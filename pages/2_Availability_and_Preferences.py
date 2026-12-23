from __future__ import annotations

from calendar import monthrange
from datetime import date, timedelta

import pandas as pd
import streamlit as st

from residency_scheduler import repository as repo
from residency_scheduler.auth import active_resident_id, is_administrator, require_page_auth
from residency_scheduler.cache import (
	clear_month_data_cache,
	clear_schedule_request_cache,
	get_cached_hard_schedule_requests_for_conflict_check,
	get_cached_period,
	get_cached_recurring_preferences_for_editor,
	get_cached_residents,
	get_cached_schedule_requests_for_editor,
)
from residency_scheduler.repository import (
	WEEKDAYS,
	WEEKDAY_NAMES,
	create_recurring_preference,
	create_schedule_request,
	default_priority_for_request_type,
	delete_recurring_preference,
	delete_schedule_request,
	find_hard_schedule_request_conflicts,
	update_recurring_preference,
	update_schedule_request,
)
from residency_scheduler.ui import (
	flash_success,
	render_page_header,
	render_user_guide,
)

REQUEST_TYPE_OPTIONS = ["prefer_off", "prefer_work"]
PRIORITY_LABELS = {"soft": "Preferred", "hard": "Required"}
PRIORITY_HELP = "Required entries must be met. Preferred entries may be missed to cover call or balance workloads."
LABEL_HELP = "Optional context, such as Vacation or Conference. Labels do not affect scheduling."
SPACING_OPTIONS = {
	"default": "No preference",
	"spread": "Spread my shifts out",
	"dates": "Honor my requested dates",
	"group": "Group my shifts together",
}
RULE_TYPES = {
	"city_of_hope": (
		"City of Hope rotation",
		"One Friday and the immediately following Saturday in this month. Off call on every other date.",
	),
	"away_rotation": (
		"Away rotation",
		"Off call this month unless another required entry explicitly calls for a shift.",
	),
	"weekday_pair_count": (
		"Other consecutive shift pairs",
		"Choose how many times to work two consecutive weekdays in this month.",
	),
	"weekday_count": (
		"Number of shifts on one weekday",
		"Choose how many shifts to work on a particular weekday in this month.",
	),
}

auth_session = require_page_auth()
can_manage_schedule = is_administrator(auth_session)
viewer_id = active_resident_id(auth_session)
owner_id = None if can_manage_schedule else viewer_id
if not can_manage_schedule and owner_id is None:
	st.stop()


def _display_type(value: str) -> str:
	names = {"prefer_off": "Off call", "prefer_work": "On call", "assign": "On call (assignment)"}
	return names.get(value, str(value).replace("_", " ").title())


def _display_date(value: date) -> str:
	return f"{value.strftime('%B')} {value.day}, {value.year}"


def _display_date_range(start_date: date, end_date: date) -> str:
	if start_date == end_date:
		return _display_date(start_date)
	return f"{_display_date(start_date)} through {_display_date(end_date)}"


def _hard_conflict_warning(candidate_type: str, conflicts: list[dict]) -> str:
	lines = ["**Conflicting required requests**"]
	for conflict in conflicts:
		lines.append(
			f"- **{conflict['resident_name']}** has a conflicting "
			f"{_display_type(conflict['request_type']).lower()} entry on "
			f"**{_display_date_range(conflict['overlap_start'], conflict['overlap_end'])}**."
		)
	lines.append(f"Resolve the conflict before saving this required {_display_type(candidate_type).lower()} entry.")
	return "\n\n".join(lines)


def _optional_text(value) -> str:
	return str(value) if pd.notna(value) else ""


def _correction_fields(priority: str, key: str) -> dict:
	if not can_manage_schedule:
		return {}
	explanation = ""
	if priority == "hard":
		explanation = st.text_input(
			"Explanation for this correction",
			key=f"{key}_explanation",
			help="The affected resident will receive this explanation.",
		)
	return {"actor_email": auth_session["email"], "explanation": explanation}


def _delete_action(key: str, priority: str) -> tuple[bool, dict]:
	if can_manage_schedule and priority == "hard":
		with st.popover("Delete"):
			fields = _correction_fields(priority, key)
			return st.button("Confirm delete", key=key), fields
	return st.button("Delete", key=key), _correction_fields(priority, key)


