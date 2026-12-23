from __future__ import annotations

from datetime import date
from pathlib import Path

import pandas as pd
import pytest
from streamlit.testing.v1 import AppTest

from residency_scheduler.auth import AUTH_SESSION_KEY, GOOGLE_CALENDAR_SCOPES
from residency_scheduler.db import init_db
from residency_scheduler.repository import (
	create_recurring_preference,
	create_schedule_rule,
	create_schedule_request,
	get_or_create_schedule_period,
	get_recurring_preferences_for_editor,
	get_assignments,
	get_schedule_requests_for_editor,
	get_schedule_rules,
	save_assignments,
	save_residents,
)

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def isolated_db(tmp_path, monkeypatch):
	monkeypatch.setenv("RESIDENCY_SCHEDULER_DB", str(tmp_path / "test.sqlite"))
	monkeypatch.setenv("GOOGLE_CLIENT_ID", "test-client-id")
	monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "test-client-secret")
	monkeypatch.setenv("GOOGLE_REDIRECT_URI", "http://localhost:8501")
	init_db()
	save_residents(
		pd.DataFrame(
			[
				{"name": "Ada", "email": "ada@example.com", "max_shifts": 10, "min_shifts": None, "weight": 1.0, "active": 1},
				{"name": "Ben", "email": "ben@example.com", "max_shifts": 10, "min_shifts": None, "weight": 1.0, "active": 1},
			]
		)
	)
	get_or_create_schedule_period(2026, 9, required_count=1)


def authenticated_session(email="aaronbastian31@gmail.com") -> dict:
	return {
		"google_sub": "test-google-sub",
		"email": email,
		"name": "Test User",
		"picture": "",
		"profile": {"sub": "test-google-sub", "email": email},
		"token": {},
		"scopes": ["openid", "email", "profile", *GOOGLE_CALENDAR_SCOPES],
		"expires_at": "2099-01-01T00:00:00+00:00",
	}


def unauthorized_session() -> dict:
	session = authenticated_session()
	session["email"] = "outsider@example.com"
	session["profile"] = {"sub": "test-google-sub", "email": "outsider@example.com"}
	return session


@pytest.mark.parametrize(
	"script_path",
	[
		"app.py",
		"pages/0_Home.py",
		"pages/1_Residents.py",
		"pages/2_Availability_and_Preferences.py",
		"pages/4_Generate_Schedule.py",
	],
)
def test_streamlit_script_loads_authenticated_without_exceptions(isolated_db, script_path: str):
	app = AppTest.from_file(str(ROOT / script_path))
	app.session_state[AUTH_SESSION_KEY] = authenticated_session()
	app.run(timeout=5)

	assert not app.exception


@pytest.mark.parametrize(
	"script_path",
	[
		"pages/0_Home.py",
		"pages/1_Residents.py",
		"pages/2_Availability_and_Preferences.py",
		"pages/4_Generate_Schedule.py",
	],
)
def test_direct_page_load_without_session_is_stopped_by_auth_gate(isolated_db, script_path: str):
	app = AppTest.from_file(str(ROOT / script_path))
	app.run(timeout=5)

	assert not app.exception
	assert not app.title or app.title[0].value == "Residency Scheduler"


def test_unauthenticated_home_shows_sign_in_gate(isolated_db):
	app = AppTest.from_file(str(ROOT / "app.py"))
	app.run(timeout=5)

	assert not app.exception
	assert app.title[0].value == "Residency Scheduler"
	assert len(app.sidebar.children) >= 1
	assert not app.error
	assert len(app.selectbox) == 0
	assert "User Guide: Google Sign-In" in [item.label for item in app.expander]
	assert any("Only the administrator" in item.value for item in app.markdown)


