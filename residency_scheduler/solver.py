from __future__ import annotations

import calendar
import random
from dataclasses import dataclass
from datetime import date, timedelta

import pandas as pd
from ortools.sat.python import cp_model

from residency_scheduler.db import scheduling_transaction
from residency_scheduler.repository import (
	HARD_UNAVAILABLE_TYPES,
	SCHEDULE_RULE_TYPES,
	get_assignments,
	get_expanded_schedule_requests,
	get_period,
	get_prior_assignment_history,
	get_residents,
	get_schedule_rules,
	record_solver_run,
	save_assignments,
)
from residency_scheduler.shift_categories import (
	SHIFT_WEIGHT_UNITS_BY_CATEGORY,
	shift_category_for_weekday,
)

# Raw count balance remains the first fairness tier. Categories are then balanced independently;
# category weights control the relative cost of an imbalance, not an aggregate points target.
TOTAL_FAIR_DISTRIBUTION_PENALTY = 5000
CATEGORY_FAIR_DISTRIBUTION_PENALTY = 500
TOTAL_SURPLUS_WEIGHT_PENALTY = 50
CATEGORY_SURPLUS_WEIGHT_PENALTY = 15
ROLLING_TOTAL_SURPLUS_PENALTY = 800
ROLLING_CATEGORY_SURPLUS_PENALTY = 300
RANDOM_TIE_BREAK_MAX = 100
SOFT_AWAY_ROTATION_PENALTY = 100000


@dataclass(frozen=True)
class SolverResult:
	status: str
	assignments: list[dict]
	objective_score: float | None
	warnings: list[str]


def _schedule_snapshot(period_id: int):
	return (
		get_period(period_id),
		get_residents(active_only=True),
		get_expanded_schedule_requests(period_id),
		get_schedule_rules(period_id).sort_values("id").reset_index(drop=True),
		get_prior_assignment_history(period_id, months=3),
		get_assignments(period_id),
	)


