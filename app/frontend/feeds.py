"""Calendar subscription feed. Calendar apps cannot log in, so the secret link is the key."""
from flask import Blueprint, Response

from ..backend import services

bp = Blueprint("feeds", __name__)


@bp.get("/calendar/<token>.ics")
def calendar(token):
    owner = services.calendar_owner(token)  # unknown or replaced link -> 404
    return Response(services.instructor_calendar(owner, services.published_schedule()),
                    mimetype="text/calendar", headers={"Cache-Control": "no-cache"})
