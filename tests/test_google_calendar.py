from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, TimeoutError
from datetime import date
from threading import Event

from googleapiclient.errors import HttpError
from httplib2 import Response
import pandas as pd
import pytest

from residency_scheduler.calendar import google
from residency_scheduler.db import init_db
from residency_scheduler.repository import (
	get_assignments,
	get_or_create_schedule_period,
	save_assignments,
	save_residents,
	update_schedule_period_settings,
)


def auth_session() -> dict:
	return {
		"email": google.auth.ADMIN_EMAIL,
		"token": {
			"token": "access-token",
			"refresh_token": "refresh-token",
			"client_id": "client",
			"client_secret": "secret",
			"token_uri": "https://oauth2.googleapis.com/token",
			"scopes": [
				"openid",
				"email",
				"profile",
				"https://www.googleapis.com/auth/calendar.calendarlist.readonly",
				"https://www.googleapis.com/auth/calendar.events",
			],
		},
		"scopes": [
			"openid",
			"email",
			"profile",
			"https://www.googleapis.com/auth/calendar.calendarlist.readonly",
			"https://www.googleapis.com/auth/calendar.events",
		],
	}


def test_has_calendar_scopes_requires_calendar_scopes():
	assert google.has_calendar_scopes(auth_session())
	assert not google.has_calendar_scopes({"scopes": ["openid", "email", "profile"]})


def test_list_writable_calendars_filters_owner_and_writer():
	service = FakeCalendarService(
		calendar_pages=[
			{
				"items": [
					{"id": "primary", "summary": "Primary", "primary": True, "accessRole": "owner"},
					{"id": "team", "summary": "Team", "accessRole": "writer"},
					{"id": "read-only", "summary": "Read Only", "accessRole": "reader"},
				]
			}
		]
	)

	calendars = google.list_writable_calendars(auth_session(), service=service)

	assert calendars == [
		{"id": "primary", "summary": "Primary", "primary": True, "accessRole": "owner"},
		{"id": "team", "summary": "Team", "primary": False, "accessRole": "writer"},
	]


def test_list_writable_calendars_accepts_timezone_expiry():
	session = auth_session()
	session["token"]["expiry"] = "2099-01-01T00:00:00+00:00"
	service = FakeCalendarService(
		calendar_pages=[
			{
				"items": [
					{"id": "primary", "summary": "Primary", "primary": True, "accessRole": "owner"},
				]
			}
		]
	)

	calendars = google.list_writable_calendars(session, service=service)

	assert calendars == [{"id": "primary", "summary": "Primary", "primary": True, "accessRole": "owner"}]


def test_build_assignment_event_contains_schedule_metadata():
	assignment = pd.DataFrame(
		[
			{
				"id": 42,
				"work_date": "2026-08-15",
				"resident_name": "Ada Smith",
			}
		]
	).itertuples().__next__()

	event = google.build_assignment_event({"id": 7, "year": 2026, "month": 8}, assignment)

	assert event["summary"] == "Ada Smith"
	assert event["start"] == {"date": "2026-08-15"}
	assert event["end"] == {"date": "2026-08-16"}
	assert "dateTime" not in event["start"]
	assert "dateTime" not in event["end"]
	assert "DO NOT EDIT OR DELETE ANY OF THIS INFORMATION" in event["description"]
	assert "Schedule Month: 2026-08" in event["description"]
	assert event["extendedProperties"]["private"] == {
		"rs_app": "residency_scheduler",
		"rs_period_id": "7",
		"rs_year_month": "2026-08",
		"rs_assignment_id": "42",
	}
	assert "attendees" not in event


def test_build_assignment_event_adds_resident_attendee_when_email_exists():
	assignment = pd.DataFrame(
		[
			{
				"id": 42,
				"work_date": "2026-08-15",
				"resident_name": "Ada Smith",
				"resident_email": "ada@example.com",
			}
		]
	).itertuples().__next__()

	event = google.build_assignment_event({"id": 7, "year": 2026, "month": 8}, assignment)

	assert event["attendees"] == [{"email": "ada@example.com", "displayName": "Ada Smith"}]


def _august_schedule():
	period_id = get_or_create_schedule_period(2026, 8)
	save_assignments(period_id, [
		{"work_date": date(2026, 8, day).isoformat(), "resident_id": 1 if day % 2 else 2}
		for day in range(1, 32)
	])
	return period_id


def _old_event(event_id, period_id, year_month="2026-08", app=google.APP_NAME):
	return {
		"id": event_id,
		"extendedProperties": {"private": {
			"rs_app": app, "rs_period_id": str(period_id), "rs_year_month": year_month,
		}},
	}


