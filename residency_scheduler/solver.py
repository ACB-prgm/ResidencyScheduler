from __future__ import annotations

import calendar
import random
import time
from dataclasses import dataclass
from datetime import date

import pandas as pd
from ortools.sat.python import cp_model

from residency_scheduler import fairness, history, repository as repo
from residency_scheduler.calendar import vacations
from residency_scheduler.db import scheduling_transaction
from residency_scheduler.repository import (
	HARD_OFF_REQUEST_TYPES,
	SCHEDULE_RULE_TYPES,
	explicit_hard_rule_dates,
	get_assignments,
	get_expanded_schedule_requests,
	get_period,
	get_residents,
	get_schedule_rules,
	hard_request_groups,
	record_solver_run,
	save_assignments,
	weekday_rule_groups,
)

RANDOM_TIE_BREAK_MAX = 100


@dataclass(frozen=True)
class SolverResult:
	status: str
	assignments: list[dict]
	objective_score: float | None
	warnings: list[str]


def _schedule_snapshot(period_id: int):
	period = get_period(period_id)
	first = date(period["year"], period["month"], 1)
	spacings = repo.read_sql("SELECT key, value FROM app_state WHERE substr(key,1,8)='spacing:'")
	return (
		(period, fairness.policy(history.academic_year(first)), fairness.prior_calls(period),
			fairness.prior_calls(period, months=1), dict(zip(spacings.key, spacings.value))),
		get_residents(active_only=True),
		get_expanded_schedule_requests(period_id),
		get_schedule_rules(period_id).sort_values("id").reset_index(drop=True),
		get_assignments(period_id),
	)


def solve_period(period_id: int, max_time_seconds: int = 120, random_seed: int | None = None) -> SolverResult:
	try:
		vacations.sync()
	except ValueError as exc:
		return SolverResult("VACATION_SYNC_FAILED", [], None, [str(exc)])
	with scheduling_transaction():
		original = _schedule_snapshot(period_id)
	(period, (weights, holidays), prior, previous, settings), residents, requests, rules, _ = original
	past = fairness.counts(prior, weights, holidays)
	choices = {rid: settings.get(f"spacing:{rid}", "default") for rid in residents.id}
	rules = rules[rules["resident_id"].isin(residents["id"])].assign(
		rule_type=lambda frame: frame["rule_type"].str.lower(),
		priority=lambda frame: frame["priority"].str.lower(),
	)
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

	hard_assignments, hard_unavailable = hard_request_groups(requests)
	for row in hard_unavailable.itertuples():
		model.Add(works[(int(row.resident_id), str(row.work_date))] == 0)
	for row in hard_assignments.itertuples():
		model.Add(works[(int(row.resident_id), str(row.work_date))] == 1)

	hard_away_allowed_dates = explicit_hard_rule_dates(rules, hard_assignments, dates)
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

	total_required_shifts = len(date_keys) * required_count
	total_shift_counts = {rid: sum(works[rid, day] for day in date_keys) for rid in resident_ids}
	minimums = []
	for row in residents.itertuples():
		if pd.notna(row.min_shifts) and row.min_shifts > 0:
			target = min(int(row.min_shifts), len(date_keys))
			shortfall = model.NewIntVar(0, target, f"minimum_shortfall_{row.id}")
			model.Add(shortfall >= target - total_shift_counts[row.id])
			minimums.append(shortfall)

	vacation = []
	contenders = requests[requests["source"] == "derived"]
	for day, group in contenders.groupby("work_date"):
		def rank(row):
			junior = vacations.surname(row.resident_name) not in {"ruiz", "park", "reddy"}
			return junior, past[row.resident_id, "thursday"], round(past[row.resident_id, "points"], 2)
		ranks = sorted({rank(row) for row in group.itertuples()})
		for row in group.itertuples():
			vacation.append((1 - works[row.resident_id, day]) * (len(contenders)**2 + 1 + len(ranks) - ranks.index(rank(row))))

	primary, secondary = [], []
	for row in requests.itertuples():
		if row.priority != "soft" or row.source == "derived":
			continue
		shift = works[row.resident_id, row.work_date]
		miss = shift if row.request_type in HARD_OFF_REQUEST_TYPES else 1 - shift
		terms = secondary if choices[row.resident_id] in {"spread", "group"} else primary
		terms.append(miss * (2 if row.request_type in HARD_OFF_REQUEST_TYPES else 1))
	for row in rules.itertuples():
		if row.rule_type == "away_rotation" and row.priority == "soft":
			primary.append(total_shift_counts[row.resident_id])

	for row in rules.itertuples():
		if row.rule_type == "away_rotation":
			continue
		resident_id = int(row.resident_id)
		for group_index, group in enumerate(weekday_rule_groups(row, dates)):
			target_count = 0 if row.rule_type == "city_of_hope" and group_index == 3 else int(row.target_count)
			group_terms = []
			for date_index, shift_dates in enumerate(group):
				shift_vars = [works[(resident_id, work_date)] for work_date in shift_dates]
				if len(shift_vars) == 1:
					group_terms.append(shift_vars[0])
				else:
					pair = model.NewBoolVar(f"rule_pair_{row.id}_{date_index}")
					model.AddMinEquality(pair, shift_vars)
					group_terms.append(pair)
			total = sum(group_terms)
			if row.priority == "hard":
				model.Add(total == target_count)
			else:
				bound = max(target_count, abs(len(group) - target_count))
				deviation = model.NewIntVar(0, bound, f"rule_deviation_{row.id}_{group_index}")
				model.AddAbsEquality(deviation, total - target_count)
				primary.append(deviation)

	balance, burden = _annual_objectives(model, works, resident_ids, date_keys, required_count, past, weights, holidays)
	strong, ordinary = _spacing(model, works, residents, date_keys, previous, choices, required_count)
	random_terms = _random_tie_break_terms(works, resident_ids, date_keys, total_required_shifts, random_seed)
	seniority = sum(int(row.weight) * total_shift_counts[row.id] for row in residents.itertuples())
	tiebreak = seniority * (total_required_shifts * RANDOM_TIE_BREAK_MAX + 1) + sum(random_terms)
	objectives = [sum(vacation), sum(minimums), balance, burden, sum(primary) * 100 + sum(strong),
		sum(secondary), sum(ordinary), tiebreak]
	status_name, solver, score = _optimize(model, works, objectives, max_time_seconds, random_seed)
	if solver is None:
		warning = "No feasible schedule found. Review required requests, monthly rules and shift limits."
		if rules.rule_type.eq("city_of_hope").any():
			warning += " City of Hope requires one available Friday and following Saturday, with every other day off."
		result = SolverResult(status_name, [], None, [warning])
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

	_refine_gaps(assignments, requests, rules, choices, previous, holidays, required_count)
	with scheduling_transaction():
		current = _schedule_snapshot(period_id)
		if original[0] != current[0] or any(not before.equals(after) for before, after in zip(original[1:], current[1:])):
			result = SolverResult("STALE_INPUT", [], None, ["The schedule or its inputs changed during generation. Run the scheduler again."])
		else:
			save_assignments(period_id, assignments)
			missed = [f"{row.resident_name} missed the pre-vacation Thursday on {row.work_date}."
				for row in contenders.itertuples() if not solver.Value(works[row.resident_id, row.work_date])]
			result = SolverResult(status_name, assignments, float(score), missed)
		record_solver_run(period_id, result.status, result.objective_score, result.warnings)
	return result


