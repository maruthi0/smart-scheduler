"""Unit tests for the service layer (business rules + database)."""
import itertools
from collections import Counter
from datetime import date

import pytest
from sqlalchemy import create_engine, inspect, text

from app import create_app
from app.backend import services
from app.backend.models import (
    ACCEPTED, ARCHIVED, COORDINATOR, DEFAULT_MAX_HOURS, DRAFT, FINAL, INSTRUCTOR, LOCKED_HASH,
    MIDTERM, PUBLISHED, REJECTED, Course, NoOverlap, Room, Schedule, ScheduledSession, User, db,
)
from app.backend.services import (
    ConflictError, NotFoundError, PermissionDenied, SchedulingError, ValidationError,
)

PREFS = {"midterms": 2, "final_exam": "on",
         "venue_type": "lecture_hall", "preferred_days": ["1", "3"],
         "preferred_period": "afternoon"}


# --- Users -----------------------------------------------------------------

def test_register_and_authenticate(app):
    user = services.register_user("amy", "password12", INSTRUCTOR, "Dr. Amy")
    assert user.password_hash != "password12"
    assert services.authenticate("amy", "password12") == user
    assert services.authenticate("amy", "wrong") is None


@pytest.mark.parametrize("username,password,role,message", [
    ("ab", "password12", INSTRUCTOR, "Username"),
    ("amy", "123", INSTRUCTOR, "Password"),
    ("amy", "x" * 129, INSTRUCTOR, "Password"),
    ("amy", "password12", "admin", "role"),
])
def test_register_rejects_bad_input(app, username, password, role, message):
    with pytest.raises(ValidationError, match=message):
        services.register_user(username, password, role)


def test_register_rejects_duplicate(app, instructor):
    with pytest.raises(ValidationError, match="taken"):
        services.register_user("smith", "password12", COORDINATOR)


# Found by fuzzing (tests/test_fuzz.py). SQLite stored these values, but PostgreSQL, the
# production database, rejects text longer than its column and text containing NUL.

def test_username_longer_than_its_column_is_rejected(app):
    with pytest.raises(ValidationError, match="at most 80"):
        services.register_user("u" * 81, "password12", INSTRUCTOR)
    assert services.register_user("u" * 80, "password12", INSTRUCTOR).username == "u" * 80


def test_text_with_nul_character_is_rejected(app):
    with pytest.raises(ValidationError, match="invalid character"):
        services.create_room("Hall\x00A", 50, "lecture_hall")
    with pytest.raises(ValidationError, match="invalid character"):
        services.register_user("smi\x00th", "password12", INSTRUCTOR)


def test_course_code_length_is_checked_after_upper_casing(app):
    with pytest.raises(ValidationError, match="at most 20"):
        services.create_course("ß" * 20, "German", 10, 1, 0)  # "ß".upper() == "SS"
    assert services.create_course("ß" * 10, "German", 10, 1, 0).code == "SS" * 10


# --- Rooms & courses -------------------------------------------------------

def test_create_room_validation(app):
    services.create_room("Hall A", 100, "lecture_hall")
    with pytest.raises(ValidationError, match="already exists"):
        services.create_room("Hall A", 50, "small_room")
    with pytest.raises(ValidationError, match="Capacity"):
        services.create_room("Hall B", 0, "small_room")
    with pytest.raises(ValidationError, match="room type"):
        services.create_room("Hall C", 10, "garage")


@pytest.mark.parametrize("room_type", ["theater", "lecture_hall", "small_room", "lab"])
def test_create_room_accepts_all_types_and_capacity_boundaries(app, room_type):
    room = services.create_room(room_type, 1, room_type)
    assert room.room_type == room_type
    assert room.capacity == 1

    largest = services.create_room(f"{room_type}-large", 2000, room_type)
    assert largest.capacity == 2000


def test_create_course_validation(app, instructor, coordinator):
    course = services.create_course("cs101", "Intro", 40, 3, 1, instructor.id)
    assert course.code == "CS101" and course.instructor == instructor
    with pytest.raises(ValidationError, match="already exists"):
        services.create_course("CS101", "Again", 10)
    with pytest.raises(ValidationError, match="at least one"):
        services.create_course("CS102", "Empty", 10, 0, 0)
    with pytest.raises(ValidationError, match="not an instructor"):
        services.create_course("CS103", "Bad", 10, 1, 0, coordinator.id)
    with pytest.raises(ValidationError, match="Enrollment"):
        services.create_course("CS104", "Bad", "lots")


def test_assign_instructor(catalog, other_instructor):
    course = services.assign_instructor(catalog["se"].id, other_instructor.id)
    assert course.instructor == other_instructor
    assert services.assign_instructor(catalog["se"].id, "").instructor is None


def test_no_overlap_rules(catalog):
    se, ml = catalog["se"], catalog["ml"]
    rule = services.add_no_overlap(ml.id, se.id)
    assert (rule.course_a_id, rule.course_b_id) == tuple(sorted((se.id, ml.id)))
    with pytest.raises(ValidationError, match="already"):
        services.add_no_overlap(se.id, ml.id)
    with pytest.raises(ValidationError, match="different"):
        services.add_no_overlap(se.id, se.id)
    services.delete_no_overlap(rule.id)
    services.add_no_overlap(se.id, ml.id)  # can be re-added after deletion


def test_delete_course_removes_its_rules(catalog):
    services.add_no_overlap(catalog["se"].id, catalog["ml"].id)
    services.delete_course(catalog["se"].id)
    assert services.build_problem().no_overlap == set()


def test_cannot_delete_room_or_course_used_by_schedule(published, catalog):
    room_id = published.sessions[0].room_id
    with pytest.raises(ValidationError, match="used in a schedule"):
        services.delete_room(room_id)
    with pytest.raises(ValidationError, match="used in a schedule"):
        services.delete_course(catalog["se"].id)


# --- Pre-assigned accounts -------------------------------------------------

ACCOUNTS = [
    {"username": "smith", "password": "new-pass-1", "role": "instructor", "full_name": "Dr. Smith"},
    {"username": "boss", "password": "new-pass-2", "role": "coordinator", "full_name": "The Boss"},
]


