"""Google Calendar OAuth and event synchronization."""
import base64
import hashlib
import json
from datetime import datetime, time, timezone
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from cryptography.fernet import Fernet, InvalidToken
from flask import current_app

from .models import GoogleCalendarConnection, GoogleCalendarEvent, User, db

AUTHORIZATION_ENDPOINT = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_ENDPOINT = "https://oauth2.googleapis.com/token"
REVOCATION_ENDPOINT = "https://oauth2.googleapis.com/revoke"
CALENDAR_API = "https://www.googleapis.com/calendar/v3"
CALENDAR_SCOPE = "https://www.googleapis.com/auth/calendar.events"


class CalendarSyncError(Exception):
    """A Google Calendar authorization or synchronization failure."""


def is_configured():
    return bool(current_app.config.get("GOOGLE_OAUTH_CLIENT_ID")
                and current_app.config.get("GOOGLE_OAUTH_CLIENT_SECRET"))


def encrypt_refresh_token(refresh_token):
    key = hashlib.sha256(
        (current_app.config["SECRET_KEY"] + ":google-calendar-token").encode()
    ).digest()
    return Fernet(base64.urlsafe_b64encode(key)).encrypt(refresh_token.encode()).decode()


def decrypt_refresh_token(encrypted_token):
    key = hashlib.sha256(
        (current_app.config["SECRET_KEY"] + ":google-calendar-token").encode()
    ).digest()
    try:
        return Fernet(base64.urlsafe_b64encode(key)).decrypt(
            encrypted_token.encode()
        ).decode()
    except (InvalidToken, ValueError) as exc:
        raise CalendarSyncError(
            "Stored Google authorization could not be decrypted. Reconnect Google Calendar."
        ) from exc


def save_connection(instructor, refresh_token):
    connection = db.session.get(GoogleCalendarConnection, instructor.id)
    if connection is None:
        connection = GoogleCalendarConnection(instructor=instructor)
        db.session.add(connection)
    connection.encrypted_refresh_token = encrypt_refresh_token(refresh_token)
    db.session.commit()
    return connection


def _http_request(url, method="GET", form=None, payload=None, access_token=None):
    headers = {"Accept": "application/json"}
    body = None
    if form is not None:
        headers["Content-Type"] = "application/x-www-form-urlencoded"
        body = urlencode(form).encode()
    elif payload is not None:
        headers["Content-Type"] = "application/json"
        body = json.dumps(payload).encode()
    if access_token:
        headers["Authorization"] = f"Bearer {access_token}"

    request = Request(url, data=body, headers=headers, method=method)
    try:
        with urlopen(request, timeout=15) as response:
            return response.status, response.read()
    except HTTPError as exc:
        return exc.code, exc.read()
    except URLError as exc:
        raise CalendarSyncError("Could not reach Google. Try again later.") from exc
    except TimeoutError as exc:
        raise CalendarSyncError("Google did not respond in time. Try again later.") from exc


def _json_response(status, body):
    if not 200 <= status < 300:
        raise CalendarSyncError(
            f"Google Calendar request failed (HTTP {status}). Reconnect and try again."
        )
    if not body:
        return {}
    try:
        return json.loads(body)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise CalendarSyncError("Google returned an invalid response.") from exc


def authorization_url(state, redirect_uri):
    params = {
        "client_id": current_app.config["GOOGLE_OAUTH_CLIENT_ID"],
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": CALENDAR_SCOPE,
        "access_type": "offline",
        "include_granted_scopes": "true",
        "prompt": "consent",
        "state": state,
    }
    return AUTHORIZATION_ENDPOINT + "?" + urlencode(params)


def exchange_code(code, redirect_uri):
    status, body = _http_request(
        TOKEN_ENDPOINT,
        method="POST",
        form={
            "code": code,
            "client_id": current_app.config["GOOGLE_OAUTH_CLIENT_ID"],
            "client_secret": current_app.config["GOOGLE_OAUTH_CLIENT_SECRET"],
            "redirect_uri": redirect_uri,
            "grant_type": "authorization_code",
        },
    )
    return _json_response(status, body)


def _access_token(connection):
    refresh_token = decrypt_refresh_token(connection.encrypted_refresh_token)
    status, body = _http_request(
        TOKEN_ENDPOINT,
        method="POST",
        form={
            "client_id": current_app.config["GOOGLE_OAUTH_CLIENT_ID"],
            "client_secret": current_app.config["GOOGLE_OAUTH_CLIENT_SECRET"],
            "refresh_token": refresh_token,
            "grant_type": "refresh_token",
        },
    )
    token = _json_response(status, body).get("access_token")
    if not token:
        raise CalendarSyncError("Google did not provide an access token. Reconnect and try again.")
    return token


