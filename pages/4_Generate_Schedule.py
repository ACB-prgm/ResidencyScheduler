from __future__ import annotations

from hashlib import sha256

import streamlit as st
from residency_scheduler import change_ui, history, repository as repo, review
from streamlit_calendar import calendar

from residency_scheduler.auth import active_resident_id, is_administrator, require_page_auth
from residency_scheduler.calendar import vacations
from residency_scheduler.calendar.google import (
	find_existing_period_events,
	has_calendar_scopes,
	list_calendars,
	preview_publication,
	publish_period_to_calendar,
	reconcile,
)
from residency_scheduler.calendar.ical import build_fullcalendar_events, build_ical_calendar
from residency_scheduler.cache import (
	clear_month_data_cache,
	get_cached_resident_options,
	get_cached_residents,
)
from residency_scheduler.repository import (
	delete_schedule_assignments,
	evaluate_assignment_preference_impacts,
	get_user_default_google_calendar_id,
	set_user_default_google_calendar_id,
	swap_assignment_residents,
	update_assignment_resident,
)
from residency_scheduler.solver import solve_period
from residency_scheduler.ui import flash_error, flash_success, flash_warning, render_page_header, render_user_guide

GOOGLE_CALENDARS_CACHE_KEY = "google_calendar_list_cache"
GOOGLE_EXISTING_EVENTS_CACHE_KEY = "google_existing_events_cache"


def _render_preference_impact_notice(impacts) -> bool:
	if impacts.empty:
		return False

	details = []
	for row in impacts.itertuples():
		action = "assigning" if row.action == "assign" else "removing"
		description = f" ({row.reason})" if str(row.reason or "").strip() else ""
		details.append(
			f"{row.resident_name}: {action} the {row.work_date} shift would violate "
			f"{str(row.request_type).replace('_', ' ')} [{str(row.priority).lower()}]{description}"
		)
	message = "Proposed preference impact:\n\n- " + "\n- ".join(details)
	has_hard_conflict = bool(impacts["priority"].astype(str).str.lower().eq("hard").any())
	if has_hard_conflict:
		st.error(message + "\n\nResolve the hard conflict before saving.")
	else:
		st.warning(message)
	return has_hard_conflict


def _google_user_key(auth_session: dict) -> str:
	return str(auth_session.get("google_sub") or auth_session.get("email") or "unknown")


def _cached_calendars(auth_session: dict):
	cache = st.session_state.get(GOOGLE_CALENDARS_CACHE_KEY) or {}
	user_key = _google_user_key(auth_session)
	if cache.get("user_key") == user_key:
		return list(cache.get("calendars") or [])
	calendars = list_calendars(auth_session)
	st.session_state[GOOGLE_CALENDARS_CACHE_KEY] = {
		"user_key": user_key,
		"calendars": calendars,
	}
	return calendars


def _cached_existing_event_ids(period_id: int, calendar_id: str, auth_session: dict) -> list[str]:
	cache = st.session_state.get(GOOGLE_EXISTING_EVENTS_CACHE_KEY) or {}
	cache_key = {
		"user_key": _google_user_key(auth_session),
		"period_id": int(period_id),
		"calendar_id": str(calendar_id),
	}
	if all(cache.get(key) == value for key, value in cache_key.items()):
		return list(cache.get("event_ids") or [])
	event_ids = find_existing_period_events(int(period_id), calendar_id, auth_session)
	st.session_state[GOOGLE_EXISTING_EVENTS_CACHE_KEY] = cache_key | {"event_ids": event_ids}
	return event_ids


def _clear_google_event_cache() -> None:
	st.session_state.pop(GOOGLE_EXISTING_EVENTS_CACHE_KEY, None)


def _clear_google_calendar_caches() -> None:
	st.session_state.pop(GOOGLE_CALENDARS_CACHE_KEY, None)
	_clear_google_event_cache()


auth_session = require_page_auth()
can_manage_schedule = is_administrator(auth_session)

@st.dialog("Run Scheduler?")
def confirm_run(period_id, month_label, max_time):
	st.write(f"Generate a new draft for **{month_label}**? A successful run replaces the working draft, including manual edits. Published changes require all affected residents' approval or an admin override.")
	if st.button("Cancel"):
		st.rerun()
	if st.button("Generate draft", type="primary"):
		with st.spinner("Generating schedule..."):
			result = solve_period(period_id, max_time_seconds=max_time)

		if result.assignments:
			st.session_state["restored_draft"] = period_id
			flash_success(f"Schedule generated. Solver status: {result.status}.")
		else:
			flash_error(f"Solver status: {result.status}.")

		for warning in result.warnings:
			flash_warning(warning)
		clear_month_data_cache()
		st.rerun()