def _month_dates(year: int, month: int) -> list[date]:
	last_day = calendar.monthrange(int(year), int(month))[1]
	return [date(int(year), int(month), day) for day in range(1, last_day + 1)]


def _balance_cost(model, counts, prior, total, maximum, label):
	"""Convex cost with zero penalty for both nearest integer shares."""
	base = (sum(prior.values()) + total) // len(counts)
	terms = []
	for rid, count in counts.items():
		delta = prior[rid] + count - base
		limit = max(abs(prior[rid] - base), abs(prior[rid] + maximum - base))
		cost = model.NewIntVar(0, limit * (limit + 1), f"{label}_cost_{rid}")
		# Supporting lines of x(x-1) on the attainable integer range.
		for k in range(prior[rid] - base, prior[rid] + maximum - base):
			model.Add(cost >= 2 * k * delta - k * (k + 1))
		terms.append(cost)
	return sum(terms)


def _annual_objectives(model, works, ids, days, required, past, weights, holidays):
	balance = []
	points = {rid: round(past[rid, "points"] * 100) for rid in ids}
	total_points = sum(points.values())
	for kind in [*weights, "total"]:
		keys = [day for day in days if kind == "total" or fairness.category(day, holidays) == kind]
		if not keys:
			continue
		counts = {rid: sum(works[rid, day] for day in keys) for rid in ids}
		prior = {rid: past[rid, kind] for rid in ids}
		balance.append(_balance_cost(model, counts, prior, required * len(keys), len(keys), kind))
		if kind != "total":
			units = round(weights[kind] * 100)
			total_points += units * required * len(keys)
			for rid in ids:
				points[rid] += counts[rid] * units
	deviations = []
	for rid in ids:
		diff = model.NewIntVar(0, total_points * len(ids), f"points_{rid}")
		model.AddAbsEquality(diff, points[rid] * len(ids) - total_points)
		deviations.append(diff)
	return sum(balance), sum(deviations)


