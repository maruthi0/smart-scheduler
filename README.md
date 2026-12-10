# Course Scheduler

A university course-scheduling web app for the CS 5551 team project (Project 2: Event Scheduling App).

- **Coordinators** manage rooms, courses and "no-overlap" rules. They **generate a semester timetable automatically**, adjust it, publish it, and answer instructors' change requests.
- **Instructors** submit teaching preferences (midterms, final exam, venue, days, time of day) for the courses and hours the coordinators assign them. They see each instructor's hour limit, assigned hours and hours left, and mark the times they cannot teach. They view the published timetable read-only, request changes, and get notified in the app when a schedule is published or a request is answered. They can download their schedule as an .ics file, or subscribe to a private calendar link so Google Calendar, Outlook or Apple Calendar keeps itself up to date.
- The generator **always satisfies the hard constraints** (room capacity and type, no double-booking, no-overlap rules, instructors' unavailable times). It **satisfies as many soft constraints (preferences) as it can** and lists the ones it could not meet.
- It also **schedules exams** from each course's preferences: midterms in one of the course's class meetings, spread over the semester, and two-hour finals in the week after classes end, placed by the same solver so they never clash.
- The calendar link only reaches Google Calendar when the app runs on a public address (for example the deployed site); on `127.0.0.1` use the .ics download.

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

Open <http://127.0.0.1:5000>. After `seed`, the demo logins are `coord` (coordinator) and `smith`, `jones`, `lee`, `patel`, `nguyen`, `brown` (instructors). Their password is `DEMO_PASSWORD` from `.env` (`demo-password` by default).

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
    instructor.py   instructor pages + .ics export
    templates/      Jinja HTML templates
    static/         CSS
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
| `DEMO_PASSWORD` | no | Password of the seeded demo accounts | `demo-password` |
| `SESSION_COOKIE_SECURE` | no | `1` when served over HTTPS | `0` |
| `GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET` | no | Turn on "Connect Google Calendar" (see below) | off |
| `MICROSOFT_CLIENT_ID`, `MICROSOFT_CLIENT_SECRET` | no | Turn on "Connect Outlook" (see below) | off |
| `MICROSOFT_TENANT` | no | `common` (any Microsoft account), `organizations`, or one tenant such as `umsystem.edu` | `common` |
| `CALENDAR_TIMEZONE` | no | Time zone of the class times, as an IANA name | `America/Chicago` |
| `PUBLIC_URL` | no | The site's public address, e.g. `https://smart-scheduler.onrender.com`. Set it on Render, where Flask sees `http://` behind the proxy and would build the wrong OAuth redirect URL | none |

All forms are protected against CSRF (Flask-WTF), the session cookie uses `SameSite=Lax`, and every response carries security headers, including a Content-Security-Policy that forbids inline scripts. Put page scripts in `app/frontend/static/app.js`.

### Calendar accounts (OAuth)

Instructors can connect a Google or Microsoft account. The app then creates a **Teaching schedule** calendar there and keeps it up to date: it changes within seconds of a publish, a moved class or a course changing instructor, not hours later as with the subscription link. The app writes only to that calendar, and refresh tokens are encrypted in the database with a key derived from `SECRET_KEY`. If you change `SECRET_KEY`, instructors must connect again. The code is in `app/backend/calendar_sync.py`.

A provider's button appears on the instructor dashboard only when both of its settings are set. After a publish, the sync runs in a background thread, so the coordinator never waits for Google or Microsoft. If a sync fails (for example, the service is down or access was withdrawn), the instructor's dashboard shows the reason, with *Update now* or *Connect again*.

You can use the team's credentials (option 1) or register your own apps (option 2). Either way, the four values go in your own `.env`, which git ignores. Never put them in `.env.example`, which is public, or in an issue, pull request or commit. Run the app at `http://localhost:5000`, not `127.0.0.1`: the app builds the redirect URL from the address in your browser, and only the `localhost` one is registered.

#### Option 1: use the team's credentials

Ask XtahBX privately for `GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET`, `MICROSOFT_CLIENT_ID` and `MICROSOFT_CLIENT_SECRET`.

Google Calendar: our Google Cloud app is in *Testing* mode, so Google lets in only the accounts on its test-user list. Anyone else sees *Error 403: access_denied*. Send XtahBX the email of the Google account you will connect, and wait to be added before you click *Connect Google Calendar*. While the app stays in Testing, Google also ends the connection after 7 days; click *Connect again* on the dashboard when that happens.

#### Option 2: register your own apps

Both are free. The redirect URL is `<site>/instructor/calendar/<provider>/callback`. For local testing that is:

- `http://localhost:5000/instructor/calendar/google/callback`
- `http://localhost:5000/instructor/calendar/microsoft/callback`

For a deployed site, also register the `https://` version with the site's address, and set `PUBLIC_URL` to that address.

**Google** (any Google account):

1. In [Google Cloud Console](https://console.cloud.google.com), create a project and select it.
2. Under *APIs & Services → Library*, find **Google Calendar API** and click *Enable*.
3. Open *Google Auth Platform* (the OAuth consent screen) and click *Get started*. Enter an app name and your email, and choose the **External** audience.
4. Under *Data Access*, add the scopes `openid`, `.../auth/userinfo.email` and `https://www.googleapis.com/auth/calendar.app.created`. If the last one is not listed, paste it under *Manually add scopes*.
5. Under *Audience → Test users*, add every Google account you will connect with, your own included.
6. Under *Clients*, create an OAuth client of type **Web application** and add the Google redirect URL above.
7. Copy the client ID and client secret into `GOOGLE_CLIENT_ID` and `GOOGLE_CLIENT_SECRET`.

When you connect, Google lists each permission with its own checkbox. **Tick the calendar one.** If you leave it unticked, the connection succeeds but every update fails with *HTTP 403*. A 403 also means the Calendar API from step 2 is not enabled. To be asked again, remove the app at <https://myaccount.google.com/permissions>, then connect again.

**Microsoft** (Outlook.com, Hotmail and work or school accounts):

1. You need a Microsoft Entra directory. A personal Microsoft account alone has none, and every page of the Entra admin center fails with a 401 error. Create a [free Azure account](https://azure.microsoft.com/free) with your personal account (it asks for a card to verify you, but app registrations cost nothing), or use a school account if your school lets students register apps.
2. In the [Entra admin center](https://entra.microsoft.com), go to *App registrations → New registration*. Under *Supported account types*, choose **Accounts in any organizational directory and personal Microsoft accounts**. Under *Redirect URI*, choose **Web** and enter the Microsoft redirect URL above.
3. Under *API permissions → Add a permission → Microsoft Graph → Delegated permissions*, add `Calendars.ReadWrite`, `offline_access`, `openid` and `email`.
4. Under *Certificates & secrets*, create a client secret. Copy its **Value** right away, because it is shown only once; the *Secret ID* is not the secret.
5. From *Overview*, copy the **Application (client) ID** into `MICROSOFT_CLIENT_ID`; the *Object ID* next to it looks similar but is wrong. Put the secret value in `MICROSOFT_CLIENT_SECRET` and set `MICROSOFT_TENANT=common`.

If you made the registration with a different account type, change it to allow personal accounts. Otherwise, signing in with a personal account fails with *unauthorized_client: … not enabled for consumers* or *does not exist in tenant 'Microsoft Services'*. To change it, open *Manifest*, set `"requestedAccessTokenVersion": 2` inside the `api` block, and **save**. Then set `"signInAudience": "AzureADandPersonalMicrosoftAccount"` and save again. Microsoft rejects the change if you make both edits in one save. To allow only one school's accounts instead, keep the single-tenant registration and set `MICROSOFT_TENANT` to that school's domain, such as `umsystem.edu`.

Client secrets expire after 6 to 24 months. When yours does, updates fail with a sign-in error; create a new secret and update `.env`.

After changing `.env`, restart the app.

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
