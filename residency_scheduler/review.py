"""Resident-facing workload review and administrator draft corrections."""
from datetime import date

import pandas as pd
import streamlit as st

from residency_scheduler import fairness, history, repository as repo
from residency_scheduler.cache import clear_month_data_cache
from residency_scheduler.shift_categories import SHIFT_CATEGORY_WEIGHTS

LABELS = {
	"weekday": "Mon–Wed", "thursday": "Thursday", "friday": "Friday", "saturday": "Saturday",
	"sunday": "Sunday", "holiday": "Holiday", "total": "Total shifts", "points": "Workload points",
	"peak": "Busiest 7 days", "month": "Month", "resident": "Resident",
}


def settings(period, admin):
	year = history.academic_year(date(period["year"], period["month"], 1))
	weights, holidays = fairness.policy(year)
	with st.expander(f"Call weights and holidays · July {year} – June {year+1}"):
		st.caption("Thursday gives a three-day weekend. Friday and Saturday lack a post-call weekday off. Sunday is 12 hours. A holiday replaces the usual shift type.")
		if not admin:
			st.write(" · ".join(f"{LABELS[k]} {v:g}" for k, v in weights.items()))
			st.write("Holidays", ", ".join(sorted(holidays)) or "None designated")
			return
		with st.form(f"policy_{year}"):
			cols = st.columns(3)
			values = {k: cols[i % 3].number_input(LABELS[k], min_value=0.01, max_value=100.0,
				value=float(v), step=0.25, format="%.2f") for i, (k, v) in enumerate(weights.items())}
			dates = st.text_area("Holiday dates", ", ".join(sorted(holidays)),
				help="Use YYYY-MM-DD, separated by commas or line breaks. Applies to this academic year.")
			if st.form_submit_button("Save academic-year settings"):
				try:
					fairness.configure(year, values, [d.strip() for d in dates.replace("\n", ",").split(",") if d.strip()])
				except ValueError as exc:
					st.error(str(exc))
				else:
					clear_month_data_cache()
					st.rerun()


def dashboard(period_id, assignments, month, admin):
	with st.spinner("Calculating confirmed and projected workload…"):
		projection = fairness.projection(period_id, assignments)
	if projection.empty:
		st.info("Add active residents to calculate workload.")
		return
	period = repo.get_period(period_id)
	year = history.academic_year(date(period["year"], period["month"], 1))
	months = history.confirmed(year * 100 + 7, period["year"] * 100 + period["month"])
	elapsed = (period["month"] - 7) % 12
	if len(months) < elapsed:
		st.warning(f"History incomplete · {len(months)} of {elapsed} earlier months confirmed. Only confirmed calls count toward prior totals.")
	summary, annual, comparison = st.tabs(["Workload summary", "Academic-year fairness", "Compare Monthly Workloads"])
	with summary:
		scope = st.radio("Workload range", ["Month", "L3M", "Academic YTD"], horizontal=True,
			help="L3M includes this month and the two preceding months. Academic YTD starts July 1.")
		frame = repo.get_workload_summary_for_scope(period_id, scope, assignments)
		table = frame.rename(columns={"resident_name": "Resident", "total_shifts": "Total Shifts",
			"workload_points": "Workload Points", "manual_shifts": "Manual Shifts",
			"hard_assigned_shifts": "Hard Assigned Shifts", **{k + "_shifts": LABELS[k] for k in SHIFT_CATEGORY_WEIGHTS}})
		if not admin:
			table = table.drop(columns=["Manual Shifts", "Hard Assigned Shifts"])
		st.dataframe(table, hide_index=True, width="stretch",
			column_config={"Workload Points": st.column_config.NumberColumn(format="%.2f")})
	with annual:
		st.caption("Prior counts include confirmed months since July 1. Projected totals add the displayed month once. A positive difference means above the equal share.")
		kind = st.selectbox("Compare residents by", ["points", "total", *SHIFT_CATEGORY_WEIGHTS, "all"],
			format_func=lambda k: LABELS.get(k, "All shift types"))
		view = projection if kind == "all" else projection[projection.category == kind]
		view = view.drop(columns="resident_id").replace({"category": LABELS})
		view.columns = ["Resident", "Measure", "Prior", "Selected month", "Projected", "Equal share", "Difference"]
		st.dataframe(view.round(2), hide_index=True, width="stretch")
	with comparison:
		roster = dict(zip(projection.resident_name, projection.resident_id))
		name = st.selectbox("Compare this resident’s month", list(roster))
		target, matches = fairness.compare(period_id, assignments, roster[name])
		st.caption("Closest published workloads for other residents this academic year. Busiest 7 days counts calls in the busiest rolling week.")
		if not matches:
			st.info("No published months are available for comparison yet.")
		else:
			if matches[0]["distance"] > 4:
				st.info("No close match. These are the nearest available workloads.")
			data = [dict(resident=name, month=month, **target), *matches]
			st.dataframe(pd.DataFrame(data).drop(columns="distance").rename(columns=LABELS).round(2), hide_index=True)
			best = matches[0]
			diffs = [f"{LABELS[k]} {best[k] - v:+g}" for k, v in target.items() if abs(best[k] - v) > 0.001]
			st.write(f"Closest match · {best['resident']} · {best['month']}")
			st.caption(" · ".join(diffs) or "Same shift mix, points and busiest week.")
			st.caption("Each point, call and peak-week difference adds one to the distance. Each shift-type difference adds half. A distance up to four is close.")