def test_publish_writes_confirmed_replacements_before_deleting_only_superseded_events(isolated_google_db):
	period_id = _august_schedule()
	service = FakeBatchCalendarService(events=[
		_old_event("old", period_id),
		_old_event("other-app", period_id, app="other"),
		_old_event("other-period", period_id + 1),
		_old_event("other-month", period_id, year_month="2026-09"),
	])

	result = google.publish_period_to_calendar(period_id, "call", auth_session(), service=service)

	assert result.inserted_count == 31
	assert result.deleted_count == 1
	assert service.batch_execute_count == 2
	assert service.actions == ["insert"] * 31 + ["delete"]
	assert "old" not in service.live
	assert {"other-app", "other-period", "other-month"}.issubset(service.live)
	assert service.inserts[0]["attendees"] == [{"email": "ada@example.com", "displayName": "Ada"}]
	assert service.event_list_calls[0]["privateExtendedProperty"] == ["rs_year_month=2026-08"]
	assert service.send_updates == ["externalOnly"] * 31


def test_publish_checks_current_coverage_and_replacement_confirmation(isolated_google_db):
	period_id = _august_schedule()
	service = FakeCalendarService(events=[_old_event("other-session-publish", period_id)])
	update_schedule_period_settings(period_id, required_count=2)
	with pytest.raises(ValueError, match="required staffing"):
		google.publish_period_to_calendar(period_id, "call", auth_session(), service=service)
	assert service.event_list_calls == []
	assert service.actions == []

	update_schedule_period_settings(period_id, required_count=1)
	with pytest.raises(ValueError, match="confirm replacement"):
		google.publish_period_to_calendar(period_id, "call", auth_session(), service=service, confirm_replace=False)
	assert list(service.live) == ["other-session-publish"]
	assert service.actions == []


def test_publish_retry_after_partial_insert_and_cleanup_failures(isolated_google_db):
	period_id = _august_schedule()
	service = FakeBatchCalendarService(events=[_old_event("old-one", period_id), _old_event("old-two", period_id)])
	service.fail_insert_on = 2
	with pytest.raises(RuntimeError, match="Retry publishing"):
		google.publish_period_to_calendar(period_id, "call", auth_session(), service=service)
	assert service.actions.count("delete") == 0
	assert len(service.live) == 32

	service.fail_delete_id = "old-two"
	with pytest.raises(RuntimeError, match="cleanup was incomplete"):
		google.publish_period_to_calendar(period_id, "call", auth_session(), service=service)
	assert len(service.inserts) == 31
	assert "old-one" not in service.live
	assert "old-two" in service.live

	result = google.publish_period_to_calendar(period_id, "call", auth_session(), service=service)
	assert result.inserted_count == 0
	assert result.deleted_count == 1
	assert len(service.live) == 31
	assert len(service.inserts) == 31


def test_publish_retry_can_confirm_an_already_created_event_by_id(isolated_google_db):
	period_id = _august_schedule()
	service = FakeBatchCalendarService()
	google.publish_period_to_calendar(period_id, "call", auth_session(), service=service)
	first_event = next(iter(service.live))
	service.event_pages = [{"items": [event for event in service.live.values() if event["id"] != first_event]}]

	google.publish_period_to_calendar(period_id, "call", auth_session(), service=service)

	assert service.insert_attempts == 32
	assert len(service.inserts) == 31
	assert len(service.live) == 31


def test_publish_notifies_only_external_guests_when_repairing_events(isolated_google_db):
	period_id = _august_schedule()
	service = FakeCalendarService()
	google.publish_period_to_calendar(period_id, "call", auth_session(), service=service)
	edited, cancelled = list(service.live.values())[:2]
	original_summary = edited["summary"]
	edited["summary"] = "Changed outside the scheduler"
	cancelled["status"] = "cancelled"
	service.send_updates.clear()

	google.publish_period_to_calendar(period_id, "call", auth_session(), service=service)

	assert edited["summary"] == original_summary
	assert cancelled["status"] == "confirmed"
	assert service.send_updates == ["externalOnly", "externalOnly"]


def test_published_schedule_cannot_be_wiped_or_replaced_without_approval(isolated_google_db):
	period_id = _august_schedule()
	service = FakeCalendarService()
	google.publish_period_to_calendar(period_id, "call", auth_session(), service=service)
	first_ids = set(service.live)
	with pytest.raises(ValueError, match="approval"):
		google.wipe_period_from_calendar(period_id, "call", auth_session(), service=service)
	save_assignments(period_id, [{"work_date": "2026-08-01", "resident_id": 2}])
	with pytest.raises(ValueError, match="approval"):
		google.publish_period_to_calendar(period_id, "call", auth_session(), service=service)
	assert set(service.live) == first_ids


