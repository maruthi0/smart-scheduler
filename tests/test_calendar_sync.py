from app.backend import calendar_sync
from app.backend.models import GoogleCalendarConnection, GoogleCalendarEvent
from app.backend import services


def test_refresh_tokens_are_encrypted_and_reversible(app):
    encrypted = calendar_sync.encrypt_refresh_token("private-refresh-token")

    assert encrypted != "private-refresh-token"
    assert calendar_sync.decrypt_refresh_token(encrypted) == "private-refresh-token"


def test_sync_creates_updates_and_removes_google_events(
        app, catalog, instructor, monkeypatch):
    first_schedule = services.publish_schedule(
        services.generate_schedule("Fall 2026", "2026-08-24", "2026-12-11").id)
    calendar_sync.save_connection(instructor, "refresh-token")
    remote_events = {}
    operations = []

    monkeypatch.setattr(calendar_sync, "_access_token", lambda connection: "access-token")

    def api_request(access_token, method, event_id=None, payload=None, missing_ok=False):
        operations.append((method, event_id, payload))
        if method == "PATCH":
            if event_id in remote_events:
                remote_events[event_id] = payload
                return payload
            return None
        if method == "POST":
            remote_events[event_id or payload["id"]] = payload
            return payload
        if method == "DELETE":
            remote_events.pop(event_id, None)
            return {}
        raise AssertionError(f"Unexpected API method: {method}")

    monkeypatch.setattr(calendar_sync, "_api_request", api_request)

    assert calendar_sync.sync_instructor(instructor, first_schedule) is True
    own_sessions = [s for s in first_schedule.sessions
                    if s.course.instructor_id == instructor.id]
    assert len(remote_events) == len(own_sessions) == 3
    assert GoogleCalendarEvent.query.filter_by(instructor_id=instructor.id).count() == 3
    assert all(
        payload["recurrence"][0].startswith("RRULE:FREQ=WEEKLY;UNTIL=")
        and payload["start"]["timeZone"] == "America/Chicago"
        for _, _, payload in operations if payload
    )

    moved = own_sessions[0]
    moved.day, moved.hour = 2, 10
    services.db.session.commit()
    calendar_sync.sync_instructor(instructor, first_schedule)
    updated = remote_events[calendar_sync._event_id(instructor.id, moved.id)]
    assert updated["start"]["dateTime"].startswith("2026-08-26T10:00:00")

    second_schedule = services.publish_schedule(
        services.generate_schedule("Spring 2027", "2027-01-11", "2027-05-14").id)
    operations.clear()
    calendar_sync.sync_instructor(instructor, second_schedule)

    assert GoogleCalendarEvent.query.filter_by(instructor_id=instructor.id).count() == 3
    assert all(method == "DELETE" for method, _, _ in operations[-3:])
    assert len(remote_events) == 3


def test_sync_without_google_connection_does_nothing(app, instructor, monkeypatch):
    def unexpected_request(*args, **kwargs):
        raise AssertionError("No API requests should happen when not connected.")

    monkeypatch.setattr(calendar_sync, "_http_request", unexpected_request)

    assert calendar_sync.sync_instructor(instructor, None) is False


def test_sync_uses_no_private_token_in_connection(instructor, app):
    connection = calendar_sync.save_connection(instructor, "private-refresh-token")

    assert isinstance(connection, GoogleCalendarConnection)
    assert "private-refresh-token" not in connection.encrypted_refresh_token


def test_disconnect_removes_events_and_revokes_refresh_token(instructor, app, monkeypatch):
    calendar_sync.save_connection(instructor, "private-refresh-token")
    events = [
        GoogleCalendarEvent(
            instructor_id=instructor.id, session_id=session_id, schedule_id=1,
            google_event_id=f"event-{session_id}",
        )
        for session_id in (1, 2)
    ]
    services.db.session.add_all(events)
    services.db.session.commit()
    deleted = []
    revoked = {}

    monkeypatch.setattr(calendar_sync, "_access_token", lambda value: "access-token")
    monkeypatch.setattr(
        calendar_sync, "_api_request",
        lambda access_token, method, event_id=None, payload=None, missing_ok=False:
            deleted.append(event_id) or {},
    )
    monkeypatch.setattr(
        calendar_sync, "_http_request",
        lambda url, method, form: revoked.update(url=url, form=form) or (200, b""),
    )

    calendar_sync.disconnect(instructor)

    assert deleted == ["event-1", "event-2"]
    assert revoked["form"] == {"token": "private-refresh-token"}
    assert services.db.session.get(GoogleCalendarConnection, instructor.id) is None