def test_sync_accounts_creates_updates_and_locks(catalog, instructor, other_instructor):
    assert services.sync_accounts(ACCOUNTS) == ["jones"]
    boss = services.authenticate("boss", "new-pass-2")
    assert boss.is_coordinator and boss.must_change_password
    # An existing account keeps the password its owner chose.
    assert services.authenticate("smith", "secret1234") == instructor
    assert not instructor.must_change_password
    # Locked out, but the account and its courses are kept.
    assert services.authenticate("jones", "secret1234") is None
    assert catalog["ml"].instructor == other_instructor


def test_sync_accounts_can_reset_existing_passwords(app, instructor):
    services.sync_accounts(ACCOUNTS, reset_passwords=True)
    assert services.authenticate("smith", "new-pass-1") == instructor
    assert services.authenticate("smith", "secret1234") is None
    assert instructor.must_change_password


def test_sync_accounts_restores_a_locked_account(app, instructor):
    services.sync_accounts([ACCOUNTS[1]])
    assert instructor.is_locked
    services.sync_accounts(ACCOUNTS)
    assert services.authenticate("smith", "new-pass-1") == instructor


@pytest.mark.parametrize("override,message", [
    ({"username": "ab"}, "Username"),
    ({"password": "short"}, "Password"),
    ({"role": "admin"}, "role"),
])
def test_sync_accounts_rejects_bad_row_without_changes(app, instructor, override, message):
    with pytest.raises(ValidationError, match=message):
        services.sync_accounts([ACCOUNTS[1], {**ACCOUNTS[0], **override}])
    assert services.authenticate("smith", "secret1234") == instructor
    assert User.query.count() == 1


def test_sync_accounts_refuses_empty_list(app, instructor):
    with pytest.raises(ValidationError, match="no accounts"):
        services.sync_accounts([])
    assert services.authenticate("smith", "secret1234") == instructor


def test_load_accounts_command(app, instructor, tmp_path):
    path = tmp_path / "accounts.csv"
    path.write_text("username,password,full_name,role\nboss,new-pass-2,The Boss,coordinator\n",
                    encoding="utf-8-sig")  # as Excel saves it
    result = app.test_cli_runner().invoke(args=["load-accounts", str(path)])
    assert "Loaded 1 account(s). Locked: smith." in result.output
    assert "new-pass-2" not in result.output
    assert services.authenticate("boss", "new-pass-2") is not None


def test_load_accounts_command_reports_bad_file(app, instructor, tmp_path):
    path = tmp_path / "accounts.csv"
    path.write_text("username,password,full_name,role\nboss,short,The Boss,coordinator\n")
    result = app.test_cli_runner().invoke(args=["load-accounts", str(path)])
    assert result.exit_code != 0 and "Password must be" in result.output
    assert services.authenticate("smith", "secret1234") == instructor


def test_import_instructors_adds_and_updates_rows(app, tmp_path):
    path = tmp_path / "instructors.csv"
    path.write_text(
        "username,password,full_name,max_hours\n"
        "newsmith,new-pass-1,New Smith,15\n",
        encoding="utf-8",
    )

    result = app.test_cli_runner().invoke(args=["import-instructors", str(path)])

    assert result.exit_code == 0
    user = User.query.filter_by(username="newsmith").one()
    assert user.full_name == "New Smith"
    assert user.max_hours == 15
    assert services.authenticate("newsmith", "new-pass-1") == user


def test_import_instructors_keeps_existing_password_and_lock(app, instructor, other_instructor):
    services.sync_accounts([ACCOUNTS[0]])  # smith listed, jones locked
    services.import_instructors([
        {"username": "smith", "password": "file-pass-1", "full_name": "Dr. Smith", "max_hours": "9"},
        {"username": "jones", "password": "file-pass-2", "full_name": "", "max_hours": ""},
    ])
    assert services.authenticate("smith", "secret1234") == instructor
    assert not instructor.must_change_password and instructor.max_hours == 9
    assert other_instructor.is_locked
    assert services.authenticate("jones", "file-pass-2") is None


def test_import_rooms_and_courses_resolve_instructor(app, instructor, tmp_path):
    rooms = tmp_path / "rooms.csv"
    rooms.write_text("name,capacity,room_type\nHall C,80,lecture_hall\n", encoding="utf-8")
    courses = tmp_path / "courses.csv"
    courses.write_text(
        "code,title,enrollment,lecture_hours,lab_hours,instructor_username\n"
        "cs6000,Advanced Topics,40,2,1,smith\n",
        encoding="utf-8",
    )

    assert app.test_cli_runner().invoke(args=["import-rooms", str(rooms)]).exit_code == 0
    result = app.test_cli_runner().invoke(args=["import-courses", str(courses)])

    assert result.exit_code == 0
    assert Room.query.filter_by(name="Hall C").one().capacity == 80
    course = Course.query.filter_by(code="CS6000").one()
    assert course.instructor == instructor
    assert (course.lecture_hours, course.lab_hours) == (2, 1)


def test_import_courses_rejects_unknown_instructor_without_changes(app, tmp_path):
    path = tmp_path / "courses.csv"
    path.write_text(
        "code,title,enrollment,lecture_hours,lab_hours,instructor_username\n"
        "cs6000,Advanced Topics,40,2,1,missing\n",
        encoding="utf-8",
    )

    result = app.test_cli_runner().invoke(args=["import-courses", str(path)])

    assert result.exit_code != 0
    assert "not an instructor" in result.output
    assert Course.query.count() == 0


def test_import_rooms_requires_expected_columns(app, tmp_path):
    path = tmp_path / "rooms.csv"
    path.write_text("name,capacity\nHall C,80\n", encoding="utf-8")

    result = app.test_cli_runner().invoke(args=["import-rooms", str(path)])

    assert result.exit_code != 0
    assert "room_type" in result.output
    assert Room.query.count() == 0


# --- Instructor workload ---------------------------------------------------

