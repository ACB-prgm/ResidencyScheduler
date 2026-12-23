from __future__ import annotations

import calendar
from contextlib import contextmanager
import json
import re
from datetime import date, timedelta
from typing import Iterable

import pandas as pd

from residency_scheduler.colors import RESIDENT_COLOR_PALETTE
from residency_scheduler.db import get_connection, scheduling_transaction, seed_calendar_months
from residency_scheduler.shift_categories import (
	SHIFT_CATEGORY_BY_WEEKDAY,
	SHIFT_CATEGORY_WEIGHTS,
	SHIFT_WEIGHT_UNITS_BY_CATEGORY,
)


HARD_UNAVAILABLE_TYPES = {"vacation", "unavailable", "approved_absence", "medical_leave"}
HARD_WORK_REQUEST_TYPES = {"assign", "prefer_work"}
HARD_OFF_REQUEST_TYPES = HARD_UNAVAILABLE_TYPES | {"prefer_off"}
REQUEST_TYPES = HARD_UNAVAILABLE_TYPES | {"prefer_off", "prefer_work", "assign"}
HARD_DEFAULT_REQUEST_TYPES = HARD_UNAVAILABLE_TYPES | {"assign"}
SOFT_DEFAULT_REQUEST_TYPES = {"prefer_off", "prefer_work"}
RECURRING_PREFERENCE_TYPES = {"prefer_off", "prefer_work"}
PRIORITIES = {"hard", "soft"}
SCHEDULE_RULE_TYPES = {"city_of_hope", "weekday_count", "weekday_pair_count", "away_rotation"}
WEEKDAYS = {
	"Monday": 0,
	"Tuesday": 1,
	"Wednesday": 2,
	"Thursday": 3,
	"Friday": 4,
	"Saturday": 5,
	"Sunday": 6,
}
WEEKDAY_NAMES = {value: key for key, value in WEEKDAYS.items()}


def read_sql(query: str, params: tuple = ()) -> pd.DataFrame:
	with get_connection() as conn:
		cursor = conn.execute(query, params)
		rows = cursor.fetchall()
		columns = [column[0] for column in cursor._cursor.description or []]
		return pd.DataFrame(rows, columns=columns)


def get_app_state(key: str) -> str | None:
	with get_connection() as conn:
		row = conn.execute("SELECT value FROM app_state WHERE key = ?", (key,)).fetchone()
		return None if row is None else str(row["value"])


def set_app_state(key: str, value: str | None) -> None:
	with get_connection() as conn:
		if value is None:
			conn.execute("DELETE FROM app_state WHERE key = ?", (key,))
			return
		conn.execute(
			"""
			INSERT INTO app_state (key, value, updated_at)
			VALUES (?, ?, CURRENT_TIMESTAMP)
			ON CONFLICT(key) DO UPDATE SET
				value = excluded.value,
				updated_at = CURRENT_TIMESTAMP
			""",
			(key, value),
		)


def google_calendar_default_state_key(google_sub: str) -> str:
	return f"google_calendar_default:{google_sub}"


def get_user_default_google_calendar_id(google_sub: str | None) -> str | None:
	if not google_sub:
		return None
	return get_app_state(google_calendar_default_state_key(str(google_sub)))


def set_user_default_google_calendar_id(google_sub: str | None, calendar_id: str | None) -> None:
	if not google_sub:
		return
	set_app_state(google_calendar_default_state_key(str(google_sub)), calendar_id)


def seed_months(start_year: int | None = None, years: int = 10) -> None:
	with get_connection() as conn:
		seed_calendar_months(conn, start_year=start_year, years=years)


def get_calendar_months() -> pd.DataFrame:
	return read_sql(
		"""
		SELECT id, year, month, month_key, start_date, display_name
		FROM calendar_months
		ORDER BY year, month
		"""
	)


def get_schedule_periods(year: int | None = None, month: int | None = None) -> pd.DataFrame:
	where = ""
	params: tuple = ()
	if year is not None and month is not None:
		where = "WHERE year = ? AND month = ?"
		params = (year, month)
	return read_sql(
		f"""
		SELECT id, year, month, required_count, google_calendar_id, created_at
		FROM schedule_periods
		{where}
		ORDER BY year DESC, month DESC, id DESC
		""",
		params,
	)


def get_or_create_schedule_period(
	year: int,
	month: int,
	required_count: int = 1,
	google_calendar_id: str | None = None,
) -> int:
	if month < 1 or month > 12:
		raise ValueError("Month must be between 1 and 12.")
	if year < 2024 or year > 2100:
		raise ValueError("Year must be between 2024 and 2100.")
	if required_count < 1:
		raise ValueError("Residents per night must be at least 1.")

	with get_connection() as conn:
		cursor = conn.execute(
			"""
			INSERT INTO schedule_periods (year, month, required_count, google_calendar_id)
			VALUES (?, ?, ?, ?)
			ON CONFLICT(year, month) DO UPDATE SET
				required_count = schedule_periods.required_count
			RETURNING id
			""",
			(year, month, required_count, google_calendar_id),
		)
		return int(cursor.fetchone()["id"])


@scheduling_transaction()
def update_schedule_period_settings(period_id: int, required_count: int, google_calendar_id: str | None = None) -> None:
	if required_count < 1:
		raise ValueError("Residents per night must be at least 1.")
	with get_connection() as conn:
		if conn.execute("SELECT id FROM schedule_versions WHERE period_id=? AND kind='published'", (period_id,)).fetchone():
			raise ValueError("Staffing is fixed after publication.")
		cursor = conn.execute(
			"""
			UPDATE schedule_periods
			SET required_count = ?, google_calendar_id = ?
			WHERE id = ?
			""",
			(int(required_count), google_calendar_id, int(period_id)),
		)
		if cursor.rowcount == 0:
			raise ValueError(f"Schedule period #{period_id} was not found.")


def get_period(period_id: int) -> dict:
	with get_connection() as conn:
		row = conn.execute("SELECT * FROM schedule_periods WHERE id = ?", (period_id,)).fetchone()
		if row is None:
			raise ValueError(f"Schedule period #{period_id} was not found.")
		return dict(row)


def period_dates(period_id: int) -> list[str]:
	period = get_period(period_id)
	last_day = calendar.monthrange(int(period["year"]), int(period["month"]))[1]
	return [date(int(period["year"]), int(period["month"]), day).isoformat() for day in range(1, last_day + 1)]


def period_date_bounds(period_id: int) -> tuple[str, str]:
	period = get_period(period_id)
	last_day = calendar.monthrange(int(period["year"]), int(period["month"]))[1]
	start = date(int(period["year"]), int(period["month"]), 1)
	end = date(int(period["year"]), int(period["month"]), last_day)
	return start.isoformat(), end.isoformat()


def get_residents(active_only: bool = False) -> pd.DataFrame:
	where = "WHERE active = 1" if active_only else ""
	return read_sql(
		f"""
		SELECT id, name, email, max_shifts, min_shifts, weight, color, active
		FROM residents
		{where}
		ORDER BY name
		"""
	)


def resident_label(row) -> str:
	return str(row.name)


def get_resident_options(active_only: bool = True) -> dict[str, int]:
	residents = get_residents(active_only=active_only)
	return {resident_label(row): int(row.id) for row in residents.itertuples()}


class StaleRosterError(ValueError):
	pass


