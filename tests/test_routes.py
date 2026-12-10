"""Integration tests through the Flask test client (HTTP -> service -> DB)."""
import io

import pytest

from app.backend import services
from app.backend.models import (
    DEFAULT_MAX_HOURS, ChangeRequest, Course, NoOverlap, Room, Schedule, User, db,
)
from tests.conftest import login


# --- Authentication & roles ------------------------------------------------

def test_home_redirects_to_login(client):
    assert "/login" in client.get("/").headers["Location"]


def test_registration_is_removed(client, app):
    assert client.get("/register").status_code == 404
    data = {"username": "amy", "password": "secret1234", "role": "coordinator"}
    assert client.post("/register", data=data).status_code == 404
    assert User.query.count() == 0
    assert b"Register" not in client.get("/login").data


def test_bad_login(client, instructor):
    resp = client.post("/login", data={"username": "smith", "password": "nope"})
    assert b"Invalid username or password" in resp.data


def test_logout(instructor_client):
    instructor_client.post("/logout")
    assert instructor_client.get("/instructor/").status_code == 302


def test_instructor_cannot_access_coordinator_pages(instructor_client):
    assert instructor_client.get("/coordinator/").status_code == 403
    assert instructor_client.get("/coordinator/rooms").status_code == 403
    assert instructor_client.get("/coordinator/courses").status_code == 403
    assert instructor_client.get("/coordinator/workload").status_code == 403
    assert instructor_client.post("/coordinator/rooms", data={}).status_code == 403


def test_instructor_cannot_set_course_or_instructor(instructor_client, catalog, instructor):
    course = catalog["ml"]
    before = (course.lecture_hours, course.lab_hours, course.instructor_id)
    assert instructor_client.post(f"/coordinator/courses/{course.id}/hours", data={
        "lecture_hours": "9", "lab_hours": "0"}).status_code == 403
    assert instructor_client.post(f"/coordinator/courses/{course.id}/instructor", data={
        "instructor_id": str(instructor.id)}).status_code == 403
    assert (course.lecture_hours, course.lab_hours, course.instructor_id) == before


def test_coordinator_cannot_access_instructor_pages(coord_client):
    assert coord_client.get("/instructor/").status_code == 403


def test_coordinator_password_management_has_own_page(coord_client, instructor):
    dashboard = coord_client.get("/coordinator/")
    assert b"Passwords" in dashboard.data
    assert b"Reset password" not in dashboard.data
    assert b"Reset a forgotten password" not in dashboard.data

    passwords = coord_client.get("/coordinator/passwords")
    assert passwords.status_code == 200
    assert b"Account passwords" in passwords.data
    assert b"Reset password" in passwords.data


def test_instructor_cannot_access_password_management(instructor_client):
    assert instructor_client.get("/coordinator/passwords").status_code == 403


def test_coordinator_management_pages_are_separate(coord_client, catalog):
    dashboard = coord_client.get("/coordinator/")
    assert b"Generate a semester schedule" in dashboard.data
    assert b"Room list" not in dashboard.data
    assert b"Courses &amp; rules" in dashboard.data
    assert b"Instructor workload" in dashboard.data

    rooms = coord_client.get("/coordinator/rooms")
    assert rooms.status_code == 200 and b"Hall A" in rooms.data
    assert b"CS5551" not in rooms.data

    courses = coord_client.get("/coordinator/courses")
    assert courses.status_code == 200
    assert b"CS5551" in courses.data and b"No-overlap rules" in courses.data

    workload = coord_client.get("/coordinator/workload")
    assert workload.status_code == 200 and b"Can work" in workload.data
    assert b"CS5551" not in workload.data


