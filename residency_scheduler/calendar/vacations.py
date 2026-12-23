"""Refresh a complete, read-only view of HH Vacation on demand."""
from __future__ import annotations

from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from hashlib import sha256
import json
import re
from zoneinfo import ZoneInfo

from residency_scheduler import auth, history, repository as repo
from residency_scheduler.db import scheduling_transaction

ZONE = ZoneInfo("America/Los_Angeles")


def connect(role, calendar, session):
	if not auth.is_administrator(session):
		raise PermissionError("Only admins can connect calendars.")
	if role not in {"vacation", "schedule"} or not calendar.get("id"):
		raise ValueError("Select a calendar.")
	if (role == "vacation") != (calendar["summary"].strip().casefold() == "hh vacation"):
		raise ValueError("HH Vacation is for read-only vacation imports.")
	if role == "schedule" and calendar["accessRole"] not in {"owner", "writer"}:
		raise ValueError("Choose a writable schedule calendar.")
	config = auth.load_google_oauth_config()
	if not config or not session["token"].get("refresh_token"):
		raise ValueError("Reconnect Google with offline Calendar access first.")
	token = auth.encrypt_token_payload(session["token"], auth._token_encryption_secret(config))
	with scheduling_transaction() as conn:
		other = "schedule" if role == "vacation" else "vacation"
		if calendar["id"] == repo.get_app_state(other + "_calendar"):
			raise ValueError("Select separate vacation and schedule calendars.")
		if role == "vacation" and conn.execute("SELECT id FROM schedule_versions WHERE calendar_id=?", (calendar["id"],)).fetchone():
			raise ValueError("This calendar already holds published schedules.")
		repo.set_app_state(role + "_calendar", calendar["id"])
		repo.set_app_state(role + "_credential", token)


def service_for(role, calendar_id):
	from residency_scheduler.calendar.google import get_calendar_service

	config = auth.load_google_oauth_config()
	encrypted = repo.get_app_state(role + "_credential")
	if not encrypted or not config or calendar_id != repo.get_app_state(role + "_calendar"):
		raise ValueError(f"An admin must reconnect the {role} calendar.")
	token = auth.decrypt_token_payload(encrypted, auth._token_encryption_secret(config))
	return get_calendar_service({"token": token})


def surname(name):
	name = name.strip()
	return (name.split(",")[0] if "," in name else name.split()[-1]).strip().casefold()


def _bounds(event):
	start, end = event["start"], event["end"]
	if "date" in start:
		return date.fromisoformat(start["date"]), date.fromisoformat(end["date"]) - timedelta(days=1)
	def local(value):
		timestamp = datetime.fromisoformat(value["dateTime"].replace("Z", "+00:00"))
		if timestamp.tzinfo is None:
			timestamp = timestamp.replace(tzinfo=ZoneInfo(value.get("timeZone", ZONE.key)))
		return timestamp.astimezone(ZONE)
	return local(start).date(), (local(end) - timedelta(microseconds=1)).date()


class UnmatchedVacations(ValueError):
	def __init__(self, items):
		self.items = items
		super().__init__("HH Vacation needs review. Open Calendar connections to match vacation events.")


def resolve(session, item, resident_id):
	if not auth.is_administrator(session):
		raise PermissionError("Only admins can resolve vacation matches.")
	if resident_id not in item["options"]:
		raise ValueError("Select an eligible resident for this event.")
	with scheduling_transaction():
		matches = json.loads(repo.get_app_state("vacation_matches") or "{}")
		matches[item["key"]] = resident_id
		repo.set_app_state("vacation_matches", json.dumps(matches))


def _intervals(events, roster, calendar_id, decisions):
	names = defaultdict(list)
	for row in roster.itertuples():
		names[surname(row.name)].append(int(row.id))
	ranges = defaultdict(list)
	unresolved = []
	used = {}
	for event in events:
		if event.get("status") == "cancelled":
			continue
		title = re.sub(r"\([^)]*\)", "", event.get("summary", "")).casefold().strip()
		matches = [rid for name, ids in names.items() if re.search(r"(?<!\w)" + re.escape(name) + r"(?!\w)", title) for rid in ids]
		start, end = _bounds(event)
		if start > end:
			raise ValueError(f"Check the vacation ending before its start date on {start}.")
		if len(matches) != 1:
			identity = [calendar_id, event.get("id"), title, str(start), str(end), sorted(matches)]
			key = sha256(json.dumps(identity).encode()).hexdigest()
			options = matches or [*map(int, roster.id), 0]
			if decisions.get(key) not in options:
				unresolved.append(dict(key=key, label=f"{start} – {end} · {title or 'hidden title'}", options=options))
				continue
			used[key] = decisions[key]
			if not decisions[key]:
				continue
			matches = [decisions[key]]
		ranges[matches[0]].append((start, end))
	if unresolved:
		raise UnmatchedVacations(unresolved)
	rows = []
	for rid, intervals in ranges.items():
		merged = []
		for start, end in sorted(intervals):
			if merged and start <= merged[-1][1] + timedelta(days=1):
				merged[-1] = (merged[-1][0], max(end, merged[-1][1]))
			else:
				merged.append((start, end))
		for start, end in merged:
			rows.append((rid, start.isoformat(), end.isoformat(), repo._previous_thursday(start).isoformat()))
	return rows, used


def sync(service=None):
	calendar_id = repo.get_app_state("vacation_calendar")
	if not calendar_id:
		return
	started = datetime.now(timezone.utc).isoformat()
	roster = repo.get_residents(active_only=True)[["id", "name"]]
	try:
		service = service or service_for("vacation", calendar_id)
		year = history.academic_year(date.today())
		events = []
		token = None
		while True:
			page = service.events().list(calendarId=calendar_id, pageToken=token, singleEvents=True,
				timeMin=f"{year-1}-06-01T00:00:00-07:00", timeMax=f"{year+11}-08-01T00:00:00-07:00",
				fields="items(id,status,summary,start,end),nextPageToken").execute()
			events.extend(page.get("items", []))
			token = page.get("nextPageToken")
			if not token:
				break
		decisions = repo.get_app_state("vacation_matches")
		rows, used = _intervals(events, roster, calendar_id, json.loads(decisions or "{}"))
	except ValueError:
		raise
	except Exception as exc:
		raise ValueError("HH Vacation could not be refreshed. Check calendar access and retry.") from exc
	with scheduling_transaction() as conn:
		if calendar_id != repo.get_app_state("vacation_calendar") or not roster.equals(repo.get_residents(True)[["id", "name"]]):
			raise ValueError("Calendar or roster changed during import. Refresh again.")
		if started < (repo.get_app_state("vacation_sync") or ""):
			return
		if decisions != repo.get_app_state("vacation_matches"):
			raise ValueError("Vacation matches changed. Refresh again.")
		if decisions:
			repo.set_app_state("vacation_matches", json.dumps(used))
		conn.execute("DELETE FROM vacations")
		if rows:
			conn.executemany("INSERT INTO vacations(resident_id,start_date,end_date,thursday) VALUES (?,?,?,?)", rows)
		repo.set_app_state("vacation_sync", started)
		conflicts = []
		for version in history.confirmed((year-1)*100+7, (year+11)*100+7):
			for item in json.loads(version["payload"]):
				if any(item["resident_id"] == rid and start <= item["work_date"] <= end for rid, start, end, _ in rows):
					conflicts.append(item["work_date"])
		repo.set_app_state("vacation_conflicts", ", ".join(sorted(set(conflicts))) or None)
