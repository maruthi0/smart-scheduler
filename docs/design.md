# Design Document — Course Scheduler

All diagrams are written in [Mermaid](https://mermaid.js.org/). GitHub renders them automatically. To export a PNG for a report, paste a diagram into <https://mermaid.live>.

## 1. Architecture

The app is a **monolith**: a single Flask application that is built, tested and deployed as one unit. A monolith suits a team of 3–4 and a one-semester project: one codebase, one process, no network calls between parts. Inside it, the code is split into two packages:

- **`app/frontend/`**: routes (Flask blueprints), Jinja templates and CSS. It handles HTTP and rendering only.
- **`app/backend/`**: models, business rules (`services.py`) and the scheduling algorithm. It has no routes or templates.

The frontend calls the backend and never the other way round. The scheduling algorithm has **no** Flask or database imports. `app/__init__.py` (the application factory) wires the two together, and `app/config.py` reads all settings from environment variables.

```mermaid
flowchart TB
    subgraph Frontend["app/frontend (Flask blueprints + Jinja templates + CSS)"]
        AUTH["auth.py<br/>login · roles"]
        COORD["coordinator.py<br/>rooms · courses · rules · schedules · requests"]
        INST["instructor.py<br/>preferences · timetable · requests · exams · notifications · .ics"]
        FEEDS["feeds.py<br/>calendar subscription (secret link, no login)"]
    end
    subgraph Backend["app/backend (business logic + data)"]
        SVC["services.py<br/>validation · permissions · persistence"]
        ALG["scheduler.py<br/>constraint solver (pure Python)"]
        ORM["models.py (SQLAlchemy)"]
    end
    DB[("PostgreSQL 18<br/>(SQLite fallback)")]
    ENV[/".env → config.py"/]
    Coordinator((Coordinator)) --> COORD
    Instructor((Instructor)) --> INST
    Coordinator --> AUTH
    Instructor --> AUTH
    CalApp((Calendar app)) --> FEEDS
    AUTH --> SVC
    FEEDS --> SVC
    COORD --> SVC
    INST --> SVC
    SVC --> ALG
    SVC --> ORM --> DB
    ENV -.-> Frontend
    ENV -.-> Backend
```

**Why this design**
- **The algorithm is isolated.** `scheduler.py` works on plain dataclasses (`RoomSpec`, `SessionSpec`, `Problem`), so it can be unit-tested exhaustively and swapped for a better solver later without touching the web code.
- **The service layer owns the rules.** Routes only translate HTTP requests into service calls and exceptions into flash messages or status codes (400/403/404).
- **Roles are enforced per blueprint.** Each blueprint's `before_request` calls `require_role`, so every coordinator route is protected, including any added later.

### Configuration and security

| Concern | How it is handled | Where |
|---|---|---|
| Secrets | `SECRET_KEY` comes from `.env` (git-ignored). The app refuses to start if it is missing. `.env.example` documents every setting. | `app/config.py`, `run.py` |
| CSRF | Every POST form carries a `csrf_token`; requests without it are rejected with 400. | `CSRFProtect` in `app/__init__.py`, all templates |
| Debug mode | Taken from `FLASK_DEBUG`, never hardcoded. | `run.py` |
| Session cookie | `HttpOnly` (Flask default), `SameSite=Lax`, `Secure` when `SESSION_COOKIE_SECURE=1`. | `app/config.py` |
| Accounts | Pre-assigned, with no public registration. `usernames&passwords.csv` (git-ignored) lists them in plain text; `flask --app run load-accounts` stores only salted hashes and locks any account not listed. Assigned passwords must be changed at first login. | `app/__init__.py`, `services.sync_accounts`, `auth.load_current_user` |
| Login throttling | Five failed logins for a username block it for 15 minutes, including for usernames that do not exist. | `services.authenticate` |
| Session validity | Each session stores a token derived from the password hash, so changing, resetting or locking a password ends other sessions. Sessions expire after 2 idle hours. | `models.User.session_token`, `auth.load_current_user`, `app/config.py` |
| Response headers | Content-Security-Policy without inline scripts, `nosniff`, `Referrer-Policy`, HSTS over HTTPS, and `no-store` on pages for logged-in users. | `app/__init__.py` |
| Dependency scanning | `pip-audit` runs in CI. | `.github/workflows/ci.yml` |
| Passwords | Stored as salted hashes (Werkzeug). | `app/backend/models.py` |
| Dependencies | Exact versions pinned. | `requirements.txt` |
| Database | PostgreSQL via `DATABASE_URL` (psycopg 3 driver), with its own least-privilege `scheduler` role. SQLite is used when `DATABASE_URL` is empty. | `app/config.py`, `.env` |

### Design patterns
| Pattern | Where |
|---|---|
| Application Factory | `create_app()` in `app/__init__.py` |
| Service Layer | `services.py` |
| Strategy-ready solver | `scheduler.generate(problem)`: any function that takes a `Problem` and returns a `Result` can replace it |
| Data Transfer Objects | frozen dataclasses in `scheduler.py` |
| Template inheritance / macro | `base.html`, `_timetable.html` |
| Exception translation | `NotFoundError` → 404, `PermissionDenied` → 403, `ValidationError`/`ConflictError`/`SchedulingError` → flashed message |

## 2. Class Diagram

The production code has 25 classes in three groups. Together, the three diagrams below show every class, attribute and method in `app/`. Python modules made only of functions (the service layer, the web blueprints, the app factory) are drawn as classes with a stereotype (`<<module>>`, `<<blueprint>>`) and their functions as operations. A leading `-` marks a private function (named with `_` in the code).

### 2.1 Domain model (`app/backend/models.py`)

All twelve classes are SQLAlchemy models (they extend `db.Model`) and map one-to-one to database tables. Methods without parameters are read-only properties.

```mermaid
classDiagram
    direction LR
    class User {
        +int id
        +str username
        +str full_name
        +str role
        +str password_hash
        +datetime created_at
        +int max_hours
        +bool must_change_password
        +str calendar_token
        +display_name() str
        +assigned_hours() int
        +hours_left() int
        +blocked_slots() set
        +is_locked() bool
        +session_token() str
        +is_coordinator() bool
        +unread_notifications() int
        +set_password(password)
        +check_password(password) bool
    }
    class Unavailability {
        +int instructor_id
        +int day
        +int hour
    }
    class LoginAttempt {
        +str username
        +int failures
        +datetime last_failure
    }
    class Room {
        +int id
        +str name
        +int capacity
        +str room_type
    }
    class Course {
        +int id
        +str code
        +str title
        +int enrollment
        +int lecture_hours
        +int lab_hours
        +int instructor_id
    }
    class CoursePreference {
        +int id
        +int course_id
        +int lecture_hours
        +int lab_hours
        +int midterms
        +bool final_exam
        +str venue_type
        +str preferred_days
        +str preferred_period
        +datetime updated_at
        +days() list
    }
    class NoOverlap {
        +int id
        +int course_a_id
        +int course_b_id
    }
    class Schedule {
        +int id
        +str semester
        +date start_date
        +date end_date
        +str status
        +int soft_penalty
        +datetime created_at
    }
    class ScheduledSession {
        +int id
        +int schedule_id
        +int course_id
        +int room_id
        +int day
        +int hour
        +str kind
    }
    class ChangeRequest {
        +int id
        +int schedule_id
        +int session_id
        +int instructor_id
        +str message
        +str status
        +str response
        +datetime created_at
    }
    class Exam {
        +int id
        +int schedule_id
        +int course_id
        +int room_id
        +str kind
        +int number
        +date date
        +int hour
        +int hours
        +label() str
    }
    class Notification {
        +int id
        +int user_id
        +str message
        +bool read
        +datetime created_at
    }

    User "1" --> "*" Course : teaches
    User "1" *-- "*" Unavailability : marks unavailable
    Course "1" *-- "0..1" CoursePreference
    NoOverlap "*" --> "2" Course : must not overlap
    Schedule "1" *-- "*" ScheduledSession
    ScheduledSession "*" --> "1" Course
    ScheduledSession "*" --> "1" Room
    Schedule "1" *-- "*" ChangeRequest
    ChangeRequest "*" --> "1" User : sent by
    ChangeRequest "*" --> "0..1" ScheduledSession : about
    Schedule "1" *-- "*" Exam
    Exam "*" --> "1" Course
    Exam "*" --> "1" Room
    User "1" *-- "*" Notification : receives
    note for LoginAttempt "Keyed by username (no link to User), so unknown usernames are throttled too"
```

### 2.2 Scheduling algorithm (`app/backend/scheduler.py`)

The solver has no Flask or database imports. `RoomSpec`, `SessionSpec` and `Placement` are frozen (immutable) dataclasses; `Problem` and `Result` are plain dataclasses.

```mermaid
classDiagram
    direction LR
    class RoomSpec {
        <<frozen dataclass>>
        +int id
        +str name
        +int capacity
        +str room_type
    }
    class SessionSpec {
        <<frozen dataclass>>
        +int course_id
        +str course_code
        +str kind
        +int index
        +int enrollment
        +int instructor_id
        +str venue_pref
        +frozenset preferred_days
        +str preferred_period
        +frozenset unavailable
    }
    class Placement {
        <<frozen dataclass>>
        +SessionSpec session
        +RoomSpec room
        +int day
        +int hour
    }
    class Problem {
        <<dataclass>>
        +list rooms
        +list sessions
        +list no_overlap
        +int days
        +list hours
        +slots() list
    }
    class Result {
        <<dataclass>>
        +list placements
        +list soft_violations
        +penalty() int
    }
    class Timetable {
        +set no_overlap
        +list placements
        -dict _by_slot
        -dict _by_course
        +add(placement)
        +remove(placement)
        +hard_violations(session, room, day, hour) list
        +soft_violations(session, room, day, hour) list
    }
    class SchedulingError {
        <<exception>>
    }
    class scheduler {
        <<module>>
        +slot_label(day, hour) str
        +room_suits(session, room) bool
        +evaluate_soft(timetable) list
        +check_capacity(problem)
        +generate(problem, max_steps) Result
    }
    Problem o-- "*" RoomSpec
    Problem o-- "*" SessionSpec
    Placement --> "1" SessionSpec
    Placement --> "1" RoomSpec
    Timetable o-- "*" Placement
    Result o-- "*" Placement
    scheduler ..> Problem : reads
    scheduler ..> Timetable : builds
    scheduler ..> Result : returns
    scheduler ..> SchedulingError : raises
    Exception <|-- SchedulingError
```

### 2.3 Layers: web blueprints, service layer and app factory

`app_factory` is `app/__init__.py`. Arrows show which layer calls which; all five service exceptions extend Python's `Exception`. The blueprints only call the service layer; the service layer owns every business rule and is the only code that touches both the models and the solver. Service exceptions become HTTP responses in one place each: `errors.register_error_pages` maps `NotFoundError` → 404 and `PermissionDenied` → 403 for the whole app, `auth.login` maps `TooManyAttempts` → 429, and the blueprints show `ValidationError` and `ConflictError` as a flashed error message.

```mermaid
classDiagram
    direction TB
    class auth {
        <<blueprint>>
        +load_current_user()
        +require_role(role)
        +home()
        +login()
        +change_password()
        +logout()
        -_start_session(user)
    }
    class coordinator {
        <<blueprint>>
        +only_coordinators()
        +dashboard() / rooms() / courses() / workload() / passwords()
        +import_csv()
        +add_room() / delete_room()
        +add_course() / assign_instructor() / set_course_hours() / delete_course()
        +set_max_hours() / reset_password()
        +add_rule() / delete_rule()
        +generate() / view_schedule() / move_session() / publish() / delete_schedule()
        +requests() / respond()
        -_run() / _back() / _warn_if_over_limit()
    }
    class instructor {
        <<blueprint>>
        +only_instructors()
        +dashboard()
        +preferences(course_id)
        +availability()
        +schedule()
        +create_request()
        +calendar()
        +read_notifications()
        +reset_calendar_link()
    }
    class feeds {
        <<blueprint>>
        +calendar(token)
    }
    class errors {
        <<module>>
        +register_error_pages(app)
        -_page(code)
    }
    class services {
        <<module>>
        +register_user() / authenticate() / change_password()
        +accounts() / reset_password() / sync_accounts()
        +import_instructors() / import_rooms() / import_courses()
        +instructors() / workloads() / set_max_hours()
        +create_room() / delete_room()
        +create_course() / assign_instructor() / set_course_hours() / delete_course()
        +add_no_overlap() / delete_no_overlap()
        +instructor_course() / save_preference() / save_unavailability()
        +build_problem() / generate_schedule() / get_schedule() / soft_report()
        +move_session() / publish_schedule() / delete_schedule() / published_schedule()
        +instructor_sessions() / timetable_grid()
        +create_change_request() / respond_change_request()
        +instructor_exams() / finals_week()
        +notifications() / mark_notifications_read()
        +instructor_calendar() / calendar_token() / calendar_owner()
        -_schedule_midterms() / _schedule_finals() / _class_meetings() / _exam_plan()
        -_schedule_courses() / _first_date() / _notify()
        -_int() / _text() / _date() / _hours() / _valid_account()
        -_room_spec() / _session_spec() / _no_overlap_pairs() / _placement() / _timetable() / _ics_text()
    }
    class app_factory {
        <<module>>
        +create_app(config) Flask
        +seed / load-accounts / import-instructors / import-rooms / import-courses (CLI)
        -_add_missing_columns() / _add_security_headers(response)
    }
    class config {
        <<module>>
        +load_config(app, overrides)
        -_flag(name) / _with_driver(url)
    }
    class models {
        <<module, see 2.1>>
    }
    class scheduler {
        <<module, see 2.2>>
    }
    class ValidationError {
        <<Exception subclass>>
    }
    class NotFoundError {
        <<Exception subclass>>
    }
    class PermissionDenied {
        <<Exception subclass>>
    }
    class TooManyAttempts {
        <<Exception subclass>>
    }
    class ConflictError {
        <<Exception subclass>>
        +list reasons
    }

    app_factory ..> config : uses
    app_factory ..> auth : registers
    app_factory ..> coordinator : registers
    app_factory ..> instructor : registers
    app_factory ..> feeds : registers
    app_factory ..> errors : registers
    feeds ..> services
    auth ..> services
    coordinator ..> services
    instructor ..> services
    services ..> models : reads/writes
    services ..> scheduler : calls generate()
    services ..> ValidationError : raises
    services ..> NotFoundError : raises
    services ..> PermissionDenied : raises
    services ..> TooManyAttempts : raises
    services ..> ConflictError : raises
    errors ..> NotFoundError : 404
    errors ..> PermissionDenied : 403
    auth ..> TooManyAttempts : 429
```

## 3. Use-Case Diagram

```mermaid
flowchart LR
    C((Coordinator))
    I((Instructor))
    G[(Google Calendar)]
    subgraph System["Course Scheduler"]
        U1([Log in])
        U2([Manage rooms])
        U3([Manage courses & instructors])
        U4([Define no-overlap rules])
        U5([Submit preferences and availability])
        U6([Generate schedule])
        U7([Adjust session])
        U8([Publish schedule])
        U9([View timetable])
        U10([Send change request])
        U11([Answer change request])
        U12([Export calendar .ics])
        U13([Subscribe to calendar link])
        U14([Read notifications])
        U15([Schedule midterms and finals])
        HC([Check hard constraints])
    end
    C --- U1 & U2 & U3 & U4 & U6 & U7 & U8 & U11
    I --- U1 & U5 & U9 & U10 & U12 & U13 & U14
    U12 -.-> G
    G -. refreshes .-> U13
    U6 -. include .-> HC
    U6 -. include .-> U15
    U15 -. include .-> HC
    U7 -. include .-> HC
```

## 4. Sequence Diagram — Generate a Schedule

```mermaid
sequenceDiagram
    actor C as Coordinator
    participant R as coordinator.generate
    participant S as services
    participant A as scheduler
    participant DB as Database
    C->>R: POST /coordinator/schedules (semester, dates)
    R->>S: generate_schedule(...)
    S->>S: validate name and dates
    S->>DB: load rooms, courses + preferences, rules
    S->>A: generate(Problem)
    A->>A: check_capacity() (fail fast)
    alt impossible
        A-->>S: SchedulingError("No room can host ...")
        S-->>R: raise
        R-->>C: dashboard + error message
    else feasible
        A->>A: backtracking search (most-constrained first,<br/>least soft penalty first)
        A-->>S: Result(placements, soft_violations)
        S->>DB: INSERT Schedule + ScheduledSessions (draft)
        S->>S: midterms: one class meeting each, spread over the semester
        S->>A: generate(finals Problem, 2-hour slots in finals week)
        A-->>S: Result (or SchedulingError "Final exams: ...")
        S->>DB: INSERT Exams, COMMIT (all or nothing)
        R-->>C: timetable with ⚠ on unmet preferences, and the exam list
    end
```

## 5. Sequence Diagram — Change Request

```mermaid
sequenceDiagram
    actor I as Instructor
    actor C as Coordinator
    participant App
    I->>App: POST /instructor/requests (session, message)
    App-->>I: "Change request sent" (pending)
    C->>App: GET /coordinator/ → "1 change request waiting"
    C->>App: POST move session (optional)
    App-->>C: accepted, or refused with a hard-constraint reason
    C->>App: POST respond (accept/reject + reply)
    I->>App: GET /instructor/ → sees status + reply
```

## 6. Scheduling Algorithm

**Model.** The week has 5 days × 10 one-hour slots, 50 slots in total. Each lecture hour or lab hour of a course is one *session*, and the solver assigns every session a *(room, day, hour)*.

| | Constraint | Checked in |
|---|---|---|
| H1 | room capacity ≥ enrollment | `room_suits`, `hard_violations` |
| H2 | labs only in lab rooms; lectures never in lab rooms | `room_suits`, `hard_violations` |
| H3 | a room holds one session per slot | `hard_violations` |
| H4 | an instructor teaches one session per slot | `hard_violations` |
| H5 | a course has at most one session per slot | `hard_violations` |
| H6 | no-overlap course pairs never share a slot | `hard_violations` |
| H7 | an instructor is never placed in a slot they marked unavailable | `hard_violations`, `check_capacity` |
| S1 | preferred days | `soft_violations` |
| S2 | preferred period (morning < 12:00 ≤ afternoon) | `soft_violations` |
| S3 | preferred venue type (lectures) | `soft_violations` |
| S4 | a course's sessions on different days | `soft_violations` |

**Search.**
1. `check_capacity` rejects inputs that are obviously impossible, before any search. Examples: no room is big enough, an instructor has more sessions than there are slots, or there are more lecture sessions than rooms × slots.
2. Sessions are ordered **most-constrained first**: fewest suitable rooms, then largest enrollment.
3. For each session, every legal (room, slot) is scored by the number of soft violations it would cause. Candidates are tried from lowest score upward. Ties go to the **least-busy slot**, then the **least-busy day**, so classes spread evenly over the week, and then to the **smallest suitable room**, which keeps large rooms free for large classes. *(Sprint 3 improvement: before, ties went to the earliest slot, which packed the whole week into Monday–Wednesday mornings.)*
4. If a session has no legal placement, the solver **backtracks**. A step limit (100,000 by default) stops pathological inputs from running forever.

**Pseudo-code.**

```text
GENERATE(problem):
    CHECK_CAPACITY(problem)                 -- fail fast on input that can never fit
    for each session s:
        suitable[s] ← rooms that fit s (big enough, right type), smallest first
    order ← sessions sorted by (fewest suitable rooms, then largest enrollment)
    timetable ← empty;  steps ← 0
    if not PLACE(0):
        fail "no timetable satisfies all hard constraints (could not place <session>)"
    return timetable and the list of preferences it could not meet

PLACE(i):
    if i = number of sessions: return true  -- every session placed
    for each (room, day, hour) in CANDIDATES(order[i]):
        steps ← steps + 1
        if steps > 100 000: fail "search limit reached"
        put order[i] in (room, day, hour)
        if PLACE(i + 1): return true
        take order[i] back out              -- backtrack
    return false

CANDIDATES(s):
    options ← every (room in suitable[s], slot in the week) that breaks no hard constraint H1–H7
    sort options by (soft violations it would cause, sessions already in that slot,
                     sessions already on that day, room size, day, hour)
    return options
```

This is a greedy best-first search with backtracking. It **guarantees** that every hard constraint holds, and it tries to minimise soft violations without guaranteeing the global minimum. A future version could add a local-search improvement pass (e.g. simulated annealing over the soft penalty).

**Complexity.** Scoring the candidates for one session costs O(rooms × slots × sessions in that slot). Without backtracking, a department-sized input (about 20 courses and 60 sessions) is solved in well under a second.

### Exam scheduling (story 14)

Exams come from each course's preferences (number of midterms, final exam yes/no). A course whose instructor saved no preferences gets the preference form's defaults: one midterm and a final.

- **Midterms** are held in one of the course's own class meetings (its lectures, or its labs if it has no lectures). The solver lists every meeting of the semester in date order and picks meetings evenly spaced through it: midterm *k* of *n* is meeting number ⌊k·M/(n+1)⌋ of the *M* meetings. Because the class timetable already satisfies H1–H7, a midterm can never clash with anything. A move of the class moves its midterm, and if the semester has too few meetings for the midterms the coordinator gets an error naming the course.
- **Finals** are two hours long, in the week after the last day of classes, at 08:00, 10:00, 13:00 or 15:00. They are a second `Problem` for the **same solver**: one session per course, the four start times as the "hours", and each instructor's unavailable hours mapped onto the two-hour slots they overlap. So H1–H7 hold for finals too (big enough room of the right type, no room, instructor or no-overlap clash, never when the instructor is unavailable), and instructors' preferred days and time of day are honoured where possible.
- Generation is **all or nothing**: if the finals cannot be placed, the class schedule is not saved either, and the message says why ("Final exams: ...").

```text
SCHEDULE_EXAMS(schedule):
    for each course in the schedule:
        n ← preferred midterms (default 1);  M ← class meetings in the semester, in time order
        if M ≤ n: fail "<course> meets only M times, too few for n midterms"
        for k in 1..n: midterm k ← meeting[⌊k·M/(n+1)⌋]            -- same room and hour as the class
    finals ← GENERATE(Problem(rooms, one session per course with a final,
                              hours = {08, 10, 13, 15}, days = Mon–Fri of finals week))
```

## 7. Testing Strategy

| Level | File | What / technique |
|---|---|---|
| Unit (algorithm) | `tests/test_scheduler.py` | Every hard and soft constraint; boundary values (enrollment = capacity vs. capacity + 1, 50 sessions in 50 slots); infeasible inputs |
| Unit (services) | `tests/test_services.py` | Validation (equivalence partitions), permissions, persistence, publishing, change requests, .ics content, exam scheduling (midterms in class meetings, clash-free finals, unavailable times), notifications and the calendar link |
| Integration | `tests/test_routes.py` | Flask test client covering HTTP → service → DB, role access (403/302), what the user sees |
| Smoke | `tests/test_seed.py` | The demo data always produces a valid schedule |
| Security | `tests/test_security.py` | Missing secrets stop start-up, settings come from the environment, CSRF rejects forms without a token |
| Fuzz (property-based) | `tests/test_fuzz.py` | Hypothesis generates random and edge-case input for the validators, CSV import, slot parser, .ics export, the scheduler and every form; checks for no crash, no hard-constraint violation and nothing PostgreSQL would refuse. Results and bugs found: [fuzzing.md](fuzzing.md) |
| CI | `.github/workflows/ci.yml` | Python 3.11–3.13 on SQLite, plus Python 3.13 on PostgreSQL 18, on every push and PR; fails if coverage drops below 85% |

## 8. Extensibility

The code grew from 11 user stories in Sprint 1 to all 20 by the end of Sprint 3. Each new story was added mostly by **adding** code (a model, a service function, a route, a template) rather than changing existing code. The table shows what each later story touched, taken from the git history.

| Story | Added (new code) | Changed (existing code) | Not touched |
|---|---|---|---|
| 15 Instructor unavailability | `Unavailability` model; `services.save_unavailability`; `instructor.availability` route and template | `SessionSpec` gained one field (`unavailable`); `Timetable.hard_violations` gained one 2-line check (H7); `check_capacity` counts free slots per instructor | `scheduler.generate()`, all other constraints, the coordinator pages |
| 17 Instructor workload | `services.workloads`, `services.set_max_hours`; `_workload.html` partial; `workload` page | `User` gained `max_hours`; `_add_missing_columns` adds the column to existing databases without losing data | the solver |
| 18 Account security | `LoginAttempt` model; `change_password`, `reset_password`; security-header hook | `authenticate` (throttling), `auth.load_current_user` (session token, forced password change) | the solver, the scheduling services |
| 19 CSV import | `import_instructors`, `import_rooms`, `import_courses`; 3 CLI commands; `coordinator.import_csv` | none: the importers reuse the existing validators (`_valid_account`, `_text`, `_int`, `_hours`) | models, the solver |
| 20 Coordinator navigation | `rooms`, `courses`, `workload`, `passwords` routes and templates | `base.html` menu; `coordinator._back(page)` gained a page argument, so each form returns to its own page | services, models, the solver |
| UMKC demo data (Sprint 3) | none | `seed.py` data only | all application code |
| Spread classes over the week (Sprint 3) | one regression test | the sort key inside `generate()`'s `candidates()` (slot and day load added before room size) | every constraint check, the services, the web layer |
| 12 Calendar sync | `feeds` blueprint (one route); `User.calendar_token`; `services.calendar_token`, `calendar_owner` | `instructor_calendar` accepts "no published schedule" (empty calendar) and adds refresh hints; `NEW_USER_COLUMNS` gained one entry | the solver, the coordinator pages |
| 13 Notifications | `Notification` model; `services._notify`, `notifications`, `mark_notifications_read`; one route and a dashboard card | `publish_schedule` and `respond_change_request` each gained one `_notify` call; the menu shows the unread count | the solver, the models of other stories |
| 14 Exam scheduling | `Exam` model; `_schedule_midterms`, `_schedule_finals`, `instructor_exams`; `_exams.html` partial | `generate_schedule` calls the two exam functions; `move_session` re-places midterms; `delete_room` also checks exams; the calendar adds exam events | **`scheduler.generate()`**: finals reuse it unchanged as a second `Problem` with two-hour slots |

**Open for extension, closed for modification**

- **The solver** (`scheduler.generate`). It only sees a `Problem` and returns a `Result`, so new constraints, new kinds of data and a different solver can be added without changing it. Adding H7 proved this: `generate()` was not edited. Any function with the signature `Problem → Result` can replace it (Strategy-ready).
- **The service layer** (`services.py`). New features are new functions. The validators (`_text`, `_int`, `_date`, `_hours`, `_valid_account`) are reused, so every entry point (web forms, CSV upload, CLI) applies the same rules.
- **Role checks.** Each blueprint checks the role once in `before_request`, so every route added later (for example the four new coordinator pages in story 20) is protected automatically.
- **Error handling.** `errors.register_error_pages` maps `NotFoundError` and `PermissionDenied` to 404 and 403 for the whole app, so new routes need no error code of their own.
- **Templates.** Pages extend `base.html`; the timetable grid (`_timetable.html`) and the workload table (`_workload.html`) are shared partials used on several pages.
- **The database schema.** New columns on existing tables are added at start-up by `_add_missing_columns`, so a deployed database is upgraded in place.

**Where the design is not yet closed**

- **`Timetable.hard_violations` and `soft_violations`** are chains of `if` checks. A new constraint still means editing these two methods. Making each constraint a separate object with a `check(...)` method, and keeping a list of them, would let constraints be added without editing the solver at all.
- **`services.py`** is one 825-line module. It is easy to extend, but splitting it by area (accounts, catalog, scheduling and exams, requests and notifications, calendar) would make each part easier to read and review.

## 9. User-Interface Design

The app is a server-rendered website (Flask + Jinja templates + one stylesheet, no JavaScript framework). It has two roles, and each sees only its own menu. Screenshots were taken with the demo data (`flask --app run seed`).

**Layout used on every page.** A dark header band holds the logo, the signed-in user with their role, and *Change password* / *Log out*. When logged in, the role's menu sits on its own row below; the current page is highlighted. Below the band, each page has a title and key figures, then white cards with one task each. Every page extends `base.html`, so the header, menu and messages look the same everywhere.

**Feedback.** Every action ends with a message at the top of the page: green for success, red for an error, with the reason (for example *"Flarsheim 310 is already booked at Mon 09:00"*). Forms are validated on the server, so the same rules apply to the web form, the CSV upload and the command line.

| Screen | Who | Purpose |
|---|---|---|
| ![Login](images/ui-01-login.jpg) | everyone | **Log in.** Only pre-assigned accounts; no public registration. The left side explains the product with a small animated timetable. |
| ![Coordinator dashboard](images/ui-02-coordinator-dashboard.jpg) | coordinator | **Dashboard.** Key figures (schedules, waiting requests), CSV import, *Generate a semester schedule*, and the list of draft, published and archived schedules. |
| ![Generated schedule](images/ui-03-schedule-draft.jpg) | coordinator | **Schedule.** The week as a grid (Mon–Fri × 08:00–17:00). Each session shows course, kind, room and instructor; unmet preferences are marked ⚠ with the reason on hover. *Publish* and *Delete* are at the top, and *Adjust sessions* below the grid moves one session at a time, refusing any move that breaks a hard constraint. |
| ![Rooms](images/ui-04-rooms.jpg) | coordinator | **Rooms.** Add a room (name, capacity, type) and see the room list. |
| ![Courses and rules](images/ui-05-courses-rules.jpg) | coordinator | **Courses & rules.** Add courses, change hours and instructor in place, and add "must not overlap" rules between courses. |
| ![Workload](images/ui-06-workload.jpg) | coordinator | **Instructor workload.** Each instructor's hour limit (editable), assigned hours, hours left and unavailable slots. |
| ![Change requests](images/ui-07-change-requests.jpg) | coordinator | **Change requests.** Instructors' requests with *Accept* / *Reject* and an optional reply. |
| ![Instructor dashboard](images/ui-08-instructor-dashboard.jpg) | instructor | **My courses.** The instructor's courses, links to their preferences, the workload of every instructor (read-only), change requests and the *Add to my calendar* (.ics) link. |
| ![Preferences](images/ui-09-preferences.jpg) | instructor | **Preferences** for one course: midterms, final exam, venue type, preferred days and time of day. Hours are shown but set by the coordinator. |
| ![Availability](images/ui-10-availability.jpg) | instructor | **Availability.** A week grid of checkboxes; ticked slots are never used for this instructor. |
| ![Instructor timetable](images/ui-11-instructor-timetable.jpg) | instructor | **Timetable.** The published schedule, read-only, with the instructor's own sessions highlighted and everyone else's faded. |
| ![Notifications](images/ui-13-notifications.jpg) | instructor | **Notifications.** A card at the top of *My courses* and a count on the menu tell the instructor when a schedule is published or a change request is answered. *Mark all as read* clears them. |
| ![Exams](images/ui-14-exams.jpg) | both | **Exams.** Every midterm and final with date, time, room and instructor, on the coordinator's schedule page and the instructor's timetable (own exams highlighted); *My courses* lists the instructor's own exams. |
| ![Calendar sync](images/ui-15-calendar-sync.jpg) | instructor | **Keep your calendar in sync.** A private subscription link with one-click buttons for Google Calendar and for Outlook/Apple Calendar. The calendar app re-reads the link, so moved classes, new schedules and exams appear without importing again. *Make a new link* cancels a leaked link. |
| ![Phone layout](images/ui-12-mobile.jpg) | both | **Phone layout.** The header and menu wrap, cards stack, and wide tables scroll inside their card instead of the page. |

**Design decisions**
- **Role-based screens.** Coordinators edit; instructors only view the schedule and ask for changes, as the brief requires ("instructors should not modify the schedule").
- **Show the constraint, not just the result.** The grid marks unmet preferences, and refused moves say which hard constraint they would break, so coordinators can explain trade-offs.
- **Accessibility.** A *Skip to content* link, real `<label>`s on every input, `aria-current` on the current menu item, `role="alert"`/`role="status"` on messages, visible keyboard focus, and animations turned off for users who ask for reduced motion.
- **Security in the UI.** Every form carries a CSRF token; the pages use no inline scripts, so a strict Content-Security-Policy can block injected code.
