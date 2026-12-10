"""Google Calendar / Outlook sync over OAuth. A fake provider stands in for the network."""
import base64
import io
import json
import logging
import re
import urllib.error
from datetime import datetime, timedelta
from urllib.parse import parse_qs, unquote, urlsplit

import pytest

from app.backend import calendar_sync, services
from app.backend.calendar_sync import ApiError, CalendarSyncError
from app.backend.models import CalendarConnection, db
from app.backend.services import ConflictError, DAYS, HOURS

REAL_REQUEST = calendar_sync._request  # kept before the fixture replaces it

def _jwt(claims):
    payload = base64.urlsafe_b64encode(json.dumps(claims).encode()).rstrip(b"=").decode()
    return f"header.{payload}.signature"


class FakeProvider:
    """Just enough of Google's and Microsoft's token and calendar APIs."""

    def __init__(self):
        self.calls, self.calendars, self.events = [], set(), {}
        self.counter = 0
        self.down = False
        self.refresh_refused = False
        self.errors = []  # (method, url regex, status): answer with that HTTP error
        self.token_changes = {}  # merged into token responses; None removes a field
        self.existing_calendar = None  # id Outlook finds when the name is already taken

    def _id(self, prefix):
        self.counter += 1
        return f"{prefix}-{self.counter}"

    def __call__(self, method, url, *, token=None, body=None, form=None):
        self.calls.append((method, url, body, form))
        if self.down:
            raise CalendarSyncError("Could not reach the calendar service (timed out).")
        for error_method, pattern, status in self.errors:
            if method == error_method and re.search(pattern, url):
                raise ApiError(status, "injected error")
        if url.endswith("/token"):
            if form["grant_type"] == "refresh_token" and self.refresh_refused:
                raise ApiError(400, '{"error": "invalid_grant"}')
            tokens = {"access_token": self._id("access"), "expires_in": 3600,
                      "refresh_token": "refresh-secret",
                      "id_token": _jwt({"email": "smith@example.com"}), **self.token_changes}
            return {k: v for k, v in tokens.items() if v is not None}
        if "revoke" in url:
            return None
        parts = [unquote(p) for p in urlsplit(url).path.split("/") if p]
        if parts[-1] == "calendars" and method == "GET":  # Outlook: find by name
            found = [self.existing_calendar] if self.existing_calendar else []
            self.calendars.update(found)
            return {"value": [{"id": i} for i in found]}
        if parts[-1] == "calendars" and method == "POST":
            calendar_id = self._id("cal")
            self.calendars.add(calendar_id)
            return {"id": calendar_id}
        if parts[-2] == "calendars":
            if parts[-1] not in self.calendars:
                raise ApiError(404, "not found")
            if method == "DELETE":
                self.calendars.discard(parts[-1])
            return {}
        if parts[-1] == "events" and method == "POST":
            event_id = self._id("ev")
            self.events[event_id] = body
            return {"id": event_id}
        if parts[-1] == "instances":
            return {"value": [{"id": f"{parts[-2]}-occurrence"}]}
        if parts[-2] == "events" and method == "DELETE":
            self.events.pop(parts[-1], None)
            return None
        raise AssertionError(f"unexpected call {method} {url}")

    def made(self, method, fragment):
        return [c for c in self.calls if c[0] == method and fragment in c[1]]


@pytest.fixture
def fake(app, monkeypatch):
    app.config.update(GOOGLE_CLIENT_ID="google-id", GOOGLE_CLIENT_SECRET="google-secret",
                      MICROSOFT_CLIENT_ID="ms-id", MICROSOFT_CLIENT_SECRET="ms-secret")
    provider = FakeProvider()
    monkeypatch.setattr(calendar_sync, "_request", provider)
    return provider


def link(client, provider="google"):
    resp = client.get(f"/instructor/calendar/{provider}/connect")
    state = parse_qs(urlsplit(resp.headers["Location"]).query)["state"][0]
    return client.get(f"/instructor/calendar/{provider}/callback",
                      query_string={"code": "auth-code", "state": state}, follow_redirects=True)


def connection(user, provider="google"):
    return CalendarConnection.query.filter_by(user_id=user.id, provider=provider).one()


def wanted(instructor):
    return services.calendar_events(instructor, services.published_schedule())


# --- Linking ------------------------------------------------------------------------------------