def _api_request(access_token, method, event_id=None, payload=None, missing_ok=False):
    path = "/calendars/primary/events"
    if event_id:
        path += "/" + event_id
    status, body = _http_request(
        CALENDAR_API + path, method=method, payload=payload, access_token=access_token,
    )
    if missing_ok and status == 404:
        return None
    return _json_response(status, body)


def _event_id(instructor_id, session_id):
    value = f"smart-scheduler:{instructor_id}:{session_id}".encode()
    return base64.b32hexencode(hashlib.sha256(value).digest()).decode().lower().rstrip("=")


def _event_payload(session, schedule, event_id):
    zone_name = current_app.config["GOOGLE_CALENDAR_TIMEZONE"]
    try:
        zone = ZoneInfo(zone_name)
    except ZoneInfoNotFoundError as exc:
        raise CalendarSyncError("GOOGLE_CALENDAR_TIMEZONE is not a valid timezone.") from exc

    offset = (session.day - schedule.start_date.weekday()) % 7
    first_date = schedule.start_date.fromordinal(schedule.start_date.toordinal() + offset)
    if first_date > schedule.end_date:
        return None
    start = datetime.combine(first_date, time(session.hour), tzinfo=zone)
    end = datetime.combine(first_date, time(session.hour + 1), tzinfo=zone)
    until = datetime.combine(schedule.end_date, time(23, 59, 59), tzinfo=zone)
    until_utc = until.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return {
        "id": event_id,
        "summary": f"{session.course.code} {session.kind.title()}",
        "location": session.room.name,
        "description": session.course.title,
        "start": {"dateTime": start.isoformat(), "timeZone": zone_name},
        "end": {"dateTime": end.isoformat(), "timeZone": zone_name},
        "recurrence": [f"RRULE:FREQ=WEEKLY;UNTIL={until_utc}"],
    }


def sync_instructor(instructor, schedule):
    connection = db.session.get(GoogleCalendarConnection, instructor.id)
    if connection is None:
        return False

    access_token = _access_token(connection)
    sessions = [
        session for session in schedule.sessions
        if session.course.instructor_id == instructor.id
    ]
    payloads = {
        session.id: (session, _event_payload(
            session, schedule, _event_id(instructor.id, session.id)
        ))
        for session in sessions
    }
    payloads = {session_id: pair for session_id, pair in payloads.items() if pair[1] is not None}
    current_ids = set(payloads)
    existing = {
        event.session_id: event for event in connection.events
    }

    for session, payload in payloads.values():
        event_id = payload["id"]
        result = _api_request(access_token, "PATCH", event_id, payload, missing_ok=True)
        if result is None:
            _api_request(access_token, "POST", payload=payload)

        record = existing.get(session.id)
        if record is None:
            record = GoogleCalendarEvent(
                instructor_id=instructor.id, session_id=session.id,
                schedule_id=schedule.id, google_event_id=event_id,
            )
            db.session.add(record)
        else:
            record.schedule_id = schedule.id
            record.google_event_id = event_id

    for session_id, record in existing.items():
        if session_id not in current_ids:
            _api_request(access_token, "DELETE", record.google_event_id, missing_ok=True)
            db.session.delete(record)
    db.session.commit()
    return True


def sync_connected_instructors(schedule):
    failures = []
    connections = GoogleCalendarConnection.query.order_by(
        GoogleCalendarConnection.instructor_id
    ).all()
    for connection in connections:
        instructor = db.session.get(User, connection.instructor_id)
        try:
            sync_instructor(instructor, schedule)
        except CalendarSyncError as exc:
            db.session.rollback()
            failures.append((instructor.display_name, str(exc)))
    return failures


def disconnect(instructor):
    connection = db.session.get(GoogleCalendarConnection, instructor.id)
    if connection is None:
        return
    refresh_token = decrypt_refresh_token(connection.encrypted_refresh_token)
    access_token = _access_token(connection)
    for event in list(connection.events):
        _api_request(access_token, "DELETE", event.google_event_id, missing_ok=True)
    status, _ = _http_request(
        REVOCATION_ENDPOINT, method="POST", form={"token": refresh_token},
    )
    if not 200 <= status < 300:
        raise CalendarSyncError(
            f"Google authorization revocation failed (HTTP {status}). Try again."
        )
    db.session.delete(connection)
    db.session.commit()