def test_workloads_show_limit_assigned_and_left(catalog, instructor, other_instructor):
    rows = {w["user"].username: w for w in services.workloads()}
    assert (rows["smith"]["assigned"], rows["smith"]["left"]) == (3, DEFAULT_MAX_HOURS - 3)
    assert (rows["jones"]["assigned"], rows["jones"]["left"]) == (3, DEFAULT_MAX_HOURS - 3)
    services.set_max_hours(instructor.id, "2")
    services.set_course_hours(catalog["ml"].id, "4", "1")
    rows = {w["user"].username: w for w in services.workloads()}
    assert rows["smith"]["left"] == -1
    assert rows["jones"]["assigned"] == 5


@pytest.mark.parametrize("value,message", [("61", "Hour limit"), ("many", "Hour limit")])
def test_set_max_hours_validation(app, instructor, value, message):
    with pytest.raises(ValidationError, match=message):
        services.set_max_hours(instructor.id, value)
    assert instructor.max_hours == DEFAULT_MAX_HOURS


def test_set_max_hours_only_for_instructors(app, coordinator):
    with pytest.raises(ValidationError, match="not an instructor"):
        services.set_max_hours(coordinator.id, "5")


# --- Instructor unavailability ---------------------------------------------

def test_generate_never_uses_unavailable_slots(catalog, instructor):
    # Every morning is blocked for smith, who would otherwise be placed there.
    services.save_unavailability(instructor, [f"{d}-{h}" for d in range(5) for h in range(8, 12)])
    schedule = services.generate_schedule("Fall 2026", "2026-08-24", "2026-12-11")
    mine = [s for s in schedule.sessions if s.course.instructor_id == instructor.id]
    assert len(mine) == 3 and all(s.hour >= 12 for s in mine)


def test_move_session_rejects_unavailable_slot(published, catalog, instructor):
    services.save_unavailability(instructor, ["4-17"])
    s = _session(published, catalog["db"])
    with pytest.raises(ConflictError, match="unavailable at Fri 17:00"):
        services.move_session(published.id, s.id, s.room_id, 4, 17)


def test_save_unavailability_replaces_previous_slots(app, instructor):
    services.save_unavailability(instructor, ["0-9", "1-10"])
    services.save_unavailability(instructor, ["1-10", "2-11"])
    assert instructor.blocked_slots == {(1, 10), (2, 11)}
    services.save_unavailability(instructor, [])
    assert instructor.blocked_slots == frozenset()


@pytest.mark.parametrize("slot,message", [("5-9", "Day"), ("0-18", "Hour"), ("junk", "Day")])
def test_save_unavailability_validation(app, instructor, slot, message):
    with pytest.raises(ValidationError, match=message):
        services.save_unavailability(instructor, [slot])
    assert instructor.blocked_slots == frozenset()


def test_save_unavailability_keeps_enough_free_slots(catalog, instructor):
    everything = [f"{d}-{h}" for d in range(5) for h in range(8, 18)]
    with pytest.raises(ValidationError, match="must stay free"):  # smith teaches 3 hours
        services.save_unavailability(instructor, everything)
    services.save_unavailability(instructor, everything[3:])  # exactly 3 free is allowed
    assert len(instructor.blocked_slots) == 47


# --- Preferences -----------------------------------------------------------

def test_save_preference(catalog, instructor):
    pref = services.save_preference(instructor, catalog["se"].id, PREFS)
    assert pref.days == [1, 3]
    assert pref.final_exam is True and pref.midterms == 2
    assert pref.preferred_period == "afternoon"
    # Saving again updates rather than duplicates
    pref2 = services.save_preference(instructor, catalog["se"].id, {**PREFS, "final_exam": ""})
    assert pref2.id == pref.id and pref2.final_exam is False


def test_instructor_cannot_change_course_hours(catalog, instructor):
    services.save_preference(instructor, catalog["se"].id,
                             {**PREFS, "lecture_hours": 4, "lab_hours": 3})
    assert (catalog["se"].lecture_hours, catalog["se"].lab_hours) == (2, 0)
    schedule = services.generate_schedule("Fall 2026", "2026-08-24", "2026-12-11")
    assert sum(s.course_id == catalog["se"].id for s in schedule.sessions) == 2


def test_coordinator_sets_course_hours(catalog):
    services.set_course_hours(catalog["se"].id, "3", "0")
    assert (catalog["se"].lecture_hours, catalog["se"].lab_hours) == (3, 0)
    schedule = services.generate_schedule("Fall 2026", "2026-08-24", "2026-12-11")
    assert sum(s.course_id == catalog["se"].id for s in schedule.sessions) == 3


@pytest.mark.parametrize("lecture,lab,message", [
    ("0", "0", "at least one"),
    ("11", "0", "Lecture hours"),
    ("1", "many", "Lab hours"),
])
def test_set_course_hours_validation(catalog, lecture, lab, message):
    with pytest.raises(ValidationError, match=message):
        services.set_course_hours(catalog["se"].id, lecture, lab)
    assert (catalog["se"].lecture_hours, catalog["se"].lab_hours) == (2, 0)


def test_preference_hours_do_not_change_generated_session_count(catalog, instructor):
    services.save_preference(instructor, catalog["se"].id, {**PREFS, "lecture_hours": 4})
    schedule = services.generate_schedule("Fall 2026", "2026-08-24", "2026-12-11")
    assert sum(session.course_id == catalog["se"].id and session.kind == "lecture"
               for session in schedule.sessions) == catalog["se"].lecture_hours


def test_upgrade_drops_retired_preference_hour_columns(tmp_path):
    # Databases from before Sprint 3 have these columns as NOT NULL with no database default;
    # left in place, every new preference row would fail to insert.
    url = f"sqlite:///{(tmp_path / 'old.db').as_posix()}"
    engine = create_engine(url)
    with engine.begin() as conn:
        conn.execute(text(
            "CREATE TABLE course_preference (id INTEGER PRIMARY KEY, "
            "course_id INTEGER NOT NULL UNIQUE REFERENCES course(id), "
            "lecture_hours INTEGER NOT NULL, lab_hours INTEGER NOT NULL, "
            "midterms INTEGER NOT NULL, final_exam BOOLEAN NOT NULL, venue_type VARCHAR(20), "
            "preferred_days VARCHAR(20), preferred_period VARCHAR(10) NOT NULL, "
            "updated_at DATETIME)"))
    engine.dispose()

    app = create_app({"TESTING": True, "SQLALCHEMY_DATABASE_URI": url, "SECRET_KEY": "test"})
    with app.app_context():
        try:
            columns = {c["name"] for c in inspect(db.engine).get_columns("course_preference")}
            assert not {"lecture_hours", "lab_hours"} & columns
            smith = services.register_user("smith", "secret1234", INSTRUCTOR)
            course = services.create_course("CS1", "T", 10, 1, 0, smith.id)
            assert services.save_preference(smith, course.id, PREFS).midterms == 2
        finally:
            db.session.remove()
            db.drop_all()
            db.engine.dispose()