def solve_period(period_id: int, max_time_seconds: int = 120, random_seed: int | None = None) -> SolverResult:
	with scheduling_transaction():
		original = _schedule_snapshot(period_id)
	period, residents, requests, rules, prior_history, _ = original
	dates = _month_dates(period["year"], period["month"])
	required_count = int(period["required_count"])

	if residents.empty:
		result = SolverResult("NO_RESIDENTS", [], None, ["No active residents are available to schedule."])
		record_solver_run(period_id, result.status, result.objective_score, result.warnings)
		return result

	validation_errors = _validate_inputs(residents, requests, rules, dates, required_count)
	if validation_errors:
		result = SolverResult("INVALID_INPUT", [], None, validation_errors)
		record_solver_run(period_id, result.status, result.objective_score, result.warnings)
		return result

	model = cp_model.CpModel()
	resident_ids = [int(row.id) for row in residents.itertuples()]
	date_keys = [d.isoformat() for d in dates]

	works = {
		(resident_id, work_date): model.NewBoolVar(f"works_{resident_id}_{work_date}")
		for resident_id in resident_ids
		for work_date in date_keys
	}

	for work_date in date_keys:
		model.Add(sum(works[(resident_id, work_date)] for resident_id in resident_ids) == required_count)

	hard_unavailable = requests[
		(requests["priority"].str.lower() == "hard")
		& (requests["request_type"].str.lower().isin(HARD_UNAVAILABLE_TYPES | {"prefer_off"}))
	]
	for row in hard_unavailable.itertuples():
		model.Add(works[(int(row.resident_id), str(row.work_date))] == 0)

	hard_assignments = requests[
		(requests["priority"].str.lower() == "hard")
		& (requests["request_type"].str.lower().isin({"assign", "prefer_work"}))
	]
	for row in hard_assignments.itertuples():
		model.Add(works[(int(row.resident_id), str(row.work_date))] == 1)

	hard_away_allowed_dates = _explicit_hard_rule_dates(rules, hard_assignments, dates)
	hard_away_rules = rules[
		(rules["priority"].str.lower() == "hard")
		& (rules["rule_type"].str.lower() == "away_rotation")
	]
	for row in hard_away_rules.itertuples():
		resident_id = int(row.resident_id)
		allowed_dates = hard_away_allowed_dates.get(resident_id, set())
		for work_date in date_keys:
			if work_date not in allowed_dates:
				model.Add(works[(resident_id, work_date)] == 0)

	for row in residents.itertuples():
		if pd.notna(row.max_shifts):
			model.Add(sum(works[(int(row.id), work_date)] for work_date in date_keys) <= int(row.max_shifts))

	objective_terms = []

	total_required_shifts = len(date_keys) * required_count
	total_shift_counts = {
		resident_id: sum(works[(resident_id, work_date)] for work_date in date_keys)
		for resident_id in resident_ids
	}
	total_surplus = _add_distribution_objective(
		model=model,
		objective_terms=objective_terms,
		residents=residents,
		counts_by_resident=total_shift_counts,
		total_required=total_required_shifts,
		max_count=len(date_keys),
		prefix="total",
		fair_distribution_penalty=TOTAL_FAIR_DISTRIBUTION_PENALTY,
		surplus_weight_penalty=TOTAL_SURPLUS_WEIGHT_PENALTY,
	)

	category_surplus: dict[str, dict[int, cp_model.IntVar]] = {}
	for category, multiplier_units in SHIFT_WEIGHT_UNITS_BY_CATEGORY.items():
		category_dates = [
			d.isoformat()
			for d in dates
			if shift_category_for_weekday(d.weekday()) == category
		]
		category_shift_counts = {
			resident_id: sum(works[(resident_id, work_date)] for work_date in category_dates)
			for resident_id in resident_ids
		}
		category_surplus[category] = _add_distribution_objective(
			model=model,
			objective_terms=objective_terms,
			residents=residents,
			counts_by_resident=category_shift_counts,
			total_required=len(category_dates) * required_count,
			max_count=len(category_dates),
			prefix=f"category_{category}",
			fair_distribution_penalty=CATEGORY_FAIR_DISTRIBUTION_PENALTY * multiplier_units,
			surplus_weight_penalty=CATEGORY_SURPLUS_WEIGHT_PENALTY * multiplier_units,
		)

	_add_rolling_surplus_objective(
		objective_terms=objective_terms,
		resident_ids=resident_ids,
		prior_history=prior_history,
		total_surplus=total_surplus,
		category_surplus=category_surplus,
	)

	for row in requests.itertuples():
		request_type = str(row.request_type).lower()
		priority = str(row.priority).lower()
		resident_id = int(row.resident_id)
		work_date = str(row.work_date)
		if priority != "soft" or (resident_id, work_date) not in works:
			continue
		if request_type == "prefer_off":
			objective_terms.append(works[(resident_id, work_date)] * 100)
		elif request_type in {"prefer_work", "assign"}:
			objective_terms.append((1 - works[(resident_id, work_date)]) * 10)

	for row in rules.itertuples():
		if str(row.rule_type).lower() == "away_rotation" and str(row.priority).lower() == "soft":
			resident_id = int(row.resident_id)
			for work_date in date_keys:
				objective_terms.append(works[(resident_id, work_date)] * SOFT_AWAY_ROTATION_PENALTY)

	for resident_id in resident_ids:
		for first, second in zip(date_keys, date_keys[1:]):
			back_to_back = model.NewBoolVar(f"back_to_back_{resident_id}_{first}_{second}")
			model.AddBoolAnd([works[(resident_id, first)], works[(resident_id, second)]]).OnlyEnforceIf(back_to_back)
			model.AddBoolOr([works[(resident_id, first)].Not(), works[(resident_id, second)].Not()]).OnlyEnforceIf(back_to_back.Not())
			objective_terms.append(back_to_back * 40)

	for row in rules.itertuples():
		rule_type = str(row.rule_type).lower()
		resident_id = int(row.resident_id)
		target_count = int(row.target_count)
		priority = str(row.priority).lower()

		if rule_type == "weekday_count":
			rule_dates = [d.isoformat() for d in dates if d.weekday() == int(row.weekday)]
			total = sum(works[(resident_id, work_date)] for work_date in rule_dates)
			if priority == "hard":
				model.Add(total == target_count)
			else:
				deviation = model.NewIntVar(0, len(rule_dates), f"rule_deviation_{row.id}")
				model.AddAbsEquality(deviation, total - target_count)
				objective_terms.append(deviation * 60)
		elif rule_type == "weekday_pair_count":
			pair_dates = _paired_date_keys(dates, int(row.weekday), int(row.paired_weekday))
			pair_vars = []
			for first, second in pair_dates:
				pair_var = model.NewBoolVar(f"rule_pair_{row.id}_{first}_{second}")
				model.AddBoolAnd([works[(resident_id, first)], works[(resident_id, second)]]).OnlyEnforceIf(pair_var)
				model.AddBoolOr([works[(resident_id, first)].Not(), works[(resident_id, second)].Not()]).OnlyEnforceIf(pair_var.Not())
				pair_vars.append(pair_var)

			weekday_dates = [d.isoformat() for d in dates if d.weekday() == int(row.weekday)]
			paired_weekday_dates = [d.isoformat() for d in dates if d.weekday() == int(row.paired_weekday)]
			pair_total = sum(pair_vars)
			weekday_total = sum(works[(resident_id, work_date)] for work_date in weekday_dates)
			paired_weekday_total = sum(works[(resident_id, work_date)] for work_date in paired_weekday_dates)
			if priority == "hard":
				model.Add(pair_total == target_count)
				model.Add(weekday_total == target_count)
				model.Add(paired_weekday_total == target_count)
			else:
				for suffix, total, max_count in [
					("pair", pair_total, len(pair_dates)),
					("weekday", weekday_total, len(weekday_dates)),
					("paired_weekday", paired_weekday_total, len(paired_weekday_dates)),
				]:
					deviation = model.NewIntVar(0, max_count, f"rule_{suffix}_deviation_{row.id}")
					model.AddAbsEquality(deviation, total - target_count)
					objective_terms.append(deviation * 60)
		elif rule_type == "away_rotation":
			continue

	random_terms = _random_tie_break_terms(
		works=works,
		resident_ids=resident_ids,
		date_keys=date_keys,
		total_required=total_required_shifts,
		random_seed=random_seed,
	)
	random_upper_bound = total_required_shifts * RANDOM_TIE_BREAK_MAX
	model.Minimize(sum(objective_terms) * (random_upper_bound + 1) + sum(random_terms))

	solver = cp_model.CpSolver()
	solver.parameters.max_time_in_seconds = max_time_seconds
	solver.parameters.num_search_workers = 1
	status = solver.Solve(model)
	status_name = solver.StatusName(status)

	if status not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
		result = SolverResult(status_name, [], None, ["No feasible schedule found. Review hard requests, rules, and max shift limits."])
		record_solver_run(period_id, result.status, result.objective_score, result.warnings)
		return result

	hard_assignment_pairs = {(int(row.resident_id), str(row.work_date)) for row in hard_assignments.itertuples()}
	assignments: list[dict] = []
	for resident_id in resident_ids:
		for work_date in date_keys:
			if solver.Value(works[(resident_id, work_date)]) == 1:
				is_hard_assigned = (resident_id, work_date) in hard_assignment_pairs
				assignments.append(
					{
						"work_date": work_date,
						"resident_id": resident_id,
						"source": "request" if is_hard_assigned else "solver",
						"is_locked": int(is_hard_assigned),
					}
				)

	with scheduling_transaction():
		current = _schedule_snapshot(period_id)
		if original[0] != current[0] or any(not before.equals(after) for before, after in zip(original[1:], current[1:])):
			result = SolverResult("STALE_INPUT", [], None, ["The schedule or its inputs changed during generation. Run the scheduler again."])
		else:
			save_assignments(period_id, assignments)
			result = SolverResult(status_name, assignments, float(solver.ObjectiveValue()), [])
		record_solver_run(period_id, result.status, result.objective_score, result.warnings)
	return result