def test_management_actions_return_to_their_page(coord_client, catalog, instructor):
    room_response = coord_client.post("/coordinator/rooms", data={
        "name": "Hall C", "capacity": "40", "room_type": "lecture_hall"})
    assert room_response.headers["Location"].endswith("/coordinator/rooms")

    course_response = coord_client.post("/coordinator/courses", data={
        "code": "CS5000", "title": "New Course", "enrollment": "25",
        "lecture_hours": "2", "lab_hours": "0", "instructor_id": str(instructor.id)})
    assert course_response.headers["Location"].endswith("/coordinator/courses")

    workload_response = coord_client.post(
        f"/coordinator/instructors/{instructor.id}/max-hours", data={"max_hours": "20"})
    assert workload_response.headers["Location"].endswith("/coordinator/workload")


def test_anonymous_redirected(client):
    assert client.get("/coordinator/").status_code == 302
    assert client.get("/instructor/schedule").status_code == 302


# --- Coordinator -----------------------------------------------------------

def test_coordinator_manages_rooms(coord_client):
    resp = coord_client.post("/coordinator/rooms", data={
        "name": "Hall A", "capacity": "80", "room_type": "lecture_hall"}, follow_redirects=True)
    assert b"Room added" in resp.data and b"Hall A" in resp.data
    resp = coord_client.post("/coordinator/rooms", data={
        "name": "Bad", "capacity": "-1", "room_type": "lecture_hall"}, follow_redirects=True)
    assert b"Capacity must be between" in resp.data
    room = Room.query.one()
    coord_client.post(f"/coordinator/rooms/{room.id}/delete")
    assert Room.query.count() == 0


def test_coordinator_imports_rooms_from_csv(coord_client):
    response = coord_client.post("/coordinator/import", data={
        "import_type": "rooms",
        "file": (io.BytesIO(b"name,capacity,room_type\nHall CSV,80,lecture_hall\n"),
                 "rooms.csv"),
    }, content_type="multipart/form-data", follow_redirects=True)

    assert response.status_code == 200
    assert b"Imported 1 rooms" in response.data
    assert Room.query.filter_by(name="Hall CSV").one().capacity == 80


def test_instructor_cannot_import_csv(instructor_client):
    response = instructor_client.get("/coordinator/import")

    assert response.status_code == 403


def test_coordinator_import_rejects_missing_csv_columns(coord_client):
    response = coord_client.post("/coordinator/import", data={
        "import_type": "rooms",
        "file": (io.BytesIO(b"name,capacity\nHall CSV,80\n"), "rooms.csv"),
    }, content_type="multipart/form-data", follow_redirects=True)

    assert b"room_type" in response.data
    assert Room.query.count() == 0


# Found by fuzzing (tests/test_fuzz.py): these uploads used to crash with a 500 error.

def test_coordinator_imports_csv_with_old_mac_line_endings(coord_client):
    response = coord_client.post("/coordinator/import", data={
        "import_type": "rooms",
        "file": (io.BytesIO(b"name,capacity,room_type\rHall CR,80,lecture_hall\r"), "rooms.csv"),
    }, content_type="multipart/form-data", follow_redirects=True)
    assert b"Imported 1 rooms" in response.data
    assert Room.query.filter_by(name="Hall CR").one().capacity == 80


def test_coordinator_import_reports_malformed_csv(coord_client):
    huge_field = b'"' + b"x" * 200_000 + b'"'  # longer than the csv module's field limit
    response = coord_client.post("/coordinator/import", data={
        "import_type": "rooms",
        "file": (io.BytesIO(b"name,capacity,room_type\n" + huge_field + b",1,lab\n"), "rooms.csv"),
    }, content_type="multipart/form-data", follow_redirects=True)
    assert response.status_code == 200
    assert b"not a valid CSV file" in response.data
    assert Room.query.count() == 0


def test_coordinator_manages_courses_and_rules(coord_client, instructor):
    for code in ("CS1", "CS2"):
        coord_client.post("/coordinator/courses", data={
            "code": code, "title": "T", "enrollment": "20", "lecture_hours": "2",
            "lab_hours": "0", "instructor_id": str(instructor.id)})
    a, b = Course.query.order_by(Course.code).all()
    resp = coord_client.post("/coordinator/rules", data={
        "course_a_id": a.id, "course_b_id": b.id}, follow_redirects=True)
    assert b"CS1 \xe2\x9c\x95 CS2" in resp.data  # "CS1 ✕ CS2"
    coord_client.post(f"/coordinator/courses/{a.id}/instructor", data={"instructor_id": ""})
    assert a.instructor is None
    coord_client.post(f"/coordinator/courses/{b.id}/delete")
    assert Course.query.count() == 1


