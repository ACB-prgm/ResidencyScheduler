from __future__ import annotations

import streamlit as st

from residency_scheduler.auth import is_administrator, render_authenticated_sidebar, require_google_auth
from residency_scheduler import history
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
if is_administrator(auth_session):
	pages.append(st.Page("pages/1_Residents.py", title="Residents"))
pages.append(st.Page("pages/2_Availability_and_Preferences.py", title="Availability and Preferences"))
if is_administrator(auth_session):
	pages.append(st.Page("pages/3_Scheduling_Rules.py", title="Scheduling Rules"))
pages.append(st.Page("pages/4_Generate_Schedule.py", title="View and Generate Schedule"))
navigation = st.navigation(pages)
render_authenticated_sidebar(auth_session)
navigation.run()
