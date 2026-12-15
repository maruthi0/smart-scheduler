"""Fuzz tests: property-based testing with Hypothesis.

Hypothesis generates thousands of random and edge-case inputs (empty strings, NUL characters,
huge numbers, unusual Unicode) and shrinks any failure to the smallest input that still fails.

    pytest tests/test_fuzz.py                                  # quick: 100 inputs per target
    HYPOTHESIS_PROFILE=fuzz pytest tests/test_fuzz.py -q       # deep: 5000 inputs per target

Production runs on PostgreSQL, which rejects text longer than its column and text containing NUL,
while the tests use SQLite, which accepts both. So the properties below also check that anything
the app accepted could be stored in PostgreSQL.
"""
import io
import os

from hypothesis import HealthCheck, example, given, settings
from hypothesis import strategies as st

from app.backend import services
from app.backend.models import (
    ChangeRequest, Course, CoursePreference, Exam, NoOverlap, Notification, Room, Schedule,
    ScheduledSession, User, db,
)
from app.backend.scheduler import (
    DAYS, HOURS, Problem, RoomSpec, SchedulingError, SessionSpec, Timetable, generate,
)
from app.backend.services import ValidationError

_common = dict(deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture,
                                                     HealthCheck.too_slow])
settings.register_profile("ci", max_examples=100, **_common)
settings.register_profile("fuzz", max_examples=5000, **_common)
settings.load_profile(os.environ.get("HYPOTHESIS_PROFILE", "ci"))

MODELS = (User, Room, Course, CoursePreference, NoOverlap, Schedule, ScheduledSession,
          ChangeRequest, Exam, Notification)
ROOM_TYPES = ("theater", "lecture_hall", "small_room", "lab")

# Form and CSV values arrive as text. Mix random Unicode with values that reach deeper code.
TRICKY = ["", " ", "0", "-1", "60", "61", "2000", "2001", "1e3", "1_000", "9" * 5000, "\x00",
          "ß" * 20, "x" * 81, "lecture_hall", "lab", "theater", "small_room", "morning",
          "afternoon", "2026-08-24", "2026-12-11", "2026-02-30", "smith", "accept", "reject"]
text = st.one_of(st.text(max_size=40), st.sampled_from(TRICKY), st.integers(-5, 3000).map(str))
cell = st.one_of(st.none(), text)  # csv.DictReader gives None for a missing trailing column


def not_storable():
    """Every saved text value that PostgreSQL would refuse (too long for its column, or NUL)."""
    problems = []
    for model in MODELS:
        for row in model.query.all():
            for column in model.__table__.columns:
                value = getattr(row, column.key)
                if not isinstance(value, str):
                    continue
                limit = getattr(column.type, "length", None)
                if "\x00" in value or (limit and len(value) > limit):
                    problems.append(f"{model.__name__}.{column.key}={value[:30]!r}"
                                    f" (length {len(value)}, limit {limit})")
    return problems


def counts():
    return {model.__name__: model.query.count() for model in MODELS}


# --- 1. Input validators -----------------------------------------------------------------

@given(value=cell)
def test_int_validator_returns_in_range_or_rejects(value):
    try:
        number = services._int(value, "Hours", 0, 60)
    except ValidationError:
        return
    assert isinstance(number, int) and 0 <= number <= 60


@given(value=cell)
def test_text_validator_returns_short_text_or_rejects(value):
    try:
        result = services._text(value, "Name", 20)
    except ValidationError:
        return
    assert result == result.strip() and 0 < len(result) <= 20


# --- 2. CSV import (untrusted files) -------------------------------------------------------

def _check_import(importer, rows):
    before = counts()
    try:
        importer(rows)
    except ValidationError:
        db.session.rollback()
        assert counts() == before, "a rejected file must not change anything"
    assert not_storable() == []


@given(rows=st.lists(st.fixed_dictionaries(
    {"name": cell, "capacity": cell, "room_type": cell}), max_size=4))
def test_import_rooms_fuzz(app, rows):
    _check_import(services.import_rooms, rows)


@given(rows=st.lists(st.fixed_dictionaries(
    {"username": cell, "password": cell, "full_name": cell, "max_hours": cell}), max_size=4))
@example(rows=[{"username": "u" * 81, "password": "secret1234", "full_name": "", "max_hours": ""}])
def test_import_instructors_fuzz(app, coordinator, rows):
    _check_import(services.import_instructors, rows)


@given(rows=st.lists(st.fixed_dictionaries(
    {"code": cell, "title": cell, "enrollment": cell, "lecture_hours": cell,
     "lab_hours": cell, "instructor_username": cell}), max_size=4))
@example(rows=[{"code": "ß" * 20, "title": "Course", "enrollment": "30", "lecture_hours": "2",
                "lab_hours": "0", "instructor_username": ""}])
def test_import_courses_fuzz(app, instructor, rows):
    _check_import(services.import_courses, rows)


@given(content=st.binary(max_size=300), kind=st.sampled_from(["rooms", "instructors", "courses"]))
@example(content=b"\r\x00", kind="rooms")  # used to crash: bare \r line ending
def test_csv_upload_never_crashes(coord_client, content, kind):
    response = coord_client.post("/coordinator/import", data={
        "import_type": kind, "file": (io.BytesIO(content), "data.csv")},
        content_type="multipart/form-data")
    assert response.status_code == 302
    assert not_storable() == []


# --- 3. Instructor unavailability ("day-hour" slots from checkboxes) ------------------------

@given(slots=st.lists(st.one_of(text, st.builds("{}-{}".format, st.integers(-2, 6),
                                                  st.integers(6, 19))), max_size=60))
