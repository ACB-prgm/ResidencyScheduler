from __future__ import annotations

import streamlit as st

from residency_scheduler.auth import active_resident_id, render_authenticated_sidebar, require_google_auth
from residency_scheduler import history, repository as repo
from residency_scheduler.cache import ensure_database_initialized

st.set_page_config(
	page_title="Residency Scheduler",
	page_icon="📅",
	layout="wide",
)

ensure_database_initialized()
auth_session = require_google_auth(render_sidebar=False)

if not st.session_state.get("history_checked"):
	history.cleanup()
	st.session_state["history_checked"] = True

pages = [st.Page("pages/0_Home.py", title="Home")]
pages.append(st.Page("pages/1_Residents.py", title="Residents"))
pages.append(st.Page("pages/2_Availability_and_Preferences.py", title="Availability & Preferences"))
pages.append(st.Page("pages/4_Generate_Schedule.py", title="View and Generate Schedule"))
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