def test_find_existing_events_checks_ownership_and_follows_pages(isolated_google_db):
	period_id = get_or_create_schedule_period(2026, 8)
	service = FakeCalendarService(event_pages=[
		{"items": [_old_event("one", period_id), {"id": "unrelated"}], "nextPageToken": "more"},
		{"items": [_old_event("two", period_id), _old_event("elsewhere", period_id + 1)]},
	])
	assert google.find_existing_period_events(period_id, "call", auth_session(), service=service) == ["one", "two"]
	assert service.event_list_calls[-1]["pageToken"] == "more"


def test_publish_and_wipe_are_serialized_across_local_connections(isolated_google_db):
	period_id = _august_schedule()
	service = FakeCalendarService()
	service.first_insert_started = Event()
	service.release_first_insert = Event()
	with ThreadPoolExecutor(max_workers=2) as pool:
		publish = pool.submit(google.publish_period_to_calendar, period_id, "call", auth_session(), service)
		try:
			assert service.first_insert_started.wait(2)
			wipe = pool.submit(google.wipe_period_from_calendar, period_id, "call", auth_session(), service)
			with pytest.raises(TimeoutError):
				wipe.result(timeout=0.1)
		finally:
			service.release_first_insert.set()
		assert publish.result(timeout=3).inserted_count == 31
		with pytest.raises(ValueError, match="approval"):
			wipe.result(timeout=3)
	assert len(service.live) == 31


def test_only_administrator_may_change_remote_schedule(isolated_google_db):
	period_id = get_or_create_schedule_period(2026, 8)
	service = FakeCalendarService()
	for action in (google.publish_period_to_calendar, google.wipe_period_from_calendar):
		with pytest.raises(PermissionError):
			action(period_id, "call", {"email": "ada@example.com"}, service=service)
	assert not service.event_list_calls


class FakeCalendarService:
	def __init__(self, calendar_pages=None, events=None, event_pages=None):
		self.calendar_pages = calendar_pages or []
		self.event_pages = event_pages or []
		self.live = {event["id"]: event for event in events or []}
		self.deleted = set()
		self.inserts = []
		self.actions = []
		self.event_list_calls = []
		self.send_updates = []
		self.insert_attempts = 0
		self.fail_insert_on = None
		self.fail_delete_id = None
		self.first_insert_started = None
		self.release_first_insert = None

	def calendarList(self):
		return FakeCalendarListResource(self)

	def events(self):
		return FakeEventsResource(self)


class FakeBatchCalendarService(FakeCalendarService):
	batch_execute_count = 0

	def new_batch_http_request(self, callback):
		return FakeBatchRequest(self, callback)


class FakeCalendarListResource:
	def __init__(self, service):
		self.service = service

	def list(self, **_kwargs):
		return FakeRequest(lambda: self.service.calendar_pages.pop(0))


class FakeEventsResource:
	def __init__(self, service):
		self.service = service

	def list(self, **kwargs):
		self.service.event_list_calls.append(kwargs)
		return FakeRequest(lambda: self.service.event_pages.pop(0) if self.service.event_pages else {
			"items": list(self.service.live.values()),
		})

	def get(self, calendarId, eventId):
		return FakeRequest(lambda: self.service.live[eventId])

	def delete(self, calendarId, eventId):
		def execute():
			if self.service.fail_delete_id == eventId:
				self.service.fail_delete_id = None
				raise RuntimeError("fake delete failed")
			self.service.actions.append("delete")
			self.service.deleted.add(eventId)
			del self.service.live[eventId]
			return {}
		return FakeRequest(execute)

	def insert(self, calendarId, body, sendUpdates=None):
		def execute():
			self.service.insert_attempts += 1
			if self.service.first_insert_started is not None and self.service.insert_attempts == 1:
				self.service.first_insert_started.set()
				assert self.service.release_first_insert.wait(3)
			if self.service.fail_insert_on == self.service.insert_attempts:
				raise RuntimeError("fake insert failed")
			event_id = body["id"]
			if event_id in self.service.live or event_id in self.service.deleted:
				raise HttpError(Response({"status": "409"}), b"ID already exists")
			self.service.actions.append("insert")
			self.service.inserts.append(body)
			self.service.send_updates.append(sendUpdates)
			self.service.live[event_id] = body
			return body
		return FakeRequest(execute)

	def patch(self, calendarId, eventId, body, sendUpdates=None):
		def execute():
			self.service.send_updates.append(sendUpdates)
			self.service.live[eventId].update(body)
			return self.service.live[eventId]
		return FakeRequest(execute)


