from __future__ import annotations

import pandas as pd
import pytest

from residency_scheduler.colors import RESIDENT_COLOR_PALETTE
from residency_scheduler.db import get_connection, init_db
from residency_scheduler.repository import (
	StaleRosterError,
	create_recurring_preference,
	create_schedule_rule,
	create_schedule_request,
	delete_schedule_assignments,
	delete_recurring_preference,
	delete_schedule_request,
	evaluate_assignment_preference_impacts,
	find_hard_schedule_request_conflicts,
	get_hard_schedule_requests_for_conflict_check,
	get_or_create_schedule_period,
	get_assignment_calendar,
	get_calendar_months,
	get_assignments,
	get_expanded_schedule_requests,
	get_period,
	get_prior_assignment_history,
	get_recurring_preferences_for_editor,
	get_resident_options,
	get_residents,
	get_user_default_google_calendar_id,
	get_schedule_rules,
	get_schedule_runs,
	get_schedule_periods,
	get_schedule_requests_for_editor,
	get_workload_summary,
	get_workload_summary_for_scope,
	replace_schedule_requests,
	replace_schedule_rules,
	record_solver_run,
	save_assignments,
	save_residents,
	set_user_default_google_calendar_id,
	seed_months,
	swap_assignment_residents,
	update_assignment_resident,
	update_recurring_preference,
	update_schedule_request,
	update_schedule_period_settings,
	update_schedule_rule,
)
from residency_scheduler.solver import solve_period


@pytest.fixture
def isolated_db(tmp_path, monkeypatch):
	monkeypatch.setenv("RESIDENCY_SCHEDULER_DB", str(tmp_path / "test.sqlite"))
	init_db()


def test_calendar_month_seeding_creates_ten_years(isolated_db):
	seed_months(start_year=2030, years=10)

	months = get_calendar_months()
	window = months[(months["year"] >= 2030) & (months["year"] <= 2039)]
	assert len(window) == 120
	assert {"2030-01", "2039-12"}.issubset(set(window["month_key"]))


def test_schedule_period_is_unique_per_year_month(isolated_db):
	first = get_or_create_schedule_period(2026, 9, required_count=1)
	second = get_or_create_schedule_period(2026, 9, required_count=3)

	periods = get_schedule_periods(year=2026, month=9)
	assert first == second
	assert len(periods) == 1
	assert int(periods.iloc[0]["id"]) == first


def test_month_settings_update_selected_period(isolated_db):
	save_residents(
		pd.DataFrame(
			[
				{"name": "Ada", "email": "ada@example.com", "max_shifts": 10, "min_shifts": None, "weight": 1, "active": 1},
			]
		)
	)
	period_id = get_or_create_schedule_period(2026, 9, required_count=1)
	save_assignments(period_id, [{"work_date": "2026-09-01", "resident_id": 1}])

	update_schedule_period_settings(period_id, required_count=2, google_calendar_id="calendar@example.com")
	period = get_period(period_id)

	assert int(period["required_count"]) == 2
	assert period["google_calendar_id"] == "calendar@example.com"
	assignments = get_assignments(period_id)
	assert not assignments.empty
	assert assignments.iloc[0]["resident_email"] == "ada@example.com"


def test_user_default_google_calendar_is_scoped_by_google_subject(isolated_db):
	set_user_default_google_calendar_id("sub-one", "calendar-one@example.com")
	set_user_default_google_calendar_id("sub-two", "calendar-two@example.com")

	assert get_user_default_google_calendar_id("sub-one") == "calendar-one@example.com"
	assert get_user_default_google_calendar_id("sub-two") == "calendar-two@example.com"
	assert get_user_default_google_calendar_id("missing-sub") is None


def test_empty_request_editor_has_no_placeholder_rows(isolated_db):
	period_id = get_or_create_schedule_period(2026, 10, required_count=1)

	editor = get_schedule_requests_for_editor(period_id)

	assert editor.empty
	assert list(editor.columns) == [
		"id",
		"resident_id",
		"resident",
		"start_date",
		"end_date",
		"request_type",
		"priority",
		"reason",
		"resident_active", "label", "request_thursday",
	]


def test_hard_request_conflict_snapshot_and_evaluator_are_global(isolated_db):
	save_residents(
		pd.DataFrame(
			[
				{"name": "Ada", "email": "", "max_shifts": 10, "min_shifts": None, "weight": 1, "active": 1},
				{"name": "Ben", "email": "", "max_shifts": 10, "min_shifts": None, "weight": 1, "active": 1},
			]
		)
	)
	vacation_id = create_schedule_request(1, "2026-08-30", "2026-09-03", "vacation", "hard", "PTO")
	create_schedule_request(1, "2026-09-01", "2026-09-01", "prefer_off", "soft", "Soft")

	snapshot = get_hard_schedule_requests_for_conflict_check()
	conflicts = find_hard_schedule_request_conflicts(
		snapshot,
		resident_id=1,
		start_date="2026-09-01",
		end_date="2026-09-05",
		request_type="assign",
		priority="hard",
	)

	assert snapshot["id"].astype(int).tolist() == [vacation_id]
	assert len(conflicts) == 1
	assert conflicts[0]["resident_name"] == "Ada"
	assert conflicts[0]["request_type"] == "vacation"
	assert conflicts[0]["overlap_start"].isoformat() == "2026-09-01"
	assert conflicts[0]["overlap_end"].isoformat() == "2026-09-03"


