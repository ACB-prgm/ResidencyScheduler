from concurrent.futures import ThreadPoolExecutor
from datetime import date
import json
from threading import Barrier

import pandas as pd
import pytest

from residency_scheduler import changes, history, repository as repo
from residency_scheduler.calendar import google
from residency_scheduler.db import get_connection, init_db
from test_google_calendar import FakeCalendarService, auth_session


ADA = {"email": "ada@example.com"}
BEN = {"email": "ben@example.com"}
CAMERON = {"email": "cameron@example.com"}


@pytest.fixture
def schedule(tmp_path, monkeypatch):
	monkeypatch.setenv("RESIDENCY_SCHEDULER_DB", str(tmp_path / "changes.sqlite"))
	init_db()
	repo.save_residents(pd.DataFrame([
		{"name": name, "email": session["email"], "active": 1, "max_shifts": 31}
		for name, session in [("Ada", ADA), ("Ben", BEN), ("Cameron", CAMERON)]
	]))
	residents = dict(repo.get_residents()[["name", "id"]].itertuples(index=False, name=None))
	year = history.academic_year(date.today())
	period_id = repo.get_or_create_schedule_period(year, 7, required_count=1)
	repo.save_assignments(period_id, [
		{"work_date": f"{year}-07-{day:02d}", "resident_id": residents["Ada" if day % 2 else "Ben"]}
		for day in range(1, 32)
	])
	repo.set_app_state("schedule_calendar", "call")
	service = FakeCalendarService()
	google.publish_period_to_calendar(period_id, "call", auth_session(), service=service)
	version = history.latest(period_id)
	original = history.materialize(period_id, version["payload"])
	service.actions.clear()
	return period_id, version["id"], original, service


def swap_first_two(assignments):
	result = assignments.copy()
	first, second = result.index[:2]
	result.loc[[first, second], "resident_id"] = result.loc[[second, first], "resident_id"].to_numpy()
	return result


def test_only_affected_residents_can_approve_and_last_approval_publishes(schedule):
	period_id, version_id, original, service = schedule
	proposed = swap_first_two(original)
	with pytest.raises(PermissionError):
		changes.propose(period_id, version_id, proposed, CAMERON)
	change_id = changes.propose(period_id, version_id, proposed, ADA)
	with pytest.raises(PermissionError):
		changes.respond(change_id, auth_session(), True, service=service)
	with pytest.raises(PermissionError):
		changes.respond(change_id, CAMERON, True, service=service)

	changes.respond(change_id, ADA, True, service=service)

	assert changes.get(change_id)["status"] == "waiting"
	assert history.latest(period_id)["id"] == version_id
	assert service.actions == []

	changes.respond(change_id, BEN, True, service=service)

	assert changes.get(change_id)["status"] == "published"
	published = history.latest(period_id)
	assert published["calendar_id"] == "call"
	assert history.pairs(history.materialize(period_id, published["payload"])) == history.pairs(proposed)
	assert len(service.live) == 31
	first_day = proposed.iloc[0]["work_date"]
	assert [item["summary"] for item in service.live.values() if item["start"]["date"] == first_day] == ["Ben"]


def test_declined_reassignment_leaves_original_schedule_in_place(schedule):
	period_id, version_id, original, service = schedule
	proposed = original.copy()
	proposed.loc[proposed.index[0], "resident_id"] = original.iloc[1]["resident_id"]
	change_id = changes.propose(period_id, version_id, proposed, auth_session())

	changes.respond(change_id, ADA, True, service=service)
	changes.respond(change_id, BEN, False, service=service)
	changes.retry(service=service)

	assert changes.get(change_id)["status"] == "declined"
	assert history.latest(period_id)["id"] == version_id
	assert service.actions == []


@pytest.mark.parametrize("declined", [False, True])
def test_admin_override_preserves_votes_and_notifies_residents(schedule, declined):
	pid, version, original, service = schedule
	proposed = swap_first_two(original)
	change_id = changes.propose(pid, version, proposed, ADA)
	changes.respond(change_id, ADA, True, service=service)
	if declined:
		changes.respond(change_id, BEN, False, service=service)
	prior = changes.get(change_id)
	with pytest.raises(PermissionError):
		changes.override(change_id, ADA, "Coverage needed", service=service)
	with pytest.raises(ValueError, match="reason"):
		changes.override(change_id, auth_session(), "  ", service=service)
	assert service.actions == []

	changes.override(change_id, auth_session(), "Coverage needed", service=service)

	updated = changes.get(change_id)
	assert updated["status"] == "published"
	assert updated["approvals"] == prior["approvals"]
	audit = json.loads(updated["admin_override"])
	assert audit["actor"] == auth_session()["email"]
	assert audit["reason"] == "Coverage needed"
	assert audit["prior_status"] == ("declined" if declined else "waiting")
	assert audit["authorized_at"]
	assert history.pairs(history.materialize(pid, history.latest(pid)["payload"])) == history.pairs(proposed)
	notices = repo.read_sql("SELECT resident_id FROM notifications WHERE message LIKE 'Admin override published%'")
	assert set(map(str, notices.resident_id)) == set(json.loads(updated["approvals"]))
	with pytest.raises(ValueError, match="no longer"):
		changes.override(change_id, auth_session(), "Coverage needed", service=service)


