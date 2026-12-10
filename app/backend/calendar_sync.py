"""Keep an instructor's Google Calendar or Outlook calendar in step with the published schedule.

How it works:
  * The instructor links an account with OAuth 2.0 (authorization-code flow with PKCE).
  * The app creates its own "Teaching schedule" calendar in that account and writes only
    there, so the instructor's other calendars and events are never read or changed.
    Google's calendar.app.created scope enforces this; Microsoft has no such scope.
  * After a publish, a moved class or a new instructor, the calendar is brought up to date:
    events that changed are deleted and created again, unchanged ones are left alone.
  * Tokens are encrypted at rest with a key derived from SECRET_KEY.

Only the standard library talks HTTP (_request), so tests replace that one function.
"""
import base64
import hashlib
import json
import secrets
import threading
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from cryptography.fernet import Fernet, InvalidToken
from flask import current_app

from . import services
from .models import CalendarConnection, db
from .services import NotFoundError, ValidationError

CALENDAR_NAME = "Teaching schedule"
HTTP_TIMEOUT = 15  # seconds per request
WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")


class CalendarSyncError(Exception):
    """The calendar service could not be reached or refused a request."""


class ReconnectNeeded(CalendarSyncError):
    """The provider no longer accepts the stored token; the instructor must link again."""


class ApiError(CalendarSyncError):
    def __init__(self, status, body):
        self.status, self.body = status, body
        super().__init__(f"The calendar service answered HTTP {status}.")


@dataclass(frozen=True)
class Provider:
    name: str
    label: str
    authorize_url: str
    token_url: str
    scope: str
    authorize_params: dict = field(default_factory=dict)
    refresh_needs_scope: bool = False


def _providers():
    tenant = current_app.config["MICROSOFT_TENANT"]
    login = f"https://login.microsoftonline.com/{urllib.parse.quote(tenant, safe='')}/oauth2/v2.0"
    return {
        "google": Provider(
            "google", "Google Calendar",
            "https://accounts.google.com/o/oauth2/v2/auth", "https://oauth2.googleapis.com/token",
            "openid email https://www.googleapis.com/auth/calendar.app.created",
            # offline + consent: Google returns a refresh token on every link, not just the first.
            {"access_type": "offline", "prompt": "consent", "include_granted_scopes": "true"}),
        "microsoft": Provider(
            "microsoft", "Outlook", f"{login}/authorize", f"{login}/token",
            "openid email offline_access Calendars.ReadWrite",
            {"prompt": "select_account"}, refresh_needs_scope=True),
    }


def _credentials(name):
    prefix = name.upper()
    return (current_app.config.get(f"{prefix}_CLIENT_ID", ""),
            current_app.config.get(f"{prefix}_CLIENT_SECRET", ""))


def provider(name):
    """The provider called `name`, if its client id and secret are configured."""
    found = _providers().get(name)
    if found is None or not all(_credentials(name)):
        raise NotFoundError("This calendar service is not available.")
    return found


def label(name):
    """The provider's display name, even if its credentials are no longer configured."""
    found = _providers().get(name)
    return found.label if found else name


def available(user):
    """[{"provider": Provider, "connection": CalendarConnection or None}] for the dashboard."""
    linked = {c.provider: c for c in CalendarConnection.query.filter_by(user_id=user.id)}
    return [{"provider": p, "connection": linked.get(p.name)}
            for p in _providers().values() if all(_credentials(p.name))]


# --- HTTP --------------------------------------------------------------------------------------

def _request(method, url, *, token=None, body=None, form=None):
    headers = {"Accept": "application/json"}
    data = None
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if body is not None:
        data, headers["Content-Type"] = json.dumps(body).encode(), "application/json"
    elif form is not None:
        data = urllib.parse.urlencode(form).encode()
        headers["Content-Type"] = "application/x-www-form-urlencoded"
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as resp:
            raw = resp.read()
    except urllib.error.HTTPError as e:
        with e:  # the error holds the open connection
            raise ApiError(e.code, e.read(2000).decode("utf-8", "replace")) from None
    except (urllib.error.URLError, OSError) as e:
        raise CalendarSyncError(f"Could not reach the calendar service ({e}).") from None
    return json.loads(raw) if raw else None


def _utcnow():
    return datetime.now(timezone.utc).replace(tzinfo=None)


# --- Token storage -----------------------------------------------------------------------------

def _fernet():
    secret = current_app.config["SECRET_KEY"].encode()
    return Fernet(base64.urlsafe_b64encode(hashlib.sha256(b"calendar-tokens:" + secret).digest()))