loading = st.empty()
loading.info("Loading calendar…")
with st.spinner("Retrieving call assignments…", show_time=True):
	period_id = render_page_header("View and Generate Schedule", "Review call coverage and workload for the selected month.", month_location="generate")
	period = repo.get_period(period_id)
	month_label = f"{period['year']}-{period['month']:02d}"
	published = history.latest(period_id)
	unverified = history.latest(period_id, "unverified")
	exporting = history.latest(period_id, "publishing")
	draft = repo.get_assignments(period_id)
	public = history.materialize(period_id, published["payload"]) if published else None
	show_draft = not published
	if st.session_state.pop("restored_draft", None) == period_id:
		st.session_state[f"view_{period_id}"] = "Working draft"
	if published and can_manage_schedule and not draft.empty and history.pairs(public) != history.pairs(draft):
		show_draft = st.radio("Schedule version", ["Published", "Working draft"], horizontal=True, key=f"view_{period_id}") == "Working draft"
	assignments = draft if show_draft else public

if exporting:
	st.warning("Export pending. The app retries the reviewed schedule on the next visit.")
elif unverified:
	st.warning("History incomplete. An admin must check this saved month against Google Calendar.")
elif published:
	st.caption("Working draft · Changes require approval" if show_draft else f"Published · {published['created_at']}")
elif not draft.empty:
	st.caption("Draft · Awaiting first publication")

review.settings(period, can_manage_schedule)

if can_manage_schedule and not unverified and not exporting:
	if not repo.get_app_state("vacation_calendar"):
		st.info("HH Vacation is awaiting setup. Connect it under Calendar connections to include automatic exclusions.")
	max_time = st.slider("Solver max time, seconds", min_value=5, max_value=120, value=120, step=5,
		help="A longer search gives the scheduler more time to improve the result.")
	if st.button("Run Scheduler", type="primary"):
		confirm_run(period_id, month_label, max_time)
	with st.expander("Schedule history"):
		versions = repo.read_sql("SELECT * FROM schedule_versions WHERE period_id=? AND kind='draft' ORDER BY id DESC", (period_id,))
		if versions.empty:
			st.caption("The last three generated drafts will appear here.")
		else:
			options = {f"{v.created_at} · #{v.id}": v for v in versions.itertuples()}
			version = options[st.selectbox("Preview draft", options.keys())]
			st.dataframe(history.materialize(period_id, version.payload)[["work_date", "resident_name"]], hide_index=True)
			if st.button("Restore as working draft"):
				try:
					history.restore(period_id, version.id)
				except ValueError as exc:
					st.error(str(exc))
					st.stop()
				st.session_state["restored_draft"] = period_id
				clear_month_data_cache()
				st.rerun()

if can_manage_schedule and not published and not unverified and not exporting:
	with st.expander("Wipe current schedule"):
		if assignments.empty:
			st.info("No local assignments exist for the selected month.")
		else:
			month_label = f"{int(period['year'])}-{int(period['month']):02d}"
			st.warning(
				f"This permanently deletes {len(assignments)} local assignment(s) for {month_label}, including manual edits. "
				"It does not delete Google Calendar events, availability/preferences, scheduling rules, hard assign requests, "
				"or solver run history."
			)
			confirmation_key = f"confirm_local_schedule_wipe_{period_id}"
			confirmed = st.checkbox(
				"I understand that the selected month's local assignments will be permanently deleted.",
				key=confirmation_key,
			)
			if st.button("Delete local schedule", disabled=not confirmed):
				deleted_count = delete_schedule_assignments(int(period_id))
				st.session_state.pop(confirmation_key, None)
				clear_month_data_cache()
				flash_success(f"Deleted {deleted_count} local assignment(s) for {month_label}.")
				st.rerun()

