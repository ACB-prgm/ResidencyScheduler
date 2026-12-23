"""Version-bound authorization for changes to published calls."""
from __future__ import annotations

import json
from datetime import datetime, timezone

from residency_scheduler import auth, history, repository as repo
from residency_scheduler.calendar import google, vacations
from residency_scheduler.db import get_connection, scheduling_transaction


def get(change_id):
	with get_connection() as conn:
		row = conn.execute("SELECT * FROM schedule_changes WHERE id=?", (int(change_id),)).fetchone()
		if not row:
			raise ValueError("This request is no longer available.")
		return row


def _notify(change, message):
	month = json.loads(change["payload"])[0]["work_date"][:7]
	with get_connection() as conn:
		for rid in json.loads(change["approvals"]):
			conn.execute("INSERT INTO notifications(resident_id, message) VALUES (?, ?)",
				(int(rid), f"{message} · {month} · Request #{change['id']}"))


def _finish(change, status, message):
	with get_connection() as conn:
		conn.execute("UPDATE schedule_changes SET status=?, error=NULL WHERE id=?", (status, change["id"]))
		_notify(change, message)


@scheduling_transaction()
def propose(period_id, base_id, proposed, session):
	base = history.latest(period_id)
	if not base or base["id"] != base_id:
		raise ValueError("The published schedule changed. Review the latest version.")
	before = history.materialize(period_id, base["payload"])
	removed = history.pairs(before) - history.pairs(proposed)
	added = history.pairs(proposed) - history.pairs(before)
	if not removed or not added:
		raise ValueError("Choose a change to the published schedule.")
	affected = {rid for _, rid in removed | added}
	if not auth.is_administrator(session):
		owner = auth.active_resident_id(session)
		outgoing = {rid for _, rid in removed}
		incoming = {rid for _, rid in added}
		if (owner not in outgoing or len(affected) != 2 or len(removed) > 2 or
				(len(removed) == 2 and (incoming != affected or outgoing != affected))):
			raise PermissionError("You can only request coverage or a swap for your own shift.")
	repo.validate_assignments(period_id, proposed)
	roster = repo.get_residents(active_only=True)
	emails = roster.email.fillna("").str.strip().str.lower()
	if any(not email or (emails == email).sum() != 1 for email in emails[roster.id.isin(affected)]):
		raise ValueError("Each affected resident needs a unique active sign-in email before requesting approval.")
	approvals = {str(rid): False for rid in sorted(affected)}
	with get_connection() as conn:
		if conn.execute("SELECT id FROM schedule_changes WHERE period_id=? AND status='approved'", (period_id,)).fetchone():
			raise ValueError("Another approved change is awaiting Google Calendar confirmation.")
		change_id = conn.execute("""INSERT INTO schedule_changes
			(period_id, base_id, payload, calendar_id, approvals, status, actor)
			VALUES (?, ?, ?, ?, ?, 'waiting', ?) RETURNING id""",
			(period_id, base_id, history.encode(proposed), base["calendar_id"], json.dumps(approvals), session["email"])).fetchone()[0]
		_notify(get(change_id), "Review and approve or decline a call change")
		return change_id


def respond(change_id, session, approve, *, service=None):
	with scheduling_transaction() as conn:
		change = get(change_id)
		approvals = json.loads(change["approvals"])
		key = str(auth.active_resident_id(session))
		if key not in approvals:
			raise PermissionError("Only affected residents may respond.")
		if change["status"] != "waiting" or approvals[key]:
			raise ValueError("This request has already been answered.")
		if not approve:
			_finish(change, "declined", "Call change declined")
			return
		approvals[key] = True
		ready = all(approvals.values())
		if ready and conn.execute("SELECT id FROM schedule_changes WHERE period_id=? AND status='approved'",
				(change["period_id"],)).fetchone():
			raise ValueError("Another approved change is awaiting publication. Review again once it finishes.")
		conn.execute("UPDATE schedule_changes SET approvals=?, status=? WHERE id=?",
			(json.dumps(approvals), "approved" if ready else "waiting", change_id))
	if ready:
		_publish(change_id, service)


def override(change_id, session, reason, *, service=None):
	if not auth.is_administrator(session):
		raise PermissionError("Only an administrator can override resident approval.")
	reason = reason.strip()
	if not reason:
		raise ValueError("Enter a reason for overriding resident approval.")
	with scheduling_transaction() as conn:
		change = get(change_id)
		if change["status"] not in {"waiting", "declined"}:
			raise ValueError("This request can no longer be overridden.")
		base = history.latest(change["period_id"])
		if not base or base["id"] != change["base_id"] or base["calendar_id"] != change["calendar_id"]:
			raise ValueError("The published schedule changed. Review the latest version.")
		if conn.execute("SELECT id FROM schedule_changes WHERE period_id=? AND status='approved'",
				(change["period_id"],)).fetchone():
			raise ValueError("Another approved change is awaiting publication. Review again once it finishes.")
		audit = json.dumps(dict(actor=session["email"], reason=reason, prior_status=change["status"],
			authorized_at=datetime.now(timezone.utc).isoformat()))
		conn.execute("UPDATE schedule_changes SET status='approved', admin_override=? WHERE id=?", (audit, change_id))
		_notify(change, "An administrator overrode resident approval. Calendar update pending")
	_publish(change_id, service)


def _publish(change_id, service):
	change = get(change_id)
	pid, calendar_id = change["period_id"], change["calendar_id"]
	try:
		vacations.sync()
		service = service or vacations.service_for("schedule", calendar_id)
		with google._calendar_operation(calendar_id, pid), scheduling_transaction() as conn:
			change = get(change_id)
			if change["status"] != "approved":
				return
			base = history.latest(pid)
			if not base or base["id"] != change["base_id"] or base["calendar_id"] != calendar_id:
				_finish(change, "stale", "Schedule changed. A new proposal is needed")
				return
			before = history.materialize(pid, base["payload"])
			after = history.materialize(pid, change["payload"])
			affected = {str(rid) for _, rid in history.pairs(before) ^ history.pairs(after)}
			approvals = json.loads(change["approvals"])
			if approvals.keys() != affected or (not change["admin_override"] and approvals != dict.fromkeys(affected, True)):
				raise ValueError("Missing approval.")
			try:
				repo.validate_assignments(pid, after)
			except ValueError:
				_finish(change, "stale", "Eligibility changed. Review coverage and propose a new change")
				return
			google.apply_approved_events(service, calendar_id, repo.get_period(pid), change_id, before, after)
			history.confirm(pid, calendar_id, after)
			if history.pairs(repo.get_assignments(pid)) == history.pairs(before):
				repo.save_assignments(pid, after.to_dict("records"), archive=False)
			message = ("Admin override published to Google Calendar" if change["admin_override"]
				else "Approved call change published to Google Calendar")
			_finish(change, "published", message)
			for other in conn.execute("SELECT * FROM schedule_changes WHERE period_id=? AND status='waiting'", (pid,)).fetchall():
				_finish(other, "stale", "Schedule changed. Review the new calendar before proposing another change")
	except Exception:
		with get_connection() as conn:
			conn.execute("UPDATE schedule_changes SET error=? WHERE id=? AND status='approved'",
				("Google Calendar has not confirmed the complete change. Check access and possible partial updates. The app will retry.", change_id))


def retry(service=None):
	for change_id in repo.read_sql("SELECT id FROM schedule_changes WHERE status='approved' ORDER BY id").id:
		_publish(int(change_id), service)