def _filter_rows(frame: pd.DataFrame, resident: str, search: str, fields: list[str]) -> pd.DataFrame:
	filtered = frame.copy()
	if resident != "All residents":
		filtered = filtered[filtered["resident"].astype(str) == resident]
	query = search.strip().casefold()
	if query and not filtered.empty:
		search_text = filtered[fields].fillna("").astype(str).agg(" ".join, axis=1).str.casefold()
		filtered = filtered[search_text.str.contains(query, regex=False)]
	return filtered


def _resident_options(residents: pd.DataFrame, active_only: bool) -> dict[str, int]:
	options: dict[str, int] = {}
	for row in residents.sort_values("name").itertuples():
		if active_only and not bool(row.active):
			continue
		label = str(row.name) if bool(row.active) else f"{row.name} (inactive)"
		options[label] = int(row.id)
	return options


def _resident_label_for_id(options: dict[str, int], resident_id: int) -> str:
	for label, option_id in options.items():
		if int(option_id) == int(resident_id):
			return label
	raise ValueError(f"Resident #{resident_id} is not available.")


period_id = render_page_header(
	"Availability & Preferences",
	"Request time on or off call, set rotation rules, and choose how to space your shifts.",
	month_location="requests",
)
render_user_guide(
	"Availability & Preferences",
	"""
	- **Dates & weekdays:** request one date, a range, or a recurring weekday. Start and end dates are inclusive and refer to the date each shift starts. For an overnight shift beginning August 14, enter **August 14 through August 14**. A range of **August 14 through August 16** includes three shift starts.
	- **Monthly rules:** set an away rotation, City of Hope rotation, or a specific number of shifts or consecutive pairs for the selected month.
	- **Required** requests must be met. **Preferred** requests are considered alongside coverage and fairness. Labels and descriptions are for reference.
	- **Vacation Thursday:** use the checkbox on a dated off-call request to ask for the Thursday before vacation. The HH Vacation calendar adds its own requests automatically.
	""",
)

all_residents = get_cached_residents(active_only=False)
active_ids = set(all_residents.loc[all_residents["active"].astype(bool), "id"])
if owner_id is not None:
	all_residents = all_residents[all_residents["id"] == owner_id]
active_residents = all_residents[all_residents["active"].astype(bool)].copy() if not all_residents.empty else all_residents
if active_residents.empty:
	st.warning("Add active residents before entering availability and preferences.")
	st.stop()

active_resident_options = _resident_options(all_residents, active_only=True)
all_resident_options = _resident_options(all_residents, active_only=False)
period = get_cached_period(period_id)
default_date = date(int(period["year"]), int(period["month"]), 1)
dated = get_cached_schedule_requests_for_editor(period_id)
hard_request_snapshot = get_cached_hard_schedule_requests_for_conflict_check()
hard_call_requests = hard_request_snapshot.loc[
	hard_request_snapshot["request_type"].isin(repo.HARD_WORK_REQUEST_TYPES)
	& hard_request_snapshot["resident_id"].isin(active_ids)
]
recurring = get_cached_recurring_preferences_for_editor()
if owner_id is not None:
	dated = dated[dated["resident_id"] == owner_id]
	recurring = recurring[recurring["resident_id"] == owner_id]
	hard_request_snapshot = hard_request_snapshot[hard_request_snapshot["resident_id"] == owner_id]

def can_edit_dated(row) -> bool:
	return can_manage_schedule or row["request_type"] != "assign"


def _warn_about_required_coverage(start: date, end: date, resident_id: int, edit_id: int | None) -> None:
	month_end = default_date.replace(day=monthrange(default_date.year, default_date.month)[1])
	day = max(default_date, start)
	saved_calls = hard_call_requests.loc[hard_call_requests["id"] != edit_id]
	while day <= min(end, month_end):
		overlaps = saved_calls.loc[(saved_calls["start_date"] <= day) & (saved_calls["end_date"] >= day)]
		if len(set(overlaps["resident_id"]) | {resident_id}) > int(period["required_count"]):
			message = (
				f"Required on-call requests exceed the available shifts on {_display_date(day)}. "
				"An administrator can review the requests before generating the schedule."
			)
			if can_manage_schedule:
				other_names = sorted(set(overlaps.loc[overlaps["resident_id"] != resident_id, "resident_name"]))
				message += " Other required requests: " + ", ".join(other_names) + "."
			st.warning(message)
			return
		day += timedelta(days=1)