class FakeRequest:
	def __init__(self, execute):
		self.execute = execute


class FakeBatchRequest:
	def __init__(self, service, callback):
		self.service = service
		self.callback = callback
		self.requests = []

	def add(self, request, request_id):
		self.requests.append((request, request_id))

	def execute(self):
		self.service.batch_execute_count += 1
		for request, request_id in self.requests:
			try:
				response = request.execute()
			except Exception as exc:
				self.callback(request_id, None, exc)
			else:
				self.callback(request_id, response, None)


@pytest.fixture
def isolated_google_db(tmp_path, monkeypatch):
	monkeypatch.setenv("RESIDENCY_SCHEDULER_DB", str(tmp_path / "google.sqlite"))
	init_db()
	save_residents(
		pd.DataFrame(
			[
				{"name": "Ada", "email": "ada@example.com", "max_shifts": 20, "min_shifts": None, "weight": 1, "active": 1},
				{"name": "Ben", "email": "ben@example.com", "max_shifts": 20, "min_shifts": None, "weight": 1, "active": 1},
			]
		)
	)


def test_history_migration_reconciliation_and_retention(isolated_google_db):
	from residency_scheduler import history, repository as repo
	from residency_scheduler.db import get_connection

	period = _august_schedule()
	with get_connection() as conn:
		conn.execute("DROP TABLE schedule_versions")
	init_db()
	assert history.latest(period, "unverified")
	frame = get_assignments(period)
	events = [dict(google.build_assignment_event(repo.get_period(period), item), id=str(item.id))
		for item in frame.itertuples()]
	service = FakeCalendarService(events=events)
	events[0]["summary"] = "Ben"
	with pytest.raises(ValueError, match="incomplete"):
		google.reconcile(period, "call", auth_session(), service)
	events[0]["summary"] = "Ada"
	google.reconcile(period, "call", auth_session(), service)
	assert not service.actions
	assert len(history.confirmed(202607, 202707)) == 1
	for day in range(1, 6):
		save_assignments(period, [{"work_date": f"2026-08-{day:02}", "resident_id": 2}])
	drafts = repo.read_sql("SELECT * FROM schedule_versions WHERE kind='draft' ORDER BY id")
	assert len(drafts) == 3
	history.restore(period, int(drafts.iloc[0].id))
	assert get_assignments(period).iloc[0].work_date == "2026-08-03"
	assert len(history.materialize(period, history.latest(period)["payload"])) == 31
	repo.record_solver_run(period, "OK", 0, [])
	assert history.cleanup(date(2028, 7, 1), preview=True)["schedule_versions"] == 4
	assert history.latest(period)
	assert history.cleanup(date(2028, 7, 1))["schedule_runs"] == 1
	assert history.latest(period) is None


def test_app_open_retries_only_the_reviewed_first_export(isolated_google_db, monkeypatch):
	from residency_scheduler import history
	pid = _august_schedule()
	service = FakeCalendarService()
	service.fail_insert_on = 2
	with pytest.raises(RuntimeError):
		google.publish_period_to_calendar(pid, "call", auth_session(), service)
	assert not history.latest(pid)
	pending = history.latest(pid, "publishing")
	assert pending
	save_assignments(pid, [{"work_date": "2026-08-01", "resident_id": 2}])
	monkeypatch.setattr(google.vacations, "service_for", lambda role, calendar: service)
	google.retry_exports()
	google.retry_exports()
	assert len(service.live) == 31
	assert not history.latest(pid, "publishing")
	assert history.latest(pid)["payload"] == pending["payload"]
	assert len(get_assignments(pid)) == 1


def test_admin_reconciles_reviewed_google_version_and_keeps_working_draft(isolated_google_db):
	from residency_scheduler import history, repository as repo
	pid = _august_schedule()
	frame = get_assignments(pid)
	events = [dict(google.build_assignment_event(repo.get_period(pid), row), id=str(row.id))
		for row in frame.itertuples()]
	service = FakeCalendarService(events=events)
	save_assignments(pid, [{"work_date": "2026-08-01", "resident_id": 2}])
	preview = google.preview_publication(pid, "call", auth_session(), service)
	events[0]["summary"] = "Ben"
	with pytest.raises(ValueError, match="changed"):
		google.reconcile(pid, "call", auth_session(), service, reviewed_calendar=history.encode(preview))
	events[0]["summary"] = "Ada"
	google.reconcile(pid, "call", auth_session(), service, reviewed_calendar=history.encode(preview))
	assert len(get_assignments(pid)) == 1
	assert history.pairs(history.materialize(pid, history.latest(pid)["payload"])) == history.pairs(frame)
	assert service.actions == []