if not assignments.empty:
	st.markdown("### Calendar")
	calendar(
		events=build_fullcalendar_events(assignments),
		options={
			"initialView": "dayGridMonth",
			"initialDate": f"{int(period['year'])}-{int(period['month']):02d}-01",
			"height": "auto",
			"editable": False,
			"selectable": False,
			"headerToolbar": {
				"left": "prev,next today",
				"center": "title",
				"right": "dayGridMonth,listMonth",
			},
		},
		key=f"assignment_calendar_{period_id}",
	)

	loading.empty()
	if published:
		change_ui.published_changes(period_id, published, public, draft if show_draft else None, auth_session)
	review.dashboard(period_id, assignments, month_label, can_manage_schedule)
	expanded_requests = repo.get_expanded_schedule_requests(period_id)
	assigned = history.pairs(assignments)
	misses = [row for row in expanded_requests.itertuples() if row.source == "derived"
		and (row.work_date, row.resident_id) not in assigned]
	for missed in misses:
		if can_manage_schedule or missed.resident_id == active_resident_id(auth_session):
			st.warning(f"{missed.resident_name} · Pre-vacation Thursday unavailable on {missed.work_date}.")
	if can_manage_schedule and show_draft and not unverified and not exporting:
		st.markdown("### Request review")
		review.corrections(period_id, assignments, expanded_requests)
		with st.expander("Edit Assignment"):
			residents = get_cached_residents(active_only=True)
			editable_assignments = assignments[assignments["is_locked"].astype(int) == 0]
			if residents.empty or editable_assignments.empty:
				st.info("No unlocked assignments are available for manual edits.")
			else:
				assignment_options = {
					f"{row.work_date} · {row.resident_name}": int(row.id)
					for row in editable_assignments.itertuples()
				}
				assignments_by_id = {int(row.id): row for row in editable_assignments.itertuples()}
				resident_options = get_cached_resident_options(active_only=True)
				mode = st.radio("Edit mode", ["Swap", "Reassign"], horizontal=True, index=0)
				make_locked = st.checkbox("Create hard assign request from this edit")
				lock_reason = st.text_input("Description", value="Manual review edit")

				if mode == "Reassign":
					assignment_label = st.selectbox("Assignment", list(assignment_options.keys()), key="reassign_assignment")
					assignment_id = assignment_options[assignment_label]
					current_resident_id = int(assignments_by_id[assignment_id].resident_id)
					filtered_resident_options = {
						label: resident_id
						for label, resident_id in resident_options.items()
						if int(resident_id) != current_resident_id
					}
					if not filtered_resident_options:
						st.warning("No alternate active resident is available for reassignment.")
					else:
						resident_label = st.selectbox("New resident", list(filtered_resident_options.keys()), key="reassign_resident")
						new_resident_id = filtered_resident_options[resident_label]
						current_assignment = assignments_by_id[assignment_id]
						impacts = evaluate_assignment_preference_impacts(
							expanded_requests,
							[
								{
									"resident_id": current_resident_id,
									"work_date": str(current_assignment.work_date),
									"action": "remove",
								},
								{
									"resident_id": new_resident_id,
									"work_date": str(current_assignment.work_date),
									"action": "assign",
								},
							],
						)
						has_hard_conflict = _render_preference_impact_notice(impacts)
						candidate = assignments.copy()
						candidate.loc[candidate.id == assignment_id, "resident_id"] = new_resident_id
						review.impact(period_id, assignments, candidate)
						if st.button("Save reassignment", type="primary", disabled=has_hard_conflict):
							try:
								update_assignment_resident(
									assignment_id,
									new_resident_id,
									make_locked=make_locked,
									lock_reason=lock_reason,
								)
							except ValueError as exc:
								st.error(str(exc))
							else:
								clear_month_data_cache()
								flash_success("Reassignment saved.")
								st.rerun()
				else:
					from_label = st.selectbox("From assignment", list(assignment_options.keys()), key="swap_from_assignment")
					from_assignment_id = assignment_options[from_label]
					from_resident_id = int(assignments_by_id[from_assignment_id].resident_id)
					to_options = {
						label: assignment_id
						for label, assignment_id in assignment_options.items()
						if assignment_id != from_assignment_id
						and int(assignments_by_id[assignment_id].resident_id) != from_resident_id
						and assignments_by_id[assignment_id].work_date != assignments_by_id[from_assignment_id].work_date
					}
					if not to_options:
						st.warning("No swap targets are available on another night with a different resident.")
					else:
						to_label = st.selectbox("To assignment", list(to_options.keys()), key="swap_to_assignment")
						to_assignment_id = to_options[to_label]
						from_assignment = assignments_by_id[from_assignment_id]
						to_assignment = assignments_by_id[to_assignment_id]
						impacts = evaluate_assignment_preference_impacts(
							expanded_requests,
							[
								{
									"resident_id": int(from_assignment.resident_id),
									"work_date": str(from_assignment.work_date),
									"action": "remove",
								},
								{
									"resident_id": int(to_assignment.resident_id),
									"work_date": str(to_assignment.work_date),
									"action": "remove",
								},
								{
									"resident_id": int(to_assignment.resident_id),
									"work_date": str(from_assignment.work_date),
									"action": "assign",
								},
								{
									"resident_id": int(from_assignment.resident_id),
									"work_date": str(to_assignment.work_date),
									"action": "assign",
								},
							],
						)
						has_hard_conflict = _render_preference_impact_notice(impacts)
						candidate = assignments.copy()
						candidate.loc[candidate.id == from_assignment_id, "resident_id"] = to_assignment.resident_id
						candidate.loc[candidate.id == to_assignment_id, "resident_id"] = from_assignment.resident_id
						review.impact(period_id, assignments, candidate)
						if st.button("Save swap", type="primary", disabled=has_hard_conflict):
							try:
								swap_assignment_residents(
									from_assignment_id,
									to_assignment_id,
									make_locked=make_locked,
									lock_reason=lock_reason,
								)
							except ValueError as exc:
								st.error(str(exc))
							else:
								clear_month_data_cache()
								flash_success("Swap saved.")
								st.rerun()

	with st.expander("ICS export"):
		calendar_name = f"{int(period['year'])}-{int(period['month']):02d}-call-schedule"
		st.download_button(
			"Download call schedule ICS",
			data=build_ical_calendar(assignments, calendar_name=calendar_name),
			file_name=f"{calendar_name}.ics",
			mime="text/calendar",
			type="primary",
		)
