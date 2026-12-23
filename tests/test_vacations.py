from datetime import date, timedelta
from types import SimpleNamespace

import pandas as pd
import pytest

from residency_scheduler import history, repository as repo
from residency_scheduler.calendar import google, vacations
from residency_scheduler.db import init_db


class ReadOnlyCalendar:
	def __init__(self, pages):
		self.pages = pages
		self.calls = []

	def events(self):
		return self

	def list(self, **params):
		self.calls.append(params)
		page = self.pages[params.get("pageToken")]

		def execute():
			if isinstance(page, Exception):
				raise page
			return page

		return SimpleNamespace(execute=execute)


@pytest.fixture
def vacation_setup(tmp_path, monkeypatch):
	monkeypatch.setenv("RESIDENCY_SCHEDULER_DB", str(tmp_path / "vacations.sqlite"))
	init_db()
	repo.save_residents(pd.DataFrame([{"name": "Ada Ruiz", "active": 1}, {"name": "Ben Park", "active": 1}]))
	repo.set_app_state("vacation_calendar", "hh")
	ada = int(repo.get_residents().iloc[0]["id"])
	return history.academic_year(date.today()), ada


def all_day_event(event_id, title, start, end, *, status="confirmed"):
	return {
		"id": event_id,
		"summary": title,
		"status": status,
		"start": {"date": start},
		"end": {"date": end},
	}


def test_vacation_refresh_merges_pages_and_updates_exclusions_without_touching_manual_requests(vacation_setup):
	year, ada = vacation_setup
	july = repo.get_or_create_schedule_period(year, 7, required_count=1)
	manual_day = f"{year}-07-15"
	repo.create_schedule_request(ada, manual_day, manual_day, "unavailable", "hard", "Manual absence")
	overlap = all_day_event("second", "Ruiz (City of Hope)", f"{year}-07-04", f"{year}-07-07")
	service = ReadOnlyCalendar({
		None: {
			"items": [all_day_event("first", "Ruiz (Park rotation)", f"{year}-07-01", f"{year}-07-05"), overlap],
			"nextPageToken": "next",
		},
		"next": {
			"items": [
				overlap,
				all_day_event("cancelled", "Ruiz", f"{year}-07-07", f"{year}-07-09", status="cancelled"),
			],
		},
	})

	vacations.sync(service=service)

	assert [call.get("pageToken") for call in service.calls] == [None, "next"]
	assert {call["calendarId"] for call in service.calls} == {"hh"}
	imported = repo.imported_requests(f"{year}-07")
	assert imported[["resident_id", "start_date", "end_date"]].values.tolist() == [[ada, f"{year}-07-01", f"{year}-07-06"]]
	expanded = repo.get_expanded_schedule_requests(july)
	hard_off = expanded[expanded["priority"].eq("hard") & expanded["request_type"].isin(repo.HARD_OFF_REQUEST_TYPES)]
	assert set(hard_off["work_date"]) == {f"{year}-07-{day:02d}" for day in range(1, 7)} | {manual_day}

	vacations.sync(service=service)
	pd.testing.assert_frame_equal(repo.imported_requests(f"{year}-07"), imported)

	moved = all_day_event("second", "Ruiz", f"{year}-07-08", f"{year}-07-10")
	vacations.sync(service=ReadOnlyCalendar({None: {"items": [moved, {"id": "first", "status": "cancelled"}]}}))

	updated = repo.get_expanded_schedule_requests(july)
	hard_off = updated[updated["priority"].eq("hard") & updated["request_type"].isin(repo.HARD_OFF_REQUEST_TYPES)]
	assert set(hard_off["work_date"]) == {f"{year}-07-08", f"{year}-07-09", manual_day}
	assert hard_off.loc[hard_off["work_date"].eq(manual_day), "reason"].tolist() == ["Manual absence"]


def test_july_vacation_creates_thursday_request_in_june(vacation_setup):
	year, ada = vacation_setup
	first = date(year, 7, 1)
	thursday = first - timedelta(days=(first.weekday() - 3) % 7 or 7)
	june = repo.get_or_create_schedule_period(year, 6, required_count=1)
	event = all_day_event("summer", "Ruiz", first.isoformat(), f"{year}-07-05")

	vacations.sync(service=ReadOnlyCalendar({None: {"items": [event]}}))

	imported = repo.imported_requests(f"{year}-06")
	assert imported[["resident_id", "thursday"]].values.tolist() == [[ada, thursday.isoformat()]]
	expanded = repo.get_expanded_schedule_requests(june)
	requests = expanded[expanded["request_type"].isin(repo.HARD_WORK_REQUEST_TYPES)]
	assert requests[["resident_id", "work_date"]].values.tolist() == [[ada, thursday.isoformat()]]