def impact(period_id, before, after):
	def points(frame):
		rows = fairness.projection(period_id, frame)
		return rows[rows.category == "points"].set_index("resident_id")
	old, new = points(before), points(after)
	affected = {rid for _, rid in history.pairs(before) ^ history.pairs(after)}
	table = new.loc[new.index.isin(affected), ["resident_name", "projected", "deviation"]].copy()
	table["change"] = table.projected - old.projected
	table.columns = ["Resident", "Projected points", "From equal share", "Change in points"]
	st.dataframe(table.round(2), hide_index=True)


def corrections(period_id, assignments, requests):
	assigned = history.pairs(assignments)
	missed = [r for r in requests.itertuples()
		if ((r.work_date, r.resident_id) in assigned) != (r.request_type in repo.HARD_WORK_REQUEST_TYPES)]
	if not missed:
		st.success("All date requests are met.")
		return
	st.dataframe(pd.DataFrame([{"Date": r.work_date, "Resident": r.resident_name,
		"Request": "On call" if r.request_type in repo.HARD_WORK_REQUEST_TYPES else "Off call",
		"Priority": "Required" if r.priority == "hard" else "Preferred", "Source": r.source}
		for r in missed]), hide_index=True)
	with st.expander("Suggested corrections"):
		missed.sort(key=lambda r: (r.priority != "hard", r.source != "derived"))
		request = st.selectbox("Request to review", range(len(missed)),
			format_func=lambda i: f"{missed[i].work_date} · {missed[i].resident_name} · {missed[i].request_type.replace('_', ' ')}")
		r = missed[request]
		options = repo.get_resident_options()
		for shift in assignments[assignments.work_date == r.work_date].itertuples():
			if shift.is_locked:
				continue
			for name, rid in options.items():
				if r.request_type in repo.HARD_WORK_REQUEST_TYPES:
					if rid != r.resident_id:
						continue
				elif shift.resident_id != r.resident_id or rid == shift.resident_id:
					continue
				try:
					repo._validate_manual_changes(period_id, {shift.id: rid})
				except ValueError:
					continue
				st.write(f"{shift.work_date} · {shift.resident_name} → {name}")
				after = assignments.copy()
				after.loc[after.id == shift.id, "resident_id"] = rid
				impact(period_id, assignments, after)
				if st.button("Apply to working draft"):
					try:
						repo.update_assignment_resident(shift.id, rid)
					except ValueError as exc:
						st.error(str(exc))
					else:
						clear_month_data_cache()
						st.rerun()
				return
		st.info("No eligible one-shift correction. Review swaps or conflicting requirements.")