def test_override_cannot_bypass_eligibility_or_use_an_old_version(schedule):
	pid, version, original, service = schedule
	proposed = swap_first_two(original)
	ineligible = changes.propose(pid, version, proposed, ADA)
	conflict = proposed.iloc[0]
	repo.create_schedule_request(int(conflict.resident_id), conflict.work_date, conflict.work_date, "unavailable", "hard")
	changes.override(ineligible, auth_session(), "Coverage needed", service=service)
	assert changes.get(ineligible)["status"] == "stale"
	assert history.latest(pid)["id"] == version
	assert service.actions == []

	another = swap_first_two(original.iloc[2:])
	after = original.copy()
	after.loc[another.index, "resident_id"] = another["resident_id"]
	obsolete = changes.propose(pid, version, after, ADA)
	changes.respond(obsolete, ADA, False)
	accepted = changes.propose(pid, version, after, ADA)
	changes.override(accepted, auth_session(), "Coverage needed", service=service)
	with pytest.raises(ValueError, match="published schedule changed"):
		changes.override(obsolete, auth_session(), "Coverage needed", service=service)


def test_override_column_added_to_existing_proposals(schedule):
	pid, version, original, _ = schedule
	change_id = changes.propose(pid, version, swap_first_two(original), ADA)
	before = changes.get(change_id)
	with get_connection() as conn:
		conn.execute("ALTER TABLE schedule_changes DROP COLUMN admin_override")
	init_db()
	init_db()
	assert changes.get(change_id) == before


def test_new_hard_exclusion_blocks_an_approved_swap(schedule):
	period_id, version_id, original, service = schedule
	proposed = swap_first_two(original)
	change_id = changes.propose(period_id, version_id, proposed, ADA)
	changes.respond(change_id, ADA, True, service=service)
	taken = proposed.iloc[0]
	repo.create_schedule_request(
		int(taken.resident_id), taken.work_date, taken.work_date, "unavailable", "hard",
	)

	changes.respond(change_id, BEN, True, service=service)

	assert changes.get(change_id)["status"] == "stale"
	assert history.latest(period_id)["id"] == version_id
	assert service.actions == []


@pytest.mark.parametrize("use_override", [False, True])
def test_partial_calendar_update_retries_without_duplicate_events(schedule, use_override):
	period_id, version_id, original, service = schedule
	proposed = swap_first_two(original)
	change_id = changes.propose(period_id, version_id, proposed, ADA)
	changes.respond(change_id, ADA, True, service=service)
	# Fail the cleanup after the new assignments have reached Google.
	first_day = proposed.iloc[0]["work_date"]
	service.fail_delete_id = next(event_id for event_id, event in service.live.items() if event["start"]["date"] == first_day)

	if use_override:
		changes.override(change_id, auth_session(), "Coverage needed", service=service)
	else:
		changes.respond(change_id, BEN, True, service=service)

	assert changes.get(change_id)["status"] == "approved"
	assert history.latest(period_id)["id"] == version_id
	assert service.actions.count("insert") == 2

	changes.retry(service=service)
	actions = service.actions.copy()
	changes.retry(service=service)

	assert changes.get(change_id)["status"] == "published"
	assert service.actions == actions
	assert service.actions.count("insert") == 2
	assert len(service.live) == 31
	assert len({item["start"]["date"] for item in service.live.values()}) == 31
	published = history.latest(period_id)
	assert history.pairs(history.materialize(period_id, published["payload"])) == history.pairs(proposed)


def test_simultaneous_approvals_publish_one_version(schedule):
	period_id, version_id, original, service = schedule
	proposed = swap_first_two(original)
	change_id = changes.propose(period_id, version_id, proposed, auth_session())
	start = Barrier(2)

	def approve(session):
		start.wait(timeout=5)
		changes.respond(change_id, session, True, service=service)

	with ThreadPoolExecutor(max_workers=2) as pool:
		tasks = [pool.submit(approve, session) for session in (ADA, BEN)]
		for task in tasks:
			task.result(timeout=10)

	assert changes.get(change_id)["status"] == "published"
	assert service.actions.count("insert") == 2
	assert len(service.live) == 31
	published = history.latest(period_id)
	assert history.pairs(history.materialize(period_id, published["payload"])) == history.pairs(proposed)


