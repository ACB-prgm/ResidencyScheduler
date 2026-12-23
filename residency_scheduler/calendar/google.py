from __future__ import annotations

from collections import Counter
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import timedelta
from hashlib import sha256
import json
from typing import Any
from uuid import uuid4

import pandas as pd
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError

from residency_scheduler import auth, history, repository as repo
from residency_scheduler.calendar import vacations
from residency_scheduler.db import get_connection, get_engine, scheduling_transaction
from residency_scheduler.repository import validate_assignments, get_app_state, get_assignments, get_period, period_dates, set_app_state

DEFAULT_TIME_ZONE = "America/Los_Angeles"
APP_NAME = "residency_scheduler"


@dataclass(frozen=True)
class PublishResult:
	deleted_count: int
	inserted_count: int
	calendar_id: str


def has_calendar_scopes(auth_session: dict[str, Any]) -> bool:
	return auth.has_calendar_scopes(auth_session)


def build_calendar_authorization_url(config: auth.GoogleOAuthConfig) -> str:
	return auth.build_calendar_authorization_url(config)


def get_calendar_service(auth_session: dict[str, Any]):
	credentials = _credentials_from_auth_session(auth_session)
	return build("calendar", "v3", credentials=credentials, cache_discovery=False)


def list_writable_calendars(auth_session: dict[str, Any], service=None) -> list[dict[str, Any]]:
	return [item for item in list_calendars(auth_session, service)
		if item["accessRole"] in {"writer", "owner"} and item["summary"].strip().casefold() != "hh vacation"]


def list_calendars(auth_session, service=None):
	service = service or get_calendar_service(auth_session)
	calendars: list[dict[str, Any]] = []
	page_token = None
	while True:
		response = (
			service.calendarList()
			.list(pageToken=page_token, fields="items(id,summary,primary,accessRole),nextPageToken")
			.execute()
		)
		for item in response.get("items", []):
			if item.get("accessRole") in {"owner", "writer", "reader"}:
				calendars.append(
					{
						"id": item.get("id", ""),
						"summary": item.get("summary", item.get("id", "")),
						"primary": bool(item.get("primary", False)),
						"accessRole": item.get("accessRole", ""),
					}
				)
		page_token = response.get("nextPageToken")
		if not page_token:
			return calendars


@contextmanager
def _calendar_operation(calendar_id: str, period_id: int):
	key = f"calendar_event_generation:{period_id}:{calendar_id}"
	if get_engine().dialect.name == "sqlite":
		# shortcut: one writer during a Calendar action on local SQLite, use Postgres for parallel scheduling
		with scheduling_transaction():
			yield key
	else:
		with get_connection() as conn:
			locked = conn.execute("SELECT pg_try_advisory_xact_lock(hashtextextended(?, 0))", (key,)).fetchone()[0]
			if not locked:
				raise ValueError("Another Calendar action is running for this month and calendar.")
			yield key


def publish_period_to_calendar(
	period_id: int,
	calendar_id: str,
	auth_session: dict[str, Any],
	service=None,
	time_zone: str = DEFAULT_TIME_ZONE,
	*,
	confirm_replace: bool = True,
	reviewed=None,
) -> PublishResult:
	if not auth.is_administrator(auth_session):
		raise PermissionError("Only the administrator can change Google Calendar schedules.")
	if calendar_id == get_app_state("vacation_calendar"):
		raise ValueError("HH Vacation is read-only.")
	service = service or get_calendar_service(auth_session)
	vacations.sync()
	with scheduling_transaction() as conn:
		period = get_period(period_id)
		assignments = get_assignments(period_id)
		if reviewed is not None and history.encode(assignments) != reviewed:
			raise ValueError("The draft changed. Review the latest calendar before publishing.")
		if history.latest(period_id, "unverified"):
			raise ValueError("Reconcile the saved month against Google Calendar first.")
		previous = history.latest(period_id)
		if previous and (calendar_id != previous["calendar_id"] or
				history.pairs(assignments) != history.pairs(history.materialize(period_id, previous["payload"]))):
			raise ValueError("Published changes require affected resident approval.")
		validate_assignments(period_id, assignments)
		pending = history.latest(period_id, "publishing")
		if pending and (pending["calendar_id"] != calendar_id or pending["payload"] != history.encode(assignments)):
			raise ValueError("Finish the pending export of the reviewed draft before publishing another version.")
		if not previous and not pending:
			if not confirm_replace and _list_existing_period_events(service, calendar_id, period):
				raise ValueError("Calendar events changed. Review the current events and confirm replacement.")
			conn.execute("INSERT INTO schedule_versions(period_id, kind, payload, calendar_id) VALUES (?, 'publishing', ?, ?)",
				(period_id, history.encode(assignments), calendar_id))
			pending = history.latest(period_id, "publishing")
	return _export(pending or previous, service, time_zone, confirm_replace)


