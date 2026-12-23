from __future__ import annotations

import calendar

import streamlit as st

from residency_scheduler.auth import is_administrator, require_page_auth
from residency_scheduler.cache import (
	clear_month_data_cache,
	get_cached_assignments,
	get_cached_period,
	get_cached_residents,
)
from residency_scheduler.history import latest
from residency_scheduler.repository import update_schedule_period_settings
from residency_scheduler.ui import flash_error, flash_success, render_page_header, render_user_guide

can_manage_schedule = is_administrator(require_page_auth())

period_id = render_page_header(
	"Residency Call Scheduler",
	"Choose a month to check call coverage or plan a schedule.",
	month_location="home",
)

with st.spinner("Loading month overview…"):
	period = get_cached_period(period_id)
	assignments = get_cached_assignments(period_id)
	active_residents = get_cached_residents(active_only=True)
	published = latest(period_id) is not None
	exporting = latest(period_id, "publishing") is not None
	needs_review = not published and not assignments.empty and latest(period_id, "unverified") is not None
nights_in_month = calendar.monthrange(int(period["year"]), int(period["month"]))[1]
total_assignments = nights_in_month * int(period["required_count"])

cols = st.columns(4)
cols[0].metric("Call dates", nights_in_month)
cols[1].metric("Residents per date", int(period["required_count"]))
cols[2].metric("Staffing target", total_assignments, help="Total call slots to fill this month.")
cols[3].metric("Active residents", len(active_residents))

if exporting:
	st.caption("First publication pending. Check Google Calendar status in View and Generate Schedule.")
elif published:
	st.caption("Published to Google Calendar. Open View and Generate Schedule to review the schedule and any proposed changes.")
elif needs_review:
	st.caption("Calendar publication needs verification. Open View and Generate Schedule to review this month.")
elif assignments.empty:
	st.caption("No working schedule yet. Open View and Generate Schedule to begin.")
else:
	st.caption(f"Draft with {len(assignments)} assignments. Open View and Generate Schedule to review it.")

if can_manage_schedule and not published and not needs_review and not exporting:
	with st.expander("Month settings"):
		with st.form("month_settings"):
			required_count = st.number_input(
				"Residents per call date",
				min_value=1,
				max_value=10,
				value=int(period["required_count"]),
				step=1,
				help="How many residents the scheduler must assign each day in this month.",
			)
			submitted = st.form_submit_button("Save month settings", type="primary")

	if submitted:
		try:
			update_schedule_period_settings(int(period_id), int(required_count), period.get("google_calendar_id"))
		except ValueError as exc:
			flash_error(str(exc))
		else:
			clear_month_data_cache()
			flash_success("Month settings saved.")
		st.rerun()

render_user_guide(
	"Home",
	"""
	- **Residents** shows the roster and identifies administrators.
	- **Availability & Preferences** is where you enter dates, recurring weekdays, and monthly rules such as City of Hope.
	- **View and Generate Schedule** shows the calendar, how call is distributed across the academic year, and ways to review or propose changes.

	Administrators can set monthly staffing above. After Google Calendar publication, every affected resident must approve a proposed change before it goes live.
	""",
)