def test_instructor_cannot_set_preferences_for_others_course(catalog, instructor):
    with pytest.raises(PermissionDenied):
        services.save_preference(instructor, catalog["ml"].id, PREFS)


@pytest.mark.parametrize("override,message", [
    ({"venue_type": "lab"}, "venue"),
    ({"preferred_period": "night"}, "time of day"),
    ({"preferred_days": ["7"]}, "Preferred day"),
])
def test_preference_validation(catalog, instructor, override, message):
    with pytest.raises(ValidationError, match=message):
        services.save_preference(instructor, catalog["se"].id, {**PREFS, **override})


# --- Schedule generation ---------------------------------------------------

def test_generate_schedule_places_every_session(catalog):
    schedule = services.generate_schedule("Fall 2026", "2026-08-24", "2026-12-11")
    assert schedule.status == DRAFT
    # 2 SE lectures + 2 ML lectures + 1 ML lab + 1 DB lecture
    assert len(schedule.sessions) == 6
    assert sum(s.kind == "lab" for s in schedule.sessions) == 1


def test_generated_schedule_satisfies_room_and_people_constraints(published, catalog):
    placements = [
        (session.day, session.hour, session.room_id, session.course_id,
         session.course.instructor_id)
        for session in published.sessions
    ]

    assert all(session.room.capacity >= session.course.enrollment
               for session in published.sessions)
    assert all(session.kind == "lab" and session.room.room_type == "lab"
               or session.kind == "lecture" and session.room.room_type != "lab"
               for session in published.sessions)
    assert len({(day, hour, room_id) for day, hour, room_id, _, _ in placements}) == len(placements)
    assert len({(day, hour, course_id) for day, hour, _, course_id, _ in placements}) == len(placements)
    instructor_slots = [(day, hour, instructor_id) for day, hour, _, _, instructor_id in placements
                        if instructor_id is not None]
    assert len(set(instructor_slots)) == len(instructor_slots)


def test_generate_uses_preferences(catalog, instructor):
    services.save_preference(instructor, catalog["se"].id, PREFS)
    schedule = services.generate_schedule("Fall 2026", "2026-08-24", "2026-12-11")
    se_sessions = [s for s in schedule.sessions if s.course_id == catalog["se"].id]
    assert {s.day for s in se_sessions} == {1, 3}
    assert all(s.hour >= 12 for s in se_sessions)


@pytest.mark.parametrize("semester,start,end,message", [
    ("", "2026-08-24", "2026-12-11", "Semester"),
    ("Fall", "bad", "2026-12-11", "Start date"),
    ("Fall", "2026-12-11", "2026-08-24", "after start"),
])
def test_generate_validates_input(catalog, semester, start, end, message):
    with pytest.raises(ValidationError, match=message):
        services.generate_schedule(semester, start, end)


def test_generate_requires_courses(app):
    with pytest.raises(ValidationError, match="at least one course"):
        services.generate_schedule("Fall", "2026-08-24", "2026-12-11")


def test_generate_reports_infeasible(catalog):
    services.create_course("BIG", "Huge class", 900, 1, 0)
    with pytest.raises(SchedulingError, match="900 seats"):
        services.generate_schedule("Fall", "2026-08-24", "2026-12-11")


# --- Manual edits ----------------------------------------------------------

def _session(schedule, course):
    return next(s for s in schedule.sessions if s.course_id == course.id)


def test_move_session_to_free_slot(published, catalog):
    s = _session(published, catalog["db"])
    moved = services.move_session(published.id, s.id, s.room_id, 4, 17)
    assert (moved.day, moved.hour) == (4, 17)


def test_move_session_rejects_hard_conflict(published, catalog):
    se1, se2 = [s for s in published.sessions if s.course_id == catalog["se"].id]
    with pytest.raises(ConflictError, match="already has a session"):
        services.move_session(published.id, se2.id, se2.room_id, se1.day, se1.hour)


def test_move_session_rejects_small_room(published, catalog):
    se = _session(published, catalog["se"])
    small = next(r for r in services.build_problem().rooms if r.capacity == 30
                 and r.room_type == "small_room")
    with pytest.raises(ConflictError, match="seats 30"):
        services.move_session(published.id, se.id, small.id, se.day, se.hour)


def test_move_session_rejects_wrong_room_type(published, catalog):
    lab_session = _session(published, catalog["ml"])
    lecture_room = next(r for r in services.build_problem().rooms
                        if r.room_type == "lecture_hall")
    with pytest.raises(ConflictError, match="lab room"):
        services.move_session(published.id, lab_session.id, lecture_room.id,
                              lab_session.day, lab_session.hour)


def test_move_session_rejects_no_overlap_conflict(published, catalog):
    services.add_no_overlap(catalog["se"].id, catalog["db"].id)
    se_session = _session(published, catalog["se"])
    db_session = _session(published, catalog["db"])
    occupied_at_target = {session.room_id for session in published.sessions
                          if (session.day, session.hour) == (se_session.day, se_session.hour)}
    available_room = next(room for room in services.build_problem().rooms
                          if room.id not in occupied_at_target
                          and room.room_type != "lab"
                          and room.capacity >= catalog["db"].enrollment)

    with pytest.raises(ConflictError, match="must not overlap"):
        services.move_session(published.id, db_session.id, available_room.id,
                              se_session.day, se_session.hour)


