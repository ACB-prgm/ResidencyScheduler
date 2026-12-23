from collections import Counter
from datetime import date, timedelta

import pandas as pd
import pytest

from residency_scheduler import fairness, history, repository as repo
from residency_scheduler.db import init_db
from residency_scheduler.solver import solve_period


@pytest.fixture
def residents(tmp_path, monkeypatch):
	monkeypatch.setenv("RESIDENCY_SCHEDULER_DB", str(tmp_path / "scheduler.sqlite"))
	init_db()
	repo.save_residents(
		pd.DataFrame(
			[
				{"name": name, "active": 1, "max_shifts": 31, "weight": 1}
				for name in ("Ada Ruiz", "Ben Park", "Cameron Jones")
			]
		)
	)
	return {row.name: int(row.id) for row in repo.get_residents().itertuples()}


def save_month(year, month, pairs, *, publish):
	period_id = repo.get_or_create_schedule_period(year, month, required_count=1)
	repo.save_assignments(
		period_id,
		[{"work_date": work_date, "resident_id": resident_id} for work_date, resident_id in pairs],
	)
	if publish:
		history.confirm(period_id, "test-call-calendar", repo.get_assignments(period_id))
	return period_id


def solve_assignments(period_id):
	result = solve_period(period_id, max_time_seconds=5, random_seed=3)
	assert result.status in {"OPTIMAL", "FEASIBLE"}, result.warnings
	return {row["work_date"]: row["resident_id"] for row in result.assignments}


def require_call(resident_id, work_date):
	repo.create_schedule_request(resident_id, work_date, work_date, "assign", "hard")


def cap_calls_at_fourteen():
	repo.save_residents(repo.get_residents().assign(max_shifts=14))


def test_balances_each_shift_type_using_confirmed_history_from_six_months_ago(residents):
	ada, ben, cam = residents.values()
	counts = Counter()
	july_calls = []
	for offset in range(31):
		day = date(2026, 7, 1) + timedelta(days=offset)
		weekday = day.weekday()
		resident_id = {4: ada, 5: ben}.get(weekday, (ada, ben)[counts[weekday] % 2])
		counts[weekday] += 1
		july_calls.append((day.isoformat(), resident_id))
	save_month(2026, 7, july_calls, publish=True)
	period_id = repo.get_or_create_schedule_period(2027, 2, required_count=1)
	cap_calls_at_fourteen()
	repo.create_schedule_rule(period_id, cam, "away_rotation")
	# All other shifts are split evenly, leaving a Friday and a Saturday to trade.
	options = {"2027-02-05", "2027-02-06"}
	for offset in range(28):
		day = date(2027, 2, 1) + timedelta(days=offset)
		if day.isoformat() not in options:
			require_call((ada, ben)[offset % 2], day.isoformat())

	result = solve_assignments(period_id)

	assert result["2027-02-05"] == ben
	assert result["2027-02-06"] == ada


def test_projection_uses_equal_shares_and_recalculates_points_after_a_swap(residents):
	ada, ben, cam = residents.values()
	save_month(2026, 6, [("2026-06-25", ada)], publish=True)
	save_month(2026, 7, [("2026-07-02", ben)], publish=True)
	save_month(2026, 7, [("2026-07-02", ada)], publish=True)
	save_month(2026, 8, [("2026-08-08", ada)], publish=False)
	save_month(2026, 11, [("2026-11-26", ben)], publish=True)
	period_id = save_month(2026, 12, [("2026-12-03", ada), ("2026-12-05", ben)], publish=True)
	save_month(2027, 1, [("2027-01-02", ada)], publish=True)
	fairness.configure(2026, {"holiday": 3.25}, ["2026-11-26"])
	assignments = repo.get_assignments(period_id)

	projected = fairness.projection(period_id, assignments).set_index(["resident_id", "category"])

	assert projected.at[(ada, "total"), "prior"] == 1
	assert projected.at[(ada, "total"), "proposed"] == 1
	assert projected.at[(ada, "total"), "projected"] == 2
	assert projected.at[(ben, "holiday"), "prior"] == 1
	assert projected.at[(ben, "thursday"), "prior"] == 0
	assert projected.at[(ben, "points"), "prior"] == 3.25
	assert projected.at[(cam, "total"), "projected"] == 0
	assert projected.at[(cam, "total"), "expected"] == pytest.approx(4 / 3)
	assert projected.at[(cam, "total"), "deviation"] == pytest.approx(-4 / 3)
	swapped = assignments.assign(resident_id=assignments["resident_id"].replace({ada: ben, ben: ada}))
	after = fairness.projection(period_id, swapped).set_index(["resident_id", "category"])

	assert after.at[(ada, "total"), "projected"] == projected.at[(ada, "total"), "projected"]
	assert after.at[(ada, "points"), "projected"] - projected.at[(ada, "points"), "projected"] == 1.5
	assert after.at[(ben, "points"), "projected"] - projected.at[(ben, "points"), "projected"] == -1.5