def test_authenticated_non_resident_email_is_blocked(isolated_db):
	app = AppTest.from_file(str(ROOT / "app.py"))
	app.session_state[AUTH_SESSION_KEY] = unauthorized_session()
	app.run(timeout=5)

	assert not app.exception
	assert app.error
	assert "not authorized to access the scheduler" in app.error[0].value
	assert "Save residents" not in [button.label for button in app.button]


def test_authenticated_sidebar_shows_logo_and_sign_out(isolated_db):
	app = AppTest.from_file(str(ROOT / "app.py"))
	app.session_state[AUTH_SESSION_KEY] = authenticated_session()
	app.run(timeout=5)

	assert not app.exception
	assert len(app.sidebar.children) >= 3
	assert "Sign out" in [button.label for button in app.button]


def test_home_defaults_to_current_year_month(isolated_db):
	app = AppTest.from_file(str(ROOT / "app.py"))
	app.session_state[AUTH_SESSION_KEY] = authenticated_session()
	app.run(timeout=5)

	assert not app.exception
	assert app.title[0].value == "Residency Call Scheduler"
	assert app.selectbox[0].value.startswith(f"{date.today().year}-{date.today().month:02d}")


@pytest.mark.parametrize(
	("script_path", "guide_label"),
	[
		("app.py", "User Guide: Home"),
		("pages/0_Home.py", "User Guide: Home"),
		("pages/1_Residents.py", "User Guide: Residents"),
		("pages/2_Availability_and_Preferences.py", "User Guide: Availability & Preferences"),
		("pages/4_Generate_Schedule.py", "User Guide: View and Generate Schedule"),
	],
)
def test_each_page_renders_user_guide(isolated_db, script_path: str, guide_label: str):
	app = AppTest.from_file(str(ROOT / script_path))
	app.session_state[AUTH_SESSION_KEY] = authenticated_session()
	app.run(timeout=5)

	assert not app.exception
	assert guide_label in [item.label for item in app.expander]


def test_generate_schedule_defaults_solver_max_time_to_120_seconds(isolated_db):
	app = AppTest.from_file(str(ROOT / "pages/4_Generate_Schedule.py"))
	app.session_state[AUTH_SESSION_KEY] = authenticated_session()
	app.run(timeout=5)

	assert not app.exception
	max_time = next(item for item in app.slider if item.label == "Solver max time, seconds")
	assert max_time.value == 120


def test_calendar_history_can_be_reviewed_without_a_local_draft(isolated_db, monkeypatch):
	from residency_scheduler.calendar import google

	monkeypatch.setattr(google, "list_calendars", lambda session: [
		{"id": "call", "summary": "Call", "accessRole": "writer"}])
	monkeypatch.setattr(google, "find_existing_period_events", lambda *args: ["existing"])
	app = AppTest.from_file(str(ROOT / "pages/4_Generate_Schedule.py"))
	app.session_state[AUTH_SESSION_KEY] = authenticated_session()
	app.run(timeout=5)

	assert not app.exception
	assert "Preview Google assignments" in [item.label for item in app.checkbox]
	assert "Verify this month against Calendar" not in [item.label for item in app.button]
	assert next(item for item in app.button if item.label == "Publish to Google Calendar").disabled


def test_generate_schedule_wipe_requires_confirmation_and_deletes_only_local_assignments(isolated_db):
	period_id = get_or_create_schedule_period(date.today().year, date.today().month, required_count=1)
	save_assignments(period_id, [{"work_date": date.today().replace(day=1).isoformat(), "resident_id": 1}])
	app = AppTest.from_file(str(ROOT / "pages/4_Generate_Schedule.py"))
	auth_session = authenticated_session()
	app.session_state[AUTH_SESSION_KEY] = auth_session
	app.run(timeout=5)

	assert not app.exception
	assert "Wipe current schedule" in [item.label for item in app.expander]
	delete_button = next(button for button in app.button if button.label == "Delete local schedule")
	assert delete_button.disabled
	confirmation = next(
		item
		for item in app.checkbox
		if item.label == "I understand that the selected month's local assignments will be permanently deleted."
	)
	confirmation.set_value(True)
	app.run(timeout=5)
	delete_button = next(button for button in app.button if button.label == "Delete local schedule")
	assert not delete_button.disabled
	delete_button.click()
	app.run(timeout=5)

	assert get_assignments(period_id).empty
	assert any("No local assignments exist" in item.value for item in app.info)