def _month_dates(year: int, month: int) -> list[date]:
	last_day = calendar.monthrange(int(year), int(month))[1]
	return [date(int(year), int(month), day) for day in range(1, last_day + 1)]


def _paired_date_keys(dates: list[date], weekday: int, paired_weekday: int) -> list[tuple[str, str]]:
	date_set = set(dates)
	pairs = []
	for first in dates:
		second = first + timedelta(days=1)
		if first.weekday() == weekday and second in date_set and second.weekday() == paired_weekday:
			pairs.append((first.isoformat(), second.isoformat()))
	return pairs


def _explicit_hard_rule_dates(rules: pd.DataFrame, hard_assignments: pd.DataFrame, dates: list[date]) -> dict[int, set[str]]:
	allowed: dict[int, set[str]] = {}
	for row in hard_assignments.itertuples():
		allowed.setdefault(int(row.resident_id), set()).add(str(row.work_date))

	hard_rules = rules[rules["priority"].str.lower() == "hard"] if not rules.empty else rules
	for row in hard_rules.itertuples():
		rule_type = str(row.rule_type).lower()
		resident_id = int(row.resident_id)
		target_count = int(row.target_count)
		if rule_type == "weekday_count" and target_count > 0:
			allowed.setdefault(resident_id, set()).update(d.isoformat() for d in dates if d.weekday() == int(row.weekday))
		elif rule_type == "weekday_pair_count" and target_count > 0 and pd.notna(row.paired_weekday):
			pair_dates = _paired_date_keys(dates, int(row.weekday), int(row.paired_weekday))
			resident_dates = allowed.setdefault(resident_id, set())
			for first, second in pair_dates:
				resident_dates.add(first)
				resident_dates.add(second)
	return allowed