def test_hard_request_conflict_evaluator_allows_soft_same_side_other_resident_and_self_edit(isolated_db):
	save_residents(
		pd.DataFrame(
			[
				{"name": "Ada", "email": "", "max_shifts": 10, "min_shifts": None, "weight": 1, "active": 1},
				{"name": "Ben", "email": "", "max_shifts": 10, "min_shifts": None, "weight": 1, "active": 1},
			]
		)
	)
	assign_id = create_schedule_request(1, "2026-09-10", "2026-09-12", "assign", "hard", "Assigned")
	snapshot = get_hard_schedule_requests_for_conflict_check()

	assert not find_hard_schedule_request_conflicts(snapshot, 1, "2026-09-10", "2026-09-12", "prefer_off", "soft")
	assert not find_hard_schedule_request_conflicts(snapshot, 1, "2026-09-10", "2026-09-12", "prefer_work", "hard")
	assert not find_hard_schedule_request_conflicts(snapshot, 2, "2026-09-10", "2026-09-12", "vacation", "hard")
	assert not find_hard_schedule_request_conflicts(
		snapshot,
		1,
		"2026-09-10",
		"2026-09-12",
		"vacation",
		"hard",
		exclude_request_id=assign_id,
	)


def test_recurring_schema_initialization_is_non_destructive(isolated_db):
	save_residents(
		pd.DataFrame(
			[{"name": "Ada", "email": "", "max_shifts": 10, "min_shifts": None, "weight": 1, "active": 1}]
		)
	)
	request_id = create_schedule_request(1, "2026-09-01", "2026-09-01", "prefer_off", "hard", "Existing")

	init_db()
	init_db()

	with get_connection() as conn:
		row = conn.execute("SELECT * FROM schedule_requests WHERE id = ?", (request_id,)).fetchone()
		tables = {item["name"] for item in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()}
	assert "recurring_preferences" in tables
	assert row["priority"] == "hard"
	assert row["reason"] == "Existing"


def test_legacy_period_migration_preserves_schedule_during_color_backfill(isolated_db):
	save_residents(pd.DataFrame([{"name": "Ada"}]))
	period_id = get_or_create_schedule_period(2026, 9)
	save_assignments(period_id, [{"work_date": "2026-09-01", "resident_id": 1}])
	create_schedule_rule(period_id, 1, "away_rotation")
	record_solver_run(period_id, "FEASIBLE", 0, [])
	with get_connection() as conn:
		conn.execute("ALTER TABLE schedule_periods ADD COLUMN draft_name TEXT")
		conn.execute("UPDATE residents SET color = NULL")

	for _ in range(2):
		init_db()
		assert get_assignments(period_id)["resident_id"].tolist() == [1]
		assert get_schedule_rules(period_id)["rule_type"].tolist() == ["away_rotation"]
		assert get_schedule_runs(period_id)["solver_status"].tolist() == ["FEASIBLE"]
		assert get_residents().iloc[0]["color"]
		with get_connection() as conn:
			assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
			assert conn.execute("PRAGMA foreign_key_check").fetchall() == []


def test_recurring_preference_crud_and_soft_priority(isolated_db):
	save_residents(
		pd.DataFrame(
			[{"name": "Ada", "email": "", "max_shifts": 10, "min_shifts": None, "weight": 1, "active": 1}]
		)
	)
	preference_id = create_recurring_preference(1, "prefer_off", 0, "2026-09-01", None, "Mondays")

	created = get_recurring_preferences_for_editor().iloc[0]
	assert int(created["id"]) == preference_id
	assert created["priority"] == "soft"
	assert pd.isna(created["effective_end_date"])

	update_recurring_preference(preference_id, 1, "prefer_work", 2, "2026-09-02", "2026-12-31", "Wednesdays")
	updated = get_recurring_preferences_for_editor().iloc[0]
	assert updated["request_type"] == "prefer_work"
	assert int(updated["weekday"]) == 2
	assert str(updated["effective_end_date"]) == "2026-12-31"
	assert updated["reason"] == "Wednesdays"

	delete_recurring_preference(preference_id)
	assert get_recurring_preferences_for_editor().empty


def test_recurring_preference_validates_type_weekday_dates_and_active_resident(isolated_db):
	save_residents(
		pd.DataFrame(
			[{"name": "Ada", "email": "", "max_shifts": 10, "min_shifts": None, "weight": 1, "active": 0}]
		)
	)
	with pytest.raises(ValueError, match="active resident"):
		create_recurring_preference(1, "prefer_off", 0, "2026-09-01")
	with pytest.raises(ValueError, match="prefer_off or prefer_work"):
		create_recurring_preference(1, "vacation", 0, "2026-09-01")
	with pytest.raises(ValueError, match="Weekday"):
		create_recurring_preference(1, "prefer_off", 7, "2026-09-01")
	with pytest.raises(ValueError, match="End date"):
		create_recurring_preference(1, "prefer_off", 0, "2026-09-10", "2026-09-01")


def test_historical_solver_warnings_display_resident_names(isolated_db):
	save_residents(
		pd.DataFrame(
			[{"name": "Ada", "email": "", "max_shifts": 10, "min_shifts": None, "weight": 1, "active": 1}]
		)
	)
	period_id = get_or_create_schedule_period(2026, 8, required_count=1)
	with get_connection() as conn:
		conn.execute(
			"""
			INSERT INTO schedule_runs (period_id, solver_status, warnings_json)
			VALUES (?, 'INVALID_INPUT', ?)
			""",
			(period_id, '["Hard request conflict: resident_id 1 must work but is unavailable."]'),
		)

	runs = get_schedule_runs(period_id, limit=1)

	assert "Hard request conflict: Ada must work" in runs.iloc[0]["warnings_json"]
	assert "resident_id" not in runs.iloc[0]["warnings_json"]


def test_schedule_requests_are_not_period_owned(isolated_db):
	with get_connection() as conn:
		columns = {row["name"] for row in conn.execute("PRAGMA table_info(schedule_requests)").fetchall()}

	assert "period_id" not in columns