def _render_spacing() -> None:
	if viewer_id is None:
		return
	key = f"resident_spacing_{viewer_id}"
	persisted = repo.get_spacing_priority(viewer_id)
	st.session_state.setdefault(key, persisted)
	choice = st.selectbox(
		"My scheduling priority",
		list(SPACING_OPTIONS),
		key=key,
		format_func=SPACING_OPTIONS.__getitem__,
		help="Applies after mandatory rules, vacation Thursday priority and annual fairness.",
	)
	if st.button("Save scheduling priority", disabled=choice == persisted):
		try:
			repo.set_spacing_priority(viewer_id, choice, owner_id=viewer_id)
		except ValueError as exc:
			st.error(str(exc))
		else:
			flash_success("Scheduling priority saved.")
			st.rerun()


_render_spacing()
dates_tab, monthly_tab = st.tabs(["Dates & weekdays", "Monthly rules"])
with dates_tab:
	dated_tab, recurring_tab = st.tabs(["Dated", "Recurring"])

with dated_tab:
	form_col, list_col = st.columns([1, 1], gap="large")
	edit_key = f"dated_preference_edit_{period_id}"
	pending_key = f"dated_preference_pending_{period_id}"
	type_key = f"dated_type_{period_id}"
	resident_key = f"dated_resident_{period_id}"
	start_key = f"dated_start_{period_id}"
	end_key = f"dated_end_{period_id}"
	priority_key = f"dated_priority_{period_id}"
	description_key = f"dated_description_{period_id}"
	label_key = f"dated_label_{period_id}"
	thursday_key = f"dated_thursday_{period_id}"

	pending = st.session_state.pop(pending_key, None)
	if pending is not None:
		if pending["id"] is None:
			st.session_state.pop(edit_key, None)
		else:
			st.session_state[edit_key] = int(pending["id"])
		st.session_state[type_key] = pending["request_type"]
		st.session_state[resident_key] = pending["resident"]
		st.session_state[start_key] = pending["start_date"]
		st.session_state[end_key] = pending["end_date"]
		st.session_state[priority_key] = pending["priority"]
		st.session_state[description_key] = pending["reason"]

		st.session_state[label_key] = pending["label"]
		st.session_state[thursday_key] = pending["request_thursday"]

	st.session_state.setdefault(label_key, "")
	st.session_state.setdefault(thursday_key, False)
	st.session_state.setdefault(type_key, REQUEST_TYPE_OPTIONS[0])
	st.session_state.setdefault(resident_key, next(iter(active_resident_options)))
	st.session_state.setdefault(start_key, default_date)
	st.session_state.setdefault(end_key, default_date)
	st.session_state.setdefault(priority_key, default_priority_for_request_type(st.session_state[type_key]))
	st.session_state.setdefault(description_key, "")
	if st.session_state[end_key] < st.session_state[start_key]:
		st.session_state[end_key] = st.session_state[start_key]

	edit_id = st.session_state.get(edit_key)
	is_editing = edit_id is not None and not dated.empty and int(edit_id) in {int(row["id"]) for _, row in dated.iterrows() if can_edit_dated(row)}
	if edit_id is not None and not is_editing:
		st.session_state.pop(edit_key, None)
		edit_id = None

	def queue_dated_reset() -> None:
		st.session_state[pending_key] = {
			"id": None,
			"request_type": REQUEST_TYPE_OPTIONS[0],
			"resident": next(iter(active_resident_options)),
			"start_date": default_date,
			"end_date": default_date,
			"priority": default_priority_for_request_type(REQUEST_TYPE_OPTIONS[0]),
			"reason": "",
			"label": "",
			"request_thursday": False,
		}

	def load_dated(row: pd.Series) -> None:
		st.session_state[pending_key] = {
			"id": int(row["id"]),
			"request_type": str(row["request_type"]),
			"resident": _resident_label_for_id(all_resident_options, int(row["resident_id"])),
			"start_date": row["start_date"],
			"end_date": row["end_date"],
			"priority": str(row["priority"]),
			"reason": _optional_text(row["reason"]),
			"label": _optional_text(row.get("label")),
			"request_thursday": bool(row.get("request_thursday", row["request_type"] == "vacation")),
		}

	def sync_dated_priority() -> None:
		if st.session_state.get(edit_key) is None:
			st.session_state[priority_key] = default_priority_for_request_type(st.session_state[type_key])

	def sync_dated_end() -> None:
		if st.session_state[end_key] < st.session_state[start_key]:
			st.session_state[end_key] = st.session_state[start_key]

	def render_dated_form() -> None:
		current_edit_id = st.session_state.get(edit_key)
		current_is_editing = (
			current_edit_id is not None
			and not dated.empty
			and int(current_edit_id) in {int(row["id"]) for _, row in dated.iterrows() if can_edit_dated(row)}
		)
		current_resident_options = all_resident_options if current_is_editing else active_resident_options
		st.subheader("Edit dated request" if current_is_editing else "Request a date or range")
		existing = dated.loc[dated["id"] == current_edit_id].iloc[0] if current_is_editing else None
		types = REQUEST_TYPE_OPTIONS.copy()
		if existing is not None and existing["request_type"] not in types:
			types.append(existing["request_type"])
		request_type = st.selectbox(
			"Availability type", types, key=type_key, format_func=_display_type, on_change=sync_dated_priority,
		)
		resident_label = st.selectbox("Resident", list(current_resident_options), key=resident_key)
		start_date = st.date_input("Start date", key=start_key, on_change=sync_dated_end)
		end_date = st.date_input("End date", min_value=start_date, key=end_key)
		priority = st.selectbox(
			"Priority", list(PRIORITY_LABELS), key=priority_key, format_func=PRIORITY_LABELS.__getitem__, help=PRIORITY_HELP,
		)
		label = st.text_input("Label", key=label_key, help=LABEL_HELP)
		description = st.text_input("Description", key=description_key)
		request_thursday = False
		if request_type not in {"prefer_work", "assign"}:
			request_thursday = st.checkbox(
				"Request Thursday before vacation",
				key=thursday_key,
				help="Ask to work the Thursday before this range to get post-call Friday off.",
			)
		correction = _correction_fields(existing["priority"], f"dated_edit_{current_edit_id}") if current_is_editing else {}
		conflicts = find_hard_schedule_request_conflicts(
			hard_request_snapshot,
			current_resident_options[resident_label],
			start_date,
			end_date,
			request_type,
			priority,
			exclude_request_id=int(current_edit_id) if current_is_editing else None,
		)
		if conflicts:
			st.warning(_hard_conflict_warning(request_type, conflicts))
		elif priority == "hard" and request_type in repo.HARD_WORK_REQUEST_TYPES:
			_warn_about_required_coverage(start_date, end_date, current_resident_options[resident_label], current_edit_id)
		buttons = st.columns([1, 1]) if current_is_editing else [st.container()]
		save = buttons[0].button(
			"Save changes" if current_is_editing else "Add availability or preference",
			type="primary",
			width="stretch",
			disabled=bool(conflicts),
		)
		cancel = current_is_editing and buttons[1].button("Cancel", width="stretch")
		if cancel:
			queue_dated_reset()
			st.rerun(scope="app")
		if not save:
			return
		try:
			if current_is_editing:
				update_schedule_request(
					int(current_edit_id),
					current_resident_options[resident_label],
					start_date,
					end_date,
					request_type,
					priority,
					description,
					owner_id=owner_id,
					label=label,
					request_thursday=request_thursday,
					**correction,
				)
			else:
				create_schedule_request(
					current_resident_options[resident_label],
					start_date,
					end_date,
					request_type,
					priority,
					description,
					owner_id=owner_id,
					label=label,
					request_thursday=request_thursday,
				)
		except ValueError as exc:
			if str(exc).startswith("Conflicting hard requests"):
				clear_schedule_request_cache()
			st.error(str(exc))
		else:
			queue_dated_reset()
			clear_schedule_request_cache()
			flash_success("Dated availability or preference saved.")
			st.rerun(scope="app")

	with form_col:
		render_dated_form()

	with list_col:
		st.subheader("Current Dated Availability")
		filter_col, search_col = st.columns([1, 1])
		resident_filter = filter_col.selectbox(
			"Filter resident",
			["All residents"] + sorted(dated["resident"].astype(str).unique().tolist()) if not dated.empty else ["All residents"],
			key=f"dated_filter_{period_id}",
		)
		search = search_col.text_input("Search", key=f"dated_search_{period_id}", placeholder="Type, label, description…")
		shown = dated.copy()
		if not shown.empty:
			shown["label"] = shown.get("label", "")
			shown["status"] = shown["resident_active"].map({1: "active", 0: "inactive", True: "active", False: "inactive"})
			shown = _filter_rows(shown, resident_filter, search, ["resident", "request_type", "priority", "status", "reason", "label"])
			shown = shown.sort_values(["start_date", "resident", "request_type", "id"])
		if shown.empty:
			st.info("No dated availability or preferences match this view.")
		else:
			for _, row in shown.iterrows():
				with st.container(border=True):
					inactive = " · Inactive" if not bool(row["resident_active"]) else ""
					st.markdown(f"**{row['resident']}**{inactive}")
					st.write(_display_type(row["request_type"]))
					date_label = row["start_date"] if row["start_date"] == row["end_date"] else f"{row['start_date']} to {row['end_date']}"
					st.caption(f"Dates: {date_label}")
					st.caption(PRIORITY_LABELS[row["priority"]])
					if row["label"]:
						st.caption(f"Label · {row['label']}")
					if row.get("request_thursday", row["request_type"] == "vacation"):
						st.caption("Pre-vacation Thursday requested")
					if row["reason"]:
						st.caption(f"Description: {row['reason']}")
					with st.container(horizontal=True, gap="small"):
						if not can_edit_dated(row):
							continue
						if st.button("Edit", key=f"edit_dated_{int(row['id'])}"):
							load_dated(row)
							st.rerun()
						delete, correction = _delete_action(f"delete_dated_{int(row['id'])}", row["priority"])
						if delete:
							try:
								delete_schedule_request(int(row["id"]), owner_id=owner_id, **correction)
							except ValueError as exc:
								st.error(str(exc))
								continue
							if st.session_state.get(edit_key) == int(row["id"]):
								queue_dated_reset()
							clear_schedule_request_cache()
							flash_success("Dated availability or preference deleted.")
							st.rerun()