def test_move_session_rejects_session_from_another_schedule(catalog):
    first = services.generate_schedule("Fall 2026", "2026-08-24", "2026-12-11")
    second = services.generate_schedule("Spring 2027", "2027-01-11", "2027-05-14")
    session = first.sessions[0]

    with pytest.raises(NotFoundError, match="not in this schedule"):
        services.move_session(second.id, session.id, session.room_id, session.day, session.hour)


def test_move_session_updates_soft_penalty(published, catalog, instructor):
    services.save_preference(instructor, catalog["db"].id, {**PREFS, "preferred_days": ["0"]})
    s = _session(published, catalog["db"])
    services.move_session(published.id, s.id, s.room_id, 4, 16)
    assert published.soft_penalty >= 1
    assert s.id in services.soft_report(published)


def test_move_session_invalid_input(published, catalog):
    s = _session(published, catalog["db"])
    with pytest.raises(ValidationError, match="Day"):
        services.move_session(published.id, s.id, s.room_id, 5, 9)
    with pytest.raises(ValidationError, match="Hour"):
        services.move_session(published.id, s.id, s.room_id, 0, 20)
    with pytest.raises(NotFoundError):
        services.move_session(published.id, 9999, s.room_id, 0, 9)


def test_publish_archives_previous(published):
    newer = services.generate_schedule("Fall 2026 v2", "2026-08-24", "2026-12-11")
    services.publish_schedule(newer.id)
    assert services.published_schedule() == newer
    assert published.status == ARCHIVED


def test_delete_schedule(catalog):
    draft = services.generate_schedule("Draft", "2026-08-24", "2026-12-11")
    services.delete_schedule(draft.id)
    assert ScheduledSession.query.count() == 0


def test_cannot_delete_published_schedule(published):
    with pytest.raises(ValidationError, match="published"):
        services.delete_schedule(published.id)


# --- Change requests -------------------------------------------------------

def test_change_request_flow(published, catalog, instructor):
    s = _session(published, catalog["se"])
    req = services.create_change_request(instructor, s.id, "Please move to Thursday")
    assert req.status == "pending" and req.session == s
    services.respond_change_request(req.id, accept=True, response="Done")
    assert req.status == ACCEPTED and req.response == "Done"
    with pytest.raises(ValidationError, match="already been answered"):
        services.respond_change_request(req.id, accept=False)


def test_change_request_rejected(published, instructor):
    req = services.create_change_request(instructor, "", "General comment")
    assert req.session is None
    assert services.respond_change_request(req.id, accept=False).status == REJECTED


def test_change_request_rules(catalog, instructor):
    with pytest.raises(ValidationError, match="no published schedule"):
        services.create_change_request(instructor, None, "Hello")
    schedule = services.publish_schedule(
        services.generate_schedule("Fall", "2026-08-24", "2026-12-11").id)
    others = _session(schedule, catalog["ml"])
    with pytest.raises(PermissionDenied):
        services.create_change_request(instructor, others.id, "Move it")
    with pytest.raises(ValidationError, match="Message"):
        services.create_change_request(instructor, None, "   ")
    assert schedule.status == PUBLISHED


# --- Calendar export -------------------------------------------------------

def test_instructor_calendar(published, catalog, instructor):
    ics = services.instructor_calendar(instructor, published)
    assert ics.startswith("BEGIN:VCALENDAR\r\n") and ics.endswith("END:VCALENDAR\r\n")
    # smith teaches SE (2 lectures) + DB (1 lecture); ML belongs to jones
    assert ics.count("RRULE:FREQ=WEEKLY;UNTIL=20261211T235959") == 3
    # plus, by default, one midterm and one final for each of SE and DB
    assert ics.count("BEGIN:VEVENT") == 3 + 4
    assert "SUMMARY:CS5551 Midterm 1" in ics and "SUMMARY:CS5551 Final exam" in ics
    assert "CS5590" not in ics


def test_calendar_text_cannot_add_lines(published, catalog, instructor):
    catalog["db"].title = "Databases\r\nATTENDEE:evil@example.com"
    ics = services.instructor_calendar(instructor, published)
    assert "\r\nATTENDEE" not in ics


def test_calendar_first_occurrence_on_correct_weekday(published, catalog, instructor):
    s = _session(published, catalog["db"])
    services.move_session(published.id, s.id, s.room_id, 2, 10)  # Wednesday 10:00
    ics = services.instructor_calendar(instructor, published)
    assert "DTSTART:20260826T100000" in ics  # semester starts Mon 24 Aug -> Wed 26 Aug


def test_calendar_skips_the_class_a_midterm_replaces(published, catalog, instructor):
    midterm = next(e for e in published.exams
                   if e.kind == MIDTERM and e.course_id == catalog["db"].id)
    ics = services.instructor_calendar(instructor, published)
    assert f"EXDATE:{midterm.date:%Y%m%d}T{midterm.hour:02d}0000" in ics


def test_calendar_without_published_schedule_is_empty_but_valid(instructor):
    ics = services.instructor_calendar(instructor, None)
    assert ics.startswith("BEGIN:VCALENDAR\r\n") and ics.endswith("END:VCALENDAR\r\n")
    assert "VEVENT" not in ics


# --- Calendar subscription (story 12) ---------------------------------------------------------

def test_calendar_link_is_secret_stable_and_replaceable(instructor):
    token = services.calendar_token(instructor)
    assert len(token) >= 40 and services.calendar_token(instructor) == token
    assert services.calendar_owner(token) == instructor
    new = services.calendar_token(instructor, reset=True)
    assert new != token and services.calendar_owner(new) == instructor
    for wrong in (token, "", None):
        with pytest.raises(NotFoundError):
            services.calendar_owner(wrong)


def test_calendar_link_only_works_for_active_instructors(instructor, coordinator):
    token = services.calendar_token(instructor)
    with pytest.raises(NotFoundError):
        services.calendar_owner(services.calendar_token(coordinator))
    services.sync_accounts([{"username": "coord", "password": "secret1234", "role": COORDINATOR}])
    with pytest.raises(NotFoundError):  # smith is now locked
        services.calendar_owner(token)


# --- Notifications (story 13) -----------------------------------------------------------------