@scheduling_transaction()
def save_residents(df: pd.DataFrame, *, original: pd.DataFrame | None = None) -> None:
	if original is not None and not get_residents().equals(original):
		raise StaleRosterError("The roster changed in another session. Review the updated roster and try again.")
	required_columns = ["id", "name", "email", "max_shifts", "min_shifts", "weight", "color", "active"]
	clean = df.copy()

	for column in required_columns:
		if column not in clean.columns:
			clean[column] = None

	clean = clean[required_columns]
	clean = clean[clean["name"].notna() & (clean["name"].astype(str).str.strip() != "")]
	clean["name"] = clean["name"].astype(str).str.strip()
	clean["email"] = clean["email"].fillna("").astype(str).str.strip()
	clean["id"] = pd.to_numeric(clean["id"], errors="coerce").astype("Int64")
	clean["max_shifts"] = pd.to_numeric(clean["max_shifts"], errors="coerce").astype("Int64")
	clean["min_shifts"] = pd.to_numeric(clean["min_shifts"], errors="coerce").astype("Int64")
	clean["weight"] = pd.to_numeric(clean["weight"], errors="coerce").fillna(1.0).round().clip(lower=1, upper=5).astype(int)
	clean["color"] = clean["color"].fillna("").astype(str).str.strip().str.upper()
	clean["active"] = clean["active"].fillna(1).astype(int)
	_validate_resident_names(clean)
	_validate_resident_shift_bounds(clean)
	_validate_resident_colors(clean)
	_restore_missing_resident_ids_by_name(clean)

	with get_connection() as conn:
		existing_ids = {int(row[0]) for row in conn.execute("SELECT id FROM residents").fetchall()}
		used_colors = {
			str(row["color"]).upper()
			for row in conn.execute("SELECT color FROM residents WHERE color IS NOT NULL AND color != ''").fetchall()
		}
		seen_ids: set[int] = set()
		for row in clean.where(pd.notnull(clean), None).itertuples(index=False):
			resident_id_value = None if pd.isna(row.id) else int(row.id)
			max_shifts = None if pd.isna(row.max_shifts) else int(row.max_shifts)
			min_shifts = None if pd.isna(row.min_shifts) else int(row.min_shifts)
			color = str(row.color or "").strip().upper()
			if resident_id_value is None:
				if color and color in used_colors:
					raise ValueError(f"Resident colors must be unique: {color}.")
				cursor = conn.execute(
					"""
					INSERT INTO residents (name, email, max_shifts, min_shifts, weight, color, active)
					VALUES (?, ?, ?, ?, ?, ?, ?)
					RETURNING id
					""",
					(row.name, row.email, max_shifts, min_shifts, int(row.weight), color or None, int(row.active)),
				)
				new_resident_id = int(cursor.fetchone()["id"])
				if not color:
					color = _next_resident_color(used_colors, new_resident_id)
					conn.execute("UPDATE residents SET color = ? WHERE id = ?", (color, new_resident_id))
				used_colors.add(color)
				continue

			resident_id = resident_id_value
			seen_ids.add(resident_id)
			if resident_id not in existing_ids:
				raise ValueError(f"Resident ID {resident_id} does not exist.")
			old_color_row = conn.execute("SELECT color FROM residents WHERE id = ?", (resident_id,)).fetchone()
			old_color = str(old_color_row["color"] or "").upper() if old_color_row else ""
			if old_color:
				used_colors.discard(old_color)
			if color and color in used_colors:
				raise ValueError(f"Resident colors must be unique: {color}.")
			if not color:
				color = _next_resident_color(used_colors, resident_id)
			used_colors.add(color)
			conn.execute(
				"""
				UPDATE residents
				SET name = ?, email = ?, max_shifts = ?, min_shifts = ?, weight = ?, color = ?,
					active = ?, updated_at = CURRENT_TIMESTAMP
				WHERE id = ?
				""",
				(row.name, row.email, max_shifts, min_shifts, int(row.weight), color, int(row.active), resident_id),
			)

		for resident_id in existing_ids - seen_ids:
			conn.execute(
				"UPDATE residents SET active = 0, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
				(resident_id,),
			)


def default_priority_for_request_type(request_type: str) -> str:
	request_type = request_type.lower()
	if request_type in SOFT_DEFAULT_REQUEST_TYPES:
		return "soft"
	return "hard"


def get_recurring_preferences_for_editor() -> pd.DataFrame:
	preferences = read_sql(
		"""
		SELECT rp.id, rp.resident_id, r.name AS resident,
			rp.request_type, rp.weekday, rp.effective_start_date, rp.effective_end_date,
			rp.priority, rp.reason, rp.label, r.active AS resident_active
		FROM recurring_preferences rp
		JOIN residents r ON r.id = rp.resident_id
		ORDER BY rp.effective_start_date, r.name, rp.weekday, rp.request_type, rp.id
		"""
	)
	columns = [
		"id",
		"resident_id",
		"resident",
		"request_type",
		"weekday",
		"effective_start_date",
		"effective_end_date",
		"priority",
		"reason",
		"resident_active", "label",
	]
	if preferences.empty:
		return pd.DataFrame(columns=columns)
	preferences["effective_start_date"] = pd.to_datetime(preferences["effective_start_date"]).dt.date
	preferences["effective_end_date"] = pd.to_datetime(preferences["effective_end_date"], errors="coerce").dt.date
	return preferences[columns]


def get_recurring_preferences_for_period(period_id: int) -> pd.DataFrame:
	month_start, month_end = period_date_bounds(period_id)
	return read_sql(
		"""
		SELECT rp.id, rp.resident_id, r.name AS resident_name,
			rp.request_type, rp.weekday, rp.effective_start_date, rp.effective_end_date,
			rp.priority, rp.reason, rp.updated_at
		FROM recurring_preferences rp
		JOIN residents r ON r.id = rp.resident_id
		WHERE r.active = 1
		  AND rp.effective_start_date <= ?
		  AND (rp.effective_end_date IS NULL OR rp.effective_end_date >= ?)
		ORDER BY rp.effective_start_date, r.name, rp.weekday, rp.request_type, rp.id
		""",
		(month_end, month_start),
	)


def imported_requests(year_month):
	return read_sql("""SELECT v.*, r.name AS resident_name FROM vacations v JOIN residents r ON r.id=v.resident_id
		WHERE r.active=1 AND substr(v.thursday,1,7)<=? AND substr(v.end_date,1,7)>=?
		ORDER BY v.start_date, r.name""", (year_month, year_month))


def get_spacing_priority(resident_id):
	return get_app_state(f"spacing:{resident_id}") or "default"


def set_spacing_priority(resident_id, priority, *, owner_id=None):
	if owner_id is not None and resident_id != owner_id:
		raise ValueError("You can only set your own scheduling priority.")
	if priority not in {"spread", "group", "dates", "default"}:
		raise ValueError("Choose a scheduling priority.")
	set_app_state(f"spacing:{resident_id}", priority)


@contextmanager
def _editing(table, key, owner_id, actor_email, explanation):
	with scheduling_transaction() as conn:
		query = f"SELECT * FROM {table} WHERE id=?"
		before = conn.execute(query, (int(key),)).fetchone()
		if not before or (owner_id is not None and before["resident_id"] != owner_id):
			raise ValueError("Entry was not found or is no longer available to edit.")
		yield conn
		if actor_email and before["priority"] == "hard":
			if not explanation.strip():
				raise ValueError("Explain the correction to this required request.")
			after = conn.execute(query, (int(key),)).fetchone()
			audit = json.dumps(dict(actor=actor_email, table=table, before=before, after=after, explanation=explanation))
			affected = {before["resident_id"]}
			if after:
				affected.add(after["resident_id"])
			for rid in affected:
				conn.execute("INSERT INTO notifications(resident_id, message, audit) VALUES (?, ?, ?)",
					(rid, f"An administrator corrected required request #{key}. {explanation}", audit))


def create_recurring_preference(
	resident_id: int,
	request_type: str,
	weekday: int,
	effective_start_date: date | str,
	effective_end_date: date | str | None = None,
	reason: str | None = None,
	*,
	owner_id: int | None = None, label="", priority="soft") -> int:
	if owner_id is not None and int(resident_id) != owner_id:
		raise ValueError("You can only manage your own availability.")
	if priority not in PRIORITIES:
		raise ValueError("Choose Preferred or Required.")
	request_type, weekday, start, end = _coerce_recurring_preference_values(
		request_type,
		weekday,
		effective_start_date,
		effective_end_date,
	)
	active_resident_ids = set(get_residents(active_only=True)["id"].astype(int).tolist())
	if int(resident_id) not in active_resident_ids:
		raise ValueError("Select a valid active resident.")
	with get_connection() as conn:
		cursor = conn.execute(
			"""
			INSERT INTO recurring_preferences (
				resident_id, request_type, weekday, effective_start_date, effective_end_date, priority, reason, label
			)
			VALUES (?, ?, ?, ?, ?, ?, ?, ?)
			RETURNING id
			""",
			(int(resident_id), request_type, weekday, start.isoformat(), end.isoformat() if end else None, priority, reason or "", label),
		)
		return int(cursor.fetchone()["id"])


def update_recurring_preference(
	preference_id: int,
	resident_id: int,
	request_type: str,
	weekday: int,
	effective_start_date: date | str,
	effective_end_date: date | str | None = None,
	reason: str | None = None,
	*,
	owner_id: int | None = None, label="", priority="soft", actor_email=None, explanation="") -> None:
	if owner_id is not None and int(resident_id) != owner_id:
		raise ValueError("You can only manage your own availability.")
	if priority not in PRIORITIES:
		raise ValueError("Choose Preferred or Required.")
	request_type, weekday, start, end = _coerce_recurring_preference_values(
		request_type,
		weekday,
		effective_start_date,
		effective_end_date,
	)
	with get_connection() as conn:
		current = conn.execute(
			"SELECT resident_id FROM recurring_preferences WHERE id = ?",
			(int(preference_id),),
		).fetchone()
	if current is None or (owner_id is not None and int(current["resident_id"]) != owner_id):
		raise ValueError(f"Recurring preference #{preference_id} was not found.")
	active_resident_ids = set(get_residents(active_only=True)["id"].astype(int).tolist())
	if int(resident_id) not in active_resident_ids and int(resident_id) != int(current["resident_id"]):
		raise ValueError("Select a valid active resident.")
	with _editing("recurring_preferences", preference_id, owner_id, actor_email, explanation) as conn:
		cursor = conn.execute(
			"""
			UPDATE recurring_preferences
			SET resident_id = ?, request_type = ?, weekday = ?, effective_start_date = ?,
				effective_end_date = ?, priority = ?, label = ?, reason = ?, updated_at = CURRENT_TIMESTAMP
			WHERE id = ? AND resident_id = COALESCE(?, resident_id)
			""",
			(
				int(resident_id),
				request_type,
				weekday,
				start.isoformat(),
				end.isoformat() if end else None,
				priority, label, reason or "",
				int(preference_id),
				owner_id,
			),
		)
		if cursor.rowcount == 0:
			raise ValueError(f"Recurring preference #{preference_id} was not found.")