def test_generate_schedule_guide_explains_replacement_wipe_and_publish_boundaries(isolated_db):
	app = AppTest.from_file(str(ROOT / "pages/4_Generate_Schedule.py"))
	app.session_state[AUTH_SESSION_KEY] = authenticated_session()
	app.run(timeout=5)

	guide_text = "\n".join(item.value for item in app.markdown)
	assert "working draft" in guide_text
	assert "Wipe current schedule" in guide_text
	assert "every affected resident must approve" in guide_text
	assert "ICS export" in guide_text


def test_generate_schedule_places_weighted_workload_summary_below_calendar(isolated_db):
	period_id = get_or_create_schedule_period(date.today().year, date.today().month, required_count=1)
	save_assignments(period_id, [{"work_date": date.today().replace(day=1).isoformat(), "resident_id": 1}])
	app = AppTest.from_file(str(ROOT / "pages/4_Generate_Schedule.py"))
	app.session_state[AUTH_SESSION_KEY] = authenticated_session()
	app.run(timeout=5)

	assert not app.exception
	markdown_values = [item.value for item in app.markdown]
	assert "### Calendar" in markdown_values
	assert [tab.label for tab in app.tabs] == ["Workload summary", "Academic-year fairness", "Compare Monthly Workloads"]
	workload_table = next(item.value for item in app.dataframe if "Workload Points" in item.value.columns)
	assert list(workload_table.columns) == [
		"Resident",
		"Total Shifts",
		"Mon–Wed", "Thursday", "Friday", "Saturday", "Sunday", "Holiday",
		"Workload Points",
		"Hard Assigned Shifts",
		"Manual Shifts",
	]


def test_edit_assignment_defaults_to_swap_and_warns_about_preference_impact(isolated_db):
	period_id = get_or_create_schedule_period(date.today().year, date.today().month, required_count=1)
	first_date = date.today().replace(day=1)
	second_date = date.today().replace(day=2)
	save_assignments(
		period_id,
		[
			{"work_date": first_date.isoformat(), "resident_id": 1},
			{"work_date": second_date.isoformat(), "resident_id": 2},
		],
	)
	create_schedule_request(
		2,
		first_date,
		first_date,
		"prefer_off",
		"soft",
		"Ben wants this date off",
	)
	app = AppTest.from_file(str(ROOT / "pages/4_Generate_Schedule.py"))
	auth_session = authenticated_session()
	app.session_state[AUTH_SESSION_KEY] = auth_session
	app.run(timeout=5)

	assert not app.exception
	edit_mode = next(item for item in app.radio if item.label == "Edit mode")
	assert edit_mode.value == "Swap"
	assert any("Proposed preference impact" in item.value for item in app.warning)
	save_swap = next(button for button in app.button if button.label == "Save swap")
	assert not save_swap.disabled


def test_edit_assignment_blocks_hard_preference_impact(isolated_db):
	period_id = get_or_create_schedule_period(date.today().year, date.today().month, required_count=1)
	first_date = date.today().replace(day=1)
	second_date = date.today().replace(day=2)
	save_assignments(
		period_id,
		[
			{"work_date": first_date.isoformat(), "resident_id": 1},
			{"work_date": second_date.isoformat(), "resident_id": 2},
		],
	)
	create_schedule_request(2, first_date, first_date, "prefer_off", "hard", "Hard day off")
	app = AppTest.from_file(str(ROOT / "pages/4_Generate_Schedule.py"))
	auth_session = authenticated_session()
	app.session_state[AUTH_SESSION_KEY] = auth_session
	app.run(timeout=5)

	assert not app.exception
	assert any("Resolve the hard conflict before saving" in item.value for item in app.error)
	save_swap = next(button for button in app.button if button.label == "Save swap")
	assert save_swap.disabled


