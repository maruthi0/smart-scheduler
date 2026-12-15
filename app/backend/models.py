"""Database models."""
import hashlib
from datetime import datetime

from flask_sqlalchemy import SQLAlchemy
from werkzeug.security import check_password_hash, generate_password_hash

db = SQLAlchemy()

COORDINATOR = "coordinator"
INSTRUCTOR = "instructor"
ROLES = (COORDINATOR, INSTRUCTOR)

ROOM_TYPES = ("theater", "lecture_hall", "small_room", "lab")
PERIODS = ("any", "morning", "afternoon")

DRAFT, PUBLISHED, ARCHIVED = "draft", "published", "archived"
PENDING, ACCEPTED, REJECTED = "pending", "accepted", "rejected"
MIDTERM, FINAL = "midterm", "final"

DEFAULT_MAX_HOURS = 12  # teaching hours a week an instructor can work, until a coordinator edits it
LOCKED_HASH = "!"  # stored instead of a password hash; matches no password


class User(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    username = db.Column(db.String(80), unique=True, nullable=False)
    full_name = db.Column(db.String(120), default="")
    role = db.Column(db.String(20), nullable=False)
    password_hash = db.Column(db.String(255), nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.now, nullable=False)
    max_hours = db.Column(db.Integer, nullable=False, default=DEFAULT_MAX_HOURS)
    must_change_password = db.Column(db.Boolean, nullable=False, default=False)
    calendar_token = db.Column(db.String(64), unique=True)  # secret part of the calendar feed URL

    courses = db.relationship("Course", back_populates="instructor")
    unavailable = db.relationship("Unavailability", cascade="all, delete-orphan")

    @property
    def display_name(self):
        return self.full_name or self.username

    @property
    def assigned_hours(self):
        return sum(c.lecture_hours + c.lab_hours for c in self.courses)

    @property
    def hours_left(self):
        return self.max_hours - self.assigned_hours

    @property
    def blocked_slots(self):
        return frozenset((u.day, u.hour) for u in self.unavailable)

    @property
    def is_locked(self):
        return self.password_hash == LOCKED_HASH

    @property
    def session_token(self):
        # Derived from the password hash, so a change, reset or lock ends existing sessions.
        return hashlib.sha256(self.password_hash.encode()).hexdigest()[:32]

    @property
    def is_coordinator(self):
        return self.role == COORDINATOR

    @property
    def unread_notifications(self):
        return Notification.query.filter_by(user_id=self.id, read=False).count()

    def set_password(self, password):
        self.password_hash = generate_password_hash(password)

    def check_password(self, password):
        return check_password_hash(self.password_hash, password)


class Unavailability(db.Model):
    """Hard constraint: this instructor cannot teach in this time slot."""
    instructor_id = db.Column(db.Integer, db.ForeignKey("user.id"), primary_key=True)
    day = db.Column(db.Integer, primary_key=True)
    hour = db.Column(db.Integer, primary_key=True)


class LoginAttempt(db.Model):
    """Recent failed logins for one username, used to slow down password guessing."""
    username = db.Column(db.String(80), primary_key=True)
    failures = db.Column(db.Integer, nullable=False, default=0)
    last_failure = db.Column(db.DateTime, nullable=False)


class Room(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(60), unique=True, nullable=False)
    capacity = db.Column(db.Integer, nullable=False)
    room_type = db.Column(db.String(20), nullable=False)


class Course(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    code = db.Column(db.String(20), unique=True, nullable=False)
    title = db.Column(db.String(120), nullable=False)
    enrollment = db.Column(db.Integer, nullable=False)
    lecture_hours = db.Column(db.Integer, nullable=False, default=3)
    lab_hours = db.Column(db.Integer, nullable=False, default=0)
    instructor_id = db.Column(db.Integer, db.ForeignKey("user.id"))

    instructor = db.relationship("User", back_populates="courses")
    preference = db.relationship("CoursePreference", back_populates="course",
                                 uselist=False, cascade="all, delete-orphan")


class NoOverlap(db.Model):
    """Hard constraint: two courses (e.g. same-cohort core courses) must not clash."""
    id = db.Column(db.Integer, primary_key=True)
    course_a_id = db.Column(db.Integer, db.ForeignKey("course.id"), nullable=False)
    course_b_id = db.Column(db.Integer, db.ForeignKey("course.id"), nullable=False)

    course_a = db.relationship("Course", foreign_keys=[course_a_id])
    course_b = db.relationship("Course", foreign_keys=[course_b_id])


class CoursePreference(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    course_id = db.Column(db.Integer, db.ForeignKey("course.id"), unique=True, nullable=False)
    midterms = db.Column(db.Integer, nullable=False, default=1)
    final_exam = db.Column(db.Boolean, nullable=False, default=True)
    venue_type = db.Column(db.String(20))
    preferred_days = db.Column(db.String(20), default="")  # e.g. "0,2,4"
    preferred_period = db.Column(db.String(10), nullable=False, default="any")
    updated_at = db.Column(db.DateTime, default=datetime.now, onupdate=datetime.now)

    course = db.relationship("Course", back_populates="preference")

    @property
    def days(self):
        return [int(d) for d in self.preferred_days.split(",") if d]


class Schedule(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    semester = db.Column(db.String(40), nullable=False)
    start_date = db.Column(db.Date, nullable=False)
    end_date = db.Column(db.Date, nullable=False)
    status = db.Column(db.String(20), nullable=False, default=DRAFT)
    soft_penalty = db.Column(db.Integer, nullable=False, default=0)
    created_at = db.Column(db.DateTime, default=datetime.now, nullable=False)

    sessions = db.relationship(
        "ScheduledSession", back_populates="schedule", cascade="all, delete-orphan",
        order_by="(ScheduledSession.day, ScheduledSession.hour)",
    )
    requests = db.relationship("ChangeRequest", back_populates="schedule",
                               cascade="all, delete-orphan")
    exams = db.relationship("Exam", back_populates="schedule", cascade="all, delete-orphan",
                            order_by="(Exam.date, Exam.hour, Exam.id)")


class ScheduledSession(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    schedule_id = db.Column(db.Integer, db.ForeignKey("schedule.id"), nullable=False)
    course_id = db.Column(db.Integer, db.ForeignKey("course.id"), nullable=False)
    room_id = db.Column(db.Integer, db.ForeignKey("room.id"), nullable=False)
    day = db.Column(db.Integer, nullable=False)   # 0 = Monday
    hour = db.Column(db.Integer, nullable=False)  # start hour, 24h clock
    kind = db.Column(db.String(10), nullable=False)

    schedule = db.relationship("Schedule", back_populates="sessions")
    course = db.relationship("Course")
    room = db.relationship("Room")


class ChangeRequest(db.Model):
    """An instructor's suggestion to change the schedule. Only coordinators act on it."""
    id = db.Column(db.Integer, primary_key=True)
    schedule_id = db.Column(db.Integer, db.ForeignKey("schedule.id"), nullable=False)
    session_id = db.Column(db.Integer, db.ForeignKey("scheduled_session.id",
                                                     ondelete="SET NULL"))
    instructor_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)
    message = db.Column(db.Text, nullable=False)
    status = db.Column(db.String(20), nullable=False, default=PENDING)
    response = db.Column(db.Text, default="")
    created_at = db.Column(db.DateTime, default=datetime.now, nullable=False)

    schedule = db.relationship("Schedule", back_populates="requests")
    session = db.relationship("ScheduledSession")
    instructor = db.relationship("User")


class Exam(db.Model):
    """A midterm (held in one of the course's class meetings) or a final (in finals week)."""
    id = db.Column(db.Integer, primary_key=True)
    schedule_id = db.Column(db.Integer, db.ForeignKey("schedule.id"), nullable=False)
    course_id = db.Column(db.Integer, db.ForeignKey("course.id"), nullable=False)
    room_id = db.Column(db.Integer, db.ForeignKey("room.id"), nullable=False)
    kind = db.Column(db.String(10), nullable=False)  # MIDTERM or FINAL
    number = db.Column(db.Integer, nullable=False, default=1)  # midterm 1, 2, ...
    date = db.Column(db.Date, nullable=False)
    hour = db.Column(db.Integer, nullable=False)  # start hour, 24h clock
    hours = db.Column(db.Integer, nullable=False)  # length

    schedule = db.relationship("Schedule", back_populates="exams")
    course = db.relationship("Course")
    room = db.relationship("Room")

    @property
    def label(self):
        return f"Midterm {self.number}" if self.kind == MIDTERM else "Final exam"


class CalendarConnection(db.Model):
    """An instructor's Google Calendar or Outlook account, linked over OAuth. The app writes
    only to a calendar it created there. Tokens are stored encrypted (calendar_sync.py)."""
    __table_args__ = (db.UniqueConstraint("user_id", "provider"),)

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)
    provider = db.Column(db.String(20), nullable=False)  # "google" or "microsoft"
    account = db.Column(db.String(255), nullable=False, default="")  # e.g. the email address
    refresh_token = db.Column(db.Text, nullable=False)
    access_token = db.Column(db.Text)
    expires_at = db.Column(db.DateTime)  # UTC
    calendar_id = db.Column(db.String(255))
    events = db.Column(db.Text, nullable=False, default="{}")  # JSON {uid: {"id", "hash"}}
    last_synced_at = db.Column(db.DateTime)  # UTC
    last_error = db.Column(db.String(300))
    needs_reconnect = db.Column(db.Boolean, nullable=False, default=False)

    user = db.relationship("User")


class Notification(db.Model):
    """A message for one user, e.g. that a schedule was published."""
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)
    message = db.Column(db.String(300), nullable=False)
    read = db.Column(db.Boolean, nullable=False, default=False)
    created_at = db.Column(db.DateTime, default=datetime.now, nullable=False)