def delete_recurring_preference(preference_id: int, *, owner_id: int | None = None, actor_email=None, explanation="") -> None:
	with _editing("recurring_preferences", preference_id, owner_id, actor_email, explanation) as conn:
		cursor = conn.execute(
			"DELETE FROM recurring_preferences WHERE id = ? AND resident_id = COALESCE(?, resident_id)",
			(int(preference_id), owner_id),
		)
		if owner_id is not None and cursor.rowcount == 0:
			raise ValueError("This recurring preference is no longer available to edit.")


def _coerce_recurring_preference_values(
	request_type: str,
	weekday: int,
	effective_start_date: date | str,
	effective_end_date: date | str | None,
) -> tuple[str, int, date, date | None]:
	request_type = str(request_type or "").strip().lower()
	if request_type not in RECURRING_PREFERENCE_TYPES:
		raise ValueError("Recurring preferences must be prefer_off or prefer_work.")
	weekday = int(weekday)
	if weekday < 0 or weekday > 6:
		raise ValueError("Weekday must be between 0 and 6.")
	start = _coerce_date(effective_start_date, "Start date")
	end = None
	if effective_end_date not in (None, "") and not pd.isna(effective_end_date):
		end = _coerce_date(effective_end_date, "End date")
		if end < start:
			raise ValueError("End date cannot be before start date.")
	return request_type, weekday, start, end


def get_schedule_requests_for_period(period_id: int, *, lookahead=False) -> pd.DataFrame:
	month_start, month_end = period_date_bounds(period_id)
	return read_sql(
		"""
		SELECT sr.id, sr.resident_id, r.name AS resident_name,
			sr.start_date, sr.end_date, sr.request_type, sr.priority, sr.reason,
			sr.label, sr.request_thursday, sr.updated_at, r.active AS resident_active
		FROM schedule_requests sr
		JOIN residents r ON r.id = sr.resident_id
		WHERE (sr.start_date <= ? OR (sr.request_thursday=1 AND sr.start_date<=?)) AND sr.end_date >= ?
		ORDER BY sr.start_date, sr.end_date, r.name, sr.request_type
		""",
		(month_end, (date.fromisoformat(month_end) + timedelta(days=7 if lookahead else 0)).isoformat(), month_start),
	)


def get_schedule_requests(period_id: int) -> pd.DataFrame:
	return get_schedule_requests_for_period(period_id)


def get_schedule_requests_for_editor(period_id: int) -> pd.DataFrame:
	requests = get_schedule_requests_for_period(period_id)
	columns = [
		"id",
		"resident_id",
		"resident",
		"start_date",
		"end_date",
		"request_type",
		"priority",
		"reason",
		"resident_active", "label", "request_thursday",
	]
	if requests.empty:
		return pd.DataFrame(columns=columns)

	requests["resident"] = requests["resident_name"]
	requests["start_date"] = pd.to_datetime(requests["start_date"]).dt.date
	requests["end_date"] = pd.to_datetime(requests["end_date"]).dt.date
	return requests[columns]


def get_hard_schedule_requests_for_conflict_check() -> pd.DataFrame:
	"""Return the global hard-request snapshot used by live form validation."""
	columns = ["id", "resident_id", "resident_name", "start_date", "end_date", "request_type", "priority"]
	requests = read_sql(
		"""
		SELECT sr.id, sr.resident_id, r.name AS resident_name,
			sr.start_date, sr.end_date, sr.request_type, sr.priority
		FROM schedule_requests sr
		JOIN residents r ON r.id = sr.resident_id
		WHERE LOWER(sr.priority) = 'hard'
		ORDER BY sr.start_date, sr.end_date, r.name, sr.request_type, sr.id
		"""
	)
	if requests.empty:
		return pd.DataFrame(columns=columns)
	requests["start_date"] = pd.to_datetime(requests["start_date"]).dt.date
	requests["end_date"] = pd.to_datetime(requests["end_date"]).dt.date
	return requests[columns]


def find_hard_schedule_request_conflicts(
	existing_requests: pd.DataFrame,
	resident_id: int,
	start_date: date | str,
	end_date: date | str,
	request_type: str,
	priority: str,
	exclude_request_id: int | None = None,
) -> list[dict]:
	"""Find opposite hard work/off requests whose inclusive date ranges overlap."""
	start = _coerce_date(start_date, "Start date")
	end = _coerce_date(end_date, "End date")
	if end < start:
		return []
	candidate_type = str(request_type or "").strip().lower()
	if str(priority or "").strip().lower() != "hard":
		return []
	if candidate_type in HARD_WORK_REQUEST_TYPES:
		opposite_types = HARD_OFF_REQUEST_TYPES
	elif candidate_type in HARD_OFF_REQUEST_TYPES:
		opposite_types = HARD_WORK_REQUEST_TYPES
	else:
		return []

	conflicts: list[dict] = []
	for row in existing_requests.itertuples(index=False):
		row_id = int(row.id)
		if exclude_request_id is not None and row_id == int(exclude_request_id):
			continue
		if int(row.resident_id) != int(resident_id):
			continue
		if str(row.priority).strip().lower() != "hard":
			continue
		existing_type = str(row.request_type).strip().lower()
		if existing_type not in opposite_types:
			continue
		existing_start = _coerce_date(row.start_date, "Start date")
		existing_end = _coerce_date(row.end_date, "End date")
		overlap_start = max(start, existing_start)
		overlap_end = min(end, existing_end)
		if overlap_start > overlap_end:
			continue
		conflicts.append(
			{
				"id": row_id,
				"resident_id": int(row.resident_id),
				"resident_name": str(row.resident_name),
				"request_type": existing_type,
				"start_date": existing_start,
				"end_date": existing_end,
				"overlap_start": overlap_start,
				"overlap_end": overlap_end,
			}
		)
	return sorted(conflicts, key=lambda item: (item["overlap_start"], item["request_type"], item["id"]))


def replace_schedule_requests(period_id: int, df: pd.DataFrame) -> None:
	columns = ["resident", "resident_id", "start_date", "end_date", "request_type", "priority", "reason", "label", "request_thursday"]
	clean = _ensure_columns(df, columns)
	month_start, month_end = period_date_bounds(period_id)
	if clean.empty:
		with get_connection() as conn:
			conn.execute(
				"DELETE FROM schedule_requests WHERE start_date <= ? AND end_date >= ?",
				(month_end, month_start),
			)
		return

	resident_options = get_resident_options(active_only=True)
	rows = []
	expanded_rows = []
	for row in clean.itertuples(index=False):
		resident_id = _resolve_resident_id(row, resident_options)
		start = _coerce_date(row.start_date, "Start date")
		end = _coerce_date(row.end_date, "End date")
		if end < start:
			raise ValueError("End date cannot be before start date.")
		request_type = str(row.request_type).strip().lower()
		if request_type not in REQUEST_TYPES:
			raise ValueError(f"Invalid request type '{row.request_type}'.")
		priority_value = default_priority_for_request_type(request_type) if pd.isna(row.priority) or str(row.priority).strip() == "" else row.priority
		priority = str(priority_value).strip().lower()
		if priority not in PRIORITIES:
			raise ValueError(f"Invalid priority '{row.priority}'.")
		for work_date in _date_range(start, end):
			expanded_rows.append(
				{
					"resident_id": resident_id,
					"work_date": work_date.isoformat(),
					"request_type": request_type,
					"priority": priority,
				}
			)
		thursday = request_type == "vacation" if pd.isna(row.request_thursday) else bool(row.request_thursday)
		rows.append((resident_id, start.isoformat(), end.isoformat(), request_type, priority, row.reason or "",
			"" if pd.isna(row.label) else row.label, int(thursday)))
	_validate_schedule_request_conflicts(expanded_rows)

	with get_connection() as conn:
		conn.execute(
			"DELETE FROM schedule_requests WHERE start_date <= ? AND end_date >= ?",
			(month_end, month_start),
		)
		conn.executemany(
			"""
			INSERT INTO schedule_requests (resident_id, start_date, end_date, request_type, priority, reason, label, request_thursday)
			VALUES (?, ?, ?, ?, ?, ?, ?, ?)
			""",
			rows,
		)