def test_publishing_notifies_every_active_instructor_once(catalog, instructor, other_instructor,
                                                          coordinator):
    other_instructor.password_hash = LOCKED_HASH
    schedule = services.generate_schedule("Fall 2026", "2026-08-24", "2026-12-11")
    services.publish_schedule(schedule.id)
    services.publish_schedule(schedule.id)  # publishing again sends nothing new
    assert [n.message for n in services.notifications(instructor)] == [
        "The Fall 2026 schedule was published. See your classes and exam dates below."]
    assert instructor.unread_notifications == 1
    assert services.notifications(other_instructor) == []
    assert services.notifications(coordinator) == []


def test_answering_a_change_request_notifies_the_instructor(published, catalog, instructor):
    request = services.create_change_request(instructor, _session(published, catalog["se"]).id,
                                             "Could this move?")
    services.mark_notifications_read(instructor)
    services.respond_change_request(request.id, False, "No room is free then.")
    latest = services.notifications(instructor)[0]
    assert latest.message == "Your change request about CS5551 lecture was rejected."
    assert not latest.read and instructor.unread_notifications == 1
    general = services.create_change_request(instructor, None, "General comment")
    services.respond_change_request(general.id, True)
    assert services.notifications(instructor)[0].message == "Your change request was accepted."
    services.mark_notifications_read(instructor)
    assert instructor.unread_notifications == 0


# --- Exam scheduling (story 14) ---------------------------------------------------------------

def _exams(schedule, kind):
    return [e for e in schedule.exams if e.kind == kind]


def test_exams_follow_preferences_and_form_defaults(catalog, instructor):
    services.save_preference(instructor, catalog["se"].id, PREFS)  # 2 midterms and a final
    services.save_preference(instructor, catalog["db"].id, {"midterms": 0})  # no exams at all
    schedule = services.generate_schedule("Fall 2026", "2026-08-24", "2026-12-11")
    # ML has no preferences, so it gets the form's defaults: one midterm and a final.
    assert Counter((e.course.code, e.kind) for e in schedule.exams) == {
        ("CS5551", MIDTERM): 2, ("CS5551", FINAL): 1, ("CS5590", MIDTERM): 1, ("CS5590", FINAL): 1}
    assert [e.label for e in _exams(schedule, MIDTERM) if e.course.code == "CS5551"] == [
        "Midterm 1", "Midterm 2"]


def test_midterms_are_class_meetings_spread_over_the_semester(catalog, instructor):
    services.save_preference(instructor, catalog["se"].id, PREFS)
    schedule = services.generate_schedule("Fall 2026", "2026-08-24", "2026-12-11")
    lectures = {(s.course_id, s.day, s.hour, s.room_id) for s in schedule.sessions
                if s.kind == "lecture"}
    for e in _exams(schedule, MIDTERM):
        assert date(2026, 8, 24) <= e.date <= date(2026, 12, 11) and e.hours == 1
        assert (e.course_id, e.date.weekday(), e.hour, e.room_id) in lectures
    first, second = (e.date for e in _exams(schedule, MIDTERM) if e.course_id == catalog["se"].id)
    assert date(2026, 9, 7) < first < date(2026, 10, 17) < second < date(2026, 12, 1)


def test_finals_are_after_classes_and_never_clash(catalog):
    services.add_no_overlap(catalog["se"].id, catalog["ml"].id)
    finals = _exams(services.generate_schedule("Fall 2026", "2026-08-24", "2026-12-11"), FINAL)
    assert len(finals) == 3
    for e in finals:
        assert date(2026, 12, 14) <= e.date <= date(2026, 12, 18)  # the week after Fri 11 Dec
        assert e.hour in services.FINAL_EXAM_STARTS and e.hours == 2
        assert e.room.capacity >= e.course.enrollment and e.room.room_type != "lab"
    for a, b in itertools.combinations(finals, 2):
        if (a.date, a.hour) == (b.date, b.hour):
            assert a.room_id != b.room_id
            assert a.course.instructor_id != b.course.instructor_id
            assert {a.course_id, b.course_id} != {catalog["se"].id, catalog["ml"].id}


def test_finals_respect_unavailable_times(catalog, instructor):
    # Busy every morning and at 14:00, so only the 15:00-17:00 final slot is free.
    services.save_unavailability(instructor, [f"{d}-{h}" for d in range(5)
                                              for h in (8, 9, 10, 11, 14)])
    schedule = services.generate_schedule("Fall 2026", "2026-08-24", "2026-12-11")
    mine = [e for e in _exams(schedule, FINAL) if e.course.instructor_id == instructor.id]
    assert len(mine) == 2 and all(e.hour == 15 for e in mine)


def test_finals_that_cannot_fit_explain_why(app, instructor):
    services.create_room("Hall", 100, "lecture_hall")
    for n in range(21):  # 21 one-hour courses fit in the week, but there are only 20 final slots
        services.create_course(f"C{n}", f"Course {n}", 10, 1, 0, instructor.id)
    with pytest.raises(SchedulingError, match="Final exams"):
        services.generate_schedule("Fall", "2026-08-24", "2026-12-11")
    assert Schedule.query.count() == 0


def test_too_few_class_meetings_for_midterms(catalog, instructor):
    services.save_preference(instructor, catalog["db"].id, {**PREFS, "midterms": 3})
    with pytest.raises(ValidationError, match="too few for 3 midterm"):
        services.generate_schedule("Short", "2026-08-24", "2026-09-04")  # DB meets twice
    assert Schedule.query.count() == 0


@pytest.mark.parametrize("start,end,message", [
    ("2026-01-01", "2027-06-01", "at most one year"),
    ("9999-12-01", "9999-12-31", "too late"),
])
def test_unworkable_semester_dates_are_rejected(catalog, start, end, message):
    with pytest.raises(ValidationError, match=message):
        services.generate_schedule("Odd", start, end)


def test_moving_a_class_moves_its_midterm(published, catalog):
    session = _session(published, catalog["db"])  # DB has one lecture a week
    used = {(s.day, s.hour) for s in published.sessions}
    day, hour = next((d, h) for d in range(5) for h in services.HOURS if (d, h) not in used)
    services.move_session(published.id, session.id, session.room_id, day, hour)
    midterm = next(e for e in _exams(published, MIDTERM) if e.course_id == catalog["db"].id)
    assert (midterm.date.weekday(), midterm.hour) == (day, hour)