def _encrypt(value):
    return _fernet().encrypt(value.encode()).decode()


def _decrypt(value):
    try:
        return _fernet().decrypt(value.encode()).decode()
    except InvalidToken:  # SECRET_KEY changed since the account was linked
        raise ReconnectNeeded("The saved sign-in can no longer be read. Connect again.") from None


def _store_tokens(conn, tokens):
    conn.access_token = _encrypt(tokens["access_token"])
    conn.expires_at = _utcnow() + timedelta(seconds=int(tokens.get("expires_in", 3600)))
    if tokens.get("refresh_token"):  # Microsoft sends a new one on every refresh
        conn.refresh_token = _encrypt(tokens["refresh_token"])


def _access_token(conn):
    if conn.access_token and conn.expires_at and conn.expires_at > _utcnow() + timedelta(minutes=1):
        return _decrypt(conn.access_token)
    p = provider(conn.provider)
    client_id, client_secret = _credentials(p.name)
    form = {"client_id": client_id, "client_secret": client_secret,
            "grant_type": "refresh_token", "refresh_token": _decrypt(conn.refresh_token)}
    if p.refresh_needs_scope:
        form["scope"] = p.scope
    try:
        tokens = _request("POST", p.token_url, form=form)
    except ApiError as e:
        if e.status in (400, 401) and "invalid_grant" in e.body:
            raise ReconnectNeeded(f"{p.label} access was withdrawn or expired. Connect again.")
        raise
    _store_tokens(conn, tokens)
    return tokens["access_token"]


# --- Linking (OAuth) ---------------------------------------------------------------------------

def _pkce_challenge(verifier):
    digest = hashlib.sha256(verifier.encode()).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode()


def begin_authorization(provider_name, redirect_uri):
    """(URL to send the browser to, state to keep in the login session until the callback)."""
    p = provider(provider_name)
    pending = {"provider": p.name, "state": secrets.token_urlsafe(32),
               "verifier": secrets.token_urlsafe(64)}
    params = {"client_id": _credentials(p.name)[0], "redirect_uri": redirect_uri,
              "response_type": "code", "scope": p.scope, "state": pending["state"],
              "code_challenge": _pkce_challenge(pending["verifier"]),
              "code_challenge_method": "S256", **p.authorize_params}
    return f"{p.authorize_url}?{urllib.parse.urlencode(params)}", pending


def _account_name(id_token):
    """The email in an OpenID id_token. It came straight from the provider over HTTPS in the
    token response, so its signature need not be checked (OpenID Connect Core 3.1.3.7)."""
    try:
        payload = id_token.split(".")[1]
        claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    except (AttributeError, IndexError, ValueError):
        return ""
    return str(claims.get("email") or claims.get("preferred_username") or "")[:255]


def complete_authorization(user, provider_name, pending, args, redirect_uri):
    """Finish linking after the provider redirects back; then fill the calendar once."""
    p = provider(provider_name)
    if args.get("error"):
        raise ValidationError(f"{p.label} was not connected"
                              + (" because you cancelled." if args["error"] == "access_denied"
                                 else f" ({str(args['error'])[:100]})."))
    if (not pending or pending.get("provider") != p.name or not args.get("code")
            or not secrets.compare_digest(str(pending.get("state", "")),
                                          str(args.get("state", "")))):
        raise ValidationError("The calendar sign-in expired or did not match. Try again.")
    client_id, client_secret = _credentials(p.name)
    try:
        tokens = _request("POST", p.token_url, form={
            "client_id": client_id, "client_secret": client_secret, "code": args["code"],
            "redirect_uri": redirect_uri, "grant_type": "authorization_code",
            "code_verifier": pending["verifier"]})
    except CalendarSyncError as e:
        raise ValidationError(f"{p.label} was not connected: {e}")
    if not tokens.get("refresh_token"):
        raise ValidationError(f"{p.label} did not allow lasting access. Remove this app from "
                              "your account's connected apps and connect again.")

    conn = (CalendarConnection.query.filter_by(user_id=user.id, provider=p.name).first()
            or CalendarConnection(user_id=user.id, provider=p.name, events="{}"))
    _store_tokens(conn, tokens)  # a re-link keeps the calendar it already made
    conn.account = _account_name(tokens.get("id_token"))
    conn.needs_reconnect, conn.last_error = False, None
    db.session.add(conn)
    db.session.commit()
    sync_connection(conn)
    return conn