def _refine_gaps(assignments, requests, rules, choices, previous, holidays, required):
	"""Improve a time-limited solution by trading unrestricted dates of the same type."""
	fixed = {(row.resident_id, row.work_date) for row in requests.itertuples()}
	restricted = set(rules.resident_id)
	horizon = min(15, max(4, len(choices) * 2 // required))
	days = {rid: set() for rid in choices}
	for item in [*previous, *assignments]:
		if item["resident_id"] in days:
			days[item["resident_id"]].add(date.fromisoformat(item["work_date"]).toordinal())
	free = [item for item in assignments if item["resident_id"] not in restricted
		and (item["resident_id"], item["work_date"]) not in fixed]

	def delta(rid, old, new):
		gain = sum(max(0, horizon - abs(day - new)) ** 2 - max(0, horizon - abs(day - old)) ** 2
			for day in days[rid] if day != old)
		if choices[rid] == "group":
			gain = -gain
		return gain if choices[rid] in {"group", "spread"} else 0, gain

	by_type = {}
	for item in free:
		by_type.setdefault(fairness.category(item["work_date"], holidays), []).append(item)
	for _ in range(len(free)):
		best = (0, 0)
		for group in by_type.values():
			for i, a in enumerate(group):
				for b in group[i+1:]:
					x, y = a["resident_id"], b["resident_id"]
					left, right = a["work_date"], b["work_date"]
					if x == y or (x, right) in fixed or (y, left) in fixed:
						continue
					d, e = date.fromisoformat(left).toordinal(), date.fromisoformat(right).toordinal()
					if e in days[x] or d in days[y]:
						continue
					change = tuple(sum(pair) for pair in zip(delta(x, d, e), delta(y, e, d)))
					if change < best:
						best, trade = change, (a, b, x, y, d, e)
		if best == (0, 0):
			break
		a, b, x, y, d, e = trade
		a["resident_id"], b["resident_id"] = y, x
		days[x].remove(d)
		days[y].remove(e)
		days[x].add(e)
		days[y].add(d)


def _spacing(model, works, residents, days, previous, choices, required):
	strong, ordinary = [], []
	for row in residents.itertuples():
		rid = row.id
		mode = choices.get(rid, "default")
		target = strong if mode in {"spread", "group"} else ordinary
		sign = -1 if mode == "group" else 1
		horizon = min(15, max(4, (len(residents) * 2) // required))
		last_dates = [date.fromisoformat(item["work_date"]) for item in previous if item["resident_id"] == rid]
		for index, day in enumerate(days):
			for past_day in last_dates:
				gap = (date.fromisoformat(day) - past_day).days
				if gap < horizon:
					target.append(sign * (horizon - gap) ** 2 * works[rid, day])
			if pd.notna(row.max_shifts) and row.max_shifts <= 1:
				continue
			for gap in range(1, min(horizon, len(days) - index)):
				pair = model.NewBoolVar(f"gap_{rid}_{index}_{gap}")
				model.AddMinEquality(pair, [works[rid, day], works[rid, days[index + gap]]])
				target.append(sign * (horizon - gap) ** 2 * pair)
	return strong, ordinary


def _optimize(model, works, objectives, seconds, seed):
	"""Constrain each achieved cost before considering the next priority."""
	deadline = time.monotonic() + seconds
	best = None
	optimal = True
	score = 0
	for index, objective in enumerate(objectives):
		if isinstance(objective, int):
			continue
		remaining = deadline - time.monotonic()
		if remaining <= 0:
			optimal = False
			break
		model.Minimize(objective)
		solver = cp_model.CpSolver()
		# Reserve nearly all remaining time for spacing before breaking ordinary ties.
		if index == len(objectives) - 2:
			solver.parameters.max_time_in_seconds = max(remaining * 0.8, remaining - 1)
		elif index == len(objectives) - 1:
			solver.parameters.max_time_in_seconds = min(remaining, 1)
		else:
			solver.parameters.max_time_in_seconds = remaining / (len(objectives) - index)
		solver.parameters.num_search_workers = 1
		if seed is not None:
			solver.parameters.random_seed = seed
		status = solver.Solve(model)
		if status not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
			if best is None:
				return solver.StatusName(status), None, None
			optimal = False
			break
		best = solver
		optimal &= status == cp_model.OPTIMAL
		value = solver.Value(objective)
		score += value
		if index + 1 < len(objectives):
			model.Add(objective <= value)
			model.ClearHints()
			for var in works.values():
				model.AddHint(var, solver.Value(var))
	return "OPTIMAL" if optimal else "FEASIBLE", best, score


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
			available_pairs = len(weekday_rule_groups(row, dates)[0])
			if row.priority == "hard" and target_count > available_pairs:
				errors.append(
					f"{resident_name}'s rule target count {target_count} exceeds "
					f"{available_pairs} available adjacent weekday pair(s)."
				)

	hard_assignments, hard_unavailable = hard_request_groups(requests)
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
	hard_away_allowed_dates = explicit_hard_rule_dates(rules, hard_assignments, dates)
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