def test_city_of_hope_requires_only_one_consecutive_weekend_pair(residents):
	ada = residents["Ada Ruiz"]
	period_id = repo.get_or_create_schedule_period(2026, 8, required_count=1)
	repo.create_schedule_rule(period_id, ada, "city_of_hope", priority="hard")
	repo.create_schedule_request(ada, "2026-08-07", "2026-08-07", "vacation", "hard")

	assignments = solve_assignments(period_id)
	friday, saturday = sorted(date.fromisoformat(day) for day, resident in assignments.items() if resident == ada)
	assert friday.weekday() == 4
	assert saturday - friday == timedelta(days=1)
	assert friday != date(2026, 8, 7)

	require_call(ada, "2026-08-10")
	conflict = solve_period(period_id, max_time_seconds=5)
	assert conflict.status in {"INVALID_INPUT", "INFEASIBLE"}
	assert dict(repo.get_assignments(period_id)[["work_date", "resident_id"]].itertuples(index=False, name=None)) == assignments


@pytest.mark.parametrize(
	("contenders", "required_resident", "expected"),
	[
		(("Ada Ruiz", "Cameron Jones"), None, "Ada Ruiz"),
		(("Ada Ruiz", "Ben Park"), None, "Ben Park"),
		(("Ada Ruiz", "Ben Park"), "Cameron Jones", "Cameron Jones"),
	],
)
def test_vacation_thursday_ranks_eligible_seniors_then_cumulative_thursdays(
	residents, contenders, required_resident, expected,
):
	ada = residents["Ada Ruiz"]
	save_month(2026, 7, [("2026-07-02", ada), ("2026-07-09", ada)], publish=True)
	period_id = repo.get_or_create_schedule_period(2026, 8, required_count=1)
	for name in contenders:
		repo.create_schedule_request(
			residents[name], "2026-08-14", "2026-08-17", "vacation", "hard", request_thursday=True,
		)
	if required_resident:
		require_call(residents[required_resident], "2026-08-13")

	assignments = solve_assignments(period_id)

	assert assignments["2026-08-13"] == residents[expected]
	for day in ("2026-08-14", "2026-08-15", "2026-08-16", "2026-08-17"):
		assert assignments[day] not in {residents[name] for name in contenders}


def test_resident_spacing_choice_changes_schedule_when_fairness_is_equal(residents):
	ada, ben, cam = residents.values()
	period_id = repo.get_or_create_schedule_period(2027, 2, required_count=1)
	cap_calls_at_fourteen()
	repo.create_schedule_rule(period_id, cam, "away_rotation")
	# February 1 and 9 are the same shift category. Ada already works on the 2nd,
	# making the choice a one-day gap versus a seven-day gap.
	for day in range(1, 29):
		if day in {1, 9}:
			continue
		assigned = ada if day == 2 or day >= 17 else ben
		require_call(assigned, f"2027-02-{day:02d}")
	repo.set_spacing_priority(ada, "spread")

	spread = solve_assignments(period_id)

	repo.set_spacing_priority(ada, "group")
	grouped = solve_assignments(period_id)
	assert spread["2027-02-09"] == ada
	assert grouped["2027-02-01"] == ada


def test_compare_uses_latest_confirmed_months_and_rolling_week(residents):
	ada, ben, cam = residents.values()
	save_month(2026, 7, [("2026-07-02", ben)], publish=True)
	save_month(2026, 7, [("2026-07-02", ben), ("2026-07-04", ben)], publish=True)
	save_month(2026, 8, [("2026-08-01", cam)], publish=False)
	period = save_month(2026, 9, [("2026-09-03", ada), ("2026-09-05", ada)], publish=False)
	target, matches = fairness.compare(period, repo.get_assignments(period), ada)
	assert target["peak"] == 2
	assert len(matches) == 2
	assert matches[0]["resident"] == "Ben Park" and matches[0]["distance"] == 0
	assert {row["month"] for row in matches} == {"2026-07"}