def create_schedule_request(
	resident_id: int,
	start_date: date | str,
	end_date: date | str,
	request_type: str,
	priority: str | None,
	reason: str | None = None,
	*,
	owner_id: int | None = None, label="", request_thursday=None) -> int:
	start = _coerce_date(start_date, "Start date")
	end = _coerce_date(end_date, "End date")
	if end < start:
		raise ValueError("End date cannot be before start date.")
	request_type = str(request_type).strip().lower()
	if request_type not in REQUEST_TYPES:
		raise ValueError(f"Invalid request type '{request_type}'.")
	priority_value = default_priority_for_request_type(request_type) if priority is None or str(priority).strip() == "" else priority
	priority = str(priority_value).strip().lower()
	if owner_id is not None and int(resident_id) != owner_id:
		raise ValueError("You can only manage your own availability.")
	if request_thursday is None:
		request_thursday = request_type == "vacation"
	if request_thursday and request_type not in HARD_OFF_REQUEST_TYPES:
		raise ValueError("Request a vacation Thursday with an off-call entry.")
	if priority not in PRIORITIES:
		raise ValueError(f"Invalid priority '{priority_value}'.")
	active_resident_ids = set(get_residents(active_only=True)["id"].astype(int).tolist())
	if int(resident_id) not in active_resident_ids:
		raise ValueError("Select a valid active resident.")

	expanded_rows = _expanded_request_conflict_rows(int(resident_id), start, end, request_type, priority)
	expanded_rows.extend(_existing_request_conflict_rows(int(resident_id), start, end))
	_validate_schedule_request_conflicts(expanded_rows)

	with get_connection() as conn:
		cursor = conn.execute(
			"""
			INSERT INTO schedule_requests (resident_id, start_date, end_date, request_type, priority, reason, label, request_thursday)
			VALUES (?, ?, ?, ?, ?, ?, ?, ?)
			RETURNING id
			""",
			(int(resident_id), start.isoformat(), end.isoformat(), request_type, priority, reason or "", label, int(request_thursday)),
		)
		return int(cursor.fetchone()["id"])


def update_schedule_request(
	request_id: int,
	resident_id: int,
	start_date: date | str,
	end_date: date | str,
	request_type: str,
	priority: str | None,
	reason: str | None = None,
	*,
	owner_id: int | None = None, label="", request_thursday=None, actor_email=None, explanation="") -> None:
	start = _coerce_date(start_date, "Start date")
	end = _coerce_date(end_date, "End date")
	if end < start:
		raise ValueError("End date cannot be before start date.")
	request_type = str(request_type).strip().lower()
	if request_type not in REQUEST_TYPES:
		raise ValueError(f"Invalid request type '{request_type}'.")
	priority_value = default_priority_for_request_type(request_type) if priority is None or str(priority).strip() == "" else priority
	priority = str(priority_value).strip().lower()
	if owner_id is not None and int(resident_id) != owner_id:
		raise ValueError("You can only manage your own availability.")
	if request_thursday is None:
		request_thursday = request_type == "vacation"
	if request_thursday and request_type not in HARD_OFF_REQUEST_TYPES:
		raise ValueError("Request a vacation Thursday with an off-call entry.")
	if priority not in PRIORITIES:
		raise ValueError(f"Invalid priority '{priority_value}'.")
	with get_connection() as conn:
		current = conn.execute("SELECT resident_id FROM schedule_requests WHERE id = ?", (int(request_id),)).fetchone()
	if current is None or (owner_id is not None and int(current["resident_id"]) != owner_id):
		raise ValueError(f"Availability/preference #{request_id} was not found.")
	active_resident_ids = set(get_residents(active_only=True)["id"].astype(int).tolist())
	if int(resident_id) not in active_resident_ids and int(resident_id) != int(current["resident_id"]):
		raise ValueError("Select a valid active resident.")

	expanded_rows = _expanded_request_conflict_rows(int(resident_id), start, end, request_type, priority)
	expanded_rows.extend(_existing_request_conflict_rows(int(resident_id), start, end, exclude_request_id=int(request_id)))
	_validate_schedule_request_conflicts(expanded_rows)

	with _editing("schedule_requests", request_id, owner_id, actor_email, explanation) as conn:
		cursor = conn.execute(
			"""
			UPDATE schedule_requests
			SET resident_id = ?, start_date = ?, end_date = ?, request_type = ?, priority = ?,
				reason = ?, label = ?, request_thursday = ?, updated_at = CURRENT_TIMESTAMP
			WHERE id = ? AND resident_id = COALESCE(?, resident_id)
			""",
			(int(resident_id), start.isoformat(), end.isoformat(), request_type, priority, reason or "", label, int(request_thursday), int(request_id), owner_id),
		)
		if cursor.rowcount == 0:
			raise ValueError(f"Availability/preference #{request_id} was not found.")


def delete_schedule_request(request_id: int, *, owner_id: int | None = None, actor_email=None, explanation="") -> None:
	with _editing("schedule_requests", request_id, owner_id, actor_email, explanation) as conn:
		cursor = conn.execute(
			"""
			DELETE FROM schedule_requests WHERE id = ?
			AND resident_id = COALESCE(?, resident_id)
			""",
			(int(request_id), owner_id),
		)
		if owner_id is not None and cursor.rowcount == 0:
			raise ValueError("This dated entry is no longer available to edit.")


def get_expanded_schedule_requests(period_id: int) -> pd.DataFrame:
	requests = get_schedule_requests_for_period(period_id, lookahead=True)
	recurring = get_recurring_preferences_for_period(period_id)
	period = get_period(period_id)
	valid_dates = set(period_dates(period_id))
	month_start = date(int(period["year"]), int(period["month"]), 1)
	month_end = date(
		int(period["year"]),
		int(period["month"]),
		calendar.monthrange(int(period["year"]), int(period["month"]))[1],
	)
	rows: list[dict] = []
	for request in requests.itertuples():
		if not bool(request.resident_active):
			continue
		start = date.fromisoformat(str(request.start_date))
		end = date.fromisoformat(str(request.end_date))
		for work_date in _date_range(start, end):
			if work_date.isoformat() not in valid_dates:
				continue
			rows.append(
				{
					"resident_id": int(request.resident_id),
					"resident_name": request.resident_name,
					"work_date": work_date.isoformat(),
					"request_type": request.request_type,
					"priority": request.priority,
					"reason": request.reason,
					"source": "dated",
					"source_id": int(request.id),
					"updated_at": request.updated_at,
				}
			)
		if request.request_thursday:
			prior_thursday = _previous_thursday(start)
			if prior_thursday.year == int(period["year"]) and prior_thursday.month == int(period["month"]):
				rows.append(
					{
						"resident_id": int(request.resident_id),
						"resident_name": request.resident_name,
						"work_date": prior_thursday.isoformat(),
						"request_type": "prefer_work",
						"priority": "soft",
						"reason": "Auto preference: Thursday before vacation starts",
						"source": "derived",
						"source_id": int(request.id),
						"updated_at": request.updated_at,
					}
				)

	for vacation in imported_requests(month_start.strftime("%Y-%m")).itertuples():
		base = dict(resident_id=int(vacation.resident_id), resident_name=vacation.resident_name,
			source_id=0, updated_at=None)
		for day in _date_range(max(month_start, date.fromisoformat(vacation.start_date)),
				min(month_end, date.fromisoformat(vacation.end_date))):
			rows.append(dict(base, work_date=day.isoformat(), request_type="vacation", priority="hard",
				reason="HH Vacation", source="imported"))
		if vacation.thursday in valid_dates:
			rows.append(dict(base, work_date=vacation.thursday, request_type="prefer_work", priority="soft",
				reason="Thursday before HH Vacation", source="derived"))

	if not recurring.empty:
		for preference in recurring.itertuples():
			start = max(date.fromisoformat(str(preference.effective_start_date)), month_start)
			end = date.fromisoformat(str(preference.effective_end_date)) if pd.notna(preference.effective_end_date) else month_end
			end = min(end, month_end)
			for work_date in _date_range(start, end):
				if work_date.weekday() != int(preference.weekday) or work_date.isoformat() not in valid_dates:
					continue
				rows.append(
					{
						"resident_id": int(preference.resident_id),
						"resident_name": preference.resident_name,
						"work_date": work_date.isoformat(),
						"request_type": preference.request_type,
						"priority": preference.priority,
						"reason": preference.reason,
						"source": "recurring",
						"source_id": int(preference.id),
						"updated_at": preference.updated_at,
					}
				)

	columns = ["resident_id", "resident_name", "work_date", "request_type", "priority", "reason", "source"]
	if not rows:
		return pd.DataFrame(columns=columns)

	expanded = pd.DataFrame(rows)
	expanded["request_type"] = expanded["request_type"].astype(str).str.lower()
	expanded["priority"] = expanded["priority"].astype(str).str.lower()

	# An explicitly dated preference owns that resident/date and suppresses weekly recurrences.
	dated_positions = set(
		expanded.loc[
			(expanded["source"] == "dated") & expanded["request_type"].isin(RECURRING_PREFERENCE_TYPES),
			["resident_id", "work_date"],
		].itertuples(index=False, name=None)
	)
	if dated_positions:
		recurring_mask = expanded["source"].eq("recurring") & expanded["priority"].eq("soft")
		suppressed = pd.Series(
			[(int(row.resident_id), str(row.work_date)) in dated_positions for row in expanded.itertuples()],
			index=expanded.index,
		)
		expanded = expanded.loc[~(recurring_mask & suppressed)].copy()

	preferences = expanded[expanded["request_type"].isin(RECURRING_PREFERENCE_TYPES)].copy()
	other_requests = expanded[~expanded["request_type"].isin(RECURRING_PREFERENCE_TYPES)].copy()
	if not preferences.empty:
		preferences["priority_rank"] = preferences["priority"].map({"soft": 0, "hard": 1}).fillna(0)
		preferences["source_rank"] = preferences["source"].map({"recurring": 0, "derived": 3, "dated": 2}).fillna(0)
		preferences["updated_rank"] = pd.to_datetime(preferences["updated_at"], errors="coerce", utc=True)
		preferences = preferences.sort_values(
			["resident_id", "work_date", "request_type", "priority_rank", "source_rank", "updated_rank", "source_id"],
			ascending=[True, True, True, False, False, False, False],
		)
		preferences = preferences.drop_duplicates(["resident_id", "work_date", "request_type"], keep="first")

	normalized = pd.concat([other_requests, preferences], ignore_index=True)
	normalized = normalized.sort_values(["work_date", "resident_name", "request_type", "source_id"])
	return normalized[columns].reset_index(drop=True)


