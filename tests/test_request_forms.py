from datetime import date
from pathlib import Path

import pandas as pd
import pytest
from streamlit.testing.v1 import AppTest

from residency_scheduler import repository as repo
from residency_scheduler.auth import ADMIN_EMAIL, AUTH_SESSION_KEY, GOOGLE_CALENDAR_SCOPES
from residency_scheduler.db import init_db

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def resident_app(tmp_path, monkeypatch):
	monkeypatch.setenv("RESIDENCY_SCHEDULER_DB", str(tmp_path / "requests.sqlite"))
	monkeypatch.setenv("GOOGLE_CLIENT_ID", "test-client-id")
	monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "test-client-secret")
	monkeypatch.setenv("GOOGLE_REDIRECT_URI", "http://localhost:8501")
	init_db()
	repo.save_residents(pd.DataFrame([
		{"name": "Ada Ruiz", "email": "ada@example.com", "max_shifts": 10, "weight": 1, "active": 1},
		{"name": "Ben Park", "email": ADMIN_EMAIL, "max_shifts": 10, "weight": 2, "active": 1},
	]))
	period_id = repo.get_or_create_schedule_period(date.today().year, date.today().month)

	def open_page(name, email="ada@example.com"):
		app = AppTest.from_file(str(ROOT / "pages" / name))
		app.session_state[AUTH_SESSION_KEY] = {
			"google_sub": "test-id", "name": "Test user", "email": email,
			"profile": {"sub": "test-id", "email": email}, "token": {},
			"scopes": ["openid", "email", "profile", *GOOGLE_CALENDAR_SCOPES],
			"expires_at": "2099-01-01T00:00:00+00:00",
		}
		app.run(timeout=10)
		assert not app.exception
		return app

	return open_page, period_id


def test_resident_roster_shows_roles_and_omits_emails(resident_app):
	open_page, _ = resident_app
	app = open_page("1_Residents.py")
	roster = app.dataframe[0].value
	assert dict(zip(roster["Resident"], roster["Role"])) == {"Ada Ruiz": "Resident", "Ben Park": "Administrator"}
	assert list(roster.columns) == ["Resident", "PGY", "Role"]
	assert "Save residents" not in [button.label for button in app.button]


def test_city_of_hope_is_one_rule_and_keeps_other_form_draft(resident_app):
	open_page, period_id = resident_app
	repo.create_schedule_rule(period_id, 2, "away_rotation")
	app = open_page("2_Availability_and_Preferences.py")
	assert {tab.label for tab in app.tabs} >= {"Dates & weekdays", "Monthly rules"}
	assert all(widget.options == ["Ada Ruiz"] for widget in app.selectbox if widget.label == "Resident")
	assert "Ben Park" not in [widget.value for widget in app.markdown]
	app.text_input(key=f"dated_label_{period_id}").set_value("Conference")
	next(button for button in app.button if button.label == "Add monthly rule").click()
	app.run(timeout=10)

	assert not app.exception
	assert app.text_input(key=f"dated_label_{period_id}").value == "Conference"
	rules = repo.get_schedule_rules(period_id)
	assert len(rules) == 2
	own_rule = rules.loc[rules["resident_id"] == 1].iloc[0]
	assert own_rule["rule_type"] == "city_of_hope"
	assert own_rule["priority"] == "hard"


def test_vacation_label_does_not_request_thursday_and_required_on_call_saves(resident_app):
	open_page, period_id = resident_app
	app = open_page("2_Availability_and_Preferences.py")
	app.text_input(key=f"dated_label_{period_id}").set_value("Vacation")
	app.run(timeout=10)
	assert app.checkbox(key=f"dated_thursday_{period_id}").value is False
	next(button for button in app.button if button.label == "Add availability or preference").click()
	app.run(timeout=10)
	request = repo.get_schedule_requests_for_editor(period_id).iloc[0]
	assert request["label"] == "Vacation"
	assert not bool(request["request_thursday"])
	assert request["priority"] == "soft"

	app.selectbox(key=f"dated_type_{period_id}").select("prefer_work")
	app.run(timeout=10)
	app.selectbox(key=f"dated_priority_{period_id}").select("hard")
	next(button for button in app.button if button.label == "Add availability or preference").click()
	app.run(timeout=10)
	assert not app.exception
	assert repo.get_schedule_requests_for_editor(period_id)["priority"].tolist().count("hard") == 1


def test_required_on_call_conflict_warns_without_showing_other_resident(resident_app):
	open_page, period_id = resident_app
	day = date.today().replace(day=1)
	repo.create_schedule_request(2, day, day, "prefer_work", "hard", "Private reason")
	app = open_page("2_Availability_and_Preferences.py")
	app.selectbox(key=f"dated_type_{period_id}").select("prefer_work").run(timeout=10)
	app.selectbox(key=f"dated_priority_{period_id}").select("hard").run(timeout=10)
	assert not app.exception
	assert any("Required on-call requests exceed" in message.value for message in app.warning)
	assert all("Ben Park" not in message.value and "Private reason" not in message.value for message in app.warning)