def test_email_retries_only_unsent_notifications_and_keeps_reasons_private(schedule, monkeypatch):
	from residency_scheduler import notifications
	from residency_scheduler.db import get_connection
	from unittest.mock import MagicMock
	pid, base_id, original, _ = schedule
	changes.propose(pid, base_id, swap_first_two(original), ADA)
	with get_connection() as conn:
		conn.execute("INSERT INTO notifications (resident_id, message) VALUES (1, 'Private vacation reason')")
	mailer = MagicMock()
	mailer.__enter__.return_value = mailer
	monkeypatch.setattr(notifications.smtplib, "SMTP", lambda *args, **kwargs: mailer)
	config = dict(host="test", username="test", password="test", sender="test@example.org", app_url="https://example.org")
	mailer.send_message.side_effect = [None, OSError("test outage")]
	notifications.deliver(config)
	assert len(repo.read_sql("SELECT id FROM notifications WHERE email_status='sent'")) == 1
	mailer.send_message.side_effect = None
	notifications.deliver(config)
	notifications.deliver(config)
	assert mailer.send_message.call_count == 6
	assert not len(repo.read_sql("SELECT id FROM notifications WHERE email_status='pending'"))
	messages = [call.args[0] for call in mailer.send_message.call_args_list]
	assert all("Private vacation reason" not in str(m) for m in messages)
	assert any("/schedule?month=" in m.get_content() for m in messages)


def test_resident_can_propose_and_approve_through_schedule_page(schedule, monkeypatch):
	from streamlit.testing.v1 import AppTest
	from residency_scheduler.auth import AUTH_SESSION_KEY
	from test_streamlit_pages import authenticated_session

	pid, version, original, service = schedule
	monkeypatch.setattr(changes.vacations, "service_for", lambda role, calendar_id: service)
	month = original.iloc[0].work_date[:7]
	def page(session):
		app = AppTest.from_file("pages/4_Generate_Schedule.py")
		app.session_state[AUTH_SESSION_KEY] = authenticated_session(session["email"])
		app.query_params["month"] = month
		app.run(timeout=10)
		assert not app.exception
		return app

	app = page(ADA)
	assert "Run Scheduler" not in [button.label for button in app.button]
	next(b for b in app.button if b.label == "Request resident approval").click().run(timeout=10)
	assert not app.exception
	next(b for b in app.button if b.label == "Approve").click().run(timeout=10)
	assert "Admin override" not in [item.label for item in app.expander]
	assert history.latest(pid)["id"] == version
	app = page(BEN)
	next(b for b in app.button if b.label == "Approve").click().run(timeout=10)
	assert not app.exception
	assert history.latest(pid)["id"] != version
	assert len(service.live) == 31


def test_admin_can_override_from_schedule_page(schedule, monkeypatch):
	from streamlit.testing.v1 import AppTest
	from residency_scheduler.auth import AUTH_SESSION_KEY
	from test_streamlit_pages import authenticated_session

	pid, version, original, service = schedule
	change_id = changes.propose(pid, version, swap_first_two(original), ADA)
	monkeypatch.setattr(changes.vacations, "service_for", lambda role, calendar_id: service)
	monkeypatch.setattr(google, "list_calendars", lambda session: [])
	app = AppTest.from_file("pages/4_Generate_Schedule.py")
	app.session_state[AUTH_SESSION_KEY] = authenticated_session()
	app.query_params["month"] = original.iloc[0].work_date[:7]
	app.run(timeout=10)
	assert not app.exception
	next(area for area in app.text_area if area.label == "Reason for override").set_value("Coverage needed")
	next(button for button in app.button if button.label == "Authorize and publish").click().run(timeout=10)
	assert not app.exception
	assert changes.get(change_id)["status"] == "published"
	assert history.latest(pid)["id"] != version


def test_retry_refuses_calendar_drift_and_unrelated_edits(schedule):
	pid, version, original, service = schedule
	bad = swap_first_two(original)
	bad.loc[bad.index[3], "resident_id"] = 3
	with pytest.raises(PermissionError):
		changes.propose(pid, version, bad, ADA)
	change_id = changes.propose(pid, version, swap_first_two(original), ADA)
	changes.respond(change_id, ADA, True, service=service)
	next(iter(service.live.values()))["summary"] = "External edit"
	changes.respond(change_id, BEN, True, service=service)
	assert history.latest(pid)["id"] == version
	assert not service.actions
	assert changes.get(change_id)["error"]