def test_unavailability_parser_fuzz(app, instructor, slots):
    try:
        services.save_unavailability(instructor, slots)
    except ValidationError:
        db.session.rollback()
        return
    for slot in instructor.unavailable:
        assert 0 <= slot.day < len(DAYS) and slot.hour in HOURS


# --- 4. Calendar export (course text inside an .ics file) ----------------------------------

# Written straight to the database (past the validators), so only text PostgreSQL can store: no
# NUL, and no lone surrogates (Cs), which are not valid UTF-8 and which no browser can send.
storable = st.characters(blacklist_categories=("Cs",), blacklist_characters="\x00")


@given(title=st.text(storable, max_size=60), room=st.text(storable, max_size=30))
@example(title="X\r\nEND:VEVENT\r\nBEGIN:VEVENT\r\nSUMMARY:Fake", room="R")
def test_calendar_text_cannot_inject_lines(published, instructor, title, room):
    Course.query.filter_by(code="CS5551").one().title = title
    for session in published.sessions:
        session.room.name = f"{room}{session.room.id}"  # room names are unique
    db.session.commit()
    lines = services.instructor_calendar(instructor, published).split("\r\n")
    events = (len(services.instructor_sessions(instructor, published))
              + len(services.instructor_exams(instructor, published)))
    assert lines.count("BEGIN:VEVENT") == lines.count("END:VEVENT") == events
    assert all("\n" not in line and "\r" not in line for line in lines)


# --- 5. The scheduling algorithm -------------------------------------------------------------

@st.composite
def problems(draw):
    rooms = [RoomSpec(i, f"R{i}", draw(st.integers(1, 200)), draw(st.sampled_from(ROOM_TYPES)))
             for i in range(draw(st.integers(1, 4)))]
    blocked = {t: draw(st.frozensets(st.tuples(st.integers(0, 4), st.sampled_from(HOURS)),
                                     max_size=40)) for t in (1, 2, 3)}
    sessions = []
    for course in range(1, draw(st.integers(1, 6)) + 1):
        teacher = draw(st.sampled_from([None, 1, 2, 3]))
        prefs = dict(
            enrollment=draw(st.integers(1, 200)), instructor_id=teacher,
            venue_pref=draw(st.sampled_from([None, "theater", "lecture_hall", "small_room"])),
            preferred_days=draw(st.frozensets(st.integers(0, 4))),
            preferred_period=draw(st.sampled_from(["any", "morning", "afternoon"])),
            unavailable=blocked.get(teacher, frozenset()))
        for kind, n in (("lecture", draw(st.integers(0, 3))), ("lab", draw(st.integers(0, 2)))):
            sessions += [SessionSpec(course, f"C{course}", kind, i, **prefs) for i in range(n)]
    pairs = draw(st.sets(st.frozensets(st.integers(1, 6), min_size=2, max_size=2), max_size=3))
    return Problem(rooms, sessions, pairs)


@given(problem=problems())
def test_generate_always_valid_or_explains(problem):
    try:
        result = generate(problem, max_steps=5_000)
    except SchedulingError as e:
        assert str(e)  # infeasible input must come with a reason
        return
    placed = [p.session for p in result.placements]
    assert sorted(placed, key=repr) == sorted(problem.sessions, key=repr)  # each exactly once
    timetable = Timetable(problem.no_overlap)
    for p in result.placements:
        assert timetable.hard_violations(p.session, p.room, p.day, p.hour) == [], p
        timetable.add(p)


# --- 6. Web forms (the whole HTTP path) -------------------------------------------------------

COORDINATOR_FORMS = {
    "/coordinator/rooms": ["name", "capacity", "room_type"],
    "/coordinator/courses": ["code", "title", "enrollment", "lecture_hours", "lab_hours",
                             "instructor_id"],
    "/coordinator/courses/1/hours": ["lecture_hours", "lab_hours"],
    "/coordinator/courses/1/instructor": ["instructor_id"],
    "/coordinator/instructors/2/max-hours": ["max_hours"],
    "/coordinator/rules": ["course_a_id", "course_b_id"],
    "/coordinator/schedules": ["semester", "start_date", "end_date"],
    "/coordinator/schedules/1/sessions/1/move": ["room_id", "day", "hour"],
    "/coordinator/accounts/2/reset-password": [],
}


@given(data=st.data(), path=st.sampled_from(sorted(COORDINATOR_FORMS)))
def test_coordinator_forms_never_crash(published, coord_client, data, path):
    form = {name: value for name in COORDINATOR_FORMS[path]
            if (value := data.draw(cell, label=name)) is not None}
    assert coord_client.post(path, data=form).status_code < 500  # 404 for an unknown id is fine
    assert not_storable() == []


@given(data=st.data())
def test_instructor_forms_never_crash(published, instructor_client, data):
    form = {"midterms": data.draw(cell), "final_exam": data.draw(cell),
            "venue_type": data.draw(cell), "preferred_period": data.draw(cell),
            "preferred_days": data.draw(st.lists(text, max_size=6))}
    form = {k: v for k, v in form.items() if v is not None}
    assert instructor_client.post("/instructor/courses/1/preferences", data=form).status_code < 500
    assert instructor_client.post("/instructor/requests", data={
        "session_id": data.draw(cell) or "", "message": data.draw(text)}).status_code < 500
    assert not_storable() == []


@given(username=text, password=text)
def test_login_never_crashes(client, instructor, username, password):
    assert client.post("/login", data={"username": username, "password": password}
                       ).status_code < 500