def test_residents_guide_mentions_email_access_control(isolated_db):
	app = AppTest.from_file(str(ROOT / "pages/1_Residents.py"))
	app.session_state[AUTH_SESSION_KEY] = authenticated_session()
	app.run(timeout=5)

	assert not app.exception
	assert any("An active resident with a unique roster email can sign in" in item.value for item in app.markdown)


def test_home_help_is_consolidated_and_month_settings_is_collapsed_section(isolated_db):
	app = AppTest.from_file(str(ROOT / "app.py"))
	app.session_state[AUTH_SESSION_KEY] = authenticated_session()
	app.run(timeout=5)

	expander_labels = [item.label for item in app.expander]
	assert "User Guide: Home" in expander_labels
	assert "Month settings" in expander_labels
	assert "Scheduling assumptions" not in expander_labels
	assert any("View and Generate Schedule" in item.value for item in app.markdown)


def test_availability_guide_explains_inclusive_shift_start_dates(isolated_db):
	app = AppTest.from_file(str(ROOT / "pages/2_Availability_and_Preferences.py"))
	app.session_state[AUTH_SESSION_KEY] = authenticated_session()
	app.run(timeout=5)

	guide_text = "\n".join(item.value for item in app.markdown)
	assert "Start and end dates are inclusive" in guide_text
	assert "August 14 through August 14" in guide_text
	assert "August 14 through August 16" in guide_text


def test_availability_renders_monthly_rule_builder(isolated_db):
	app = AppTest.from_file(str(ROOT / "pages/2_Availability_and_Preferences.py"))
	app.session_state[AUTH_SESSION_KEY] = authenticated_session()
	app.run(timeout=5)

	assert not app.exception
	assert "Priority rules" not in [item.label for item in app.expander]
	assert "Rule examples" not in [item.label for item in app.expander]
	assert next(item for item in app.selectbox if item.label == "Rule type").value == "city_of_hope"
	assert "Add monthly rule" in [button.label for button in app.button]
	assert not app.number_input


def test_availability_resident_selection_persists_and_saves(isolated_db):
	app = AppTest.from_file(str(ROOT / "pages/2_Availability_and_Preferences.py"))
	app.session_state[AUTH_SESSION_KEY] = authenticated_session()
	app.run(timeout=5)

	assert not app.exception
	resident_selectbox = next(item for item in app.selectbox if item.label == "Resident")
	assert "Ben" in resident_selectbox.options

	resident_selectbox.select("Ben")
	app.run(timeout=5)
	assert next(item for item in app.selectbox if item.label == "Resident").value == "Ben"

	next(button for button in app.button if button.label == "Add availability or preference").click()
	app.run(timeout=5)

	period_id = get_or_create_schedule_period(date.today().year, date.today().month, required_count=1)
	requests = get_schedule_requests_for_editor(period_id)
	assert len(requests) == 1
	assert requests.iloc[0]["resident"] == "Ben"


def test_availability_end_date_is_not_before_start_date(isolated_db):
	app = AppTest.from_file(str(ROOT / "pages/2_Availability_and_Preferences.py"))
	app.session_state[AUTH_SESSION_KEY] = authenticated_session()
	period_id = get_or_create_schedule_period(date.today().year, date.today().month, required_count=1)
	app.session_state[f"dated_start_{period_id}"] = date(date.today().year, date.today().month, 10)
	app.session_state[f"dated_end_{period_id}"] = date(date.today().year, date.today().month, 5)
	app.run(timeout=5)

	assert not app.exception
	assert app.session_state[f"dated_end_{period_id}"] == app.session_state[f"dated_start_{period_id}"]