def _export(version, service, time_zone, confirm_replace):
	period_id, calendar_id = version["period_id"], version["calendar_id"]
	with _calendar_operation(calendar_id, period_id) as generation_key, scheduling_transaction() as conn:
		current = history.latest(period_id, version["kind"])
		if not current or current["id"] != version["id"]:
			raise ValueError("The selected publication has already changed.")
		if calendar_id == get_app_state("vacation_calendar"):
			raise ValueError("HH Vacation is read-only.")
		period = get_period(period_id)
		assignments = history.materialize(period_id, version["payload"])
		validate_assignments(period_id, assignments)
		generation = get_app_state(generation_key) or ""
		existing = _list_existing_period_events(service, calendar_id, period)
		desired = {}
		for assignment in assignments.sort_values(["work_date", "id"]).itertuples():
			event = build_assignment_event(period, assignment, time_zone=time_zone)
			identity = json.dumps([calendar_id, generation, event], sort_keys=True)
			event_id = "rs" + sha256(identity.encode("utf-8")).hexdigest()
			desired[event_id] = event

		obsolete = sorted(existing.keys() - desired.keys())
		if obsolete and not confirm_replace:
			raise ValueError("Calendar events changed. Review the current events and confirm replacement.")
		added = _write_assignment_events(service, calendar_id, desired, existing)
		deleted = _delete_events(service, calendar_id, obsolete)
		if version["kind"] == "publishing":
			history.confirm(period_id, calendar_id, assignments)
			conn.execute("DELETE FROM schedule_versions WHERE id=?", (version["id"],))
			conn.executemany("INSERT INTO notifications(resident_id, message) VALUES (?, ?)",
				[(int(rid), f"Call schedule published · {period['year']}-{period['month']:02d}")
					for rid in assignments.resident_id.unique()])
		return PublishResult(deleted_count=deleted, inserted_count=added, calendar_id=calendar_id)


def retry_exports():
	with get_connection() as conn:
		pending = conn.execute("SELECT * FROM schedule_versions WHERE kind='publishing'").fetchall()
	for version in pending:
		try:
			service = vacations.service_for("schedule", version["calendar_id"])
			_export(version, service, DEFAULT_TIME_ZONE, confirm_replace=False)
		except Exception:
			# Preserve the reviewed version and surface pending months to the administrator.
			continue


def wipe_period_from_calendar(
	period_id: int,
	calendar_id: str,
	auth_session: dict[str, Any],
	service=None,
	time_zone: str = DEFAULT_TIME_ZONE,
) -> PublishResult:
	if not auth.is_administrator(auth_session):
		raise PermissionError("Only the administrator can change Google Calendar schedules.")
	if calendar_id == get_app_state("vacation_calendar"):
		raise ValueError("HH Vacation is read-only.")
	service = service or get_calendar_service(auth_session)
	with _calendar_operation(calendar_id, period_id) as generation_key:
		if history.latest(period_id) or history.latest(period_id, "unverified") or history.latest(period_id, "publishing"):
			raise ValueError("Published schedules require affected resident approval.")
		existing = _list_existing_period_events(service, calendar_id, get_period(period_id))
		deleted = _delete_events(service, calendar_id, list(existing))
		# A later publish needs new IDs because Google can retain deleted event IDs.
		set_app_state(generation_key, uuid4().hex)
		return PublishResult(deleted_count=deleted, inserted_count=0, calendar_id=calendar_id)