def _add_distribution_objective(
	model: cp_model.CpModel,
	objective_terms: list,
	residents: pd.DataFrame,
	counts_by_resident: dict[int, cp_model.LinearExpr],
	total_required: int,
	max_count: int,
	prefix: str,
	fair_distribution_penalty: int,
	surplus_weight_penalty: int,
) -> dict[int, cp_model.IntVar]:
	resident_count = len(counts_by_resident)
	base = total_required // resident_count
	ceiling = base + (1 if total_required % resident_count else 0)
	surplus_by_resident = {}

	for row in residents.itertuples():
		resident_id = int(row.id)
		count = counts_by_resident[resident_id]
		under_base = model.NewIntVar(0, max_count, f"{prefix}_under_base_{resident_id}")
		over_ceiling = model.NewIntVar(0, max_count, f"{prefix}_over_ceiling_{resident_id}")
		surplus = model.NewIntVar(0, max_count, f"{prefix}_surplus_{resident_id}")

		model.Add(under_base >= base - count)
		model.Add(over_ceiling >= count - ceiling)
		model.Add(surplus >= count - base)
		surplus_by_resident[resident_id] = surplus

		objective_terms.append(under_base * fair_distribution_penalty)
		objective_terms.append(over_ceiling * fair_distribution_penalty)
		objective_terms.append(surplus * _weight_penalty(row.weight, surplus_weight_penalty))
	return surplus_by_resident


def _add_rolling_surplus_objective(
	objective_terms: list,
	resident_ids: list[int],
	prior_history: pd.DataFrame,
	total_surplus: dict[int, cp_model.IntVar],
	category_surplus: dict[str, dict[int, cp_model.IntVar]],
) -> None:
	if prior_history.empty:
		return

	prior_total_surplus = _historical_surplus_counts(prior_history, resident_ids)
	prior_category_surplus = {
		category: _historical_surplus_counts(prior_history, resident_ids, category=category)
		for category in category_surplus
	}

	for resident_id in resident_ids:
		total_penalty = prior_total_surplus.get(resident_id, 0) * ROLLING_TOTAL_SURPLUS_PENALTY
		if total_penalty and resident_id in total_surplus:
			objective_terms.append(total_surplus[resident_id] * total_penalty)

		for category, current_surplus in category_surplus.items():
			category_penalty = (
				prior_category_surplus[category].get(resident_id, 0)
				* ROLLING_CATEGORY_SURPLUS_PENALTY
				* SHIFT_WEIGHT_UNITS_BY_CATEGORY[category]
			)
			if category_penalty and resident_id in current_surplus:
				objective_terms.append(current_surplus[resident_id] * category_penalty)