def evaluate_assignment_preference_impacts(
	expanded_requests: pd.DataFrame,
	changes: list[dict],
) -> pd.DataFrame:
	"""Return preferences a proposed manual assignment edit would violate."""
	columns = ["resident_id", "resident_name", "work_date", "request_type", "priority", "reason", "action"]
	if expanded_requests.empty or not changes:
		return pd.DataFrame(columns=columns)

	preferences = expanded_requests[
		expanded_requests["request_type"].astype(str).str.lower().isin(HARD_OFF_REQUEST_TYPES | HARD_WORK_REQUEST_TYPES)
	].copy()
	if preferences.empty:
		return pd.DataFrame(columns=columns)

	impacts: list[pd.DataFrame] = []
	for change in changes:
		action = str(change["action"]).strip().lower()
		violated_types = {"assign": HARD_OFF_REQUEST_TYPES, "remove": HARD_WORK_REQUEST_TYPES}.get(action)
		if violated_types is None:
			raise ValueError("Preference impact action must be assign or remove.")
		matches = preferences[
			(preferences["resident_id"].astype(int) == int(change["resident_id"]))
			& (preferences["work_date"].astype(str) == str(change["work_date"]))
			& (preferences["request_type"].astype(str).str.lower().isin(violated_types))
		].copy()
		if not matches.empty:
			matches["action"] = action
			impacts.append(matches[columns])

	if not impacts:
		return pd.DataFrame(columns=columns)
	return (
		pd.concat(impacts, ignore_index=True)
		.drop_duplicates(["resident_id", "work_date", "request_type", "priority", "action"])
		.sort_values(["work_date", "resident_name", "request_type"])
		.reset_index(drop=True)
	)


def get_schedule_rules(period_id: int) -> pd.DataFrame:
	return read_sql(
		"""
		SELECT sr.id, sr.period_id, sr.resident_id, r.name AS resident_name,
			sr.rule_type, sr.weekday, sr.paired_weekday, sr.comparator, sr.target_count, sr.priority, sr.reason, sr.label
		FROM schedule_rules sr
		JOIN residents r ON r.id = sr.resident_id
		WHERE sr.period_id = ?
		ORDER BY r.name, sr.weekday, sr.paired_weekday, sr.rule_type
		""",
		(period_id,),
	)


def get_schedule_rules_for_editor(period_id: int) -> pd.DataFrame:
	rules = get_schedule_rules(period_id)
	columns = ["resident", "rule_type", "weekday", "paired_weekday", "comparator", "target_count", "priority", "reason"]
	if rules.empty:
		return pd.DataFrame(columns=columns)

	rules["resident"] = rules["resident_name"]
	rules["weekday"] = rules["weekday"].map(WEEKDAY_NAMES)
	rules["paired_weekday"] = rules["paired_weekday"].map(WEEKDAY_NAMES)
	return rules[columns]


def replace_schedule_rules(period_id: int, df: pd.DataFrame) -> None:
	columns = [
		"resident",
		"resident_id",
		"rule_type",
		"weekday",
		"paired_weekday",
		"comparator",
		"target_count",
		"priority",
		"reason",
	]
	clean = _ensure_columns(df, columns)
	if clean.empty:
		with get_connection() as conn:
			conn.execute("DELETE FROM schedule_rules WHERE period_id = ?", (period_id,))
		return

	resident_options = get_resident_options(active_only=True)
	rows = []
	for row in clean.itertuples(index=False):
		resident_id = _resolve_resident_id(row, resident_options)
		rule_type = str(row.rule_type or "weekday_count").strip().lower()
		if rule_type not in SCHEDULE_RULE_TYPES:
			raise ValueError("Only weekday_count, weekday_pair_count, and away_rotation rules are supported.")
		weekday = 4 if rule_type == "city_of_hope" else (0 if rule_type == "away_rotation" else _coerce_weekday(row.weekday))
		paired_weekday = None
		if rule_type == "weekday_pair_count":
			paired_weekday = _coerce_weekday(row.paired_weekday)
		comparator = "exactly" if rule_type == "away_rotation" else str(row.comparator or "exactly").strip().lower()
		if rule_type != "away_rotation" and comparator != "exactly":
			raise ValueError("Only exactly rules are supported.")
		if rule_type == "city_of_hope":
			paired_weekday, target_count = 5, 1
		else:
			target_count = 0 if rule_type == "away_rotation" else int(pd.to_numeric(row.target_count, errors="raise"))
		if target_count < 0:
			raise ValueError("Rule target count cannot be negative.")
		priority = str(row.priority or "hard").strip().lower()
		if priority not in PRIORITIES:
			raise ValueError(f"Invalid priority '{row.priority}'.")
		rows.append((period_id, resident_id, rule_type, weekday, paired_weekday, comparator, target_count, priority, row.reason or ""))

	with get_connection() as conn:
		conn.execute("DELETE FROM schedule_rules WHERE period_id = ?", (period_id,))
		conn.executemany(
			"""
			INSERT INTO schedule_rules (
				period_id, resident_id, rule_type, weekday, paired_weekday, comparator, target_count, priority, reason
			)
			VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
			""",
			rows,
		)


def create_schedule_rule(
	period_id: int,
	resident_id: int,
	rule_type: str,
	weekday: int | None = None,
	paired_weekday: int | None = None,
	target_count: int | None = None,
	priority: str = "hard",
	reason: str = "",
	*, owner_id=None, label="") -> None:
	if owner_id is not None and int(resident_id) != owner_id:
		raise ValueError("You can only manage your own monthly rules.")
	if int(resident_id) not in set(get_residents(active_only=True)["id"]):
		raise ValueError("Select a valid active resident.")
	rule_type, weekday_value, paired_weekday_value, target_count_value, priority = _coerce_schedule_rule_values(
		rule_type=rule_type,
		weekday=weekday,
		paired_weekday=paired_weekday,
		target_count=target_count,
		priority=priority,
	)

	with get_connection() as conn:
		conn.execute(
			"""
			INSERT INTO schedule_rules (
				period_id, resident_id, rule_type, weekday, paired_weekday, comparator, target_count, priority, reason, label
			)
			VALUES (?, ?, ?, ?, ?, 'exactly', ?, ?, ?, ?)
			""",
			(
				int(period_id),
				int(resident_id),
				rule_type,
				weekday_value,
				paired_weekday_value,
				target_count_value,
				priority,
				str(reason or ""), label,
			),
		)


def update_schedule_rule(
	rule_id: int,
	period_id: int,
	resident_id: int,
	rule_type: str,
	weekday: int | None = None,
	paired_weekday: int | None = None,
	target_count: int | None = None,
	priority: str = "hard",
	reason: str = "",
	*, owner_id=None, label="", actor_email=None, explanation="") -> None:
	if owner_id is not None and int(resident_id) != owner_id:
		raise ValueError("You can only manage your own monthly rules.")
	if int(resident_id) not in set(get_residents(active_only=True)["id"]):
		raise ValueError("Select a valid active resident.")
	rule_type, weekday_value, paired_weekday_value, target_count_value, priority = _coerce_schedule_rule_values(
		rule_type=rule_type,
		weekday=weekday,
		paired_weekday=paired_weekday,
		target_count=target_count,
		priority=priority,
	)

	with _editing("schedule_rules", rule_id, owner_id, actor_email, explanation) as conn:
		cursor = conn.execute(
			"""
			UPDATE schedule_rules
			SET resident_id = ?, rule_type = ?, weekday = ?, paired_weekday = ?, comparator = 'exactly',
				target_count = ?, priority = ?, reason = ?, label = ?
			WHERE id = ? AND period_id = ?
			""",
			(
				int(resident_id),
				rule_type,
				weekday_value,
				paired_weekday_value,
				target_count_value,
				priority,
				str(reason or ""), label,
				int(rule_id),
				int(period_id),
			),
		)
		if cursor.rowcount == 0:
			raise ValueError(f"Scheduling rule #{rule_id} was not found for the selected month.")


def delete_schedule_rule(rule_id: int, period_id: int, *, owner_id=None, actor_email=None, explanation="") -> None:
	with _editing("schedule_rules", rule_id, owner_id, actor_email, explanation) as conn:
		if not conn.execute("DELETE FROM schedule_rules WHERE id = ? AND period_id = ?", (int(rule_id), int(period_id))).rowcount:
			raise ValueError("This rule belongs to another month.")