def test_coordinator_edits_course_hours(coord_client, catalog):
    url = f"/coordinator/courses/{catalog['se'].id}/hours"
    resp = coord_client.post(url, data={"lecture_hours": "4", "lab_hours": "1"},
                             follow_redirects=True)
    assert b"Hours updated" in resp.data
    assert (catalog["se"].lecture_hours, catalog["se"].lab_hours) == (4, 1)
    resp = coord_client.post(url, data={"lecture_hours": "0", "lab_hours": "0"},
                             follow_redirects=True)
    assert b"at least one lecture or lab hour" in resp.data


def test_coordinator_sets_hour_limit(coord_client, catalog, instructor):
    url = f"/coordinator/instructors/{instructor.id}/max-hours"
    resp = coord_client.post(url, data={"max_hours": "2"}, follow_redirects=True)
    assert b"Hour limit updated" in resp.data
    assert b"over by 1" in resp.data  # smith is assigned 3 hours
    resp = coord_client.post(url, data={"max_hours": "61"}, follow_redirects=True)
    assert b"Hour limit must be between" in resp.data
    assert instructor.max_hours == 2


def test_coordinator_warned_when_changes_exceed_limit(coord_client, catalog, instructor):
    instructor.max_hours = 3  # smith is assigned exactly 3 hours
    page = coord_client.get("/coordinator/workload")
    assert b"Dr. Smith" in page.data and b"Hours left" in page.data
    resp = coord_client.post(f"/coordinator/courses/{catalog['se'].id}/hours",
                             data={"lecture_hours": "3", "lab_hours": "0"}, follow_redirects=True)
    assert b"Hours updated" in resp.data and b"over their limit by 1" in resp.data
    resp = coord_client.post(f"/coordinator/courses/{catalog['ml'].id}/instructor",
                             data={"instructor_id": str(instructor.id)}, follow_redirects=True)
    assert b"over their limit by 4" in resp.data  # the save itself still goes through
    assert catalog["ml"].instructor == instructor


def test_no_limit_warning_within_limit_or_on_failure(coord_client, catalog):
    url = f"/coordinator/courses/{catalog['se'].id}/hours"
    resp = coord_client.post(url, data={"lecture_hours": "3", "lab_hours": "0"},
                             follow_redirects=True)
    assert b"over their limit" not in resp.data
    resp = coord_client.post(url, data={"lecture_hours": "0", "lab_hours": "0"},
                             follow_redirects=True)
    assert b"over their limit" not in resp.data


def test_instructor_saves_availability(instructor_client, instructor):
    url = "/instructor/availability"
    assert b'value="0-8"' in instructor_client.get(url).data
    resp = instructor_client.post(url, data={"unavailable": ["0-8", "4-17"]},
                                  follow_redirects=True)
    assert b"availability was saved" in resp.data
    assert instructor.blocked_slots == {(0, 8), (4, 17)}
    assert resp.data.count(b"checked") == 2
    resp = instructor_client.post(url, data={"unavailable": ["9-9"]}, follow_redirects=True)
    assert b"Day must be between" in resp.data
    assert instructor.blocked_slots == {(0, 8), (4, 17)}


def test_coordinator_cannot_use_availability_page(coord_client):
    assert coord_client.get("/instructor/availability").status_code == 403


def test_instructor_sees_every_workload_but_cannot_edit(instructor_client, catalog, instructor):
    page = instructor_client.get("/instructor/").get_data(as_text=True)
    assert "Dr. Smith" in page and "Dr. Jones" in page and "Instructor workload" in page
    assert 'name="max_hours"' not in page
    assert instructor_client.post(f"/coordinator/instructors/{instructor.id}/max-hours",
                                  data={"max_hours": "60"}).status_code == 403
    assert instructor.max_hours == DEFAULT_MAX_HOURS