def find_existing_period_events(
	period_id: int,
	calendar_id: str,
	auth_session: dict[str, Any],
	service=None,
	time_zone: str = DEFAULT_TIME_ZONE,
) -> list[str]:
	service = service or get_calendar_service(auth_session)
	return list(_list_existing_period_events(service, calendar_id, get_period(period_id)))


def build_assignment_event(period: dict[str, Any], assignment, time_zone: str = DEFAULT_TIME_ZONE) -> dict[str, Any]:
	work_date = pd.to_datetime(assignment.work_date).date()
	end_date = work_date + timedelta(days=1)
	year_month = f"{int(period['year'])}-{int(period['month']):02d}"
	assignment_id = str(int(assignment.id))
	resident_name = str(assignment.resident_name)
	event = {
		"summary": resident_name,
		"description": (
			"DO NOT EDIT OR DELETE ANY OF THIS INFORMATION\n"
			"Generated by Residency Scheduler\n"
			f"Resident: {resident_name}\n"
			f"Assignment ID: {assignment_id}\n"
			f"Schedule Month: {year_month}"
		),
		"start": {"date": work_date.isoformat()},
		"end": {"date": end_date.isoformat()},
		"extendedProperties": {
			"private": {
				"rs_app": APP_NAME,
				"rs_period_id": str(int(period["id"])),
				"rs_year_month": year_month,
				"rs_assignment_id": assignment_id,
			}
		},
	}
	resident_email = str(getattr(assignment, "resident_email", "") or "").strip()
	if resident_email:
		event["attendees"] = [{"email": resident_email, "displayName": resident_name}]
	return event


def _list_existing_period_events(service, calendar_id: str, period: dict[str, Any]) -> dict[str, dict]:
	year_month = f"{int(period['year'])}-{int(period['month']):02d}"
	events = {}
	page_token = None
	while True:
		response = service.events().list(
			calendarId=calendar_id,
			privateExtendedProperty=[f"rs_year_month={year_month}"],
			pageToken=page_token,
			fields="items(id,status,summary,description,start,end,attendees(email),extendedProperties),nextPageToken",
		).execute()
		for event in response.get("items", []):
			properties = event.get("extendedProperties", {}).get("private", {})
			if (
				event.get("id") and event.get("status") != "cancelled"
				and properties.get("rs_app") == APP_NAME
				and properties.get("rs_period_id") == str(period["id"])
				and properties.get("rs_year_month") == year_month
			):
				events[event["id"]] = event
		page_token = response.get("nextPageToken")
		if not page_token:
			return events


def _execute_event_requests(service, requests: dict) -> dict:
	results = {}
	if not requests:
		return results
	if hasattr(service, "new_batch_http_request"):
		def callback(request_id, response, error):
			results[request_id] = (response, error)

		batch = service.new_batch_http_request(callback=callback)
		for event_id, request in requests.items():
			batch.add(request, request_id=event_id)
		batch.execute()
	else:
		for event_id, request in requests.items():
			try:
				results[event_id] = (request.execute(), None)
			except Exception as exc:
				results[event_id] = (None, exc)
	return results


def _delete_events(service, calendar_id: str, event_ids: list[str]) -> int:
	requests = {event_id: service.events().delete(calendarId=calendar_id, eventId=event_id) for event_id in event_ids}
	results = _execute_event_requests(service, requests)
	for event_id in event_ids:
		if event_id not in results:
			raise RuntimeError(f"Calendar did not confirm deletion of event {event_id}. Retry the action.")
		_, error = results[event_id]
		if error is not None and not (isinstance(error, HttpError) and error.resp.status == 410):
			raise RuntimeError(f"Calendar cleanup was incomplete. Retry the action. {error}") from error
	return len(event_ids)