def _historical_surplus_counts(
	prior_history: pd.DataFrame,
	resident_ids: list[int],
	category: str | None = None,
) -> dict[int, int]:
	surplus_counts = {resident_id: 0 for resident_id in resident_ids}
	resident_count = len(resident_ids)
	if resident_count == 0:
		return surplus_counts

	history = prior_history.copy()
	if category is not None:
		history = history[history["shift_category"] == category]
	if history.empty:
		return surplus_counts

	for _, month_assignments in history.groupby(["year", "month", "period_id"]):
		total_required = len(month_assignments)
		counts = month_assignments["resident_id"].astype(int).value_counts().to_dict()
		if total_required == 0:
			continue
		base = total_required // resident_count
		for resident_id in resident_ids:
			surplus_counts[resident_id] += max(0, counts.get(resident_id, 0) - base)
	return surplus_counts


def _random_tie_break_terms(
	works: dict[tuple[int, str], cp_model.IntVar],
	resident_ids: list[int],
	date_keys: list[str],
	total_required: int,
	random_seed: int | None,
) -> list:
	if total_required <= 0:
		return []
	rng = random.Random(random_seed) if random_seed is not None else random.SystemRandom()
	return [
		works[(resident_id, work_date)] * rng.randint(1, RANDOM_TIE_BREAK_MAX)
		for resident_id in resident_ids
		for work_date in date_keys
	]


def _weight_penalty(weight, multiplier: int) -> int:
	if pd.isna(weight):
		return multiplier
	return max(1, int(round(float(weight) * multiplier)))