def test_connect_sends_the_browser_to_google_with_state_and_pkce(instructor_client, fake):
    resp = instructor_client.get("/instructor/calendar/google/connect")
    assert resp.status_code == 302
    url = urlsplit(resp.headers["Location"])
    params = {k: v[0] for k, v in parse_qs(url.query).items()}
    assert url.netloc == "accounts.google.com"
    assert params["client_id"] == "google-id" and params["response_type"] == "code"
    assert params["scope"].endswith("auth/calendar.app.created")  # only its own calendars
    assert params["code_challenge_method"] == "S256" and len(params["state"]) >= 40
    assert params["redirect_uri"] == "http://localhost/instructor/calendar/google/callback"
    assert params["access_type"] == "offline"


def test_microsoft_uses_the_configured_tenant(app, instructor_client, fake):
    app.config["MICROSOFT_TENANT"] = "umsystem.edu"
    location = instructor_client.get("/instructor/calendar/microsoft/connect").headers["Location"]
    assert location.startswith("https://login.microsoftonline.com/umsystem.edu/oauth2/v2.0/")
    assert "Calendars.ReadWrite" in unquote(location) and "offline_access" in unquote(location)


def test_public_url_sets_the_redirect_uri(app, instructor_client, fake):
    app.config["PUBLIC_URL"] = "https://scheduler.example.edu/"
    location = instructor_client.get("/instructor/calendar/google/connect").headers["Location"]
    assert parse_qs(urlsplit(location).query)["redirect_uri"] == [
        "https://scheduler.example.edu/instructor/calendar/google/callback"]


def test_unconfigured_services_are_hidden_and_unreachable(instructor_client):
    page = instructor_client.get("/instructor/")
    assert b"Connect Google Calendar" not in page.data
    assert instructor_client.get("/instructor/calendar/google/connect").status_code == 404
    assert instructor_client.get("/instructor/calendar/yahoo/connect").status_code == 404


def test_dashboard_offers_both_services(instructor_client, fake):
    page = instructor_client.get("/instructor/").data
    assert b"Connect Google Calendar" in page and b"Connect Outlook" in page


def test_coordinators_cannot_link_calendars(coord_client, fake):
    assert coord_client.get("/instructor/calendar/google/connect").status_code == 403


def test_linking_fills_a_dedicated_calendar(published, instructor, instructor_client, fake):
    page = link(instructor_client)
    assert b"Google Calendar is connected" in page.data
    conn = connection(instructor)
    assert conn.account == "smith@example.com" and conn.calendar_id in fake.calendars
    assert len(fake.events) == len(wanted(instructor)) > 0
    assert conn.last_error is None and conn.last_synced_at is not None
    exchange = fake.made("POST", "/token")[0][3]
    assert exchange["grant_type"] == "authorization_code" and exchange["code_verifier"]


def test_tokens_are_encrypted_in_the_database(published, instructor, instructor_client, fake):
    link(instructor_client)
    conn = connection(instructor)
    assert "refresh-secret" not in conn.refresh_token
    assert "access-" not in conn.access_token


def test_forged_state_links_nothing(published, instructor, instructor_client, fake):
    instructor_client.get("/instructor/calendar/google/connect")
    page = instructor_client.get("/instructor/calendar/google/callback",
                                 query_string={"code": "stolen", "state": "forged"},
                                 follow_redirects=True)
    assert b"did not match" in page.data
    assert CalendarConnection.query.count() == 0 and not fake.made("POST", "/token")


def test_callback_without_starting_links_nothing(published, instructor_client, fake):
    page = instructor_client.get("/instructor/calendar/google/callback",
                                 query_string={"code": "x", "state": "x"}, follow_redirects=True)
    assert b"did not match" in page.data and CalendarConnection.query.count() == 0


def test_cancelling_at_google_says_so(published, instructor_client, fake):
    instructor_client.get("/instructor/calendar/google/connect")
    page = instructor_client.get("/instructor/calendar/google/callback",
                                 query_string={"error": "access_denied"}, follow_redirects=True)
    assert b"because you cancelled" in page.data and CalendarConnection.query.count() == 0


# --- Event content ------------------------------------------------------------------------------

def test_google_events_repeat_weekly_and_skip_midterm_days(published, instructor,
                                                           instructor_client, fake):
    link(instructor_client)
    bodies = list(fake.events.values())
    weekly = [b for b in bodies if "recurrence" in b]
    exams = [b for b in bodies if "recurrence" not in b]
    assert weekly and exams
    # Semester ends Fri 11 Dec 2026; 23:59:59 in Chicago (CST, UTC-6) is 05:59:59 UTC next day.
    assert all(b["recurrence"][0] == "RRULE:FREQ=WEEKLY;UNTIL=20261212T055959Z" for b in weekly)
    assert any(r.startswith("EXDATE;TZID=America/Chicago:") for b in weekly
               for r in b["recurrence"][1:])
    assert all(b["start"]["timeZone"] == "America/Chicago" for b in bodies)


