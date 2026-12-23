"""Published schedule proposals and resident decisions."""
from hashlib import sha256
import json

import pandas as pd
import streamlit as st

from residency_scheduler import auth, changes, history, repository as repo, review
from residency_scheduler.cache import clear_month_data_cache
from residency_scheduler.ui import flash_success


def _preview(period_id, before, after):
	old = history.pairs(before)
	new = history.pairs(after)
	names = dict(zip(before.resident_id, before.resident_name))
	names.update({rid: name for name, rid in repo.get_resident_options().items()})
	rows = []
	for day in sorted({day for day, rid in old ^ new}):
		rows.append({"Date": day, "Giving up call": ", ".join(names[rid] for d, rid in sorted(old - new) if d == day),
			"Taking call": ", ".join(names[rid] for d, rid in sorted(new - old) if d == day)})
	if rows:
		st.dataframe(pd.DataFrame(rows), hide_index=True)
		review.impact(period_id, before, after)


def _submit(period_id, published, before, candidate, session):
	_preview(period_id, before, candidate)
	signature = sha256(history.encode(candidate).encode()).hexdigest()
	if st.button("Request resident approval", type="primary", key=f"propose_{published['id']}_{signature}",
			help="Every resident gaining or giving up call must approve, including the proposer."):
		try:
			changes.propose(period_id, published["id"], candidate, session)
		except (ValueError, PermissionError) as exc:
			st.error(str(exc))
		else:
			flash_success("Approval requested. Each affected resident can respond below.")
			st.rerun()


def published_changes(period_id, published, public, working, session):
	admin = auth.is_administrator(session)
	owner = auth.active_resident_id(session)
	st.subheader("Published schedule changes")
	st.caption("Every affected resident must approve. The last approval triggers publication to the original Google Calendar.")
	pending = repo.read_sql("SELECT * FROM schedule_changes WHERE period_id=? AND status IN ('approved','waiting') ORDER BY id",
		(period_id,))
	for row in pending.itertuples():
		approvals = json.loads(row.approvals)
		if not admin and str(owner) not in approvals:
			continue
		with st.container(border=True):
			st.markdown(f"**Request #{row.id}** · {sum(approvals.values())} of {len(approvals)} approved")
			if row.status == "approved":
				st.warning("Approved · publication pending")
				if row.error:
					st.caption(row.error)
				if admin and st.button("Retry approved changes", key=f"retry_{row.id}"):
					changes.retry()
					clear_month_data_cache()
					st.rerun()
			_preview(period_id, public, history.materialize(period_id, row.payload))
			if row.status == "waiting" and approvals.get(str(owner)) is False:
				with st.container(horizontal=True):
					approve = st.button("Approve", key=f"approve_{row.id}", type="primary")
					decline = st.button("Decline", key=f"decline_{row.id}")
				if approve or decline:
					try:
						changes.respond(row.id, session, approve)
					except (ValueError, PermissionError) as exc:
						st.error(str(exc))
					else:
						clear_month_data_cache()
						st.rerun()
	if pending.status.eq("approved").any():
		return
	if working is not None:
		with st.expander("Propose this working draft", expanded=True):
			_submit(period_id, published, public, working, session)
		return
	shifts = public if admin else public[public.resident_id == owner]
	if shifts.empty:
		return
	with st.expander("Request coverage or swap shifts"):
		options = {f"{row.work_date} · {row.resident_name}": row for row in shifts.itertuples()}
		shift = options[st.selectbox("Shift to cover", list(options))]
		candidate = public.copy()
		mode = st.radio("Change", ["Request coverage", "Swap shifts"], horizontal=True)
		if mode == "Request coverage":
			on_call = set(public.loc[public.work_date == shift.work_date, "resident_id"])
			names = {name: rid for name, rid in repo.get_resident_options().items() if rid not in on_call}
			if not names:
				st.info("No other residents are available.")
				return
			rid = names[st.selectbox("Ask to cover", list(names))]
		else:
			targets = {f"{row.work_date} · {row.resident_name}": row for row in public.itertuples()
				if row.resident_id != shift.resident_id and row.work_date != shift.work_date}
			if not targets:
				st.info("No other shifts to swap.")
				return
			target = targets[st.selectbox("Swap with", list(targets))]
			rid = target.resident_id
			candidate.loc[candidate.id == target.id, "resident_id"] = shift.resident_id
		candidate.loc[candidate.id == shift.id, "resident_id"] = rid
		changed = candidate.resident_id != public.resident_id
		candidate.loc[changed, "source"] = "manual"
		candidate.loc[changed, "is_locked"] = 0
		_submit(period_id, published, public, candidate, session)