def test_availability_live_hard_conflict_disables_save_and_soft_clears_warning(isolated_db):
	period_id = get_or_create_schedule_period(date.today().year, date.today().month, required_count=1)
	month_start = date(date.today().year, date.today().month, 1)
	create_schedule_request(1, month_start, month_start, "vacation", "hard", "PTO")
	app = AppTest.from_file(str(ROOT / "pages/2_Availability_and_Preferences.py"))
	app.session_state[AUTH_SESSION_KEY] = authenticated_session()
	app.run(timeout=5)

	next(item for item in app.selectbox if item.label == "Availability type").select("prefer_work")
	app.run(timeout=5)
	next(item for item in app.selectbox if item.label == "Priority").select("hard")
	app.run(timeout=5)

	save = next(button for button in app.button if button.label == "Add availability or preference")
	assert save.disabled
	assert any("conflicting vacation entry" in item.value for item in app.warning)

	next(item for item in app.selectbox if item.label == "Priority").select("soft")
	app.run(timeout=5)

	save = next(button for button in app.button if button.label == "Add availability or preference")
	assert not save.disabled
	assert not any("Conflicting required requests" in item.value for item in app.warning)


def test_availability_live_conflict_check_excludes_row_being_edited(isolated_db):
	period_id = get_or_create_schedule_period(date.today().year, date.today().month, required_count=1)
	month_start = date(date.today().year, date.today().month, 1)
	create_schedule_request(1, month_start, month_start, "assign", "hard", "Assigned")
	app = AppTest.from_file(str(ROOT / "pages/2_Availability_and_Preferences.py"))
	app.session_state[AUTH_SESSION_KEY] = authenticated_session()
	app.run(timeout=5)
	next(button for button in app.button if button.label == "Edit").click()
	app.run(timeout=5)

	save = next(button for button in app.button if button.label == "Save changes")
	assert not save.disabled
	assert not any("Conflicting required requests" in item.value for item in app.warning)


def test_availability_page_edits_existing_row(isolated_db):
	period_id = get_or_create_schedule_period(date.today().year, date.today().month, required_count=1)
	create_schedule_request(1, date(date.today().year, date.today().month, 10), date(date.today().year, date.today().month, 10), "vacation", "hard", "Original")
	app = AppTest.from_file(str(ROOT / "pages/2_Availability_and_Preferences.py"))
	app.session_state[AUTH_SESSION_KEY] = authenticated_session()
	app.run(timeout=5)

	assert not app.exception
	assert "Edit" in [button.label for button in app.button]
	next(button for button in app.button if button.label == "Edit").click()
	app.run(timeout=5)

	assert not app.exception
	assert next(item for item in app.selectbox if item.label == "Resident").value == "Ada"
	next(item for item in app.selectbox if item.label == "Resident").select("Ben")
	app.run(timeout=5)
	assert "Save changes" in [button.label for button in app.button]
	assert next(item for item in app.selectbox if item.label == "Resident").value == "Ben"
	next(item for item in app.selectbox if item.label == "Availability type").select("prefer_off")
	app.run(timeout=5)
	assert "Save changes" in [button.label for button in app.button]
	assert next(item for item in app.selectbox if item.label == "Availability type").value == "prefer_off"
	next(item for item in app.selectbox if item.label == "Priority").select("soft")
	app.run(timeout=5)
	assert "Save changes" in [button.label for button in app.button]
	next(item for item in app.text_input if item.label == "Description").set_value("Updated reason")
	next(item for item in app.text_input if item.label == "Explanation for this correction").set_value("Resolve coverage conflict")
	app.run(timeout=5)
	assert "Save changes" in [button.label for button in app.button]
	next(button for button in app.button if button.label == "Save changes").click()
	app.run(timeout=5)

	requests = get_schedule_requests_for_editor(period_id)
	assert len(requests) == 1
	assert requests.iloc[0]["resident"] == "Ben"
	assert requests.iloc[0]["request_type"] == "prefer_off"
	assert requests.iloc[0]["priority"] == "soft"
	assert requests.iloc[0]["reason"] == "Updated reason"