def test_generate_view_publish_schedule(coord_client, catalog):
    resp = coord_client.post("/coordinator/schedules", data={
        "semester": "Fall 2026", "start_date": "2026-08-24", "end_date": "2026-12-11"},
        follow_redirects=True)
    assert b"Schedule generated" in resp.data
    assert b"all hard constraints satisfied" in resp.data
    schedule = Schedule.query.one()
    resp = coord_client.post(f"/coordinator/schedules/{schedule.id}/publish",
                             follow_redirects=True)
    assert b"Schedule published" in resp.data
    assert schedule.status == "published"


def test_generate_shows_scheduling_error(coord_client, catalog):
    coord_client.post("/coordinator/courses", data={
        "code": "BIG", "title": "Huge", "enrollment": "900", "lecture_hours": "1",
        "lab_hours": "0"})
    resp = coord_client.post("/coordinator/schedules", data={
        "semester": "Fall", "start_date": "2026-08-24", "end_date": "2026-12-11"},
        follow_redirects=True)
    assert b"900 seats" in resp.data
    assert Schedule.query.count() == 0


def test_move_session_conflict_is_shown(coord_client, published, catalog):
    se1, se2 = [s for s in published.sessions if s.course_id == catalog["se"].id]
    resp = coord_client.post(
        f"/coordinator/schedules/{published.id}/sessions/{se2.id}/move",
        data={"room_id": se2.room_id, "day": se1.day, "hour": se1.hour}, follow_redirects=True)
    assert b"already has a session" in resp.data


def test_delete_draft_schedule(coord_client, catalog):
    coord_client.post("/coordinator/schedules", data={
        "semester": "Draft", "start_date": "2026-08-24", "end_date": "2026-12-11"})
    schedule = Schedule.query.one()
    resp = coord_client.post(f"/coordinator/schedules/{schedule.id}/delete",
                             follow_redirects=True)
    assert b"Schedule deleted" in resp.data


def test_published_schedule_cannot_be_deleted(coord_client, published):
    resp = coord_client.post(f"/coordinator/schedules/{published.id}/delete",
                             follow_redirects=True)
    assert b"published schedule cannot be deleted" in resp.data
    assert Schedule.query.filter_by(id=published.id).one().status == "published"


def test_missing_schedule_404(coord_client):
    assert coord_client.get("/coordinator/schedules/999").status_code == 404


def test_coordinator_responds_to_request(client, published, catalog, coordinator):
    login(client, "smith")
    client.post("/instructor/requests", data={"session_id": "", "message": "Hi"})
    client.post("/logout")
    login(client, "coord")
    assert b"1 change request waiting" in client.get("/coordinator/").data
    req = ChangeRequest.query.one()
    resp = client.post(f"/coordinator/requests/{req.id}/respond",
                       data={"decision": "reject", "response": "Room unavailable"},
                       follow_redirects=True)
    assert b"Request rejected" in resp.data and b"Room unavailable" in resp.data


def test_instructor_cannot_request_change_to_others_session(instructor_client, published,
                                                            catalog):
    other_session = next(session for session in published.sessions
                         if session.course_id == catalog["ml"].id)
    resp = instructor_client.post("/instructor/requests", data={
        "session_id": other_session.id, "message": "Move this session"},
        follow_redirects=True)
    assert resp.status_code == 403
    assert b"only request changes to your own sessions" in resp.data
    assert ChangeRequest.query.count() == 0


# --- Instructor ------------------------------------------------------------

def test_instructor_dashboard_without_schedule(instructor_client, catalog):
    resp = instructor_client.get("/instructor/")
    assert b"CS5551" in resp.data and b"CS5590" not in resp.data
    assert b"not published a schedule yet" in resp.data
    assert b"not published" in instructor_client.get("/instructor/schedule").data
    resp = instructor_client.get("/instructor/calendar.ics", follow_redirects=True)
    assert b"no published schedule" in resp.data


