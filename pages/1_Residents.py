from __future__ import annotations

import pandas as pd
import streamlit as st
from urllib.parse import quote

from residency_scheduler.auth import ADMIN_EMAIL, is_administrator, require_page_auth
from residency_scheduler.colors import RESIDENT_COLOR_PALETTE
from residency_scheduler.cache import clear_all_data_caches
from residency_scheduler.db import get_database_url
from residency_scheduler.repository import StaleRosterError, get_residents, save_residents
from residency_scheduler.ui import flash_error, flash_success, render_page_header, render_user_guide

can_manage_roster = is_administrator(require_page_auth())

def color_swatch_data_uri(color: str | None) -> str:
	if not color:
		return ""
	value = str(color).strip()
	if not value.startswith("#"):
		return ""
	svg = (
		"<svg xmlns='http://www.w3.org/2000/svg' width='64' height='24' viewBox='0 0 64 24'>"
		f"<rect x='1' y='1' width='62' height='22' rx='4' fill='{value}' stroke='#D1D5DB'/>"
		"</svg>"
	)
	return "data:image/svg+xml;utf8," + quote(svg)


def _restore_hidden_ids(edited: pd.DataFrame, original: pd.DataFrame) -> pd.DataFrame:
	restored = edited.copy()
	if "id" in restored.columns and restored["id"].notna().any():
		return restored

	original_by_position = original["id"].to_dict() if "id" in original.columns else {}
	original_by_name = {
		str(row.name).strip().lower(): row.id
		for row in original.itertuples()
		if pd.notna(row.id) and str(row.name).strip()
	}
	ids = []
	for index, row in restored.iterrows():
		resident_id = original_by_position.get(index)
		if pd.isna(resident_id):
			resident_id = original_by_name.get(str(row.get("name", "")).strip().lower())
		ids.append(resident_id)
	restored["id"] = ids
	return restored

render_page_header("Residents", "View the active call roster and who administers it.")

if not can_manage_roster:
	active = get_residents(active_only=True)
	if active.empty:
		st.info("No active residents.")
	else:
		roster = active[["name", "weight"]].rename(columns={"name": "Resident", "weight": "PGY"})
		roster["Role"] = [
			"Administrator" if is_administrator({"email": email}) else "Resident"
			for email in active["email"]
		]
		st.dataframe(roster, hide_index=True)
	if active.empty or not any(is_administrator({"email": email}) for email in active["email"]):
		st.caption(f"Schedule administrator · {ADMIN_EMAIL}")
	st.stop()

render_user_guide(
	"Residents",
	"""
	Use this page to maintain the roster that the scheduler can assign.

	- **Name:** the resident name shown in dropdowns, schedules, and calendar events.
	- **PGY:** postgraduate year level from 1 through 5. Seniority breaks ties in ordinary scheduling.
	- **Min/Max:** optional monthly shift bounds. Min asks the solver to reach at least that many shifts; Max prevents assignments above the limit.
	- **Email:** contact reference and app access control. An active resident with a unique roster email can sign in.
	- **Color/Swatch:** the color used for that resident in the schedule calendar. Colors must be unique.
	- **Active:** marking a resident inactive removes sign-in and scheduling access while preserving history.

	Removing a resident row marks that resident inactive instead of deleting historical schedule data. Use **Save residents** after roster changes.
	""",
)

database_url = get_database_url()
snapshot = st.session_state.get("resident_roster_snapshot")
if snapshot is None or snapshot[0] != database_url:
	snapshot = (database_url, get_residents())
	st.session_state["resident_roster_snapshot"] = snapshot
original = snapshot[1]
existing = original.copy()
active_existing = existing[existing["active"].astype(int) == 1] if not existing.empty else existing
admin_names = [row.name for row in active_existing.itertuples() if is_administrator({"email": row.email})]
st.caption("Schedule administrator · " + (", ".join(admin_names) if admin_names else ADMIN_EMAIL))

if existing.empty:
	existing = pd.DataFrame(
		[
			{"id": None, "name": "", "email": "", "max_shifts": 6, "min_shifts": None, "weight": 1, "color": "", "active": 1}
		]
	)
else:
	existing = existing[["id", "name", "email", "max_shifts", "min_shifts", "weight", "color", "active"]]

existing["weight"] = pd.to_numeric(existing["weight"], errors="coerce").fillna(1).round().clip(lower=1, upper=5).astype(int)
existing = existing.sort_values(["weight", "name"], ascending=[True, True], na_position="last").reset_index(drop=True)
existing["color_preview"] = existing["color"].apply(color_swatch_data_uri)
column_order = ["name", "weight", "min_shifts", "max_shifts", "email", "color_preview", "color", "active", "id"]

metric_cols = st.columns(4)
metric_cols[0].metric("Total residents", len(existing[existing["name"].astype(str).str.strip() != ""]))
metric_cols[1].metric("Active residents", len(active_existing))
for pgy_level in [1, 2]:
	count = 0 if active_existing.empty else int((pd.to_numeric(active_existing["weight"], errors="coerce").fillna(1).round().astype(int) == pgy_level).sum())
	metric_cols[pgy_level + 1].metric(f"PGY {pgy_level}", count)

with st.expander("Full PGY breakdown"):
	if active_existing.empty:
		st.info("No active residents.")
	else:
		breakdown = (
			pd.to_numeric(active_existing["weight"], errors="coerce")
			.fillna(1)
			.round()
			.clip(lower=1, upper=5)
			.astype(int)
			.value_counts()
			.reindex([1, 2, 3, 4, 5], fill_value=0)
			.rename_axis("PGY level")
			.reset_index(name="Active residents")
		)
		st.dataframe(breakdown, hide_index=True, width="stretch")

edited = st.data_editor(
	existing[column_order],
	num_rows="dynamic",
	width="stretch",
	column_config={
		"id": None,
		"name": st.column_config.TextColumn("Name", required=True),
		"email": st.column_config.TextColumn("Email"),
		"max_shifts": st.column_config.NumberColumn("Max", min_value=0, step=1),
		"min_shifts": st.column_config.NumberColumn("Min", min_value=0, step=1),
		"weight": st.column_config.SelectboxColumn("PGY", options=[1, 2, 3, 4, 5], required=True),
		"color_preview": st.column_config.ImageColumn("Swatch", width="small"),
		"color": st.column_config.SelectboxColumn("Color", options=RESIDENT_COLOR_PALETTE),
		"active": st.column_config.CheckboxColumn("Active"),
	},
)

if st.button("Save residents", type="primary"):
	try:
		save_residents(_restore_hidden_ids(edited, existing), original=original)
	except StaleRosterError as exc:
		st.session_state.pop("resident_roster_snapshot", None)
		flash_error(str(exc))
	except ValueError as exc:
		flash_error(str(exc))
	else:
		st.session_state.pop("resident_roster_snapshot", None)
		clear_all_data_caches()
		flash_success("Residents saved.")
	st.rerun()