with recurring_tab:
	form_col, list_col = st.columns([1, 1], gap="large")
	edit_key = "recurring_preference_edit"
	pending_key = "recurring_preference_pending"
	type_key = "recurring_type"
	resident_key = "recurring_resident"
	weekday_key = "recurring_weekday"
	start_key = "recurring_start"
	duration_key = "recurring_duration"
	end_key = "recurring_end"
	description_key = "recurring_description"
	priority_key = "recurring_priority"
	label_key = "recurring_label"

	pending = st.session_state.pop(pending_key, None)
	if pending is not None:
		if pending["id"] is None:
			st.session_state.pop(edit_key, None)
		else:
			st.session_state[edit_key] = int(pending["id"])
		st.session_state[type_key] = pending["request_type"]
		st.session_state[resident_key] = pending["resident"]
		st.session_state[weekday_key] = pending["weekday"]
		st.session_state[start_key] = pending["start_date"]
		st.session_state[duration_key] = pending["duration"]
		st.session_state[end_key] = pending["end_date"]
		st.session_state[description_key] = pending["reason"]

		st.session_state[priority_key] = pending["priority"]
		st.session_state[label_key] = pending["label"]

	st.session_state.setdefault(priority_key, "soft")
	st.session_state.setdefault(label_key, "")
	st.session_state.setdefault(type_key, REQUEST_TYPE_OPTIONS[0])
	st.session_state.setdefault(resident_key, next(iter(active_resident_options)))
	st.session_state.setdefault(weekday_key, "Monday")
	st.session_state.setdefault(start_key, default_date)
	st.session_state.setdefault(duration_key, "Indefinite")
	st.session_state.setdefault(end_key, default_date)
	st.session_state.setdefault(description_key, "")
	if st.session_state[end_key] < st.session_state[start_key]:
		st.session_state[end_key] = st.session_state[start_key]

	edit_id = st.session_state.get(edit_key)
	is_editing = edit_id is not None and not recurring.empty and int(edit_id) in set(recurring["id"].astype(int))
	if edit_id is not None and not is_editing:
		st.session_state.pop(edit_key, None)
		edit_id = None

	def queue_recurring_reset() -> None:
		st.session_state[pending_key] = {
			"id": None,
			"request_type": REQUEST_TYPE_OPTIONS[0],
			"resident": next(iter(active_resident_options)),
			"weekday": "Monday",
			"start_date": default_date,
			"duration": "Indefinite",
			"end_date": default_date,
			"reason": "",
			"priority": "soft",
			"label": "",
		}

	def load_recurring(row: pd.Series) -> None:
		end_date = row["effective_end_date"]
		bounded = pd.notna(end_date)
		st.session_state[pending_key] = {
			"id": int(row["id"]),
			"request_type": str(row["request_type"]),
			"resident": _resident_label_for_id(all_resident_options, int(row["resident_id"])),
			"weekday": WEEKDAY_NAMES[int(row["weekday"])],
			"start_date": row["effective_start_date"],
			"duration": "Ends on date" if bounded else "Indefinite",
			"end_date": end_date if bounded else row["effective_start_date"],
			"reason": _optional_text(row["reason"]),
			"priority": row["priority"],
			"label": _optional_text(row.get("label")),
		}

	def sync_recurring_end() -> None:
		if st.session_state[end_key] < st.session_state[start_key]:
			st.session_state[end_key] = st.session_state[start_key]

	def render_recurring_form() -> None:
		current_edit_id = st.session_state.get(edit_key)
		current_is_editing = (
			current_edit_id is not None
			and not recurring.empty
			and int(current_edit_id) in set(recurring["id"].astype(int))
		)
		current_resident_options = all_resident_options if current_is_editing else active_resident_options
		st.subheader("Edit Recurring Preference" if current_is_editing else "+ Add Recurring Preference")
		request_type = st.selectbox("Preference type", REQUEST_TYPE_OPTIONS, key=type_key, format_func=_display_type)
		resident_label = st.selectbox("Resident", list(current_resident_options), key=resident_key)
		weekday_label = st.selectbox("Weekday", list(WEEKDAYS), key=weekday_key)
		start_date = st.date_input("Start date", key=start_key, on_change=sync_recurring_end)
		duration = st.segmented_control("Duration", ["Indefinite", "Ends on date"], key=duration_key)
		end_date = None
		if duration == "Ends on date":
			end_date = st.date_input("End date", min_value=start_date, key=end_key)
		priority = st.selectbox(
			"Priority", list(PRIORITY_LABELS), key=priority_key, format_func=PRIORITY_LABELS.__getitem__, help=PRIORITY_HELP,
		)
		label = st.text_input("Label", key=label_key, help=LABEL_HELP)
		description = st.text_input("Description", key=description_key)
		existing = recurring.loc[recurring["id"] == current_edit_id].iloc[0] if current_is_editing else None
		correction = _correction_fields(existing["priority"], f"recurring_edit_{current_edit_id}") if current_is_editing else {}
		buttons = st.columns([1, 1]) if current_is_editing else [st.container()]
		save = buttons[0].button(
			"Save changes" if current_is_editing else "Add recurring preference",
			type="primary",
			width="stretch",
		)
		cancel = current_is_editing and buttons[1].button("Cancel", width="stretch")
		if cancel:
			queue_recurring_reset()
			st.rerun(scope="app")
		if not save:
			return
		try:
			if current_is_editing:
				update_recurring_preference(
					int(current_edit_id),
					current_resident_options[resident_label],
					request_type,
					WEEKDAYS[weekday_label],
					start_date,
					end_date,
					description,
					owner_id=owner_id,
					priority=priority,
					label=label,
					**correction,
				)
			else:
				create_recurring_preference(
					current_resident_options[resident_label],
					request_type,
					WEEKDAYS[weekday_label],
					start_date,
					end_date,
					description,
					owner_id=owner_id,
					priority=priority,
					label=label,
				)
		except ValueError as exc:
			st.error(str(exc))
		else:
			queue_recurring_reset()
			clear_schedule_request_cache()
			flash_success("Recurring preference saved.")
			st.rerun(scope="app")

	with form_col:
		render_recurring_form()

	with list_col:
		st.subheader("Current Recurring Preferences")
		filter_col, search_col = st.columns([1, 1])
		resident_filter = filter_col.selectbox(
			"Filter resident",
			["All residents"] + sorted(recurring["resident"].astype(str).unique().tolist()) if not recurring.empty else ["All residents"],
			key="recurring_filter",
		)
		search = search_col.text_input("Search", key="recurring_search", placeholder="Weekday, label, description…")
		shown = recurring.copy()
		if not shown.empty:
			shown["label"] = shown.get("label", "")
			shown["weekday_name"] = shown["weekday"].map(WEEKDAY_NAMES)
			shown["status"] = shown["resident_active"].map({1: "active", 0: "inactive", True: "active", False: "inactive"})
			shown = _filter_rows(
				shown,
				resident_filter,
				search,
				["resident", "request_type", "weekday_name", "priority", "status", "reason", "label"],
			)
			shown = shown.sort_values(["effective_start_date", "resident", "weekday", "request_type", "id"])
		if shown.empty:
			st.info("No recurring preferences match this view.")
		else:
			for _, row in shown.iterrows():
				with st.container(border=True):
					inactive = " · Inactive" if not bool(row["resident_active"]) else ""
					st.markdown(f"**{row['resident']}**{inactive}")
					st.write(_display_type(row["request_type"]))
					end_label = row["effective_end_date"] if pd.notna(row["effective_end_date"]) else "Indefinite"
					st.caption(f"Every {WEEKDAY_NAMES[int(row['weekday'])]} · {row['effective_start_date']} to {end_label}")
					st.caption(PRIORITY_LABELS[row["priority"]])
					if row["label"]:
						st.caption(f"Label · {row['label']}")
					if row["reason"]:
						st.caption(f"Description: {row['reason']}")
					with st.container(horizontal=True, gap="small"):
						if st.button("Edit", key=f"edit_recurring_{int(row['id'])}"):
							load_recurring(row)
							st.rerun()
						delete, correction = _delete_action(f"delete_recurring_{int(row['id'])}", row["priority"])
						if delete:
							try:
								delete_recurring_preference(int(row["id"]), owner_id=owner_id, **correction)
							except ValueError as exc:
								st.error(str(exc))
								continue
							if st.session_state.get(edit_key) == int(row["id"]):
								queue_recurring_reset()
							clear_schedule_request_cache()
							flash_success("Recurring preference deleted.")
							st.rerun()