def test_cross_month_availability_appears_for_each_overlapping_month(isolated_db):
	save_residents(
		pd.DataFrame(
			[
				{"name": "Ada", "email": "ada@example.com", "max_shifts": 10, "min_shifts": None, "weight": 1, "active": 1},
			]
		)
	)
	september_id = get_or_create_schedule_period(2026, 9, required_count=1)
	october_id = get_or_create_schedule_period(2026, 10, required_count=1)

	request_id = create_schedule_request(1, "2026-09-25", "2026-10-10", "vacation", "", "PTO")

	september = get_schedule_requests_for_editor(september_id)
	october = get_schedule_requests_for_editor(october_id)
	assert september["id"].astype(int).tolist() == [request_id]
	assert october["id"].astype(int).tolist() == [request_id]


def test_availability_range_covering_entire_month_without_endpoints_appears(isolated_db):
	save_residents(
		pd.DataFrame(
			[
				{"name": "Ada", "email": "ada@example.com", "max_shifts": 10, "min_shifts": None, "weight": 1, "active": 1},
			]
		)
	)
	get_or_create_schedule_period(2026, 8, required_count=1)
	september_id = get_or_create_schedule_period(2026, 9, required_count=1)

	request_id = create_schedule_request(1, "2026-08-25", "2026-10-10", "vacation", "hard", "PTO")

	september = get_schedule_requests_for_editor(september_id)
	assert september["id"].astype(int).tolist() == [request_id]


def test_availability_outside_month_does_not_appear(isolated_db):
	save_residents(
		pd.DataFrame(
			[
				{"name": "Ada", "email": "ada@example.com", "max_shifts": 10, "min_shifts": None, "weight": 1, "active": 1},
			]
		)
	)
	get_or_create_schedule_period(2026, 7, required_count=1)
	september_id = get_or_create_schedule_period(2026, 9, required_count=1)

	create_schedule_request(1, "2026-07-01", "2026-07-05", "vacation", "hard", "PTO")

	assert get_schedule_requests_for_editor(september_id).empty


def test_delete_overlapping_availability_removes_it_globally(isolated_db):
	save_residents(
		pd.DataFrame(
			[
				{"name": "Ada", "email": "ada@example.com", "max_shifts": 10, "min_shifts": None, "weight": 1, "active": 1},
			]
		)
	)
	september_id = get_or_create_schedule_period(2026, 9, required_count=1)
	october_id = get_or_create_schedule_period(2026, 10, required_count=1)
	request_id = create_schedule_request(1, "2026-09-25", "2026-10-10", "vacation", "hard", "PTO")

	delete_schedule_request(request_id)

	assert get_schedule_requests_for_editor(september_id).empty
	assert get_schedule_requests_for_editor(october_id).empty


def test_adding_availability_does_not_delete_unrelated_overlapping_rows(isolated_db):
	save_residents(
		pd.DataFrame(
			[
				{"name": "Ada", "email": "ada@example.com", "max_shifts": 10, "min_shifts": None, "weight": 1, "active": 1},
				{"name": "Ben", "email": "ben@example.com", "max_shifts": 10, "min_shifts": None, "weight": 1, "active": 1},
			]
		)
	)
	september_id = get_or_create_schedule_period(2026, 9, required_count=1)
	first_id = create_schedule_request(1, "2026-09-01", "2026-09-03", "vacation", "hard", "PTO")
	second_id = create_schedule_request(2, "2026-09-04", "2026-09-05", "prefer_off", "soft", "Preference")

	editor = get_schedule_requests_for_editor(september_id)

	assert set(editor["id"].astype(int)) == {first_id, second_id}


def test_update_availability_preserves_id_and_updates_global_overlap(isolated_db):
	save_residents(
		pd.DataFrame(
			[
				{"name": "Ada", "email": "ada@example.com", "max_shifts": 10, "min_shifts": None, "weight": 1, "active": 1},
				{"name": "Ben", "email": "ben@example.com", "max_shifts": 10, "min_shifts": None, "weight": 1, "active": 1},
			]
		)
	)
	september_id = get_or_create_schedule_period(2026, 9, required_count=1)
	october_id = get_or_create_schedule_period(2026, 10, required_count=1)
	request_id = create_schedule_request(1, "2026-09-25", "2026-10-10", "vacation", "hard", "PTO")

	update_schedule_request(request_id, 2, "2026-09-28", "2026-10-02", "prefer_off", "soft", "Updated")

	september = get_schedule_requests_for_editor(september_id)
	october = get_schedule_requests_for_editor(october_id)
	for editor in [september, october]:
		assert editor["id"].astype(int).tolist() == [request_id]
		assert editor.iloc[0]["resident"] == "Ben"
		assert editor.iloc[0]["request_type"] == "prefer_off"
		assert editor.iloc[0]["priority"] == "soft"
		assert editor.iloc[0]["reason"] == "Updated"


def test_update_availability_rejects_end_date_before_start_date(isolated_db):
	save_residents(
		pd.DataFrame(
			[
				{"name": "Ada", "email": "ada@example.com", "max_shifts": 10, "min_shifts": None, "weight": 1, "active": 1},
			]
		)
	)
	request_id = create_schedule_request(1, "2026-09-25", "2026-09-25", "vacation", "hard", "PTO")

	with pytest.raises(ValueError, match="End date cannot be before start date"):
		update_schedule_request(request_id, 1, "2026-09-28", "2026-09-25", "vacation", "hard", "PTO")


def test_update_availability_excludes_current_row_but_rejects_other_conflicts(isolated_db):
	save_residents(
		pd.DataFrame(
			[
				{"name": "Ada", "email": "ada@example.com", "max_shifts": 10, "min_shifts": None, "weight": 1, "active": 1},
			]
		)
	)
	assign_id = create_schedule_request(1, "2026-09-10", "2026-09-10", "assign", "hard", "Assigned")
	soft_id = create_schedule_request(1, "2026-09-10", "2026-09-10", "prefer_off", "soft", "Preference")

	update_schedule_request(assign_id, 1, "2026-09-10", "2026-09-10", "vacation", "hard", "Converted")

	with pytest.raises(ValueError, match="Conflicting hard requests"):
		update_schedule_request(soft_id, 1, "2026-09-10", "2026-09-10", "assign", "hard", "Conflict")