def test_outlook_series_drop_the_midterm_occurrence(published, instructor, instructor_client, fake):
    link(instructor_client, "microsoft")
    weekly = [b for b in fake.events.values() if "recurrence" in b]
    assert weekly and all(b["recurrence"]["range"]["endDate"] == "2026-12-11" for b in weekly)
    for b in weekly:
        start = datetime.fromisoformat(b["start"]["dateTime"])
        assert b["recurrence"]["pattern"]["daysOfWeek"] == [calendar_sync.WEEKDAYS[start.weekday()]]
    midterms = sum(len(e.skipped) for e in wanted(instructor))
    assert midterms > 0
    assert len(fake.made("GET", "/instances")) == midterms
    assert len([c for c in fake.made("DELETE", "/events/") if "occurrence" in c[1]]) == midterms


# --- Staying in step ----------------------------------------------------------------------------

def test_publishing_a_new_schedule_replaces_the_events(published, instructor, instructor_client,
                                                       fake):
    link(instructor_client)
    old = set(fake.events)
    draft = services.generate_schedule("Spring 2027", "2027-01-18", "2027-05-07")
    services.publish_schedule(draft.id)
    assert not old & set(fake.events)
    assert len(fake.events) == len(wanted(instructor))
    assert all("20270508T" in b["recurrence"][0] for b in fake.events.values()
               if "recurrence" in b)


def _move_somewhere(schedule, session):
    for day in range(len(DAYS)):
        for hour in HOURS:
            if (day, hour) != (session.day, session.hour):
                try:
                    return services.move_session(schedule.id, session.id, session.room_id,
                                                 day, hour)
                except (ConflictError, services.ValidationError):
                    continue
    raise AssertionError("no free slot")


def test_moving_a_class_updates_only_what_changed(published, catalog, instructor,
                                                  instructor_client, fake):
    link(instructor_client)
    before = len(fake.calls)
    session = next(s for s in published.sessions if s.course_id == catalog["se"].id)
    _move_somewhere(published, session)
    created = [c for c in fake.calls[before:] if c[0] == "POST" and c[1].endswith("/events")]
    assert 0 < len(created) < len(wanted(instructor))  # not a full rebuild
    assert len(fake.events) == len(wanted(instructor))
    times = {(b["start"]["dateTime"], b["summary"]) for b in fake.events.values()}
    assert times == {(e.start.isoformat(), e.summary) for e in wanted(instructor)}


def test_reassigning_a_course_moves_it_between_calendars(published, catalog, instructor,
                                                         other_instructor, instructor_client,
                                                         fake):
    link(instructor_client)
    services.assign_instructor(catalog["se"].id, other_instructor.id)
    assert not any(b["summary"].startswith("CS5551") for b in fake.events.values())
    assert len(fake.events) == len(wanted(instructor))


def test_a_draft_change_does_not_touch_calendars(published, catalog, instructor,
                                                 instructor_client, fake):
    link(instructor_client)
    draft = services.generate_schedule("Spring 2027", "2027-01-18", "2027-05-07")
    before = len(fake.calls)
    _move_somewhere(draft, draft.sessions[0])
    assert len(fake.calls) == before


def test_a_calendar_deleted_by_the_user_is_made_again(published, instructor, instructor_client,
                                                      fake):
    link(instructor_client)
    fake.calendars.clear()
    fake.events.clear()
    page = instructor_client.post("/instructor/calendar/google/sync", follow_redirects=True)
    assert b"Your calendar is up to date" in page.data
    assert connection(instructor).calendar_id in fake.calendars
    assert len(fake.events) == len(wanted(instructor))


def test_expired_access_token_is_refreshed(published, instructor, instructor_client, fake):
    link(instructor_client)
    conn = connection(instructor)
    conn.expires_at -= timedelta(hours=2)
    db.session.commit()
    instructor_client.post("/instructor/calendar/google/sync")
    refresh = [c[3] for c in fake.made("POST", "/token") if c[3]["grant_type"] == "refresh_token"]
    assert refresh and refresh[0]["refresh_token"] == "refresh-secret"
    assert connection(instructor).last_error is None