def test_availability_page_renders_dated_and_recurring_workflows(isolated_db):
	app = AppTest.from_file(str(ROOT / "pages/2_Availability_and_Preferences.py"))
	app.session_state[AUTH_SESSION_KEY] = authenticated_session()
	app.run(timeout=5)

	assert not app.exception
	assert {tab.label for tab in app.tabs} == {"Dates & weekdays", "Monthly rules", "Dated", "Recurring"}
	assert "Add recurring preference" in [button.label for button in app.button]
	assert "Description" in [item.label for item in app.text_input]
	assert "Reason" not in [item.label for item in app.text_input]


def test_availability_page_adds_recurring_preference(isolated_db):
	app = AppTest.from_file(str(ROOT / "pages/2_Availability_and_Preferences.py"))
	app.session_state[AUTH_SESSION_KEY] = authenticated_session()
	app.run(timeout=5)

	resident_inputs = [item for item in app.selectbox if item.label == "Resident"]
	assert len(resident_inputs) == 3
	resident_inputs[1].select("Ben")
	next(item for item in app.selectbox if item.label == "Preference type").select("prefer_work")
	next(item for item in app.selectbox if item.label == "Weekday").select("Wednesday")
	next(button for button in app.button if button.label == "Add recurring preference").click()
	app.run(timeout=5)

	preferences = get_recurring_preferences_for_editor()
	assert not app.exception
	assert len(preferences) == 1
	assert preferences.iloc[0]["resident"] == "Ben"
	assert preferences.iloc[0]["request_type"] == "prefer_work"
	assert int(preferences.iloc[0]["weekday"]) == 2
	assert preferences.iloc[0]["priority"] == "soft"


def test_recurring_edit_mode_persists_across_field_reruns(isolated_db):
	create_recurring_preference(1, "prefer_off", 0, date.today(), None, "Original")
	app = AppTest.from_file(str(ROOT / "pages/2_Availability_and_Preferences.py"))
	app.session_state[AUTH_SESSION_KEY] = authenticated_session()
	app.run(timeout=5)

	recurring_edit_buttons = [button for button in app.button if button.label == "Edit"]
	assert recurring_edit_buttons
	recurring_edit_buttons[-1].click()
	app.run(timeout=5)

	next(item for item in app.selectbox if item.label == "Preference type").select("prefer_work")
	app.run(timeout=5)

	assert "Save changes" in [button.label for button in app.button]
	assert next(item for item in app.selectbox if item.label == "Preference type").value == "prefer_work"


def test_availability_page_cancel_exits_edit_mode(isolated_db):
	period_id = get_or_create_schedule_period(date.today().year, date.today().month, required_count=1)
	create_schedule_request(1, date(date.today().year, date.today().month, 10), date(date.today().year, date.today().month, 10), "vacation", "hard", "Original")
	app = AppTest.from_file(str(ROOT / "pages/2_Availability_and_Preferences.py"))
	app.session_state[AUTH_SESSION_KEY] = authenticated_session()
	app.run(timeout=5)
	next(button for button in app.button if button.label == "Edit").click()
	app.run(timeout=5)
	next(button for button in app.button if button.label == "Cancel").click()
	app.run(timeout=5)

	assert not app.exception
	assert "Add availability or preference" in [button.label for button in app.button]