def test_away_rotation_rule_saves_without_weekday_fields_and_defaults_hard(isolated_db):
	save_residents(
		pd.DataFrame(
			[
				{"name": "Ada", "email": "ada@example.com", "max_shifts": 10, "min_shifts": None, "weight": 1, "active": 1},
			]
		)
	)
	period_id = get_or_create_schedule_period(2026, 10, required_count=1)

	replace_schedule_rules(
		period_id,
		pd.DataFrame(
			[
				{
					"resident": "Ada · resident #1",
					"rule_type": "away_rotation",
					"priority": "",
					"reason": "Away rotation",
				}
			]
		),
	)

	rules = get_schedule_rules(period_id)
	assert len(rules) == 1
	assert rules.iloc[0]["rule_type"] == "away_rotation"
	assert rules.iloc[0]["priority"] == "hard"
	assert int(rules.iloc[0]["target_count"]) == 0


def test_weekday_rule_still_requires_weekday(isolated_db):
	save_residents(
		pd.DataFrame(
			[
				{"name": "Ada", "email": "ada@example.com", "max_shifts": 10, "min_shifts": None, "weight": 1, "active": 1},
			]
		)
	)
	period_id = get_or_create_schedule_period(2026, 10, required_count=1)

	with pytest.raises(ValueError, match="Weekday is required"):
		replace_schedule_rules(
			period_id,
			pd.DataFrame(
				[
					{
						"resident": "Ada · resident #1",
						"rule_type": "weekday_count",
						"priority": "hard",
						"target_count": 1,
						"reason": "",
					}
				]
			),
		)


def test_update_schedule_rule_changes_supported_rule_fields(isolated_db):
	save_residents(
		pd.DataFrame(
			[
				{"name": "Ada", "email": "ada@example.com", "max_shifts": 10, "min_shifts": None, "weight": 1, "active": 1},
				{"name": "Ben", "email": "ben@example.com", "max_shifts": 10, "min_shifts": None, "weight": 1, "active": 1},
			]
		)
	)
	period_id = get_or_create_schedule_period(2026, 10, required_count=1)
	create_schedule_rule(period_id, 1, "weekday_count", weekday=4, target_count=1, priority="hard", reason="Original")
	rule_id = int(get_schedule_rules(period_id).iloc[0]["id"])

	update_schedule_rule(
		rule_id,
		period_id,
		2,
		"weekday_pair_count",
		weekday=4,
		paired_weekday=5,
		target_count=2,
		priority="soft",
		reason="Updated",
	)

	rule = get_schedule_rules(period_id).iloc[0]
	assert int(rule["id"]) == rule_id
	assert int(rule["resident_id"]) == 2
	assert rule["rule_type"] == "weekday_pair_count"
	assert int(rule["weekday"]) == 4
	assert int(rule["paired_weekday"]) == 5
	assert int(rule["target_count"]) == 2
	assert rule["priority"] == "soft"
	assert rule["reason"] == "Updated"


def test_update_schedule_rule_can_change_to_away_rotation(isolated_db):
	save_residents(
		pd.DataFrame(
			[
				{"name": "Ada", "email": "ada@example.com", "max_shifts": 10, "min_shifts": None, "weight": 1, "active": 1},
			]
		)
	)
	period_id = get_or_create_schedule_period(2026, 10, required_count=1)
	create_schedule_rule(period_id, 1, "weekday_pair_count", weekday=4, paired_weekday=5, target_count=1, priority="hard")
	rule_id = int(get_schedule_rules(period_id).iloc[0]["id"])

	update_schedule_rule(rule_id, period_id, 1, "away_rotation", priority="hard", reason="Away")

	rule = get_schedule_rules(period_id).iloc[0]
	assert rule["rule_type"] == "away_rotation"
	assert int(rule["weekday"]) == 0
	assert pd.isna(rule["paired_weekday"])
	assert int(rule["target_count"]) == 0
	assert rule["reason"] == "Away"


def test_update_schedule_rule_does_not_cross_periods(isolated_db):
	save_residents(
		pd.DataFrame(
			[
				{"name": "Ada", "email": "ada@example.com", "max_shifts": 10, "min_shifts": None, "weight": 1, "active": 1},
			]
		)
	)
	september_id = get_or_create_schedule_period(2026, 9, required_count=1)
	october_id = get_or_create_schedule_period(2026, 10, required_count=1)
	create_schedule_rule(september_id, 1, "weekday_count", weekday=4, target_count=1, priority="hard")
	rule_id = int(get_schedule_rules(september_id).iloc[0]["id"])

	with pytest.raises(ValueError, match="selected month"):
		update_schedule_rule(rule_id, october_id, 1, "away_rotation", priority="hard")

	assert get_schedule_rules(october_id).empty
	assert get_schedule_rules(september_id).iloc[0]["rule_type"] == "weekday_count"


def test_resident_edits_preserve_existing_ids(isolated_db):
	save_residents(
		pd.DataFrame(
			[
				{"name": "Ada", "email": "ada@example.com", "max_shifts": 10, "min_shifts": None, "weight": 1.0, "active": 1},
				{"name": "Ben", "email": "ben@example.com", "max_shifts": 10, "min_shifts": None, "weight": 1.0, "active": 1},
			]
		)
	)
	existing = get_residents(active_only=False)
	ada_id = int(existing.loc[existing["name"] == "Ada", "id"].iloc[0])

	edited = existing.copy()
	edited.loc[edited["id"] == ada_id, "email"] = "ada.new@example.com"
	save_residents(edited)

	updated = get_residents(active_only=False)
	assert int(updated.loc[updated["name"] == "Ada", "id"].iloc[0]) == ada_id
	assert updated.loc[updated["id"] == ada_id, "email"].iloc[0] == "ada.new@example.com"