def _validate_inputs(
	residents: pd.DataFrame,
	requests: pd.DataFrame,
	rules: pd.DataFrame,
	dates: list[date],
	required_count: int,
) -> list[str]:
	errors: list[str] = []
	valid_residents = set(residents["id"].astype(int).tolist())
	valid_dates = {item.isoformat() for item in dates}
	resident_names = {
		int(row.id): str(row.name)
		for row in residents.itertuples()
	}

	def display_name(resident_id: int, fallback: str | None = None) -> str:
		return resident_names.get(int(resident_id), str(fallback or "Unknown resident"))

	if required_count > len(valid_residents):
		active_names = ", ".join(sorted(resident_names.values())) or "none"
		errors.append(
			f"Each date requires {required_count} resident(s), but only {len(valid_residents)} active resident(s) exist: "
			f"{active_names}."
		)

	total_required = len(dates) * required_count
	configured_capacity = 0
	has_unbounded_capacity = False
	for row in residents.itertuples():
		if pd.notna(row.max_shifts):
			configured_capacity += int(row.max_shifts)
		else:
			has_unbounded_capacity = True
	if not has_unbounded_capacity and configured_capacity < total_required:
		capacity_details = ", ".join(
			f"{row.name}: {int(row.max_shifts)}"
			for row in residents.sort_values("name").itertuples()
		)
		errors.append(
			f"Configured max shifts allow only {configured_capacity} total assignment(s), but the period requires "
			f"{total_required}. Resident limits: {capacity_details}."
		)

	for row in requests.itertuples():
		resident_name = display_name(row.resident_id, getattr(row, "resident_name", None))
		if int(row.resident_id) not in valid_residents:
			errors.append(f"Request references inactive or missing resident {resident_name}.")
		if str(row.work_date) not in valid_dates:
			errors.append(f"{resident_name}'s request date {row.work_date} is outside the selected month.")

	for row in rules.itertuples():
		resident_name = display_name(row.resident_id, getattr(row, "resident_name", None))
		if int(row.resident_id) not in valid_residents:
			errors.append(f"Rule references inactive or missing resident {resident_name}.")
		rule_type = str(row.rule_type).lower()
		if rule_type not in SCHEDULE_RULE_TYPES:
			errors.append(
				f"{resident_name}'s rule is not supported. Use weekday_count, weekday_pair_count, or away_rotation."
			)
		if rule_type != "away_rotation" and str(row.comparator).lower() != "exactly":
			errors.append(f"{resident_name}'s rule must use the exactly comparator.")
		target_count = int(row.target_count)
		if rule_type == "weekday_pair_count":
			if pd.isna(row.paired_weekday):
				errors.append(f"{resident_name}'s weekday-pair rule requires a paired weekday.")
				continue
			weekday = int(row.weekday)
			paired_weekday = int(row.paired_weekday)
			if paired_weekday != (weekday + 1) % 7:
				errors.append(f"{resident_name}'s paired weekday rule must use adjacent weekdays.")
				continue
			available_pairs = len(_paired_date_keys(dates, weekday, paired_weekday))
			if target_count > available_pairs:
				errors.append(
					f"{resident_name}'s rule target count {target_count} exceeds "
					f"{available_pairs} available adjacent weekday pair(s)."
				)

	hard_assignments = requests[
		(requests["priority"].str.lower() == "hard")
		& (requests["request_type"].str.lower().isin({"assign", "prefer_work"}))
	]
	if not hard_assignments.empty:
		for work_date, group in hard_assignments.groupby("work_date"):
			hard_work_count = group["resident_id"].astype(int).nunique()
			if hard_work_count > required_count:
				resident_list = ", ".join(
					display_name(resident_id)
					for resident_id in sorted(group["resident_id"].astype(int).unique())
				)
				errors.append(
					f"{work_date} has {hard_work_count} hard assign request(s) or hard prefer-work request(s), "
					f"but only requires {required_count} resident(s): {resident_list}."
				)

		for resident_id, group in hard_assignments.groupby("resident_id"):
			matches = residents.loc[residents["id"].astype(int) == int(resident_id), "max_shifts"]
			hard_work_count = group["work_date"].astype(str).nunique()
			if not matches.empty and pd.notna(matches.iloc[0]) and hard_work_count > int(matches.iloc[0]):
				errors.append(
					f"{display_name(resident_id)} has {hard_work_count} hard work request(s), "
					f"exceeding max_shifts {int(matches.iloc[0])}."
				)

	hard_unavailable = requests[
		(requests["priority"].str.lower() == "hard")
		& (requests["request_type"].str.lower().isin(HARD_UNAVAILABLE_TYPES | {"prefer_off"}))
	]
	if not hard_assignments.empty and not hard_unavailable.empty:
		conflicts = hard_assignments.merge(hard_unavailable, on=["resident_id", "work_date"], suffixes=("_assign", "_unavailable"))
		for row in conflicts.itertuples():
			errors.append(
				f"Hard request conflict: {display_name(row.resident_id)} must work on {row.work_date} "
				"but is marked hard unavailable/off."
			)

	hard_away_rules = rules[
		(rules["priority"].str.lower() == "hard")
		& (rules["rule_type"].str.lower() == "away_rotation")
	]
	away_residents = set(hard_away_rules["resident_id"].astype(int).tolist()) if not hard_away_rules.empty else set()
	hard_away_allowed_dates = _explicit_hard_rule_dates(rules, hard_assignments, dates)
	for work_date in valid_dates:
		unavailable_residents = set(
			hard_unavailable.loc[hard_unavailable["work_date"].astype(str) == work_date, "resident_id"].astype(int).tolist()
		)
		away_blocked_residents = {
			resident_id
			for resident_id in away_residents
			if work_date not in hard_away_allowed_dates.get(resident_id, set())
		}
		available_count = len(valid_residents - unavailable_residents - away_blocked_residents)
		if available_count < required_count:
			blocked_residents = unavailable_residents | away_blocked_residents
			blocked_names = ", ".join(display_name(resident_id) for resident_id in sorted(blocked_residents)) or "none"
			errors.append(
				f"{work_date} has only {available_count} available resident(s), but requires {required_count}. "
				f"Blocked residents: {blocked_names}."
			)

	return errors
