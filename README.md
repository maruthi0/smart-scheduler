# Course Scheduler

A university course-scheduling web app for the CS 5551 team project (Project 2: Event Scheduling App).

- **Coordinators** manage rooms, courses and "no-overlap" rules. They **generate a semester timetable automatically**, adjust it, publish it, and answer instructors' change requests.
- **Instructors** submit teaching preferences (midterms, final exam, venue, days, time of day) for the courses and hours the coordinators assign them. They see each instructor's hour limit, assigned hours and hours left, and mark the times they cannot teach. They view the published timetable read-only, request changes, and connect Google Calendar to synchronize their teaching events.
- The generator **always satisfies the hard constraints** (room capacity and type, no double-booking, no-overlap rules). It **satisfies as many soft constraints (preferences) as it can** and lists the ones it could not meet.

## Run it

```powershell
python -m venv .venv
.\.venv\Scripts\activate          # macOS/Linux: source .venv/bin/activate
pip install -r requirements.txt
copy .env.example .env            # macOS/Linux: cp .env.example .env, then fill in the values
flask --app run seed              # optional: demo rooms, courses and users
python run.py
```

The app will not start until `SECRET_KEY` is set in `.env` (see [Configuration](#configuration)).

Open <http://127.0.0.1:5000>. After `seed`, the demo logins are `coord` (coordinator) and `smith`, `jones`, `lee`, `patel`, `nguyen`, `brown` (instructors). Their password is `DEMO_PASSWORD` from `.env` (`password` by default).

## Accounts

There is no public registration: only pre-assigned instructors and coordinators can log in. Their usernames and passwords are in `usernames&passwords.csv`, a table with the columns `username,password,full_name,role`. **The file holds real passwords and is git-ignored, so never commit it.** Share each person's row with them privately.

```powershell
flask --app run load-accounts     # run after seed, and again whenever the file changes
flask --app run import-instructors instructors.csv
flask --app run import-rooms rooms.csv
flask --app run import-courses courses.csv
```

The command adds or updates every listed account. New accounts get the file's password, and everyone must choose their own password at first login. Existing accounts keep the password they chose, unless you add `--reset-passwords`, which puts everyone back on the file's passwords. Any account not in the file is locked: it can no longer log in and its open sessions end, but its courses and history are kept. Adding it back to the file and re-running restores it.

The Accounts section of the coordinator dashboard shows who has chosen a password. Once someone has, their password in the file stops working. Keep the file private but do not delete it: it must list everyone, because `load-accounts` locks anyone missing from it. Coordinators can reset a forgotten password from that same section.

Five failed logins for a username block it for 15 minutes, and sessions end after 2 idle hours. `seed` refuses to run when `SESSION_COOKIE_SECURE=1`, because demo accounts have known passwords.

To load accounts into a hosted database such as Render's, set `DATABASE_URL` to its external URL in your shell and run the same command on your own machine, because the file is not deployed.

To reset the data, drop and recreate the database (PostgreSQL) or delete `instance/scheduler.db` (SQLite).

CSV imports add or update records. Instructor CSV files require
`username,password,full_name,max_hours`; room files require
`name,capacity,room_type`; course files require
`code,title,enrollment,lecture_hours,lab_hours,instructor_username`.
Course instructor usernames must already exist as instructors. Empty
`instructor_username` values leave a course unassigned. The file's password is
used only for new instructors: existing ones keep their own password, and locked
accounts stay locked.

## Test

```powershell
pytest --cov=app --cov-report=term-missing
```

## Project structure

The app is a **monolith**: one Flask application, deployed and run as a single process. Inside it, the code is split into a backend and a frontend package.

```
app/
  __init__.py       application factory: wires backend + frontend together
  config.py         settings from environment variables (.env)
  backend/          data, business rules, algorithm (no routes or templates)
    models.py       SQLAlchemy models
    services.py     business rules, validation, permissions
    scheduler.py    constraint-based timetable generator (pure Python)
    seed.py         demo data (flask --app run seed)
  frontend/         what the user sees (no business rules)
    auth.py         login / role checks
    coordinator.py  coordinator pages
    instructor.py   instructor pages + Google Calendar OAuth
    templates/      Jinja HTML templates
    static/         CSS
  backend/
    calendar_sync.py OAuth token handling and Google Calendar event sync
tests/              unit + integration tests
.env.example        template for .env (the real .env is git-ignored)
docs/
  sprint1_report.md user stories, Given-When-Then acceptance criteria, test mapping
  design.md         architecture, UML, algorithm
.github/workflows/ci.yml
```

## Configuration

All settings come from environment variables. `run.py` loads them from `.env`. Copy `.env.example` to `.env`; never commit `.env`.

| Env var | Required | Purpose | Default |
|---|---|---|---|
| `SECRET_KEY` | yes | Signs the login session cookie. Generate with `python -c "import secrets; print(secrets.token_hex(32))"` | none |
| `FLASK_DEBUG` | no | `1` for auto-reload and debugger (local only) | `0` |
| `DATABASE_URL` | no | Database connection string, e.g. `postgresql://scheduler:PASSWORD@localhost:5432/scheduler` | SQLite file `instance/scheduler.db` |
| `DEMO_PASSWORD` | no | Password of the seeded demo accounts | `password` |
| `SESSION_COOKIE_SECURE` | no | `1` when served over HTTPS | `0` |
| `GOOGLE_OAUTH_CLIENT_ID` | no | Google OAuth web-client ID | none |
| `GOOGLE_OAUTH_CLIENT_SECRET` | no | Google OAuth web-client secret | none |
| `GOOGLE_OAUTH_REDIRECT_URI` | no | Exact authorized callback URL; required behind proxies | Flask-generated URL |
| `GOOGLE_CALENDAR_TIMEZONE` | no | IANA timezone used for calendar event times | `America/Chicago` |

All forms are protected against CSRF (Flask-WTF), the session cookie uses `SameSite=Lax`, and every response carries security headers, including a Content-Security-Policy that forbids inline scripts. Put page scripts in `app/frontend/static/app.js`.

### Google Calendar connection

To enable calendar synchronization, create a Google Cloud project, enable the
Google Calendar API, configure the OAuth consent screen, and create OAuth
credentials for a **Web application**. Register this callback URI as an
authorized redirect URI:

```text
https://your-host/instructor/calendar/google/callback
```

For local development, use
`http://localhost:5000/instructor/calendar/google/callback`. Put the client ID
and secret in `.env`, and set `GOOGLE_OAUTH_REDIRECT_URI` to the exact URI
registered in Google Cloud. Instructors connect from their dashboard. The app
requests event access only, stores refresh tokens encrypted using `SECRET_KEY`,
and synchronizes events when a schedule is published or a session is moved.
Changing `SECRET_KEY` requires instructors to reconnect.

## Database

The app uses **PostgreSQL** when `DATABASE_URL` is set, and falls back to a local **SQLite** file when it is empty. Tables are created automatically on start-up.

**Set up PostgreSQL once** (any PostgreSQL 14+ server, local or hosted):

```sql
-- run as the postgres superuser, e.g. psql -U postgres
CREATE ROLE scheduler LOGIN PASSWORD 'choose-a-strong-password';
CREATE DATABASE scheduler OWNER scheduler;
CREATE DATABASE scheduler_test OWNER scheduler;   -- optional, for tests
```

Then put the URL in `.env`:

```
DATABASE_URL=postgresql://scheduler:choose-a-strong-password@localhost:5432/scheduler
```

`postgres://` and `postgresql://` URLs are both accepted; the app uses the psycopg 3 driver automatically. If the password contains `@`, `:` or `/`, URL-encode it.

**Tests** use an in-memory SQLite database by default. To run them against PostgreSQL:

```powershell
$env:TEST_DATABASE_URL = "postgresql://scheduler:PASSWORD@localhost:5432/scheduler_test"
pytest
```

CI runs the suite on SQLite (Python 3.11–3.13) and on PostgreSQL 18.