def test_instructor_submits_preferences(instructor_client, catalog):
    url = f"/instructor/courses/{catalog['se'].id}/preferences"
    page = instructor_client.get(url)
    assert page.status_code == 200 and b'name="lecture_hours"' not in page.data
    resp = instructor_client.post(url, data={
        "midterms": "2", "final_exam": "on",
        "venue_type": "theater", "preferred_days": ["0", "2"], "preferred_period": "morning",
    }, follow_redirects=True)
    assert b"Preferences for CS5551 saved" in resp.data
    assert catalog["se"].preference.days == [0, 2]


def test_instructor_preference_validation_shown(instructor_client, catalog):
    resp = instructor_client.post(f"/instructor/courses/{catalog['se'].id}/preferences",
                                  data={"preferred_period": "night"})
    assert b"valid time of day" in resp.data


def test_instructor_cannot_edit_others_preferences(instructor_client, catalog):
    url = f"/instructor/courses/{catalog['ml'].id}/preferences"
    assert instructor_client.get(url).status_code == 403


def test_instructor_sees_published_schedule_readonly(instructor_client, published):
    resp = instructor_client.get("/instructor/schedule")
    assert b"Fall 2026 timetable" in resp.data and b"read-only" in resp.data
    assert b"Move" not in resp.data


def test_instructor_sends_change_request(instructor_client, published, catalog):
    s = next(x for x in published.sessions if x.course_id == catalog["se"].id)
    resp = instructor_client.post("/instructor/requests", data={
        "session_id": s.id, "message": "Can this move to the afternoon?"},
        follow_redirects=True)
    assert b"Change request sent" in resp.data and b"pending" in resp.data
    resp = instructor_client.post("/instructor/requests", data={"message": ""},
                                  follow_redirects=True)
    assert b"Message is required" in resp.data


def test_instructor_downloads_calendar(instructor_client, published):
    resp = instructor_client.get("/instructor/calendar.ics")
    assert resp.mimetype == "text/calendar"
    assert "attachment" in resp.headers["Content-Disposition"]
    assert b"BEGIN:VEVENT" in resp.data


def test_calendar_feed_needs_no_login_but_a_valid_link(client, published, instructor):
    token = services.calendar_token(instructor)
    resp = client.get(f"/calendar/{token}.ics")
    assert resp.status_code == 200 and resp.mimetype == "text/calendar"
    assert b"SUMMARY:CS5551 Lecture" in resp.data and b"Final exam" in resp.data
    assert client.get("/calendar/not-a-real-link.ics").status_code == 404


def test_instructor_subscribes_and_replaces_calendar_link(instructor_client, instructor):
    resp = instructor_client.get("/instructor/")
    token = services.calendar_token(instructor)
    assert f"/calendar/{token}.ics".encode() in resp.data
    assert b"calendar.google.com/calendar/render?cid=webcal" in resp.data
    resp = instructor_client.post("/instructor/calendar/reset", follow_redirects=True)
    assert b"old calendar link no longer works" in resp.data
    assert instructor_client.get(f"/calendar/{token}.ics").status_code == 404


def test_instructor_sees_and_clears_notifications(instructor_client, published):
    resp = instructor_client.get("/instructor/")
    assert b"The Fall 2026 schedule was published" in resp.data
    assert b"1 new" in resp.data and b'class="count"' in resp.data
    resp = instructor_client.post("/instructor/notifications/read", follow_redirects=True)
    assert b"The Fall 2026 schedule was published" in resp.data
    assert b"1 new" not in resp.data and b'class="count"' not in resp.data


def test_coordinator_sees_generated_exams(coord_client, published):
    resp = coord_client.get(f"/coordinator/schedules/{published.id}")
    assert b"Midterm 1" in resp.data and b"Final exam" in resp.data


def test_instructor_sees_exams(instructor_client, published):
    assert b"CS5551 Final exam" in instructor_client.get("/instructor/").data
    resp = instructor_client.get("/instructor/schedule")
    assert b"Final exam" in resp.data and b'class="mine"' in resp.data