def test_courses_without_finals_get_none(catalog, instructor, other_instructor):
    for teacher, key in ((instructor, "se"), (instructor, "db"), (other_instructor, "ml")):
        services.save_preference(teacher, catalog[key].id, {"midterms": 1})  # final unticked
    schedule = services.generate_schedule("Fall 2026", "2026-08-24", "2026-12-11")
    assert _exams(schedule, FINAL) == [] and len(_exams(schedule, MIDTERM)) == 3


def test_move_that_leaves_too_few_meetings_for_midterms_is_refused(catalog, instructor):
    # Mon 24 Aug - Wed 2 Sep: a Monday class meets twice; moved to Thursday it would meet once.
    services.save_preference(instructor, catalog["db"].id,
                             {"midterms": 1, "preferred_days": ["0"]})
    schedule = services.generate_schedule("Short", "2026-08-24", "2026-09-02")
    session = _session(schedule, catalog["db"])
    assert session.day == 0
    used = {(s.day, s.hour) for s in schedule.sessions}
    hour = next(h for h in services.HOURS if (3, h) not in used)
    with pytest.raises(ValidationError, match="too few for 1 midterm"):
        services.move_session(schedule.id, session.id, session.room_id, 3, hour)
    assert db.session.get(ScheduledSession, session.id).day == 0  # nothing changed


def test_room_with_an_exam_cannot_be_deleted(published):
    with pytest.raises(ValidationError, match="used in a schedule"):
        services.delete_room(published.exams[0].room_id)


# --- Command-line import of unreadable files --------------------------------------------------

@pytest.mark.parametrize("content", [
    b"name,capacity,room_type\n\xff\xfe not UTF-8\n",          # e.g. an Excel export in Latin-1
    b'name,capacity,room_type\n"' + b"x" * 200_000 + b"\n",      # a field over csv's size limit
], ids=["not-utf8", "huge-field"])
def test_import_command_reports_unreadable_csv(app, tmp_path, content):
    path = tmp_path / "rooms.csv"
    path.write_bytes(content)
    result = app.test_cli_runner().invoke(args=["import-rooms", str(path)])
    assert result.exit_code == 1 and "not a valid UTF-8 CSV file" in result.output
    assert Room.query.count() == 0


def test_course_import_rejects_nul_in_instructor_username(catalog):
    row = {"code": "CS9000", "title": "T", "enrollment": "10", "lecture_hours": "1",
           "lab_hours": "0", "instructor_username": "smi\x00th"}
    with pytest.raises(ValidationError, match="invalid character"):
        services.import_courses([row])


# --- Edits after a schedule exists (found in the Sprint 3 bug hunt) -----------------------------

def _move_to_free_slot(schedule, session):
    for day in range(len(services.DAYS)):
        for hour in services.HOURS:
            if (day, hour) != (session.day, session.hour):
                try:
                    return services.move_session(schedule.id, session.id, session.room_id,
                                                 day, hour)
                except (ConflictError, ValidationError):
                    continue
    raise AssertionError("no free slot")


def _put_beside(schedule, session, other):
    """Move `session` to the time of `other`, in any room that allows it."""
    for room in Room.query.order_by(Room.id):
        try:
            return services.move_session(schedule.id, session.id, room.id, other.day, other.hour)
        except ConflictError:
            continue
    raise AssertionError("no room free at that time")


def _midterms(schedule, course):
    return sorted((e.id, e.date, e.hour) for e in schedule.exams
                  if e.kind == MIDTERM and e.course_id == course.id)


def test_moving_a_class_leaves_other_courses_midterms_alone(published, catalog,
                                                            other_instructor):
    before = _midterms(published, catalog["ml"])
    # Dr. Jones plans next semester; the published one must not pick this up.
    services.save_preference(other_instructor, catalog["ml"].id, {**PREFS, "midterms": 3})
    _move_to_free_slot(published, next(s for s in published.sessions
                                       if s.course_id == catalog["se"].id))
    assert _midterms(published, catalog["ml"]) == before


def test_moved_course_keeps_its_midterm_count_and_events(published, catalog, instructor):
    before = _midterms(published, catalog["se"])
    services.save_preference(instructor, catalog["se"].id, {**PREFS, "midterms": 4})
    _move_to_free_slot(published, next(s for s in published.sessions
                                       if s.course_id == catalog["se"].id))
    after = _midterms(published, catalog["se"])
    assert [e[0] for e in after] == [e[0] for e in before]  # same exams, so same calendar UIDs


def test_fresh_schedules_break_no_hard_constraint(published):
    assert services.hard_problems(published) == []


def test_reassigning_a_course_cannot_double_book_an_instructor(published, catalog, instructor,
                                                               other_instructor):
    smith_class = next(s for s in published.sessions if s.course.instructor_id == instructor.id)
    ml_lecture = next(s for s in published.sessions
                      if s.course_id == catalog["ml"].id and s.kind == "lecture")
    _put_beside(published, ml_lecture, smith_class)  # fine while Dr. Jones teaches it
    with pytest.raises(ConflictError, match="already teaches"):
        services.assign_instructor(catalog["ml"].id, instructor.id)
    assert db.session.get(Course, catalog["ml"].id).instructor == other_instructor


def test_reassigning_a_course_respects_the_new_instructors_unavailability(published, catalog,
                                                                          instructor):
    ml = next(s for s in published.sessions if s.course_id == catalog["ml"].id)
    services.save_unavailability(instructor, [f"{ml.day}-{ml.hour}"])
    with pytest.raises(ConflictError, match="unavailable"):
        services.assign_instructor(catalog["ml"].id, instructor.id)


def test_reassigning_without_clashes_still_works(published, catalog, instructor):
    assert services.assign_instructor(catalog["se"].id, None).instructor is None


def test_room_import_cannot_shrink_a_room_the_published_schedule_uses(published):
    room = published.sessions[0].room
    with pytest.raises(ConflictError, match="seats 1"):
        services.import_rooms([{"name": room.name, "capacity": "1", "room_type": room.room_type}])
    assert db.session.get(Room, room.id).capacity > 1


