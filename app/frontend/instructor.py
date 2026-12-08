"""Instructor pages: preferences, read-only timetable, change requests, calendar."""
import secrets

from flask import (
    Blueprint, current_app, flash, g, redirect, render_template, request, session, url_for,
)

from ..backend import calendar_sync
from ..backend import services
from .auth import require_role
from ..backend.models import (
    INSTRUCTOR, PERIODS, ROOM_TYPES, ChangeRequest, Course, GoogleCalendarConnection, db,
)
from ..backend.services import DAYS, HOURS, ValidationError

bp = Blueprint("instructor", __name__, url_prefix="/instructor")


@bp.before_request
def only_instructors():
    return require_role(INSTRUCTOR)


@bp.get("/")
def dashboard():
    schedule = services.published_schedule()
    return render_template(
        "instructor/dashboard.html",
        courses=Course.query.filter_by(instructor_id=g.user.id).order_by(Course.code).all(),
        workloads=services.workloads(),
        schedule=schedule,
        sessions=services.instructor_sessions(g.user, schedule) if schedule else [],
        my_requests=ChangeRequest.query.filter_by(instructor_id=g.user.id)
                                       .order_by(ChangeRequest.created_at.desc()).all(),
        days=DAYS,
        google_calendar_connected=g.user.google_calendar is not None,
    )


@bp.route("/courses/<int:course_id>/preferences", methods=["GET", "POST"])
def preferences(course_id):
    course = services.instructor_course(g.user, course_id)
    if request.method == "POST":
        data = request.form.to_dict()
        data["preferred_days"] = request.form.getlist("preferred_days")
        try:
            services.save_preference(g.user, course_id, data)
        except ValidationError as e:
            flash(str(e), "error")
        else:
            flash(f"Preferences for {course.code} saved.", "success")
            return redirect(url_for("instructor.dashboard"))
    return render_template("instructor/preferences.html", course=course, pref=course.preference,
                           days=DAYS, periods=PERIODS,
                           venues=[t for t in ROOM_TYPES if t != "lab"])


@bp.route("/availability", methods=["GET", "POST"])
def availability():
    if request.method == "POST":
        try:
            services.save_unavailability(g.user, request.form.getlist("unavailable"))
        except ValidationError as e:
            flash(str(e), "error")
        else:
            flash("Your availability was saved. It applies the next time a schedule is generated.",
                  "success")
            return redirect(url_for("instructor.availability"))
    return render_template("instructor/availability.html", blocked=g.user.blocked_slots,
                           days=DAYS, hours=HOURS)


@bp.get("/schedule")
def schedule():
    published = services.published_schedule()
    return render_template(
        "instructor/schedule.html",
        schedule=published,
        grid=services.timetable_grid(published.sessions) if published else {},
        days=DAYS, hours=HOURS,
    )


@bp.post("/requests")
def create_request():
    try:
        services.create_change_request(g.user, request.form.get("session_id"),
                                       request.form.get("message"))
    except ValidationError as e:
        flash(str(e), "error")
    else:
        flash("Change request sent to the coordinators.", "success")
    return redirect(url_for("instructor.dashboard"))


def _google_redirect_uri():
    return (current_app.config.get("GOOGLE_OAUTH_REDIRECT_URI")
            or url_for("instructor.google_calendar_callback", _external=True))


@bp.get("/calendar/google/connect")
def google_calendar_connect():
    if not calendar_sync.is_configured():
        flash("Google Calendar is not configured. Contact the administrator.", "error")
        return redirect(url_for("instructor.dashboard"))
    state = secrets.token_urlsafe(32)
    session["google_calendar_oauth"] = {"state": state, "user_id": g.user.id}
    return redirect(calendar_sync.authorization_url(state, _google_redirect_uri()))


@bp.get("/calendar/google/callback")
def google_calendar_callback():
    flow = session.pop("google_calendar_oauth", None)
    if (not flow or flow["user_id"] != g.user.id
            or not secrets.compare_digest(flow["state"], request.args.get("state", ""))):
        flash("Google authorization could not be verified. Please try connecting again.", "error")
        return redirect(url_for("instructor.dashboard"))
    if request.args.get("error"):
        flash("Google Calendar connection was not completed.", "error")
        return redirect(url_for("instructor.dashboard"))

    try:
        token = calendar_sync.exchange_code(request.args.get("code", ""), _google_redirect_uri())
        refresh_token = token.get("refresh_token")
        if not refresh_token:
            connection = db.session.get(GoogleCalendarConnection, g.user.id)
            if connection:
                refresh_token = calendar_sync.decrypt_refresh_token(
                    connection.encrypted_refresh_token)
        if not refresh_token:
            raise calendar_sync.CalendarSyncError(
                "Google did not provide offline access. Please reconnect and approve access."
            )
        calendar_sync.save_connection(g.user, refresh_token)
    except calendar_sync.CalendarSyncError as exc:
        flash(str(exc), "error")
        return redirect(url_for("instructor.dashboard"))

    schedule = services.published_schedule()
    if schedule:
        try:
            calendar_sync.sync_instructor(g.user, schedule)
        except calendar_sync.CalendarSyncError as exc:
            flash(f"Google Calendar connected, but sync failed: {exc}", "error")
            return redirect(url_for("instructor.dashboard"))
    flash("Google Calendar connected and synchronized.", "success")
    return redirect(url_for("instructor.dashboard"))


@bp.post("/calendar/google/disconnect")
def google_calendar_disconnect():
    try:
        calendar_sync.disconnect(g.user)
    except calendar_sync.CalendarSyncError as exc:
        flash(str(exc), "error")
    else:
        flash("Google Calendar disconnected.", "success")
    return redirect(url_for("instructor.dashboard"))