def get_assignments(period_id: int) -> pd.DataFrame:
	return read_sql(
		"""
		SELECT a.id, a.period_id, a.work_date, a.resident_id, r.name AS resident_name,
			r.email AS resident_email,
			r.color AS resident_color,
			CASE
				WHEN CAST(ROUND(r.weight) AS INTEGER) < 1 THEN 1
				WHEN CAST(ROUND(r.weight) AS INTEGER) > 5 THEN 5
				ELSE CAST(ROUND(r.weight) AS INTEGER)
			END AS resident_pgy,
			a.source, a.is_locked
		FROM assignments a
		JOIN residents r ON r.id = a.resident_id
		WHERE a.period_id = ?
		ORDER BY a.work_date, r.name
		""",
		(period_id,),
	)


def get_prior_assignment_history(period_id: int, months: int = 3) -> pd.DataFrame:
	period = get_period(period_id)
	columns = [
		"period_id",
		"year",
		"month",
		"resident_id",
		"work_date",
		"shift_category",
		"shift_point_units",
		"shift_points",
	]
	if months < 1:
		return pd.DataFrame(columns=columns)

	selected_period_ids = []
	cursor_month = date(int(period["year"]), int(period["month"]), 1)
	with get_connection() as conn:
		for _ in range(months):
			cursor_month = _previous_month(cursor_month)
			row = conn.execute(
				"""
				SELECT sp.id
				FROM schedule_periods sp
				WHERE sp.year = ?
					AND sp.month = ?
					AND EXISTS (
						SELECT 1
						FROM assignments a
						WHERE a.period_id = sp.id
					)
				LIMIT 1
				""",
				(cursor_month.year, cursor_month.month),
			).fetchone()
			if row is not None:
				selected_period_ids.append(int(row["id"]))

	if not selected_period_ids:
		return pd.DataFrame(columns=columns)

	placeholders = ",".join("?" for _ in selected_period_ids)
	history = read_sql(
		f"""
		SELECT sp.id AS period_id, sp.year, sp.month, a.resident_id, a.work_date
		FROM schedule_periods sp
		JOIN assignments a ON a.period_id = sp.id
		WHERE sp.id IN ({placeholders})
		ORDER BY sp.year, sp.month, a.work_date, a.resident_id
		""",
		tuple(selected_period_ids),
	)
	if not history.empty:
		weekdays = pd.to_datetime(history["work_date"]).dt.weekday
		history["shift_category"] = weekdays.map(SHIFT_CATEGORY_BY_WEEKDAY)
		history["shift_point_units"] = history["shift_category"].map(SHIFT_WEIGHT_UNITS_BY_CATEGORY).astype(int)
		history["shift_points"] = history["shift_category"].map(SHIFT_CATEGORY_WEIGHTS).astype(float)
	return history[columns]


def _validate_resident_colors(df: pd.DataFrame) -> None:
	provided = [str(color).strip().upper() for color in df["color"].tolist() if str(color).strip()]
	invalid = sorted(set(provided) - set(RESIDENT_COLOR_PALETTE))
	if invalid:
		raise ValueError(f"Resident color must be one of the configured palette colors: {', '.join(invalid)}.")
	duplicates = sorted({color for color in provided if provided.count(color) > 1})
	if duplicates:
		raise ValueError(f"Resident colors must be unique: {', '.join(duplicates)}.")


def _validate_resident_names(df: pd.DataFrame) -> None:
	names = [str(name).strip() for name in df["name"].tolist() if str(name).strip()]
	if len(names) != len(df):
		raise ValueError("Resident name is required.")
	normalized = [name.lower() for name in names]
	duplicates = sorted({names[index] for index, value in enumerate(normalized) if normalized.count(value) > 1})
	if duplicates:
		raise ValueError(f"Resident names must be unique: {', '.join(duplicates)}.")


def _validate_resident_shift_bounds(df: pd.DataFrame) -> None:
	for row in df.itertuples(index=False):
		if pd.notna(row.min_shifts) and pd.notna(row.max_shifts) and int(row.min_shifts) > int(row.max_shifts):
			raise ValueError(f"Minimum shifts cannot exceed maximum shifts for {row.name}.")


def _restore_missing_resident_ids_by_name(df: pd.DataFrame) -> None:
	missing_id = df["id"].isna()
	if not missing_id.any():
		return
	with get_connection() as conn:
		existing_by_name = {
			str(row["name"]).strip().lower(): int(row["id"])
			for row in conn.execute("SELECT id, name FROM residents").fetchall()
		}
	for index, row in df[missing_id].iterrows():
		resident_id = existing_by_name.get(str(row["name"]).strip().lower())
		if resident_id is not None:
			df.at[index, "id"] = resident_id


def _expanded_request_conflict_rows(
	resident_id: int,
	start: date,
	end: date,
	request_type: str,
	priority: str,
) -> list[dict]:
	return [
		{
			"resident_id": int(resident_id),
			"work_date": work_date.isoformat(),
			"request_type": request_type,
			"priority": priority,
		}
		for work_date in _date_range(start, end)
	]


def _existing_request_conflict_rows(
	resident_id: int,
	start: date,
	end: date,
	exclude_request_id: int | None = None,
) -> list[dict]:
	where = "WHERE resident_id = ? AND start_date <= ? AND end_date >= ?"
	params: list[object] = [int(resident_id), end.isoformat(), start.isoformat()]
	if exclude_request_id is not None:
		where += " AND id != ?"
		params.append(int(exclude_request_id))
	existing = read_sql(
		f"""
		SELECT resident_id, start_date, end_date, request_type, priority
		FROM schedule_requests
		{where}
		""",
		tuple(params),
	)
	rows: list[dict] = []
	for request in existing.itertuples():
		request_start = date.fromisoformat(str(request.start_date))
		request_end = date.fromisoformat(str(request.end_date))
		overlap_start = max(start, request_start)
		overlap_end = min(end, request_end)
		rows.extend(
			_expanded_request_conflict_rows(
				int(request.resident_id),
				overlap_start,
				overlap_end,
				str(request.request_type),
				str(request.priority),
			)
		)
	return rows


def _coerce_schedule_rule_values(
	rule_type: str,
	weekday: int | None,
	paired_weekday: int | None,
	target_count: int | None,
	priority: str,
) -> tuple[str, int, int | None, int, str]:
	rule_type = str(rule_type or "").strip().lower()
	if rule_type not in SCHEDULE_RULE_TYPES:
		raise ValueError("Only weekday_count, weekday_pair_count, and away_rotation rules are supported.")
	priority = str(priority or "hard").strip().lower()
	if priority not in PRIORITIES:
		raise ValueError(f"Invalid priority '{priority}'.")

	if rule_type == "city_of_hope":
		return rule_type, 4, 5, 1, priority
	if rule_type == "away_rotation":
		return rule_type, 0, None, 0, priority

	if weekday is None:
		raise ValueError("Weekday is required.")
	weekday_value = int(weekday)
	if weekday_value < 0 or weekday_value > 6:
		raise ValueError("Weekday must be between 0 and 6.")
	target_count_value = int(target_count if target_count is not None else 0)
	if target_count_value < 0:
		raise ValueError("Rule target count cannot be negative.")
	paired_weekday_value = None
	if rule_type == "weekday_pair_count":
		if paired_weekday is None:
			raise ValueError("Paired weekday is required.")
		paired_weekday_value = int(paired_weekday)
		if paired_weekday_value < 0 or paired_weekday_value > 6:
			raise ValueError("Paired weekday must be between 0 and 6.")
	return rule_type, weekday_value, paired_weekday_value, target_count_value, priority


def _validate_schedule_request_conflicts(expanded_rows: list[dict]) -> None:
	if not expanded_rows:
		return
	requests = pd.DataFrame(expanded_rows)
	hard_assignments = requests[
		(requests["priority"].str.lower() == "hard")
		& (requests["request_type"].str.lower().isin(HARD_WORK_REQUEST_TYPES))
	]
	hard_unavailable = requests[
		(requests["priority"].str.lower() == "hard")
		& (requests["request_type"].str.lower().isin(HARD_OFF_REQUEST_TYPES))
	]
	if hard_assignments.empty or hard_unavailable.empty:
		return
	conflicts = hard_assignments.merge(hard_unavailable, on=["resident_id", "work_date"], suffixes=("_assign", "_unavailable"))
	if not conflicts.empty:
		row = conflicts.iloc[0]
		raise ValueError(
			f"Conflicting hard requests: resident must work and is unavailable/off on {row['work_date']}."
		)


def _next_resident_color(used_colors: set[str], resident_id: int) -> str:
	if len(used_colors) >= len(RESIDENT_COLOR_PALETTE):
		raise ValueError("No unused resident colors remain in the configured palette.")
	start = (resident_id - 1) % len(RESIDENT_COLOR_PALETTE)
	for offset in range(len(RESIDENT_COLOR_PALETTE)):
		color = RESIDENT_COLOR_PALETTE[(start + offset) % len(RESIDENT_COLOR_PALETTE)]
		if color not in used_colors:
			return color
	raise ValueError("No unused resident colors remain in the configured palette.")


