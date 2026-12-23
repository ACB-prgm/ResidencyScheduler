from __future__ import annotations

import streamlit as st

from residency_scheduler.calendar import google, vacations
from residency_scheduler.auth import active_resident_id, is_administrator, render_authenticated_sidebar, require_google_auth
from residency_scheduler import changes, history, notifications, repository as repo
from residency_scheduler.cache import ensure_database_initialized

st.set_page_config(
	page_title="Residency Scheduler",
	page_icon="📅",
	layout="wide",
)

ensure_database_initialized()
auth_session = require_google_auth(render_sidebar=False)

if st.session_state.get("opened_by") != auth_session["email"]:
	with st.spinner("Checking vacation dates and schedule history…", show_time=True):
		st.session_state.pop("unmatched_vacations", None)
		try:
			vacations.sync()
		except ValueError as exc:
			st.session_state["sync_problem"] = str(exc)
			if isinstance(exc, vacations.UnmatchedVacations) and is_administrator(auth_session):
				st.session_state["unmatched_vacations"] = exc.items
		else:
			st.session_state.pop("sync_problem", None)
			google.retry_exports()
		changes.retry()
		st.session_state["opened_by"] = auth_session["email"]
	history.cleanup()
notifications.deliver()
if st.session_state.get("sync_problem"):
	st.warning(st.session_state["sync_problem"] if is_administrator(auth_session) else "Vacation refresh failed. Showing the last complete import.")
if is_administrator(auth_session):
	pending_exports = repo.read_sql("""SELECT p.year, p.month FROM schedule_versions v
		JOIN schedule_periods p ON p.id=v.period_id WHERE v.kind='publishing'""")
	for pending in pending_exports.itertuples():
		st.warning(f"{pending.year}-{pending.month:02d} · Google Calendar export pending. Check for a partial update and review the calendar connection.")
	pending_email = repo.read_sql("SELECT COUNT(*) AS total FROM notifications WHERE email_status='pending'").iloc[0].total
	if pending_email:
		st.sidebar.caption(f"{pending_email} emails awaiting delivery. Check SMTP settings and roster email addresses.")
	conflicts = repo.get_app_state("vacation_conflicts")
	if conflicts:
		st.warning(f"Published calls overlap HH Vacation on {conflicts}. Review coverage and request approval for corrections.")

pages = [st.Page("pages/0_Home.py", title="Home")]
pages.append(st.Page("pages/1_Residents.py", title="Residents"))
pages.append(st.Page("pages/2_Availability_and_Preferences.py", title="Availability & Preferences"))
pages.append(st.Page("pages/4_Generate_Schedule.py", title="View and Generate Schedule", url_path="schedule"))
navigation = st.navigation(pages)
render_authenticated_sidebar(auth_session)
viewer = active_resident_id(auth_session)
if viewer:
	notices = repo.read_sql("SELECT message, created_at FROM notifications WHERE resident_id=? ORDER BY id DESC LIMIT 30", (viewer,))
	with st.sidebar.expander("Notifications", expanded=not notices.empty):
		if notices.empty:
			st.caption("You’re up to date.")
		for notice in notices.itertuples():
			st.caption(notice.created_at)
			st.text(notice.message)
navigation.run()