def _matches_event(actual: dict, desired: dict) -> bool:
	return (
		actual.get("status") != "cancelled"
		and all(actual.get(key) == desired[key] for key in ("summary", "description"))
		and all(actual.get(key, {}).get("date") == desired[key]["date"] for key in ("start", "end"))
		and {entry["email"].casefold() for entry in actual.get("attendees", []) if entry.get("email")}
		== {entry["email"].casefold() for entry in desired.get("attendees", [])}
		and actual.get("extendedProperties", {}).get("private") == desired["extendedProperties"]["private"]
	)


def _write_assignment_events(service, calendar_id: str, desired: dict, existing: dict) -> int:
	events = service.events()
	requests = {}
	for event_id, event in desired.items():
		if event_id not in existing:
			requests[event_id] = events.insert(calendarId=calendar_id, body={**event, "id": event_id}, sendUpdates="externalOnly")
		elif not _matches_event(existing[event_id], event):
			body = {**event, "attendees": event.get("attendees", [])}
			requests[event_id] = events.patch(calendarId=calendar_id, eventId=event_id, body=body, sendUpdates="externalOnly")

	results = _execute_event_requests(service, requests)
	for event_id in requests:
		response, error = results.get(event_id, (None, None))
		if isinstance(error, HttpError) and error.resp.status == 409 and event_id not in existing:
			try:
				response = events.get(calendarId=calendar_id, eventId=event_id).execute()
				if _matches_event(response, desired[event_id]):
					error = None
				elif response.get("status") == "cancelled":
					body = {**desired[event_id], "status": "confirmed"}
					response = events.patch(calendarId=calendar_id, eventId=event_id, body=body, sendUpdates="externalOnly").execute()
					error = None
			except HttpError as exc:
				error = exc
		if error is not None or not response or response.get("id") != event_id:
			detail = f" {error}" if error else ""
			raise RuntimeError(f"Calendar did not confirm all replacement events. Retry publishing.{detail}") from error
	return sum(event_id not in existing for event_id in requests)


def _credentials_from_auth_session(auth_session: dict[str, Any]) -> Credentials:
	token_payload = dict(auth_session.get("token") or {})
	scopes = sorted(auth._normalise_scopes(token_payload.get("scopes") or auth_session.get("scopes")))
	credentials = Credentials.from_authorized_user_info(auth._google_authorized_user_info(token_payload), scopes)
	if credentials.expired and credentials.refresh_token:
		credentials.refresh(Request())
		refreshed_payload = auth._credentials_to_token_payload(credentials)
		profile = dict(auth_session.get("profile") or {})
		config = auth.load_google_oauth_config()
		if profile and config is not None:
			auth.persist_authenticated_user(profile, refreshed_payload, config, True)
		auth_session["token"] = refreshed_payload
		auth_session["scopes"] = list(refreshed_payload.get("scopes") or scopes)
		expires_at = auth._parse_timestamp(refreshed_payload.get("expiry"))
		if expires_at:
			auth_session["expires_at"] = expires_at.isoformat()
	return credentials


def _calendar_snapshot(period, events):
	roster = {r.name.strip().casefold(): r for r in repo.get_residents().itertuples()}
	rows = []
	for event in events.values():
		resident = roster.get(event.get("summary", "").strip().casefold())
		day = event.get("start", {}).get("date")
		assignment_id = event["extendedProperties"]["private"].get("rs_assignment_id", "")
		if not resident or not day or not str(assignment_id).isdigit():
			raise ValueError("Review unknown residents, dates and assignment metadata in the call calendar.")
		rows.append(dict(id=int(assignment_id), work_date=day, resident_id=resident.id,
			resident_name=resident.name, source="calendar", is_locked=0))
	if not rows or Counter(row["work_date"] for row in rows) != dict.fromkeys(period_dates(period["id"]), period["required_count"]):
		raise ValueError("The call calendar has missing or extra shifts. Verify coverage first.")
	frame = pd.DataFrame(rows).sort_values(["work_date", "id"])
	if frame.id.duplicated().any() or len(history.pairs(frame)) != len(frame):
		raise ValueError("Review duplicate calendar assignments before confirming history.")
	return frame