def test_resident_save_restores_hidden_ids_by_name(isolated_db):
	save_residents(
		pd.DataFrame(
			[
				{"name": "Ada", "email": "ada@example.com", "max_shifts": 10, "min_shifts": None, "weight": 1.0, "active": 1},
				{"name": "Ben", "email": "ben@example.com", "max_shifts": 10, "min_shifts": None, "weight": 1.0, "active": 1},
			]
		)
	)
	original = get_residents(active_only=False)
	ada_id = int(original.loc[original["name"] == "Ada", "id"].iloc[0])

	edited_without_ids = original.drop(columns=["id"]).copy()
	edited_without_ids.loc[edited_without_ids["name"] == "Ada", "email"] = "ada.hidden@example.com"
	save_residents(edited_without_ids)

	updated = get_residents(active_only=False)
	assert len(updated) == 2
	assert int(updated.loc[updated["name"] == "Ada", "id"].iloc[0]) == ada_id
	assert updated.loc[updated["id"] == ada_id, "email"].iloc[0] == "ada.hidden@example.com"


def test_resident_colors_are_auto_assigned_and_unique(isolated_db):
	save_residents(
		pd.DataFrame(
			[
				{"name": "Ada", "email": "ada@example.com", "max_shifts": 10, "min_shifts": None, "weight": 1.0, "active": 1},
				{"name": "Ben", "email": "ben@example.com", "max_shifts": 10, "min_shifts": None, "weight": 1.0, "active": 1},
			]
		)
	)

	residents = get_residents(active_only=False)

	assert residents["color"].notna().all()
	assert len(set(residents["color"])) == len(residents)
	assert set(residents["color"]).issubset(set(RESIDENT_COLOR_PALETTE))


def test_resident_pgy_levels_are_normalized_to_one_through_five(isolated_db):
	save_residents(
		pd.DataFrame(
			[
				{"name": "Ada", "email": "ada@example.com", "max_shifts": 10, "min_shifts": None, "weight": 0.4, "active": 1},
				{"name": "Ben", "email": "ben@example.com", "max_shifts": 10, "min_shifts": None, "weight": 7, "active": 1},
				{"name": "Cam", "email": "cam@example.com", "max_shifts": 10, "min_shifts": None, "weight": 3.4, "active": 1},
			]
		)
	)

	residents = get_residents(active_only=False).sort_values("name")

	assert residents["weight"].astype(int).tolist() == [1, 5, 3]


def test_resident_options_use_names_without_internal_ids(isolated_db):
	save_residents(
		pd.DataFrame(
			[
				{"name": "Ada", "email": "ada@example.com", "max_shifts": 10, "min_shifts": None, "weight": 1.0, "active": 1},
				{"name": "Ben", "email": "ben@example.com", "max_shifts": 10, "min_shifts": None, "weight": 1.0, "active": 1},
			]
		)
	)

	options = get_resident_options(active_only=True)

	assert set(options) == {"Ada", "Ben"}
	assert all("resident #" not in label for label in options)


def test_duplicate_resident_names_are_rejected(isolated_db):
	with pytest.raises(ValueError, match="Resident names must be unique"):
		save_residents(
			pd.DataFrame(
				[
					{"name": "Ada", "email": "ada@example.com", "max_shifts": 10, "min_shifts": None, "weight": 1.0, "active": 1},
					{"name": "ada", "email": "ada2@example.com", "max_shifts": 10, "min_shifts": None, "weight": 1.0, "active": 1},
				]
			)
		)


def test_resident_min_shift_above_max_shift_is_rejected(isolated_db):
	with pytest.raises(ValueError, match="Minimum shifts cannot exceed maximum shifts"):
		save_residents(
			pd.DataFrame(
				[
					{"name": "Ada", "email": "ada@example.com", "max_shifts": 3, "min_shifts": 4, "weight": 1.0, "active": 1},
				]
			)
		)


def test_duplicate_resident_colors_are_rejected(isolated_db):
	with pytest.raises(ValueError, match="Resident colors must be unique"):
		save_residents(
			pd.DataFrame(
				[
					{
						"name": "Ada",
						"email": "ada@example.com",
						"max_shifts": 10,
						"min_shifts": None,
						"weight": 1.0,
						"color": RESIDENT_COLOR_PALETTE[0],
						"active": 1,
					},
					{
						"name": "Ben",
						"email": "ben@example.com",
						"max_shifts": 10,
						"min_shifts": None,
						"weight": 1.0,
						"color": RESIDENT_COLOR_PALETTE[0],
						"active": 1,
					},
				]
			)
		)


def test_manual_reassignment_marks_assignment_manual_and_can_create_assign_request(isolated_db):
	save_residents(
		pd.DataFrame(
			[
				{"name": "Ada", "email": "ada@example.com", "max_shifts": 20, "min_shifts": None, "weight": 1.0, "active": 1},
				{"name": "Ben", "email": "ben@example.com", "max_shifts": 20, "min_shifts": None, "weight": 1.0, "active": 1},
			]
		)
	)
	period_id = get_or_create_schedule_period(2026, 8, required_count=1)
	result = solve_period(period_id, max_time_seconds=5)
	assert result.status in {"OPTIMAL", "FEASIBLE"}

	assignments = get_assignments(period_id)
	target = assignments.iloc[0]
	new_resident_id = 1 if int(target.resident_id) == 2 else 2

	update_assignment_resident(int(target.id), new_resident_id, make_locked=True, lock_reason="Test lock")

	updated = get_assignments(period_id)
	changed = updated.loc[updated["id"] == int(target.id)].iloc[0]
	requests = get_schedule_requests_for_editor(period_id)
	assert int(changed.resident_id) == new_resident_id
	assert changed.source == "manual"
	assert int(changed.is_locked) == 1
	assert len(requests) == 1
	assert requests.iloc[0]["request_type"] == "assign"


