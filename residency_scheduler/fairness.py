"""Academic-year policy and workload calculations for the solver and review page."""
from __future__ import annotations

from collections import Counter
from datetime import date
import json

import pandas as pd

from residency_scheduler import history, repository as repo
from residency_scheduler.shift_categories import SHIFT_CATEGORY_WEIGHTS, shift_category_for_weekday


def configure(year, weights, holidays):
	if not set(weights) <= SHIFT_CATEGORY_WEIGHTS.keys():
		raise ValueError("Unknown shift type.")
	if any(not 0.01 <= v <= 100 or round(v, 2) != v for v in weights.values()):
		raise ValueError("Use weights from 0.01 to 100 with at most two decimal places.")
	if any(history.academic_year(date.fromisoformat(day)) != year for day in holidays):
		raise ValueError(f"Enter holiday dates from July {year} through June {year + 1}.")
	repo.set_app_state(f"fairness:{year}", json.dumps(dict(weights=weights, holidays=sorted(set(holidays)))))


def policy(year):
	config = json.loads(repo.get_app_state(f"fairness:{year}") or "{}")
	return SHIFT_CATEGORY_WEIGHTS | config.get("weights", {}), set(config.get("holidays", []))


def category(day, holidays):
	return "holiday" if day in holidays else shift_category_for_weekday(date.fromisoformat(day).weekday())


def prior_calls(period, months=None):
	first = date(period["year"], period["month"], 1)
	start = date(history.academic_year(first), 7, 1)
	if months is not None:
		start = first
		for _ in range(months):
			start = repo._previous_month(start)
	versions = history.confirmed(start.year * 100 + start.month, first.year * 100 + first.month)
	return [dict(item, period_id=v["period_id"], year=v["year"], month=v["month"])
		for v in versions for item in json.loads(v["payload"])]


def counts(calls, weights, holidays):
	result = Counter()
	for row in calls:
		rid = row["resident_id"]
		kind = category(row["work_date"], holidays)
		result[rid, kind] += 1
		result[rid, "total"] += 1
		result[rid, "points"] += weights[kind]
	return result


def projection(period_id, assignments):
	period = repo.get_period(period_id)
	weights, holidays = policy(history.academic_year(date(period["year"], period["month"], 1)))
	prior = counts(prior_calls(period), weights, holidays)
	proposed = counts(assignments.to_dict("records"), weights, holidays)
	roster = repo.get_residents(active_only=True)
	rows = []
	for kind in [*weights, "total", "points"]:
		expected = sum(prior[rid, kind] + proposed[rid, kind] for rid in roster.id) / max(1, len(roster))
		for resident in roster.itertuples():
			key = resident.id, kind
			projected = prior[key] + proposed[key]
			rows.append(dict(resident_id=resident.id, resident_name=resident.name, category=kind,
				prior=prior[key], proposed=proposed[key], projected=projected,
				expected=expected, deviation=projected - expected))
	return pd.DataFrame(rows)


def compare(period_id, assignments, resident_id):
	period = repo.get_period(period_id)
	year = history.academic_year(date(period["year"], period["month"], 1))
	weights, holidays = policy(year)
	roster = repo.get_residents(active_only=True)

	def workload(calls, rid):
		days = [date.fromisoformat(item["work_date"]) for item in calls if item["resident_id"] == rid]
		busiest = max((sum(0 <= (day - start).days < 7 for day in days) for start in days), default=0)
		totals = counts(calls, weights, holidays)
		return {kind: totals[rid, kind] for kind in ["points", "total", *weights]} | {"peak": busiest}

	target = workload(assignments.to_dict("records"), resident_id)
	matches = []
	for version in history.confirmed(year * 100 + 7, (year + 1) * 100 + 7):
		calls = json.loads(version["payload"])
		for resident in roster.itertuples():
			if resident.id == resident_id:
				continue
			other = workload(calls, resident.id)
			diff = {key: abs(other[key] - target[key]) for key in target}
			distance = diff["points"] + diff["total"] + diff["peak"] + sum(diff[k] for k in weights) / 2
			matches.append(dict(resident=resident.name, month=f"{version['year']}-{version['month']:02d}",
				distance=distance, **other))
	return target, sorted(matches, key=lambda m: m["distance"])[:3]