@scheduling_transaction()
def save_assignments(period_id: int, assignments: Iterable[dict]) -> None:
	rows = [
		(
			period_id,
			item["work_date"],
			item["resident_id"],
			item.get("source", "solver"),
			int(item.get("is_locked", 0)),
		)
		for item in assignments
	]

	with get_connection() as conn:
		conn.execute("DELETE FROM assignments WHERE period_id = ?", (period_id,))
		conn.executemany(
			"""
			INSERT INTO assignments (period_id, work_date, resident_id, source, is_locked)
			VALUES (?, ?, ?, ?, ?)
			""",
			rows,
		)
		from residency_scheduler.history import archive_draft
		archive_draft(period_id)


@scheduling_transaction()
def delete_schedule_assignments(period_id: int) -> int:
	"""Delete only the local assignments for one schedule month."""
	with get_connection() as conn:
		cursor = conn.execute("DELETE FROM assignments WHERE period_id = ?", (int(period_id),))
		return int(cursor.rowcount)


@scheduling_transaction()
def update_assignment_resident(
	assignment_id: int,
	resident_id: int,
	make_locked: bool = False,
	lock_reason: str | None = None,
) -> None:
	with get_connection() as conn:
		current = conn.execute("SELECT * FROM assignments WHERE id = ?", (assignment_id,)).fetchone()
		if current is None:
			raise ValueError(f"Assignment #{assignment_id} was not found.")
		if int(current["is_locked"]) == 1:
			raise ValueError("Hard assigned shifts cannot be reassigned from the review page.")

	_validate_manual_changes(int(current["period_id"]), {int(assignment_id): int(resident_id)})

	with get_connection() as conn:
		conn.execute(
			"""
			UPDATE assignments
			SET resident_id = ?, source = 'manual', is_locked = ?, updated_at = CURRENT_TIMESTAMP
			WHERE id = ?
			""",
			(int(resident_id), int(make_locked), assignment_id),
		)
		if make_locked:
			conn.execute(
				"""
				INSERT INTO schedule_requests (resident_id, start_date, end_date, request_type, priority, reason)
				VALUES (?, ?, ?, 'assign', 'hard', ?)
				""",
				(
					int(resident_id),
					str(current["work_date"]),
					str(current["work_date"]),
					lock_reason or "Manual review edit",
				),
			)


@scheduling_transaction()
def swap_assignment_residents(
	first_assignment_id: int,
	second_assignment_id: int,
	make_locked: bool = False,
	lock_reason: str | None = None,
) -> None:
	if int(first_assignment_id) == int(second_assignment_id):
		raise ValueError("Select two different assignments to swap.")

	with get_connection() as conn:
		first = conn.execute("SELECT * FROM assignments WHERE id = ?", (int(first_assignment_id),)).fetchone()
		second = conn.execute("SELECT * FROM assignments WHERE id = ?", (int(second_assignment_id),)).fetchone()

	if first is None or second is None:
		raise ValueError("Both assignments must exist before they can be swapped.")
	if int(first["period_id"]) != int(second["period_id"]):
		raise ValueError("Assignments must belong to the same schedule month.")
	if int(first["is_locked"]) == 1 or int(second["is_locked"]) == 1:
		raise ValueError("Hard assigned shifts cannot be swapped.")
	if int(first["resident_id"]) == int(second["resident_id"]):
		raise ValueError("Select assignments with different residents to swap.")

	if first["work_date"] == second["work_date"]:
		raise ValueError("Select assignments on different nights to swap.")

	_validate_manual_changes(
		int(first["period_id"]),
		{int(first["id"]): int(second["resident_id"]), int(second["id"]): int(first["resident_id"])},
	)

	with get_connection() as conn:
		conn.execute(
			"""
			UPDATE assignments
			SET resident_id = ?, source = 'manual', is_locked = ?, updated_at = CURRENT_TIMESTAMP
			WHERE id = ?
			""",
			(int(second["resident_id"]), int(make_locked), int(first["id"])),
		)
		conn.execute(
			"""
			UPDATE assignments
			SET resident_id = ?, source = 'manual', is_locked = ?, updated_at = CURRENT_TIMESTAMP
			WHERE id = ?
			""",
			(int(first["resident_id"]), int(make_locked), int(second["id"])),
		)
		if make_locked:
			reason = lock_reason or "Manual review swap"
			conn.executemany(
				"""
				INSERT INTO schedule_requests (resident_id, start_date, end_date, request_type, priority, reason)
				VALUES (?, ?, ?, 'assign', 'hard', ?)
				""",
				[
					(int(second["resident_id"]), str(first["work_date"]), str(first["work_date"]), reason),
					(int(first["resident_id"]), str(second["work_date"]), str(second["work_date"]), reason),
				],
			)


def get_schedule_runs(period_id: int, limit: int | None = None) -> pd.DataFrame:
	limit_clause = ""
	params: list[object] = [period_id]
	if limit is not None:
		limit_clause = "LIMIT ?"
		params.append(int(limit))
	runs = read_sql(
		f"""
		SELECT id, period_id, run_at, solver_status, objective_score, warnings_json
		FROM schedule_runs
		WHERE period_id = ?
		ORDER BY run_at DESC, id DESC
		{limit_clause}
		""",
		tuple(params),
	)
	if runs.empty:
		return runs

	resident_names = {
		int(row.id): str(row.name)
		for row in get_residents(active_only=False).itertuples()
	}

	def display_warnings(value: str | None) -> str:
		try:
			warnings = json.loads(str(value or "[]"))
		except (TypeError, ValueError, json.JSONDecodeError):
			return str(value or "")
		if not isinstance(warnings, list):
			return str(value or "")
		normalized = [
			re.sub(
				r"\bresident_id\s+(\d+)\b",
				lambda match: resident_names.get(int(match.group(1)), "Unknown resident"),
				str(warning),
			)
			for warning in warnings
		]
		return json.dumps(normalized)

	runs["warnings_json"] = runs["warnings_json"].map(display_warnings)
	return runs


def record_solver_run(period_id: int, solver_status: str, objective_score: float | None, warnings: list[str]) -> None:
	with get_connection() as conn:
		conn.execute(
			"""
			INSERT INTO schedule_runs (period_id, solver_status, objective_score, warnings_json)
			VALUES (?, ?, ?, ?)
			""",
			(period_id, solver_status, objective_score, json.dumps(warnings)),
		)


def get_workload_summary(period_id: int) -> pd.DataFrame:
	assignments = get_assignments(period_id)
	return _summarize_workload_assignments(assignments)


def get_workload_summary_for_scope(period_id: int, scope: str) -> pd.DataFrame:
	period = get_period(period_id)
	_, month_end = period_date_bounds(period_id)
	scope_key = str(scope).strip().lower()
	if scope_key == "month":
		month_start, _ = period_date_bounds(period_id)
		start_date = date.fromisoformat(month_start)
	elif scope_key == "l3m":
		selected_month = date(int(period["year"]), int(period["month"]), 1)
		start_date = _previous_month(_previous_month(selected_month))
	elif scope_key in {"academic ytd", "ytd"}:
		year = int(period["year"])
		start_date = date(year - int(period["month"] < 7), 7, 1)
	else:
		raise ValueError("Workload scope must be Month, L3M, or Academic YTD.")

	assignments = read_sql(
		"""
		SELECT a.id, a.period_id, a.work_date, a.resident_id, r.name AS resident_name,
			r.email AS resident_email,
			r.color AS resident_color,
			CASE
				WHEN CAST(ROUND(r.weight) AS INTEGER) < 1 THEN 1
				WHEN CAST(ROUND(r.weight) AS INTEGER) > 5 THEN 5
				ELSE CAST(ROUND(r.weight) AS INTEGER)
			END AS resident_pgy,
			a.source, a.is_locked
		FROM assignments a
		JOIN residents r ON r.id = a.resident_id
		WHERE a.work_date >= ? AND a.work_date <= ?
		ORDER BY a.work_date, r.name
		""",
		(start_date.isoformat(), month_end),
	)
	return _summarize_workload_assignments(assignments)


def _summarize_workload_assignments(assignments: pd.DataFrame) -> pd.DataFrame:
	if assignments.empty:
		return pd.DataFrame(
			columns=[
				"resident_name",
				"total_shifts",
				"weekday_shifts",
				"friday_shifts",
				"saturday_shifts",
				"sunday_shifts",
				"workload_points",
				"hard_assigned_shifts",
				"manual_shifts",
			]
		)

	work_dates = pd.to_datetime(assignments["work_date"])
	shift_categories = work_dates.dt.weekday.map(SHIFT_CATEGORY_BY_WEEKDAY)
	assignments = assignments.assign(
		is_weekday=shift_categories.eq("weekday"),
		is_friday=shift_categories.eq("friday"),
		is_saturday=shift_categories.eq("saturday"),
		is_sunday=shift_categories.eq("sunday"),
		workload_points=shift_categories.map(SHIFT_CATEGORY_WEIGHTS).astype(float),
	)
	return (
		assignments.groupby("resident_name")
		.agg(
			total_shifts=("id", "count"),
			weekday_shifts=("is_weekday", "sum"),
			friday_shifts=("is_friday", "sum"),
			saturday_shifts=("is_saturday", "sum"),
			sunday_shifts=("is_sunday", "sum"),
			workload_points=("workload_points", "sum"),
			hard_assigned_shifts=("is_locked", "sum"),
			manual_shifts=("source", lambda values: int((values == "manual").sum())),
		)
		.reset_index()
		.sort_values(["workload_points", "total_shifts", "resident_name"], ascending=[False, False, True])
	)