def test_room_import_cannot_turn_a_used_lecture_room_into_a_lab(published):
    room = next(s.room for s in published.sessions if s.kind == "lecture")
    with pytest.raises(ConflictError, match="lab room"):
        services.import_rooms([{"name": room.name, "capacity": "500", "room_type": "lab"}])


def test_room_import_still_updates_rooms(published):
    services.create_room("Spare", 10, "small_room")
    services.import_rooms([{"name": "Spare", "capacity": "25", "room_type": "theater"}])
    room = Room.query.filter_by(name="Spare").one()
    assert (room.capacity, room.room_type) == (25, "theater")


def test_course_import_cannot_outgrow_the_published_rooms(published, catalog):
    with pytest.raises(ConflictError, match="students"):
        services.import_courses([{"code": "CS5551", "title": "Software Engineering",
                                  "enrollment": "2000", "lecture_hours": "2", "lab_hours": "0",
                                  "instructor_username": "smith"}])
    assert db.session.get(Course, catalog["se"].id).enrollment == 60


def test_no_overlap_rule_cannot_contradict_the_published_schedule(published, catalog, instructor):
    smith_class = next(s for s in published.sessions if s.course_id == catalog["se"].id)
    ml_lecture = next(s for s in published.sessions
                      if s.course_id == catalog["ml"].id and s.kind == "lecture")
    _put_beside(published, ml_lecture, smith_class)
    with pytest.raises(ConflictError, match="must not overlap"):
        services.add_no_overlap(catalog["se"].id, catalog["ml"].id)
    assert NoOverlap.query.count() == 0


def test_a_draft_that_no_longer_fits_cannot_be_published(catalog):
    draft = services.generate_schedule("Fall 2026", "2026-08-24", "2026-12-11")
    room = draft.sessions[0].room
    services.import_rooms([{"name": room.name, "capacity": "1", "room_type": room.room_type}])
    assert services.hard_problems(draft)
    with pytest.raises(ConflictError, match="Generate a new schedule"):
        services.publish_schedule(draft.id)
    assert draft.status == DRAFT


def test_instructor_import_does_not_check_passwords_it_keeps(app, instructor):
    services.import_instructors([{"username": "smith", "password": "old-6", "full_name": "",
                                  "max_hours": "8"}])
    assert services.authenticate("smith", "secret1234") == instructor
    with pytest.raises(ValidationError, match="Password"):  # a new account still needs one
        services.import_instructors([{"username": "newbie", "password": "old-6",
                                      "full_name": "", "max_hours": ""}])


# --- Coverage gaps (Sprint 3 bug hunt) ----------------------------------------------------------

def test_long_calendar_lines_are_folded(published, catalog, instructor):
    title = "Software Engineering für Fortgeschrittene, " * 3  # 129 characters, some 2 bytes
    catalog["se"].title = title[:120]
    db.session.commit()
    ics = services.instructor_calendar(instructor, published)
    assert all(len(line.encode("utf-8")) <= 75 for line in ics.split("\r\n"))
    unfolded = ics.replace("\r\n ", "")
    assert f"DESCRIPTION:{services._ics_text(title[:120])}\r\n" in unfolded


def test_ics_fold_never_splits_a_character():
    line = "SUMMARY:" + "€" * 40  # 3 bytes each
    parts = services._ics_fold(line).split("\r\n ")
    assert "".join(parts) == line
    assert all(len(p.encode("utf-8")) <= 74 for p in parts[1:])


@pytest.mark.parametrize("importer,rows,message", [
    ("import_instructors", [{"username": "amy", "password": "long-enough-1"}] * 2, "amy appears"),
    ("import_rooms", [{"name": "R1", "capacity": "10", "room_type": "lab"}] * 2, "R1 appears"),
    ("import_courses", [{"code": "cs1", "title": "T", "enrollment": "5", "lecture_hours": "1"}] * 2,
     "CS1 appears"),
])
def test_import_files_reject_repeated_rows(app, importer, rows, message):
    with pytest.raises(ValidationError, match=message):
        getattr(services, importer)(rows)


def test_instructor_import_refuses_a_coordinator_account(coordinator):
    with pytest.raises(ValidationError, match="coord is not an instructor"):
        services.import_instructors([{"username": "coord", "password": "long-enough-1"}])


def test_course_import_without_an_instructor(app):
    [course] = services.import_courses([{"code": "cs1", "title": "T", "enrollment": "5",
                                         "lecture_hours": "1", "instructor_username": ""}])
    assert course.instructor is None


def test_course_import_updates_courses_in_the_published_schedule(published, catalog):
    services.import_courses([{"code": "CS5551", "title": "Software Engineering II",
                              "enrollment": "60", "lecture_hours": "2", "lab_hours": "0",
                              "instructor_username": "smith"}])
    assert db.session.get(Course, catalog["se"].id).title == "Software Engineering II"


def test_change_request_about_an_old_schedules_session(published, instructor):
    old = next(s for s in published.sessions if s.course.instructor_id == instructor.id)
    draft = services.generate_schedule("Spring 2027", "2027-01-18", "2027-05-07")
    services.publish_schedule(draft.id)
    with pytest.raises(NotFoundError, match="not in the published schedule"):
        services.create_change_request(instructor, old.id, "Move this?")


def test_negative_ids_are_rejected(published):
    with pytest.raises(ValidationError, match="Room must be at least 0"):
        services.move_session(published.id, published.sessions[0].id, "-1", 0, 8)


def test_dates_can_be_passed_as_dates(catalog):
    schedule = services.generate_schedule("Fall 2026", date(2026, 8, 24), date(2026, 12, 11))
    assert schedule.start_date == date(2026, 8, 24)


def test_cli_instructor_import_reports_a_bad_file(app, tmp_path):
    path = tmp_path / "instructors.csv"
    path.write_text("username,password,full_name,max_hours\nnewbie,short,,\n", encoding="utf-8")
    result = app.test_cli_runner().invoke(args=["import-instructors", str(path)])
    assert result.exit_code != 0 and "Password must be" in result.output