def test_swap_assignment_residents_swaps_unlocked_assignments_and_can_lock(isolated_db):
	save_residents(
		pd.DataFrame(
			[
				{"name": "Ada", "email": "ada@example.com", "max_shifts": 20, "min_shifts": None, "weight": 1, "active": 1},
				{"name": "Ben", "email": "ben@example.com", "max_shifts": 20, "min_shifts": None, "weight": 1, "active": 1},
			]
		)
	)
	period_id = get_or_create_schedule_period(2026, 8, required_count=1)
	save_assignments(
		period_id,
		[
			{"work_date": "2026-08-01", "resident_id": 1},
			{"work_date": "2026-08-02", "resident_id": 2},
		],
	)
	assignments = get_assignments(period_id)
	first_id = int(assignments.loc[assignments["work_date"] == "2026-08-01", "id"].iloc[0])
	second_id = int(assignments.loc[assignments["work_date"] == "2026-08-02", "id"].iloc[0])

	swap_assignment_residents(first_id, second_id, make_locked=True, lock_reason="Swap lock")

	updated = get_assignments(period_id)
	requests = get_schedule_requests_for_editor(period_id)
	assert int(updated.loc[updated["id"] == first_id, "resident_id"].iloc[0]) == 2
	assert int(updated.loc[updated["id"] == second_id, "resident_id"].iloc[0]) == 1
	assert int(updated.loc[updated["id"] == first_id, "is_locked"].iloc[0]) == 1
	assert len(requests) == 2
	assert set(requests["request_type"]) == {"assign"}


def test_swap_assignment_residents_rejects_hard_unavailable_target(isolated_db):
	save_residents(
		pd.DataFrame(
			[
				{"name": "Ada", "email": "ada@example.com", "max_shifts": 20, "min_shifts": None, "weight": 1, "active": 1},
				{"name": "Ben", "email": "ben@example.com", "max_shifts": 20, "min_shifts": None, "weight": 1, "active": 1},
			]
		)
	)
	period_id = get_or_create_schedule_period(2026, 8, required_count=1)
	save_assignments(
		period_id,
		[
			{"work_date": "2026-08-01", "resident_id": 1},
			{"work_date": "2026-08-02", "resident_id": 2},
		],
	)
	replace_schedule_requests(
		period_id,
		pd.DataFrame(
			[
				{
					"resident": "Ada · resident #1",
					"start_date": "2026-08-02",
					"end_date": "2026-08-02",
					"request_type": "unavailable",
					"priority": "hard",
					"reason": "Cannot swap here",
				}
			]
		),
	)
	assignments = get_assignments(period_id)

	with pytest.raises(ValueError, match="hard unavailable"):
		swap_assignment_residents(int(assignments.iloc[0].id), int(assignments.iloc[1].id))


def test_proposed_assignment_edit_reports_prefer_off_and_prefer_work_impacts(isolated_db):
	save_residents(
		pd.DataFrame(
			[
				{"name": "Ada", "email": "ada@example.com", "max_shifts": 20, "min_shifts": None, "weight": 1, "active": 1},
				{"name": "Ben", "email": "ben@example.com", "max_shifts": 20, "min_shifts": None, "weight": 1, "active": 1},
			]
		)
	)
	period_id = get_or_create_schedule_period(2026, 8, required_count=1)
	create_schedule_request(1, "2026-08-01", "2026-08-01", "prefer_work", "soft", "Ada wants this shift")
	create_schedule_request(2, "2026-08-01", "2026-08-01", "prefer_off", "soft", "Ben wants this off")

	impacts = evaluate_assignment_preference_impacts(
		get_expanded_schedule_requests(period_id),
		[
			{"resident_id": 1, "work_date": "2026-08-01", "action": "remove"},
			{"resident_id": 2, "work_date": "2026-08-01", "action": "assign"},
		],
	)

	assert list(impacts["resident_name"]) == ["Ada", "Ben"]
	assert set(impacts["request_type"]) == {"prefer_off", "prefer_work"}
	assert set(impacts["action"]) == {"assign", "remove"}
	assert set(impacts["priority"]) == {"soft"}


def test_delete_schedule_assignments_only_wipes_selected_month_assignments(isolated_db):
	save_residents(
		pd.DataFrame(
			[
				{"name": "Ada", "email": "ada@example.com", "max_shifts": 20, "min_shifts": None, "weight": 1, "active": 1},
				{"name": "Ben", "email": "ben@example.com", "max_shifts": 20, "min_shifts": None, "weight": 1, "active": 1},
			]
		)
	)
	august_id = get_or_create_schedule_period(2026, 8, required_count=1)
	september_id = get_or_create_schedule_period(2026, 9, required_count=1)
	create_schedule_request(1, "2026-08-10", "2026-08-10", "assign", "hard", "Keep request")
	create_schedule_rule(august_id, 1, "weekday_count", weekday=4, target_count=1, priority="hard", reason="Keep rule")
	record_solver_run(august_id, "FEASIBLE", 123.0, ["Keep run"])
	save_assignments(
		august_id,
		[
			{"work_date": "2026-08-01", "resident_id": 1},
			{"work_date": "2026-08-02", "resident_id": 2},
		],
	)
	save_assignments(september_id, [{"work_date": "2026-09-01", "resident_id": 1}])

	deleted_count = delete_schedule_assignments(august_id)

	assert deleted_count == 2
	assert get_assignments(august_id).empty
	assert len(get_assignments(september_id)) == 1
	assert len(get_schedule_requests_for_editor(august_id)) == 1
	assert len(get_schedule_rules(august_id)) == 1
	assert len(get_schedule_runs(august_id)) == 1