# --- Failures never break the schedule ----------------------------------------------------------

def test_withdrawn_access_asks_to_reconnect_and_publish_still_works(published, instructor,
                                                                    instructor_client, fake):
    link(instructor_client)
    conn = connection(instructor)
    conn.expires_at -= timedelta(hours=2)
    db.session.commit()
    fake.refresh_refused = True
    draft = services.generate_schedule("Spring 2027", "2027-01-18", "2027-05-07")
    assert services.publish_schedule(draft.id).status == "published"
    conn = connection(instructor)
    assert conn.needs_reconnect and "Connect again" in conn.last_error
    assert b"Connect again" in instructor_client.get("/instructor/").data


def test_service_outage_is_reported_not_raised(published, instructor, instructor_client, fake):
    link(instructor_client)
    fake.down = True
    draft = services.generate_schedule("Spring 2027", "2027-01-18", "2027-05-07")
    assert services.publish_schedule(draft.id).status == "published"
    assert "Could not reach" in connection(instructor).last_error
    assert b"Last update failed" in instructor_client.get("/instructor/").data


def test_partial_progress_is_remembered(published, instructor, instructor_client, fake,
                                        monkeypatch):
    link(instructor_client)
    draft = services.generate_schedule("Spring 2027", "2027-01-18", "2027-05-07")
    real = fake.__call__
    posts = []

    def fail_after_two_creates(method, url, **kw):
        if method == "POST" and url.endswith("/events"):
            posts.append(url)
            if len(posts) > 2:
                raise CalendarSyncError("Could not reach the calendar service.")
        return real(method, url, **kw)

    monkeypatch.setattr(calendar_sync, "_request", fail_after_two_creates)
    services.publish_schedule(draft.id)
    assert len(json.loads(connection(instructor).events)) == 2
    monkeypatch.setattr(calendar_sync, "_request", fake)
    instructor_client.post("/instructor/calendar/google/sync")
    assert len(fake.events) == len(wanted(instructor))  # nothing created twice


# --- Disconnecting ------------------------------------------------------------------------------

def test_disconnect_removes_the_calendar_and_revokes_access(published, instructor,
                                                            instructor_client, fake):
    link(instructor_client)
    page = instructor_client.post("/instructor/calendar/google/disconnect", follow_redirects=True)
    assert b"Disconnected" in page.data
    assert not fake.calendars and fake.made("POST", "revoke")
    assert CalendarConnection.query.count() == 0


def test_disconnect_works_even_when_the_service_is_down(published, instructor, instructor_client,
                                                        fake):
    link(instructor_client)
    fake.down = True
    page = instructor_client.post("/instructor/calendar/google/disconnect", follow_redirects=True)
    assert CalendarConnection.query.count() == 0
    assert b"could not delete" in page.data and b"was removed" not in page.data


def test_sync_and_disconnect_need_a_connection(instructor_client, fake):
    assert instructor_client.post("/instructor/calendar/google/sync").status_code == 404
    assert instructor_client.post("/instructor/calendar/google/disconnect").status_code == 404


def test_another_instructors_calendar_is_untouched(published, instructor, other_instructor,
                                                   instructor_client, fake):
    link(instructor_client)
    before = len(fake.calls)
    services.assign_instructor(  # a course of Dr. Jones changes hands to nobody
        next(s.course_id for s in published.sessions
             if s.course.instructor_id == other_instructor.id), None)
    assert len(fake.calls) == before  # Dr. Smith's calendar had nothing to do with it


def test_outside_tests_the_sync_runs_in_a_background_thread(app, published, instructor,
                                                            instructor_client, fake, monkeypatch):
    link(instructor_client)
    started = []
    real_thread = calendar_sync.threading.Thread

    def recording_thread(*args, **kwargs):
        started.append(real_thread(*args, **kwargs))
        return started[-1]

    monkeypatch.setattr(calendar_sync.threading, "Thread", recording_thread)
    app.config["CALENDAR_SYNC_INLINE"] = False
    draft = services.generate_schedule("Spring 2027", "2027-01-18", "2027-05-07")
    services.publish_schedule(draft.id)  # returns without waiting for the calendar
    assert len(started) == 1 and started[0].daemon
    started[0].join(timeout=30)
    db.session.expire_all()
    assert connection(instructor).last_error is None
    assert len(fake.events) == len(wanted(instructor))


# --- Linking failures ---------------------------------------------------------------------------

