"""Instructor pages: preferences, read-only timetable, change requests, calendar."""
from flask import (Blueprint, Response, current_app, flash, g, redirect, render_template, request,
                   session, url_for)

from ..backend import calendar_sync, services
from .auth import require_role
from ..backend.models import INSTRUCTOR, PERIODS, ROOM_TYPES, ChangeRequest, Course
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
        exams=services.instructor_exams(g.user, schedule) if schedule else [],
        notifications=services.notifications(g.user),
        feed_url=url_for("feeds.calendar", token=services.calendar_token(g.user),
                         _external=True),
        calendar_accounts=calendar_sync.available(g.user),
        my_requests=ChangeRequest.query.filter_by(instructor_id=g.user.id)
                                       .order_by(ChangeRequest.created_at.desc()).all(),
        days=DAYS,
    )


@bp.post("/notifications/read")
def read_notifications():
    services.mark_notifications_read(g.user)
    return redirect(url_for("instructor.dashboard"))


@bp.post("/calendar/reset")
def reset_calendar_link():
    services.calendar_token(g.user, reset=True)
    flash("Your old calendar link no longer works. Subscribe again with the new link.",
          "success")
    return redirect(url_for("instructor.dashboard", _anchor="calendar"))


def _oauth_redirect_uri(provider):
    # Must match the redirect URI registered with Google / Microsoft exactly.
    path = url_for("instructor.calendar_callback", provider=provider)
    public = current_app.config.get("PUBLIC_URL", "").rstrip("/")
    return public + path if public else url_for("instructor.calendar_callback",
                                                provider=provider, _external=True)


def _back_to_calendar():
    return redirect(url_for("instructor.dashboard", _anchor="calendar"))


# A link, not a form: the CSP's form-action 'self' would block a form that redirects to Google.
@bp.get("/calendar/<provider>/connect")
def connect_calendar(provider):
    url, pending = calendar_sync.begin_authorization(provider, _oauth_redirect_uri(provider))
    session["calendar_oauth"] = pending
    return redirect(url)


@bp.get("/calendar/<provider>/callback")
def calendar_callback(provider):
    pending = session.pop("calendar_oauth", None)
    try:
        conn = calendar_sync.complete_authorization(
            g.user, provider, pending, request.args, _oauth_redirect_uri(provider))
    except ValidationError as e:
        flash(str(e), "error")
    else:
        label = calendar_sync.provider(provider).label
        if conn.last_error:
            flash(f"{label} is connected, but the first update failed: {conn.last_error}",
                  "error")
        else:
            flash(f'{label} is connected. Your classes and exams are in its '
                  f'"{calendar_sync.CALENDAR_NAME}" calendar.', "success")
    return _back_to_calendar()


@bp.post("/calendar/<provider>/sync")
def sync_calendar(provider):
    conn = next((a["connection"] for a in calendar_sync.available(g.user)
                 if a["provider"].name == provider and a["connection"]), None)
    if conn is None:
        raise services.NotFoundError("This calendar is not connected.")
    calendar_sync.sync_connection(conn)
    if conn.last_error:
        flash(f"The update failed: {conn.last_error}", "error")
    else:
        flash("Your calendar is up to date.", "success")
    return _back_to_calendar()


@bp.post("/calendar/<provider>/disconnect")
def disconnect_calendar(provider):
    if calendar_sync.disconnect(g.user, provider):
        flash(f'Disconnected. The "{calendar_sync.CALENDAR_NAME}" calendar was removed from '
              "that account.", "success")
    else:
        # Not provider(): that refuses services whose credentials were since removed.
        label = calendar_sync.label(provider)
        flash(f'Disconnected, but the app could not delete the "{calendar_sync.CALENDAR_NAME}" '
              f"calendar from your {label} account. Delete it yourself in {label}'s calendar "
              "settings.", "error")
    return _back_to_calendar()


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
        exams=published.exams if published else [],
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


@bp.get("/calendar.ics")
def calendar():
    published = services.published_schedule()
    if published is None:
        flash("There is no published schedule yet.", "error")
        return redirect(url_for("instructor.dashboard"))
    return Response(
        services.instructor_calendar(g.user, published),
        mimetype="text/calendar",
        headers={"Content-Disposition": "attachment; filename=teaching-schedule.ics"},
    )