def test_assignment_calendar_returns_month_grid(isolated_db):
	save_residents(
		pd.DataFrame(
			[
				{"name": "Ada", "email": "ada@example.com", "max_shifts": 20, "min_shifts": None, "weight": 1.0, "active": 1},
				{"name": "Ben", "email": "ben@example.com", "max_shifts": 20, "min_shifts": None, "weight": 1.0, "active": 1},
			]
		)
	)
	period_id = get_or_create_schedule_period(2026, 11, required_count=1)
	assert solve_period(period_id, max_time_seconds=5).assignments

	calendar_df = get_assignment_calendar(period_id)

	assert list(calendar_df.columns) == ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
	assert calendar_df.astype(str).apply(lambda col: col.str.contains("Ada|Ben", regex=True)).any().any()


def test_prior_assignment_history_skips_missing_months_with_single_month_periods(isolated_db):
	save_residents(
		pd.DataFrame(
			[
				{"name": "Ada", "email": "ada@example.com", "max_shifts": 20, "min_shifts": None, "weight": 1.0, "active": 1},
				{"name": "Ben", "email": "ben@example.com", "max_shifts": 20, "min_shifts": None, "weight": 1.0, "active": 1},
			]
		)
	)
	june_id = get_or_create_schedule_period(2026, 6, required_count=1)
	july_id = get_or_create_schedule_period(2026, 7, required_count=1)
	august_id = get_or_create_schedule_period(2026, 8, required_count=1)
	current_id = get_or_create_schedule_period(2026, 9, required_count=1)
	save_assignments(
		june_id,
		[
			{"work_date": "2026-06-05", "resident_id": 1},
			{"work_date": "2026-06-06", "resident_id": 1},
			{"work_date": "2026-06-08", "resident_id": 2},
		],
	)
	save_assignments(august_id, [{"work_date": "2026-08-02", "resident_id": 2}])

	from residency_scheduler.history import confirm
	assert get_prior_assignment_history(current_id, months=3).empty
	for pid in [june_id, august_id]:
		confirm(pid, "call", get_assignments(pid))
	history = get_prior_assignment_history(current_id, months=3)

	assert set(history["period_id"].astype(int)) == {june_id, august_id}
	assert july_id not in set(history["period_id"].astype(int))
	assert history.loc[history["work_date"] == "2026-06-05", "shift_category"].iloc[0] == "friday"
	assert history.loc[history["work_date"] == "2026-06-05", "shift_point_units"].iloc[0] == 8
	assert history.loc[history["work_date"] == "2026-06-06", "shift_category"].iloc[0] == "saturday"
	assert history.loc[history["work_date"] == "2026-06-06", "shift_points"].iloc[0] == 2.0
	assert history.loc[history["work_date"] == "2026-06-08", "shift_category"].iloc[0] == "weekday"
	assert history.loc[history["work_date"] == "2026-08-02", "shift_category"].iloc[0] == "sunday"


def test_workload_summary_counts_shift_categories_and_points(isolated_db):
	save_residents(
		pd.DataFrame(
			[
				{"name": "Ada", "email": "ada@example.com", "max_shifts": 20, "min_shifts": None, "weight": 1.0, "active": 1},
				{"name": "Ben", "email": "ben@example.com", "max_shifts": 20, "min_shifts": None, "weight": 1.0, "active": 1},
			]
		)
	)
	period_id = get_or_create_schedule_period(2026, 6, required_count=1)
	save_assignments(
		period_id,
		[
			{"work_date": "2026-06-05", "resident_id": 1},
			{"work_date": "2026-06-08", "resident_id": 1},
			{"work_date": "2026-06-06", "resident_id": 2},
		],
	)

	summary = get_workload_summary(period_id)
	ada = summary.loc[summary["resident_name"] == "Ada"].iloc[0]
	ben = summary.loc[summary["resident_name"] == "Ben"].iloc[0]

	assert int(ada["weekday_shifts"]) == 1
	assert int(ada["friday_shifts"]) == 1
	assert int(ada["saturday_shifts"]) == 0
	assert int(ada["sunday_shifts"]) == 0
	assert float(ada["workload_points"]) == 3.0
	assert int(ben["saturday_shifts"]) == 1
	assert float(ben["workload_points"]) == 2.0


def test_workload_summary_scope_supports_l3m_and_academic_ytd(isolated_db):
	save_residents(
		pd.DataFrame(
			[
				{"name": "Ada", "email": "ada@example.com", "max_shifts": 20, "min_shifts": None, "weight": 1.0, "active": 1},
				{"name": "Ben", "email": "ben@example.com", "max_shifts": 20, "min_shifts": None, "weight": 1.0, "active": 1},
			]
		)
	)
	january_id = get_or_create_schedule_period(2026, 1, required_count=1)
	may_id = get_or_create_schedule_period(2026, 5, required_count=1)
	june_id = get_or_create_schedule_period(2026, 6, required_count=1)
	july_id = get_or_create_schedule_period(2026, 7, required_count=1)
	august_id = get_or_create_schedule_period(2026, 8, required_count=1)
	save_assignments(january_id, [{"work_date": "2026-01-03", "resident_id": 1}])
	save_assignments(may_id, [{"work_date": "2026-05-04", "resident_id": 1}])
	save_assignments(june_id, [{"work_date": "2026-06-05", "resident_id": 1}])
	save_assignments(july_id, [{"work_date": "2026-07-06", "resident_id": 2}])
	save_assignments(august_id, [{"work_date": "2026-08-07", "resident_id": 2}])

	from residency_scheduler.history import confirm
	for pid in [january_id, may_id, june_id, july_id, august_id]:
		confirm(pid, "call", get_assignments(pid))
	month = get_workload_summary_for_scope(august_id, "Month")
	l3m = get_workload_summary_for_scope(august_id, "L3M")
	next_january_id = get_or_create_schedule_period(2027, 1)
	save_assignments(next_january_id, [{"work_date": "2027-01-01", "resident_id": 2}])
	academic_ytd = get_workload_summary_for_scope(august_id, "Academic YTD")
	assert get_workload_summary_for_scope(june_id, "Academic YTD")["total_shifts"].sum() == 3
	assert get_workload_summary_for_scope(july_id, "Academic YTD")["total_shifts"].sum() == 1
	assert get_workload_summary_for_scope(next_january_id, "Academic YTD")["total_shifts"].sum() == 3

	assert int(month["total_shifts"].sum()) == 1
	assert int(l3m["total_shifts"].sum()) == 3
	assert int(academic_ytd["total_shifts"].sum()) == 2
	assert float(month["workload_points"].sum()) == 2.0
	assert float(l3m["workload_points"].sum()) == 5.0
	assert float(academic_ytd["workload_points"].sum()) == 3.0
	assert int(l3m.loc[l3m["resident_name"] == "Ada", "total_shifts"].iloc[0]) == 1
	assert int(l3m.loc[l3m["resident_name"] == "Ben", "total_shifts"].iloc[0]) == 2