else:
	loading.empty()
	st.info("No assignments have been generated for this month yet.")

render_user_guide("View and Generate Schedule", """
**Run Scheduler** creates a working draft. Review workload and proposed corrections before publishing.
**Wipe current schedule** clears the working month before first publication. Recent drafts can be restored.
After publication, every affected resident must approve a change unless an admin authorizes an override. **ICS export** downloads a one-time copy.
""")
if can_manage_schedule:
	st.markdown("### Google Calendar publishing")
	if not has_calendar_scopes(auth_session):
		st.warning("Sign out and sign in again to grant Google Calendar access.")
	else:
		try:
			calendars = _cached_calendars(auth_session)
		except Exception as exc:
			st.error(f"Could not load Google calendars: {exc}")
			calendars = []

		with st.expander("Calendar connections"):
			st.caption("Connect once to refresh vacations and publish approved changes when any user opens the app. Access is encrypted and persists after sign-out.")
			for role, label in (("vacation", "HH Vacation · read only"), ("schedule", "Automatic publication")):
				st.markdown(f"**{label}**")
				current = repo.get_app_state(role + "_calendar")
				if current and repo.get_app_state(role + "_credential"):
					st.caption(f"Connected · {current}")
					if st.button("Disconnect", key="disconnect_" + role):
						repo.set_app_state(role + "_credential", None)
						st.rerun()
				options = {f"{item['summary']} · {item['id']}": item for item in calendars
					if (role == "vacation" and item["summary"].strip().casefold() == "hh vacation")
					or (role == "schedule" and item["summary"].strip().casefold() != "hh vacation" and item["accessRole"] in {"owner", "writer"})}
				if options:
					choice = st.selectbox("Source" if role == "vacation" else "Publication calendar", list(options))
					if st.button(f"Connect {role} calendar"):
						try:
							vacations.connect(role, options[choice], auth_session)
							st.session_state.pop("opened_by", None)
							st.rerun()
						except ValueError as exc:
							st.error(str(exc))
				else:
					st.info(f"Share the {role} calendar with the signed-in admin, then refresh.")
			unmatched = st.session_state.get("unmatched_vacations")
			if unmatched:
				st.warning(f"{len(unmatched)} vacation events need review before the next import.")
				item = unmatched[0]
				st.text(item["label"])
				names = {rid: name for name, rid in repo.get_resident_options().items()}
				names[0] = "Outside the eligible roster"
				resident = st.selectbox("Who is on vacation?", item["options"], index=None,
					format_func=names.get, key="resolve_" + item["key"])
				if st.button("Save match and refresh", disabled=resident is None):
					vacations.resolve(auth_session, item, resident)
					st.session_state.pop("opened_by", None)
					st.rerun()
			if st.button("Refresh connections and vacation dates"):
				_clear_google_calendar_caches()
				st.session_state.pop("opened_by", None)
				st.rerun()
		calendars = [item for item in calendars if item["accessRole"] in {"writer", "owner"}
			and item["summary"].strip().casefold() != "hh vacation"]
		if published:
			if published["calendar_id"] != repo.get_app_state("schedule_calendar") or not repo.get_app_state("schedule_credential"):
				st.warning("Reconnect the original published calendar for automatic updates.")
			else:
				st.caption("Published changes use the original schedule calendar after approval.")
		elif not calendars:
			st.info("No writable Google calendars were found for this account.")
		else:
			calendar_options = {
				f"{item['summary']} · {item['accessRole']}{' · primary' if item.get('primary') else ''}": item["id"]
				for item in calendars
			}
			user_default_calendar_id = str(get_user_default_google_calendar_id(auth_session.get("google_sub")) or "")
			selected_calendar_id = repo.get_app_state("schedule_calendar") or user_default_calendar_id or str(period.get("google_calendar_id") or "")
			selected_index = 0
			for index, calendar_id in enumerate(calendar_options.values()):
				if calendar_id == selected_calendar_id:
					selected_index = index
					break
			calendar_label = st.selectbox("Calendar", list(calendar_options.keys()), index=selected_index)
			calendar_id = calendar_options[calendar_label]
			if st.button("Refresh Google Calendar status"):
				_clear_google_calendar_caches()
				st.rerun()
			try:
				existing_event_ids = _cached_existing_event_ids(int(period_id), calendar_id, auth_session)
			except Exception as exc:
				st.error(f"Could not check existing Google Calendar events: {exc}")
				existing_event_ids = []
				can_publish = False
			else:
				can_publish = True

			if existing_event_ids and not unverified and not exporting:
				st.warning("Existing schedule events need review before first publication.")
				if not draft.empty and st.button("Verify this month against Calendar"):
					try:
						reconcile(period_id, calendar_id, auth_session)
						st.rerun()
					except Exception as exc:
						st.error(str(exc))
				can_publish = False
			if existing_event_ids:
				st.warning(
					f"Found {len(existing_event_ids)} existing Residency Scheduler events for this month in the selected calendar."
				)
				confirm_replace = exporting and st.checkbox(
					"Publish the current schedule and remove superseded events.",
					key=f"confirm_calendar_replacement_{period_id}_{calendar_id}",
				)
			else:
				st.info("No existing Residency Scheduler events were found for this month in the selected calendar.")
				confirm_replace = True

			if unverified and can_publish:
				if st.button("Reconcile saved schedule" if existing_event_ids else "Confirm this month was never published"):
					try:
						reconcile(period_id, calendar_id, auth_session, mark_draft=not existing_event_ids)
						st.rerun()
					except Exception as exc:
						st.error(str(exc))
			if existing_event_ids and not exporting:
				with st.expander("Review differences with the published calendar"):
					st.caption("Verify the complete Google Calendar month. Confirming saves that publication for fairness and keeps any local draft.")
					if st.checkbox("Preview Google assignments", key=f"review_{period_id}_{calendar_id}"):
						try:
							remote = preview_publication(period_id, calendar_id, auth_session)
							st.dataframe(remote[["work_date", "resident_name"]], hide_index=True)
							reviewed = history.encode(remote)
							if st.button("Confirm these published assignments", key="confirm_" + sha256(reviewed.encode()).hexdigest()):
								reconcile(period_id, calendar_id, auth_session, reviewed_calendar=reviewed)
								st.rerun()
						except Exception as exc:
							st.error(str(exc))
			connected = calendar_id == repo.get_app_state("schedule_calendar") and bool(repo.get_app_state("schedule_credential"))
			if not connected and not unverified:
				st.info("Connect this schedule calendar under Calendar connections to enable automatic publication after approvals.")
			if st.button(
				"Publish to Google Calendar",
				key=f"publish_{period_id}_{calendar_id}_{sha256(history.encode(assignments).encode()).hexdigest()}",
				type="primary",
				disabled=not connected or bool(unverified) or not can_publish or not bool(confirm_replace) or assignments.empty,
			):
				try:
					set_user_default_google_calendar_id(auth_session.get("google_sub"), calendar_id)
					result = publish_period_to_calendar(
						int(period_id), calendar_id, auth_session,
						confirm_replace=bool(existing_event_ids) and confirm_replace,
						reviewed=history.encode(assignments),
					)
				except Exception as exc:
					flash_error(f"Google Calendar publish failed: {exc}")
				else:
					flash_success(
						f"Google Calendar is up to date. Added {result.inserted_count} event(s) "
						f"and removed {result.deleted_count} superseded event(s)."
					)
				_clear_google_event_cache()
				st.rerun()

if can_manage_schedule:
	runs = repo.get_schedule_runs(period_id, limit=1)
	with st.expander("Developer details"):
		if runs.empty:
			st.info("No solver runs recorded for this month.")
		else:
			st.markdown("Latest solver run")
			st.dataframe(runs, width="stretch", hide_index=True)