@pytest.mark.parametrize("failure", ["second_page", "ambiguous_surname"])
def test_incomplete_refresh_preserves_last_successful_import(vacation_setup, failure):
	year, _ = vacation_setup
	original = all_day_event("original", "Ruiz", f"{year}-08-02", f"{year}-08-05")
	vacations.sync(service=ReadOnlyCalendar({None: {"items": [original]}}))
	snapshot = repo.imported_requests(f"{year}-08")
	replacement = all_day_event("replacement", "Ruiz (Rotation)", f"{year}-08-10", f"{year}-08-13")
	if failure == "second_page":
		service = ReadOnlyCalendar({
			None: {"items": [replacement], "nextPageToken": "error"},
			"error": ValueError("Calendar unavailable"),
		})
	else:
		residents = pd.concat([repo.get_residents(), pd.DataFrame([{"name": "Cameron Ruiz", "active": 1}])])
		repo.save_residents(residents)
		service = ReadOnlyCalendar({None: {"items": [replacement]}})

	with pytest.raises(ValueError):
		vacations.sync(service=service)

	pd.testing.assert_frame_equal(repo.imported_requests(f"{year}-08"), snapshot)


def test_new_vacation_flags_conflicting_published_shift_without_changing_it(vacation_setup):
	year, ada = vacation_setup
	period_id = repo.get_or_create_schedule_period(year, 8, required_count=1)
	work_date = f"{year}-08-10"
	repo.save_assignments(period_id, [{"resident_id": ada, "work_date": work_date}])
	assignments = repo.get_assignments(period_id)
	history.confirm(period_id, "test-call-calendar", assignments)
	before = history.latest(period_id)
	event = all_day_event("new-vacation", "Ruiz", work_date, f"{year}-08-12")

	vacations.sync(service=ReadOnlyCalendar({None: {"items": [event]}}))

	assert work_date in repo.get_app_state("vacation_conflicts")
	assert history.latest(period_id)["id"] == before["id"]
	assert history.latest(period_id)["payload"] == before["payload"]
	pd.testing.assert_frame_equal(repo.get_assignments(period_id), assignments)

	ben = int(repo.get_residents().iloc[1]["id"])
	history.confirm(period_id, "test-call-calendar", assignments.assign(resident_id=ben))
	assert not repo.get_app_state("vacation_conflicts")


@pytest.mark.parametrize("operation", [google.publish_period_to_calendar, google.wipe_period_from_calendar])
def test_admin_cannot_write_schedule_events_to_vacation_calendar(vacation_setup, operation):
	year, ada = vacation_setup
	period_id = repo.get_or_create_schedule_period(year, 7, required_count=1)
	repo.save_assignments(
		period_id,
		[{"resident_id": ada, "work_date": f"{year}-07-{day:02d}"} for day in range(1, 32)],
	)
	service = ReadOnlyCalendar({None: {"items": []}})

	with pytest.raises((ValueError, PermissionError), match=r"(?i)vacation|read.only"):
		operation(period_id, "hh", {"email": google.auth.ADMIN_EMAIL}, service=service)

	assert service.calls == []


def test_admin_can_resolve_unmatched_event_and_edited_event_needs_review_again(vacation_setup):
	year, ada = vacation_setup
	event = all_day_event("leave", "Nickname (Rotation)", f"{year}-08-01", f"{year}-08-03")
	service = ReadOnlyCalendar({None: {"items": [event]}})
	with pytest.raises(vacations.UnmatchedVacations) as exc:
		vacations.sync(service)
	item = exc.value.items[0]
	with pytest.raises(PermissionError):
		vacations.resolve({"email": "resident@example.com"}, item, ada)
	vacations.resolve({"email": google.auth.ADMIN_EMAIL}, item, ada)
	vacations.sync(service)
	assert repo.imported_requests(f"{year}-08").resident_id.tolist() == [ada]
	event["summary"] = "Another person"
	with pytest.raises(vacations.UnmatchedVacations):
		vacations.sync(service)
