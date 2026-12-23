"""Working assignments are editable. Only confirmed snapshots contribute to history."""
from __future__ import annotations

import json
from datetime import date, timedelta

import pandas as pd

from residency_scheduler import repository as repo
from residency_scheduler.db import get_connection, scheduling_transaction


def academic_year(day: date) -> int:
	return day.year - int(day.month < 7)


def encode(frame):
	return frame[["id", "work_date", "resident_id", "source", "is_locked"]].to_json(orient="records")


def pairs(frame):
	return {(str(r.work_date), int(r.resident_id)) for r in frame.itertuples()}


def materialize(period_id, payload):
	rows = pd.DataFrame(json.loads(payload))
	if rows.empty:
		return repo.get_assignments(period_id).iloc[:0]
	roster = repo.get_residents().rename(columns={
		"id": "resident_id", "name": "resident_name", "email": "resident_email",
		"color": "resident_color", "weight": "resident_pgy",
	})
	rows["period_id"] = period_id
	return rows.merge(roster[["resident_id", "resident_name", "resident_email", "resident_color", "resident_pgy"]],
		on="resident_id", validate="many_to_one", how="left").sort_values(["work_date", "resident_name"])


def latest(period_id, kind="published"):
	with get_connection() as conn:
		return conn.execute("SELECT * FROM schedule_versions WHERE period_id=? AND kind=? ORDER BY id DESC LIMIT 1",
			(period_id, kind)).fetchone()


def confirmed(start, end):
	"""Latest publication per month in a half-open range of year-month integers."""
	with get_connection() as conn:
		return conn.execute("""
			SELECT v.*, p.year, p.month FROM schedule_versions v
			JOIN schedule_periods p ON p.id=v.period_id
			WHERE p.year*100+p.month >= ? AND p.year*100+p.month < ?
			AND v.id=(SELECT MAX(id) FROM schedule_versions WHERE period_id=p.id AND kind='published')
			ORDER BY p.year,p.month""", (start, end)).fetchall()


@scheduling_transaction()
def confirm(period_id, calendar_id, assignments):
	previous = latest(period_id)
	if previous and previous["calendar_id"] != calendar_id:
		raise ValueError("Use the original published calendar.")
	if previous and pairs(assignments) == pairs(materialize(period_id, previous["payload"])):
		return
	with get_connection() as conn:
		conn.execute("DELETE FROM schedule_versions WHERE period_id=? AND kind='unverified'", (period_id,))
		conn.execute("INSERT INTO schedule_versions(period_id, kind, payload, calendar_id) VALUES (?, 'published', ?, ?)",
			(period_id, encode(assignments), calendar_id))
		if repo.get_app_state("vacation_calendar"):
			refresh_vacation_conflicts()


def refresh_vacation_conflicts():
	with get_connection() as conn:
		rows = conn.execute("SELECT resident_id, start_date, end_date FROM vacations").fetchall()
	year = academic_year(date.today())
	conflicts = set()
	for version in confirmed((year-1)*100+7, (year+11)*100+7):
		for item in json.loads(version["payload"]):
			if any(item["resident_id"] == row["resident_id"] and row["start_date"] <= item["work_date"] <= row["end_date"] for row in rows):
				conflicts.add(item["work_date"])
	repo.set_app_state("vacation_conflicts", ", ".join(sorted(conflicts)) or None)


def archive_draft(period_id):
	frame = repo.get_assignments(period_id)
	if frame.empty:
		return
	with get_connection() as conn:
		conn.execute("INSERT INTO schedule_versions(period_id, kind, payload) VALUES (?, 'draft', ?)",
			(period_id, encode(frame)))
		conn.execute("""DELETE FROM schedule_versions WHERE period_id=? AND kind='draft' AND id NOT IN
			(SELECT id FROM schedule_versions WHERE period_id=? AND kind='draft' ORDER BY id DESC LIMIT 3)""",
			(period_id, period_id))


@scheduling_transaction()
def restore(period_id, version_id):
	with get_connection() as conn:
		row = conn.execute("SELECT payload FROM schedule_versions WHERE id=? AND period_id=? AND kind='draft'",
			(version_id, period_id)).fetchone()
		if not row:
			raise ValueError("That draft has expired. Refresh the page.")
		repo.save_assignments(period_id, json.loads(row["payload"]), archive=False)


@scheduling_transaction()
def cleanup(today=None, *, preview=False):
	today = today or date.today()
	cutoff = (academic_year(today) - 1) * 100 + 7
	with get_connection() as conn:
		expired = """period_id IN (SELECT id FROM schedule_periods WHERE year*100+month < ?)
			AND period_id NOT IN (SELECT period_id FROM schedule_changes WHERE status IN ('waiting','approved'))
			AND period_id NOT IN (SELECT period_id FROM schedule_versions WHERE kind IN ('unverified','publishing'))"""
		counts = {}
		for table in ("schedule_runs", "assignments", "schedule_changes", "schedule_versions"):
			where, value = expired, cutoff
			if table == "schedule_runs":
				where, value = "run_at < ?", (today - timedelta(days=30)).isoformat()
			if preview:
				counts[table] = conn.execute(f"SELECT COUNT(*) FROM {table} WHERE {where}", (value,)).fetchone()[0]
			else:
				counts[table] = conn.execute(f"DELETE FROM {table} WHERE {where}", (value,)).rowcount
		where = "email_status='sent' AND created_at < ?"
		boundary = date(academic_year(today)-1, 7, 1).isoformat()
		if preview:
			counts["notifications"] = conn.execute(f"SELECT COUNT(*) FROM notifications WHERE {where}", (boundary,)).fetchone()[0]
		else:
			counts["notifications"] = conn.execute(f"DELETE FROM notifications WHERE {where}", (boundary,)).rowcount
		return counts