def test_failed_code_exchange_links_nothing(published, instructor_client, fake):
    fake.errors.append(("POST", r"/token$", 400))
    page = link(instructor_client)
    assert b"Google Calendar was not connected" in page.data
    assert CalendarConnection.query.count() == 0


def test_link_without_lasting_access_is_refused(published, instructor_client, fake):
    fake.token_changes["refresh_token"] = None
    page = link(instructor_client)
    assert b"did not allow lasting access" in page.data
    assert CalendarConnection.query.count() == 0


def test_unreadable_id_token_leaves_the_account_name_blank(published, instructor,
                                                           instructor_client, fake):
    fake.token_changes["id_token"] = "not-a-jwt"
    link(instructor_client)
    assert connection(instructor).account == ""


def test_link_whose_first_update_fails_says_so(published, instructor, instructor_client, fake):
    fake.errors.append(("POST", r"/events$", 500))
    page = link(instructor_client)
    assert b"is connected, but the first update failed" in page.data
    assert connection(instructor).last_error


# --- Sync failures ------------------------------------------------------------------------------

def _expire(user, provider="google"):
    conn = connection(user, provider)
    conn.expires_at -= timedelta(hours=2)
    db.session.commit()


def test_google_keeps_the_refresh_token_when_it_sends_none(published, instructor,
                                                           instructor_client, fake):
    link(instructor_client)
    stored = connection(instructor).refresh_token
    _expire(instructor)
    fake.token_changes["refresh_token"] = None  # Google does not rotate refresh tokens
    instructor_client.post("/instructor/calendar/google/sync")
    conn = connection(instructor)
    assert conn.refresh_token == stored and conn.last_error is None


def test_outlook_refresh_sends_the_scope(published, instructor, instructor_client, fake):
    link(instructor_client, "microsoft")
    _expire(instructor, "microsoft")
    instructor_client.post("/instructor/calendar/microsoft/sync")
    refresh = [c[3] for c in fake.made("POST", "/token") if c[3]["grant_type"] == "refresh_token"]
    assert "Calendars.ReadWrite" in refresh[0]["scope"]


def test_refresh_outage_is_not_mistaken_for_withdrawn_access(published, instructor,
                                                             instructor_client, fake):
    link(instructor_client)
    _expire(instructor)
    fake.errors.append(("POST", r"/token$", 503))
    page = instructor_client.post("/instructor/calendar/google/sync", follow_redirects=True)
    assert b"The update failed" in page.data
    conn = connection(instructor)
    assert conn.last_error and not conn.needs_reconnect


def test_changed_secret_key_asks_to_reconnect(app, published, instructor, instructor_client, fake):
    link(instructor_client)
    _expire(instructor)
    app.config["SECRET_KEY"] = "a-different-key"
    calendar_sync.sync_users([instructor.id])
    conn = connection(instructor)
    assert conn.needs_reconnect and "can no longer be read" in conn.last_error


@pytest.mark.parametrize("provider", ["google", "microsoft"])
def test_calendar_check_errors_are_reported(published, instructor, instructor_client, fake,
                                            provider):
    link(instructor_client, provider)
    fake.errors.append(("GET", r"/calendars/cal-", 500))
    calendar_sync.sync_users([instructor.id])
    assert "HTTP 500" in connection(instructor, provider).last_error


@pytest.mark.parametrize("provider", ["google", "microsoft"])
def test_event_delete_errors_are_reported_and_retried(published, instructor, instructor_client,
                                                      fake, provider):
    link(instructor_client, provider)
    fake.errors.append(("DELETE", r"/events/", 500))
    draft = services.generate_schedule("Spring 2027", "2027-01-18", "2027-05-07")
    services.publish_schedule(draft.id)
    assert "HTTP 500" in connection(instructor, provider).last_error
    fake.errors.clear()
    calendar_sync.sync_users([instructor.id])  # the next update finishes the job
    assert connection(instructor, provider).last_error is None
    assert len(fake.events) == len(wanted(instructor))


def test_events_already_deleted_by_the_user_are_fine(published, instructor, instructor_client,
                                                     fake):
    link(instructor_client)
    fake.errors.append(("DELETE", r"/events/", 410))  # Google: gone
    draft = services.generate_schedule("Spring 2027", "2027-01-18", "2027-05-07")
    services.publish_schedule(draft.id)
    assert connection(instructor).last_error is None