def get_preference_violations(period_id: int) -> pd.DataFrame:
	assignments = get_assignments(period_id)
	requests = get_expanded_schedule_requests(period_id)
	if assignments.empty or requests.empty:
		return pd.DataFrame(columns=["work_date", "resident_name", "request_type", "priority", "reason"])

	soft = requests[requests["priority"].str.lower() == "soft"].copy()
	if soft.empty:
		return pd.DataFrame(columns=["work_date", "resident_name", "request_type", "priority", "reason"])

	violations = assignments.merge(
		soft,
		on=["resident_id", "work_date"],
		suffixes=("_assignment", "_request"),
	)
	violations = violations[violations["request_type"].str.lower().isin(HARD_OFF_REQUEST_TYPES)]
	return violations[["work_date", "resident_name_assignment", "request_type", "priority", "reason"]].rename(
		columns={"resident_name_assignment": "resident_name"}
	)


def get_assignment_calendar(period_id: int) -> pd.DataFrame:
	period = get_period(period_id)
	assignments = get_assignments(period_id)
	by_date: dict[str, list[str]] = {}
	for row in assignments.itertuples():
		marker = " *" if int(row.is_locked) else ""
		by_date.setdefault(str(row.work_date), []).append(f"{row.resident_name}{marker}")

	weeks = calendar.monthcalendar(int(period["year"]), int(period["month"]))
	rows = []
	for week in weeks:
		display_week = {}
		for index, day in enumerate(week):
			weekday = calendar.day_name[index]
			if day == 0:
				display_week[weekday] = ""
				continue
			work_date = date(int(period["year"]), int(period["month"]), day).isoformat()
			names = "\n".join(by_date.get(work_date, []))
			display_week[weekday] = f"{day}\n{names}" if names else str(day)
		rows.append(display_week)
	return pd.DataFrame(rows)


def _ensure_columns(df: pd.DataFrame, columns: list[str]) -> pd.DataFrame:
	clean = df.copy()
	for column in columns:
		if column not in clean.columns:
			clean[column] = None
	clean = clean[columns]
	clean = clean.dropna(how="all")
	if "resident" in clean.columns:
		mask = clean["resident"].notna() | clean["resident_id"].notna()
		if "start_date" in clean.columns:
			mask = mask | clean["start_date"].notna()
		if "rule_type" in clean.columns:
			mask = mask | clean["rule_type"].notna()
		clean = clean[mask]
	return clean


def _resolve_resident_id(row, resident_options: dict[str, int]) -> int:
	if getattr(row, "resident", None) in resident_options:
		return resident_options[row.resident]
	resident_label_value = str(getattr(row, "resident", "") or "")
	match = re.search(r"resident #(\d+)", resident_label_value)
	if match:
		resident_id = int(match.group(1))
		if resident_id in set(resident_options.values()):
			return resident_id
	if pd.notna(getattr(row, "resident_id", None)):
		resident_id = int(row.resident_id)
		if resident_id in set(resident_options.values()):
			return resident_id
	raise ValueError("Select a valid active resident.")


def _coerce_date(value, label: str) -> date:
	if pd.isna(value):
		raise ValueError(f"{label} is required.")
	if isinstance(value, date):
		return value
	return pd.to_datetime(value).date()


def _coerce_weekday(value) -> int:
	if pd.isna(value):
		raise ValueError("Weekday is required.")
	if isinstance(value, str):
		value = value.strip()
		if value in WEEKDAYS:
			return WEEKDAYS[value]
		if value.isdigit():
			number = int(value)
			if 0 <= number <= 6:
				return number
	if isinstance(value, int) and 0 <= value <= 6:
		return value
	raise ValueError(f"Invalid weekday '{value}'.")


def _date_range(start: date, end: date) -> list[date]:
	return [start + timedelta(days=offset) for offset in range((end - start).days + 1)]


def _previous_thursday(start: date) -> date:
	days_back = (start.weekday() - WEEKDAYS["Thursday"]) % 7
	if days_back == 0:
		days_back = 7
	return start - timedelta(days=days_back)


def _previous_month(month_start: date) -> date:
	if month_start.month == 1:
		return date(month_start.year - 1, 12, 1)
	return date(month_start.year, month_start.month - 1, 1)


def weekday_rule_groups(rule, dates: list[date]) -> list[list[tuple[str, ...]]]:
	"""Return the date groups whose completed shifts count toward a weekday rule."""
	first = [(day.isoformat(),) for day in dates if day.weekday() == int(rule.weekday)]
	if rule.rule_type not in {"weekday_pair_count", "city_of_hope"}:
		return [first]
	second = [(day.isoformat(),) for day in dates if day.weekday() == int(rule.paired_weekday)]
	date_set = set(dates)
	pairs = []
	for day in dates:
		next_day = day + timedelta(days=1)
		if day.weekday() == int(rule.weekday) and next_day in date_set and next_day.weekday() == int(rule.paired_weekday):
			pairs.append((day.isoformat(), next_day.isoformat()))
	if rule.rule_type == "city_of_hope":
		return [pairs, first, second, [(d.isoformat(),) for d in dates if d.weekday() not in {4, 5}]]
	return [pairs, first, second]


def hard_request_groups(requests: pd.DataFrame) -> tuple[pd.DataFrame, pd.DataFrame]:
	hard = requests[requests["priority"].str.lower() == "hard"]
	types = hard["request_type"].str.lower()
	return hard[types.isin(HARD_WORK_REQUEST_TYPES)], hard[types.isin(HARD_OFF_REQUEST_TYPES)]


def explicit_hard_rule_dates(rules: pd.DataFrame, hard_work: pd.DataFrame, dates: list[date]) -> dict[int, set[str]]:
	allowed: dict[int, set[str]] = {}
	for row in hard_work.itertuples():
		allowed.setdefault(int(row.resident_id), set()).add(str(row.work_date))
	for row in rules.itertuples():
		if row.priority != "hard" or row.rule_type not in {"weekday_count", "weekday_pair_count", "city_of_hope"} or int(row.target_count) <= 0:
			continue
		if row.rule_type == "weekday_pair_count" and pd.isna(row.paired_weekday):
			continue
		groups = weekday_rule_groups(row, dates)
		allowed.setdefault(int(row.resident_id), set()).update(day for group in groups[0] for day in group)
	return allowed


def _validate_manual_changes(period_id: int, replacements: dict[int, int]) -> None:
	assignments = get_assignments(period_id)
	changed = assignments[assignments["id"].isin(replacements)]
	affected = set(changed["resident_id"]) | set(replacements.values())
	assignments["resident_id"] = [replacements.get(row.id, row.resident_id) for row in assignments.itertuples()]
	validate_assignments(period_id, assignments, affected)


def validate_assignments(period_id, assignments, affected=None):
	active = get_residents(active_only=True).set_index("id")
	if affected is None:
		affected = set(active.index)
		expected = get_period(period_id)["required_count"]
		if assignments.groupby("work_date").size().to_dict() != dict.fromkeys(period_dates(period_id), expected):
			raise ValueError("Each night must have the required staffing.")
	if not set(assignments["resident_id"]).issubset(active.index):
		raise ValueError("Selected resident is not active.")

	keys = set(period_dates(period_id))
	dates = [date.fromisoformat(key) for key in sorted(keys)]
	hard_work, hard_off = hard_request_groups(get_expanded_schedule_requests(period_id))
	rules = get_schedule_rules(period_id)
	rules = rules[rules["resident_id"].isin(active.index) & rules["priority"].eq("hard")]
	away_dates = explicit_hard_rule_dates(rules, hard_work, dates)

	for resident_id in affected:
		shifts = assignments.loc[assignments["resident_id"] == resident_id, "work_date"].astype(str)
		assigned = set(shifts)
		if not assigned.issubset(keys):
			raise ValueError("Assignment date is outside the selected month.")
		if len(assigned) != len(shifts):
			raise ValueError("Selected resident is already assigned on that date.")
		if resident_id not in active.index:
			continue
		limit = active.loc[resident_id, "max_shifts"]
		if pd.notna(limit) and len(assigned) > int(limit):
			raise ValueError("Selected resident would exceed their configured max monthly shifts.")
		if assigned.intersection(hard_off.loc[hard_off["resident_id"] == resident_id, "work_date"]):
			raise ValueError("Selected resident is hard unavailable on an assigned date.")
		if not set(hard_work.loc[hard_work["resident_id"] == resident_id, "work_date"]).issubset(assigned):
			raise ValueError("This edit would remove a required assignment.")

		for rule in rules[rules["resident_id"] == resident_id].itertuples():
			if rule.rule_type == "away_rotation":
				if not assigned.issubset(away_dates.get(resident_id, set())):
					raise ValueError("This edit would violate a hard away rotation.")
				continue
			for index, group in enumerate(weekday_rule_groups(rule, dates)):
				target = 0 if rule.rule_type == "city_of_hope" and index == 3 else int(rule.target_count)
				if sum(assigned.issuperset(shift_dates) for shift_dates in group) != target:
					raise ValueError("This edit would violate a hard weekday scheduling rule.")