def test_monthly_rules_edits_existing_rule(isolated_db):
	period_id = get_or_create_schedule_period(date.today().year, date.today().month, required_count=1)
	create_schedule_rule(period_id, 2, "weekday_count", weekday=4, target_count=1, priority="hard", reason="Original")
	app = AppTest.from_file(str(ROOT / "pages/2_Availability_and_Preferences.py"))
	app.session_state[AUTH_SESSION_KEY] = authenticated_session()
	app.run(timeout=5)

	assert not app.exception
	assert "Edit" in [button.label for button in app.button]
	next(button for button in app.button if button.label == "Edit").click()
	app.run(timeout=5)

	assert not app.exception
	assert next(item for item in app.selectbox if item.label == "Rule type").value == "weekday_count"
	assert next(item for item in app.selectbox if str(item.key).startswith("monthly_") and item.label == "Resident").value == "Ben"
	next(item for item in app.selectbox if item.label == "Rule type").select("away_rotation")
	app.run(timeout=5)
	next(item for item in app.text_input if item.label == "Explanation for this correction").set_value("Changed rotation")
	next(button for button in app.button if button.label == "Save changes").click()
	app.run(timeout=5)

	rules = get_schedule_rules(period_id)
	assert len(rules) == 1
	assert rules.iloc[0]["rule_type"] == "away_rotation"
	assert int(rules.iloc[0]["resident_id"]) == 2


def test_monthly_rules_cancel_exits_edit_mode(isolated_db):
	period_id = get_or_create_schedule_period(date.today().year, date.today().month, required_count=1)
	create_schedule_rule(period_id, 1, "weekday_count", weekday=4, target_count=1, priority="hard", reason="Original")
	app = AppTest.from_file(str(ROOT / "pages/2_Availability_and_Preferences.py"))
	app.session_state[AUTH_SESSION_KEY] = authenticated_session()
	app.run(timeout=5)
	next(button for button in app.button if button.label == "Edit").click()
	app.run(timeout=5)
	next(button for button in app.button if button.label == "Cancel").click()
	app.run(timeout=5)

	assert not app.exception
	assert "Add monthly rule" in [button.label for button in app.button]


def test_resident_views_schedule_and_manages_only_own_availability(isolated_db):
	period_id = get_or_create_schedule_period(2026, 9)
	ada_id = create_schedule_request(1, "2026-09-01", "2026-09-01", "prefer_off", "soft")
	ben_id = create_schedule_request(2, "2026-09-02", "2026-09-02", "prefer_off", "soft")
	save_assignments(period_id, [{"work_date": "2026-09-01", "resident_id": 1}])

	app = AppTest.from_file("pages/1_Residents.py")
	app.session_state[AUTH_SESSION_KEY] = authenticated_session("ada@example.com")
	app.run()
	assert not app.exception
	assert "Save residents" not in [button.label for button in app.button]

	app = AppTest.from_file("pages/4_Generate_Schedule.py")
	app.session_state[AUTH_SESSION_KEY] = authenticated_session("ada@example.com")
	app.query_params["month"] = "2026-09"
	app.run()
	assert not app.exception
	assert all(button.label not in {"Run Scheduler", "Delete local schedule", "Save swap", "Publish to Google Calendar"} for button in app.button)

	app = AppTest.from_file("pages/2_Availability_and_Preferences.py")
	app.session_state[AUTH_SESSION_KEY] = authenticated_session("ada@example.com")
	app.query_params["month"] = "2026-09"
	app.run()
	assert not app.exception
	assert f"edit_dated_{ada_id}" in {button.key for button in app.button}
	assert f"edit_dated_{ben_id}" not in {button.key for button in app.button}
	assert "assign" not in next(widget.options for widget in app.selectbox if widget.label == "Availability type")


def test_scheduler_requires_confirmation(isolated_db):
	app = AppTest.from_file(str(ROOT / "pages/4_Generate_Schedule.py"))
	app.session_state[AUTH_SESSION_KEY] = authenticated_session()
	app.run()
	next(b for b in app.button if b.label == "Run Scheduler").click().run()
	assert any("Generate a new draft" in m.value for m in app.markdown)
	next(b for b in app.button if b.label == "Cancel").click().run()
	assert not app.exception
	assert not any(b.label == "Generate draft" for b in app.button)