def disconnect(user, provider_name):
    """Remove the app's calendar from the account (best effort) and forget the tokens.

    Returns False when the app made a calendar but could not delete it (e.g. the login had
    expired), so the person can be told to remove it themselves; True otherwise.
    """
    conn = CalendarConnection.query.filter_by(user_id=user.id, provider=provider_name).first()
    if conn is None:
        raise NotFoundError("This calendar is not connected.")
    removed = not conn.calendar_id
    if conn.calendar_id:
        try:
            _api(conn).delete_calendar(conn.calendar_id)
            removed = True
        except (CalendarSyncError, NotFoundError):
            pass  # the account may already be gone; the link is removed here regardless
    if conn.provider == "google":
        try:
            _request("POST", "https://oauth2.googleapis.com/revoke",
                     form={"token": _decrypt(conn.refresh_token)})
        except (CalendarSyncError, NotFoundError):
            pass  # an expired or already-revoked token needs no revoking
    db.session.delete(conn)
    db.session.commit()
    return removed


# --- Calendar APIs -----------------------------------------------------------------------------

def _gone(error):
    return isinstance(error, ApiError) and error.status in (404, 410)


class _GoogleCalendar:
    base = "https://www.googleapis.com/calendar/v3"

    def __init__(self, token, tz):
        self.token, self.tz = token, tz

    def _call(self, method, path, body=None):
        return _request(method, self.base + path, token=self.token, body=body)

    def calendar_exists(self, calendar_id):
        try:
            self._call("GET", f"/calendars/{_q(calendar_id)}")
        except ApiError as e:
            if _gone(e):
                return False
            raise
        return True

    def create_calendar(self):
        return self._call("POST", "/calendars",
                          {"summary": CALENDAR_NAME, "timeZone": self.tz})["id"]

    def delete_calendar(self, calendar_id):
        try:
            self._call("DELETE", f"/calendars/{_q(calendar_id)}")
        except ApiError as e:
            if not _gone(e):
                raise

    def create_event(self, calendar_id, event):
        body = {"summary": event.summary, "location": event.location,
                "description": event.description,
                "start": {"dateTime": event.start.isoformat(), "timeZone": self.tz},
                "end": {"dateTime": event.end.isoformat(), "timeZone": self.tz}}
        if event.until:
            # RFC 5545: with a time zone on the start, UNTIL must be in UTC.
            last = datetime.combine(event.until, time(23, 59, 59), ZoneInfo(self.tz))
            body["recurrence"] = [
                f"RRULE:FREQ=WEEKLY;UNTIL={last.astimezone(timezone.utc):%Y%m%dT%H%M%SZ}",
                *[f"EXDATE;TZID={self.tz}:{d:%Y%m%dT%H%M%S}" for d in event.skipped]]
        return self._call("POST", f"/calendars/{_q(calendar_id)}/events", body)["id"]

    def delete_event(self, calendar_id, event_id):
        try:
            self._call("DELETE", f"/calendars/{_q(calendar_id)}/events/{_q(event_id)}")
        except ApiError as e:
            if not _gone(e):
                raise


class _OutlookCalendar:
    base = "https://graph.microsoft.com/v1.0/me"

    def __init__(self, token, tz):
        self.token, self.tz = token, tz

    def _call(self, method, path, body=None):
        return _request(method, self.base + path, token=self.token, body=body)

    def calendar_exists(self, calendar_id):
        try:
            self._call("GET", f"/calendars/{_q(calendar_id)}")
        except ApiError as e:
            if _gone(e):
                return False
            raise
        return True

    def create_calendar(self):
        try:
            return self._call("POST", "/calendars", {"name": CALENDAR_NAME})["id"]
        except ApiError as e:
            if e.status != 409:  # Outlook calendar names are unique: reuse the existing one
                raise
        name = CALENDAR_NAME.replace("'", "''")
        found = self._call("GET", "/calendars?" + urllib.parse.urlencode(
            {"$filter": f"name eq '{name}'"}))["value"]
        if not found:
            raise CalendarSyncError(f'Could not create the "{CALENDAR_NAME}" calendar.')
        return found[0]["id"]

    def delete_calendar(self, calendar_id):
        try:
            self._call("DELETE", f"/calendars/{_q(calendar_id)}")
        except ApiError as e:
            if not _gone(e):
                raise

    def create_event(self, calendar_id, event):
        body = {"subject": event.summary, "location": {"displayName": event.location},
                "body": {"contentType": "text", "content": event.description},
                "start": {"dateTime": event.start.isoformat(), "timeZone": self.tz},
                "end": {"dateTime": event.end.isoformat(), "timeZone": self.tz}}
        if event.until:
            body["recurrence"] = {
                "pattern": {"type": "weekly", "interval": 1, "firstDayOfWeek": "monday",
                            "daysOfWeek": [WEEKDAYS[event.start.weekday()]]},
                "range": {"type": "endDate", "startDate": event.start.date().isoformat(),
                          "endDate": event.until.isoformat()}}
        event_id = self._call("POST", f"/calendars/{_q(calendar_id)}/events", body)["id"]
        # Graph cannot leave dates out of a new series; delete those occurrences instead.
        zone = ZoneInfo(self.tz)
        for day in event.skipped:
            window = {"startDateTime": _utc_iso(day, zone),
                      "endDateTime": _utc_iso(day + (event.end - event.start), zone)}
            found = self._call("GET", f"/events/{_q(event_id)}/instances?"
                               + urllib.parse.urlencode(window))["value"]
            for occurrence in found:
                self.delete_event(calendar_id, occurrence["id"])
        return event_id

    def delete_event(self, calendar_id, event_id):
        try:
            self._call("DELETE", f"/events/{_q(event_id)}")  # a series takes its occurrences
        except ApiError as e:
            if not _gone(e):
                raise