def _rule_summary(row) -> str:
	if row.rule_type == "weekday_count":
		return f"{row.target_count:g} shifts on {WEEKDAY_NAMES[row.weekday]}"
	if row.rule_type == "weekday_pair_count":
		return f"{row.target_count:g} {WEEKDAY_NAMES[row.weekday]}–{WEEKDAY_NAMES[row.paired_weekday]} pairs"
	return RULE_TYPES[row.rule_type][0]


def _render_monthly_rules() -> None:
	rules = repo.get_schedule_rules(period_id)
	if owner_id is not None:
		rules = rules[rules["resident_id"] == owner_id]
	form_col, list_col = st.columns([1, 1], gap="large")
	prefix = f"monthly_{period_id}_"

	def initialize(row=None) -> None:
		values = {
			"edit_id": int(row.id) if row else None,
			"resident": _resident_label_for_id(all_resident_options, int(row.resident_id)) if row else next(iter(active_resident_options)),
			"type": row.rule_type if row else "city_of_hope",
			"weekday": WEEKDAY_NAMES.get(row.weekday, "Friday") if row else "Friday",
			"paired_weekday": WEEKDAY_NAMES.get(row.paired_weekday, "Saturday") if row else "Saturday",
			"count": int(row.target_count) if row and pd.notna(row.target_count) else 1,
			"priority": row.priority if row else "hard",
			"label": _optional_text(getattr(row, "label", "")),
			"description": _optional_text(row.reason) if row else "",
		}
		for name, value in values.items():
			st.session_state[prefix + name] = value

	edit_id = st.session_state.get(prefix + "edit_id")
	editing = next((row for row in rules.itertuples() if row.id == edit_id), None)
	if st.session_state.pop(prefix + "reset", False) or prefix + "type" not in st.session_state or (edit_id is not None and editing is None):
		initialize()
		edit_id = editing = None

	with form_col:
		st.subheader("Edit monthly rule" if editing else "Add a monthly rule")
		rule_type = st.selectbox(
			"Rule type", list(RULE_TYPES), key=prefix + "type",
			format_func=lambda value: RULE_TYPES[value][0],
		)
		st.caption(RULE_TYPES[rule_type][1])
		options = all_resident_options if editing else active_resident_options
		resident = st.selectbox("Resident", list(options), key=prefix + "resident")
		weekday = paired_weekday = target_count = None
		if rule_type in {"weekday_count", "weekday_pair_count"}:
			weekday = WEEKDAYS[st.selectbox("Weekday", list(WEEKDAYS), key=prefix + "weekday")]
			if rule_type == "weekday_pair_count":
				paired_weekday = WEEKDAYS[st.selectbox("Following weekday", list(WEEKDAYS), key=prefix + "paired_weekday")]
			target_count = st.number_input("Number of pairs" if paired_weekday is not None else "Number of shifts",
				min_value=0, step=1, key=prefix + "count")
		priority = st.selectbox(
			"Priority", list(PRIORITY_LABELS), key=prefix + "priority",
			format_func=PRIORITY_LABELS.__getitem__, help=PRIORITY_HELP,
		)
		label = st.text_input("Label", key=prefix + "label", help=LABEL_HELP)
		reason = st.text_input("Description", key=prefix + "description")
		correction = _correction_fields(editing.priority, f"monthly_edit_{edit_id}") if editing else {}
		with st.container(horizontal=True, gap="small"):
			save = st.button("Save changes" if editing else "Add monthly rule", key=prefix + "save", type="primary")
			if editing:
				st.button("Cancel", key=prefix + "cancel", on_click=initialize)
		if save:
			values = dict(
				period_id=period_id, resident_id=options[resident], rule_type=rule_type, weekday=weekday,
				paired_weekday=paired_weekday, target_count=target_count, priority=priority,
				reason=reason, label=label, owner_id=owner_id,
			)
			try:
				if editing:
					repo.update_schedule_rule(rule_id=edit_id, **values, **correction)
				else:
					repo.create_schedule_rule(**values)
			except ValueError as exc:
				st.error(str(exc))
			else:
				st.session_state[prefix + "reset"] = True
				clear_month_data_cache()
				flash_success("Monthly rule saved.")
				st.rerun()

	with list_col:
		st.subheader("Saved monthly rules")
		if rules.empty:
			st.info("No monthly rules for this month.")
		for row in rules.itertuples():
			with st.container(border=True):
				st.markdown(f"**{row.resident_name}**")
				st.write(_rule_summary(row))
				st.caption(PRIORITY_LABELS[row.priority])
				label = _optional_text(getattr(row, "label", ""))
				if label:
					st.caption(f"Label · {label}")
				if row.reason:
					st.caption(f"Description: {row.reason}")
				with st.container(horizontal=True, gap="small"):
					st.button("Edit", key=f"edit_rule_{row.id}", on_click=initialize, args=(row,))
					delete, correction = _delete_action(f"delete_rule_{row.id}", row.priority)
					if delete:
						try:
							repo.delete_schedule_rule(row.id, period_id, owner_id=owner_id, **correction)
						except ValueError as exc:
							st.error(str(exc))
						else:
							if edit_id == row.id:
								st.session_state[prefix + "reset"] = True
							clear_month_data_cache()
							flash_success("Monthly rule deleted.")
							st.rerun()


with monthly_tab:
	_render_monthly_rules()

with dates_tab:
	st.subheader("Automatic requests from HH Vacation")
	last_sync = repo.get_app_state("vacation_sync")
	st.caption(f"Last successful import · {last_sync[:16]} UTC" if last_sync else "Awaiting first calendar import.")
	year_month = f"{default_date:%Y-%m}"
	imported = repo.imported_requests(year_month)
	if not imported.empty and owner_id is not None:
		imported = imported[imported["resident_id"] == owner_id]
	if imported.empty:
		st.info("No imported vacation requests for this month.")
	else:
		st.caption("Imported dates are required time off. Pre-vacation Thursdays are requested automatically.")
		table = imported.rename(columns={
			"resident_name": "Resident", "start_date": "Vacation starts", "end_date": "Vacation ends",
			"thursday": "Pre-vacation Thursday",
		})
		st.dataframe(table[["Resident", "Vacation starts", "Vacation ends", "Pre-vacation Thursday"]], hide_index=True)