def test_outlook_reuses_a_calendar_with_the_same_name(published, instructor, instructor_client,
                                                      fake):
    fake.errors.append(("POST", r"/me/calendars$", 409))
    fake.existing_calendar = "existing-cal"
    link(instructor_client, "microsoft")
    assert connection(instructor, "microsoft").calendar_id == "existing-cal"
    assert fake.made("GET", "%24filter=name+eq+%27Teaching+schedule%27")


def test_outlook_name_clash_without_a_match_is_reported(published, instructor, instructor_client,
                                                        fake):
    fake.errors.append(("POST", r"/me/calendars$", 409))
    link(instructor_client, "microsoft")
    assert "Could not create" in connection(instructor, "microsoft").last_error


@pytest.mark.parametrize("provider", ["google", "microsoft"])
def test_calendar_delete_errors_do_not_block_disconnecting(published, instructor,
                                                           instructor_client, fake, provider):
    link(instructor_client, provider)
    fake.errors.append(("DELETE", r"/calendars/", 500))
    page = instructor_client.post(f"/instructor/calendar/{provider}/disconnect",
                                  follow_redirects=True)
    assert CalendarConnection.query.count() == 0
    assert b"could not delete" in page.data
    # A failed delete must not skip revoking Google's access.
    assert bool(fake.made("POST", "revoke")) == (provider == "google")


def test_disconnecting_outlook_revokes_nothing(published, instructor, instructor_client, fake):
    link(instructor_client, "microsoft")
    instructor_client.post("/instructor/calendar/microsoft/disconnect")
    assert not fake.made("POST", "revoke") and not fake.calendars


def test_disconnecting_before_any_calendar_exists(published, instructor, instructor_client, fake):
    fake.errors.append(("POST", r"/calendars$", 500))
    link(instructor_client)
    assert connection(instructor).calendar_id is None
    page = instructor_client.post("/instructor/calendar/google/disconnect", follow_redirects=True)
    assert not fake.made("DELETE", "/calendars/") and CalendarConnection.query.count() == 0
    assert b"was removed" in page.data  # nothing was made, so nothing is left behind


def test_background_failures_are_logged_not_raised(app, monkeypatch, caplog):
    def broken(user_ids):
        raise RuntimeError("database went away")

    monkeypatch.setattr(calendar_sync, "sync_users", broken)
    with caplog.at_level(logging.ERROR):
        calendar_sync._sync_in_background(app, [1])
    assert "Calendar sync failed" in caplog.text


# --- The one function that talks HTTP -----------------------------------------------------------

class _Recorder:
    def __init__(self, answer):
        self.answer, self.requests = answer, []

    def __call__(self, req, timeout):
        self.requests.append(req)
        if isinstance(self.answer, Exception):
            raise self.answer
        return io.BytesIO(self.answer)


def test_request_sends_json_with_the_token(monkeypatch):
    recorder = _Recorder(b'{"id": "x"}')
    monkeypatch.setattr(calendar_sync.urllib.request, "urlopen", recorder)
    assert REAL_REQUEST("POST", "https://api.example/x", token="t", body={"a": 1}) == {"id": "x"}
    req = recorder.requests[0]
    assert req.get_method() == "POST" and req.get_header("Authorization") == "Bearer t"
    assert req.get_header("Content-type") == "application/json" and json.loads(req.data) == {"a": 1}


def test_request_sends_forms_and_accepts_empty_answers(monkeypatch):
    recorder = _Recorder(b"")
    monkeypatch.setattr(calendar_sync.urllib.request, "urlopen", recorder)
    assert REAL_REQUEST("POST", "https://api.example/token", form={"a": "b c"}) is None
    req = recorder.requests[0]
    assert req.data == b"a=b+c" and req.get_header("Authorization") is None


def test_request_turns_http_errors_into_api_errors(monkeypatch):
    error = urllib.error.HTTPError("https://api.example/x", 403, "Forbidden", {},
                                   io.BytesIO(b"rate limit"))
    monkeypatch.setattr(calendar_sync.urllib.request, "urlopen", _Recorder(error))
    with pytest.raises(ApiError) as caught:
        REAL_REQUEST("GET", "https://api.example/x")
    assert (caught.value.status, caught.value.body) == (403, "rate limit")
    assert error.fp.closed  # the connection behind the error is released


def test_request_turns_network_errors_into_sync_errors(monkeypatch):
    monkeypatch.setattr(calendar_sync.urllib.request, "urlopen",
                        _Recorder(urllib.error.URLError("no route")))
    with pytest.raises(CalendarSyncError, match="Could not reach"):
        REAL_REQUEST("GET", "https://api.example/x")