def _q(value):
    return urllib.parse.quote(str(value), safe="")


def _utc_iso(local, zone):
    return local.replace(tzinfo=zone).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _api(conn):
    api_class = {"google": _GoogleCalendar, "microsoft": _OutlookCalendar}[conn.provider]
    return api_class(_access_token(conn), current_app.config["CALENDAR_TIMEZONE"])


# --- Sync --------------------------------------------------------------------------------------

def _fingerprint(event, tz):
    fields = [event.uid, event.start.isoformat(), event.end.isoformat(), event.summary,
              event.location, event.description, str(event.until),
              [d.isoformat() for d in event.skipped], tz]
    return hashlib.sha256(json.dumps(fields).encode()).hexdigest()[:16]


def sync_connection(conn):
    """Make the app's calendar in this account match the published schedule. Errors are
    recorded on the connection (shown on the dashboard), never raised."""
    user, tz = conn.user, current_app.config["CALENDAR_TIMEZONE"]
    schedule = services.published_schedule()
    wanted = {} if user.is_locked else {
        e.uid: (e, _fingerprint(e, tz)) for e in services.calendar_events(user, schedule)}
    synced = json.loads(conn.events or "{}")
    try:
        api = _api(conn)
        if not conn.calendar_id or not api.calendar_exists(conn.calendar_id):
            conn.calendar_id, synced = api.create_calendar(), {}  # first link, or user deleted it
        for uid, entry in list(synced.items()):
            if uid not in wanted or wanted[uid][1] != entry["hash"]:
                api.delete_event(conn.calendar_id, entry["id"])
                del synced[uid]
        for uid, (event, fingerprint) in wanted.items():
            if uid not in synced:
                synced[uid] = {"id": api.create_event(conn.calendar_id, event),
                               "hash": fingerprint}
        conn.last_synced_at, conn.last_error = _utcnow(), None
    except ReconnectNeeded as e:
        conn.needs_reconnect, conn.last_error = True, str(e)[:300]
    except (CalendarSyncError, NotFoundError) as e:
        conn.last_error = str(e)[:300]
    finally:  # saved after partial progress too, so nothing is created twice
        conn.events = json.dumps(synced)
        db.session.commit()


def sync_users(user_ids):
    for conn in CalendarConnection.query.filter(CalendarConnection.user_id.in_(user_ids)):
        sync_connection(conn)


_one_sync_at_a_time = threading.Lock()  # two overlapping syncs could create an event twice


def _sync_in_background(app, user_ids):
    with _one_sync_at_a_time, app.app_context():
        try:
            sync_users(user_ids)
        except Exception:  # a background thread has nobody to report to but the log
            app.logger.exception("Calendar sync failed")
        finally:
            db.session.remove()


def schedule_sync(user_ids):
    """Sync these users' linked calendars. Runs in a background thread so a publish never
    waits on Google or Microsoft; tests (or CALENDAR_SYNC_INLINE) run it right away."""
    ids = {i for i in user_ids if i is not None}
    if not ids:
        return
    linked = [row[0] for row in db.session.query(CalendarConnection.user_id)
              .filter(CalendarConnection.user_id.in_(ids)).distinct()]
    if not linked:
        return
    app = current_app._get_current_object()
    if app.config.get("CALENDAR_SYNC_INLINE", app.testing):
        sync_users(linked)
    else:
        threading.Thread(target=_sync_in_background, args=(app, linked), daemon=True).start()