def test_error_pages_are_rendered(coord_client):
    resp = coord_client.get("/coordinator/schedules/999")
    assert resp.status_code == 404 and b"Error 404" in resp.data
    resp = coord_client.get("/no-such-page")
    assert resp.status_code == 404 and b"Page not found" in resp.data


def test_forbidden_page_is_rendered(instructor_client):
    resp = instructor_client.get("/coordinator/")
    assert resp.status_code == 403 and b"No access" in resp.data


def test_calendar_link_with_nul_is_not_found(client, instructor):
    services.calendar_token(instructor)
    assert client.get("/calendar/abc%00def.ics").status_code == 404  # was a 500 on PostgreSQL


def test_schedule_page_shows_broken_hard_constraints(coord_client, catalog):
    draft = services.generate_schedule("Fall 2026", "2026-08-24", "2026-12-11")
    room = draft.sessions[0].room
    services.import_rooms([{"name": room.name, "capacity": "1", "room_type": room.room_type}])
    page = coord_client.get(f"/coordinator/schedules/{draft.id}").data
    assert b"Hard constraints broken" in page and b"seats 1" in page
    assert b"all hard constraints satisfied" not in page
    resp = coord_client.post(f"/coordinator/schedules/{draft.id}/publish", follow_redirects=True)
    assert b"Generate a new schedule" in resp.data


def test_csv_upload_that_would_break_the_published_schedule_is_refused(coord_client, published):
    room = published.sessions[0].room
    response = coord_client.post("/coordinator/import", data={
        "import_type": "rooms",
        "file": (io.BytesIO(f"name,capacity,room_type\n{room.name},1,{room.room_type}\n"
                            .encode()), "rooms.csv"),
    }, content_type="multipart/form-data", follow_redirects=True)
    assert response.status_code == 200 and b"would break the published" in response.data
    assert Room.query.filter_by(name=room.name).one().capacity > 1


def test_cli_import_that_would_break_the_published_schedule_is_refused(app, published, tmp_path):
    room = published.sessions[0].room
    path = tmp_path / "rooms.csv"
    path.write_text(f"name,capacity,room_type\n{room.name},1,{room.room_type}\n", encoding="utf-8")
    result = app.test_cli_runner().invoke(args=["import-rooms", str(path)])
    assert result.exit_code != 0 and "would break the published" in result.output


@pytest.mark.parametrize("decision", [None, "", "maybe", "ACCEPT"])
def test_unclear_decision_leaves_the_request_pending(coord_client, published, instructor,
                                                     decision):
    request = services.create_change_request(instructor, "", "Could we swap rooms?")
    data = {"response": "?"} if decision is None else {"decision": decision}
    resp = coord_client.post(f"/coordinator/requests/{request.id}/respond", data=data,
                             follow_redirects=True)
    assert b"Choose Accept or Reject" in resp.data
    assert db.session.get(ChangeRequest, request.id).status == "pending"


def test_csv_upload_needs_a_file_and_a_type(coord_client):
    resp = coord_client.post("/coordinator/import", data={"import_type": "rooms"},
                             content_type="multipart/form-data", follow_redirects=True)
    assert b"Choose a CSV file to import" in resp.data
    resp = coord_client.post("/coordinator/import", data={
        "import_type": "teachers", "file": (io.BytesIO(b"name\nx\n"), "x.csv"),
    }, content_type="multipart/form-data", follow_redirects=True)
    assert b"Choose what the CSV file contains" in resp.data


def test_coordinator_removes_a_no_overlap_rule(coord_client, catalog):
    rule = services.add_no_overlap(catalog["se"].id, catalog["ml"].id)
    resp = coord_client.post(f"/coordinator/rules/{rule.id}/delete", follow_redirects=True)
    assert b"Rule removed" in resp.data and NoOverlap.query.count() == 0


def test_home_sends_instructors_to_their_dashboard(instructor_client):
    assert instructor_client.get("/").headers["Location"].endswith("/instructor/")


def test_home_sends_coordinators_to_their_dashboard(coord_client):
    assert coord_client.get("/").headers["Location"].endswith("/coordinator/")