def preview_publication(period_id, calendar_id, session, service=None):
	if not auth.is_administrator(session):
		raise PermissionError("Only admins can reconcile history.")
	period = get_period(period_id)
	events = _list_existing_period_events(service or get_calendar_service(session), calendar_id, period)
	return _calendar_snapshot(period, events)


def reconcile(period_id, calendar_id, auth_session, service=None, *, mark_draft=False, reviewed_calendar=None):
	"""Verify both coverage and identities. Never infer a publication from a local event ID."""
	if not auth.is_administrator(auth_session):
		raise PermissionError("Only an administrator can reconcile history.")
	service = service or get_calendar_service(auth_session)
	with _calendar_operation(calendar_id, period_id), scheduling_transaction() as conn:
		period = get_period(period_id)
		frame = get_assignments(period_id)
		events = _list_existing_period_events(service, calendar_id, period)
		if history.latest(period_id, "publishing"):
			raise ValueError("Complete the pending publication first.")
		if not events and mark_draft and not history.latest(period_id):
			conn.execute("DELETE FROM schedule_versions WHERE period_id=? AND kind='unverified'", (period_id,))
			history.archive_draft(period_id)
			return
		if reviewed_calendar is not None:
			if history.latest(period_id):
				raise ValueError("This month already has a confirmed publication.")
			remote = _calendar_snapshot(period, events)
			if history.encode(remote) != reviewed_calendar:
				raise ValueError("The call calendar changed. Review the new assignments first.")
			history.archive_draft(period_id)
			history.confirm(period_id, calendar_id, remote)
			return
		expected = Counter((r.work_date, r.resident_name.strip().casefold()) for r in frame.itertuples())
		actual = Counter((event.get("start", {}).get("date"), event.get("summary", "").strip().casefold())
			for event in events.values())
		if (actual != expected or Counter(frame.work_date) != dict.fromkeys(period_dates(period_id), period["required_count"])
				or any(n != 1 for n in actual.values())):
			raise ValueError(f"History incomplete. Missing or different calls: {list(expected - actual)[:5]}. "
				f"Extra or duplicate calls: {list(actual - expected)[:5]}. Check staffing and resident names.")
		previous = history.latest(period_id)
		if previous and history.pairs(history.materialize(period_id, previous["payload"])) != history.pairs(frame):
			raise ValueError("Schedule changes require resident approval.")
		history.confirm(period_id, calendar_id, frame)


def apply_approved_events(service, calendar_id, period, change_id, before, after):
	"""Require the confirmed remote baseline, allowing this exact change's partial writes."""
	if calendar_id == get_app_state("vacation_calendar") or calendar_id != get_app_state("schedule_calendar"):
		raise ValueError("Reconnect the original published schedule calendar.")
	existing = _list_existing_period_events(service, calendar_id, period)
	added = history.pairs(after) - history.pairs(before)
	removed = history.pairs(before) - history.pairs(after)
	desired = {}
	for row in after.itertuples():
		if (row.work_date, row.resident_id) in added:
			key = f"{calendar_id}:{period['id']}:{change_id}:{row.work_date}:{row.resident_id}"
			desired["rs" + sha256(key.encode()).hexdigest()] = build_assignment_event(period, row)
	original = {(row.work_date, row.resident_name): row.resident_id for row in before.itertuples()}
	obsolete = []
	seen = set()
	for event_id, event in existing.items():
		if event_id in desired:
			if not _matches_event(event, desired[event_id]):
				raise ValueError("The replacement event changed.")
			continue
		key = event.get("start", {}).get("date"), event.get("summary")
		if key not in original or key in seen:
			raise ValueError("Calendar changed since publication.")
		seen.add(key)
		if (key[0], original[key]) in removed:
			obsolete.append(event_id)
	for key in original.keys() - seen:
		if (key[0], original[key]) not in removed or not desired.keys() <= existing.keys():
			raise ValueError("Published calendar events are missing.")
	_write_assignment_events(service, calendar_id, desired, existing)
	_delete_events(service, calendar_id, obsolete)