def test_resident_availability_mutations_require_ownership(isolated_db):
	save_residents(pd.DataFrame([{"name": "Ada"}, {"name": "Ben"}]))
	request_id = create_schedule_request(2, "2026-09-01", "2026-09-01", "vacation", "hard")
	preference_id = create_recurring_preference(2, "prefer_off", 0, "2026-09-01")

	with pytest.raises(ValueError):
		update_schedule_request(request_id, 1, "2026-09-01", "2026-09-01", "prefer_off", "soft", owner_id=1)
	with pytest.raises(ValueError):
		delete_schedule_request(request_id, owner_id=1)
	with pytest.raises(ValueError):
		update_recurring_preference(preference_id, 1, "prefer_work", 0, "2026-09-01", owner_id=1)
	with pytest.raises(ValueError):
		delete_recurring_preference(preference_id, owner_id=1)
	create_schedule_request(1, "2026-09-01", "2026-09-01", "assign", "hard", owner_id=1)

	delete_schedule_request(request_id, owner_id=2)
	delete_recurring_preference(preference_id, owner_id=2)


def test_stale_roster_save_preserves_a_new_resident(isolated_db):
	save_residents(pd.DataFrame([{"name": "Ada"}]))
	original = get_residents()
	save_residents(pd.concat([original, pd.DataFrame([{"name": "Ben"}])], ignore_index=True))

	with pytest.raises(StaleRosterError):
		save_residents(original.assign(name="Ada Updated"), original=original)

	assert get_residents(active_only=True)["name"].tolist() == ["Ada", "Ben"]


def test_manual_edit_checks_hard_rules_for_both_residents(isolated_db):
	save_residents(pd.DataFrame([{"name": "Ada"}, {"name": "Ben"}]))
	period_id = get_or_create_schedule_period(2026, 9)
	save_assignments(period_id, [
		{"work_date": "2026-09-04", "resident_id": 1},
		{"work_date": "2026-09-05", "resident_id": 1},
		{"work_date": "2026-09-06", "resident_id": 2},
	])
	create_schedule_rule(period_id, 1, "weekday_pair_count", 4, 5, 1)
	create_schedule_rule(period_id, 2, "away_rotation")
	create_schedule_request(2, "2026-09-06", "2026-09-06", "assign", "hard")
	first, _, last = get_assignments(period_id)["id"].tolist()

	with pytest.raises(ValueError, match="hard weekday"):
		update_assignment_resident(first, 2)
	with pytest.raises(ValueError, match="required assignment"):
		update_assignment_resident(last, 1)
	assert get_assignments(period_id)["resident_id"].tolist() == [1, 1, 2]


def test_swap_validates_away_rotation_and_rejects_same_night(isolated_db):
	save_residents(pd.DataFrame([{"name": "Ada"}, {"name": "Ben"}, {"name": "Cam"}]))
	period_id = get_or_create_schedule_period(2026, 9, required_count=2)
	save_assignments(period_id, [
		{"work_date": "2026-09-04", "resident_id": 1},
		{"work_date": "2026-09-04", "resident_id": 2},
		{"work_date": "2026-09-05", "resident_id": 3},
	])
	create_schedule_rule(period_id, 1, "away_rotation")
	first, second, third = get_assignments(period_id)["id"].tolist()

	with pytest.raises(ValueError, match="different nights"):
		swap_assignment_residents(first, second)
	with pytest.raises(ValueError, match="hard away rotation"):
		swap_assignment_residents(first, third)
	assert get_assignments(period_id)["resident_id"].tolist() == [1, 2, 3]


def test_owner_checks_and_required_correction_audit(isolated_db):
	from residency_scheduler import repository as repo
	save_residents(pd.DataFrame([{"name": "Ada"}, {"name": "Ben"}]))
	period = get_or_create_schedule_period(2026, 9)
	repo.create_schedule_rule(period, 1, "city_of_hope", owner_id=1)
	rule = int(repo.get_schedule_rules(period).iloc[0].id)
	with pytest.raises(ValueError):
		repo.update_schedule_rule(rule, period, 2, "away_rotation", owner_id=2)
	with pytest.raises(ValueError):
		repo.delete_schedule_rule(rule, period, owner_id=2)
	with pytest.raises(ValueError, match="Explain"):
		repo.delete_schedule_rule(rule, period, actor_email="admin@example.org")
	repo.update_schedule_rule(rule, period, 1, "away_rotation", actor_email="admin@example.org", explanation="Rotation ended")
	notice = repo.read_sql("SELECT * FROM notifications").iloc[0]
	assert notice.resident_id == 1 and "Rotation ended" in notice.message
	assert all(word in notice.audit for word in ("admin@example.org", "city_of_hope", "away_rotation"))
