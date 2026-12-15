"""Settings read from environment variables. Copy .env.example to .env to set them."""
import os
from datetime import timedelta

REQUIRED = ("SECRET_KEY",)


def _flag(name):
    return os.environ.get(name, "").strip().lower() in ("1", "true", "yes", "on")


def _with_driver(url):
    """Use the psycopg 3 driver for PostgreSQL URLs (SQLAlchemy defaults to psycopg2)."""
    for prefix in ("postgres://", "postgresql://"):
        if url.startswith(prefix):
            return "postgresql+psycopg://" + url[len(prefix):]
    return url


def load_config(app, overrides=None):
    app.config.update(
        SECRET_KEY=os.environ.get("SECRET_KEY"),
        SQLALCHEMY_DATABASE_URI=os.environ.get("DATABASE_URL")
        or "sqlite:///" + os.path.join(app.instance_path, "scheduler.db"),
        SQLALCHEMY_TRACK_MODIFICATIONS=False,
        # Password given to the demo accounts created by `flask --app run seed`.
        DEMO_PASSWORD=os.environ.get("DEMO_PASSWORD") or "demo-password",
        PERMANENT_SESSION_LIFETIME=timedelta(hours=2),  # logged out after 2 idle hours
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_SECURE=_flag("SESSION_COOKIE_SECURE"),
        # Calendar sync over OAuth (optional). A provider appears on the instructor
        # dashboard only when its client id and secret are set.
        GOOGLE_CLIENT_ID=os.environ.get("GOOGLE_CLIENT_ID", ""),
        GOOGLE_CLIENT_SECRET=os.environ.get("GOOGLE_CLIENT_SECRET", ""),
        MICROSOFT_CLIENT_ID=os.environ.get("MICROSOFT_CLIENT_ID", ""),
        MICROSOFT_CLIENT_SECRET=os.environ.get("MICROSOFT_CLIENT_SECRET", ""),
        MICROSOFT_TENANT=os.environ.get("MICROSOFT_TENANT") or "common",
        # Time zone the class times are in (IANA name).
        CALENDAR_TIMEZONE=os.environ.get("CALENDAR_TIMEZONE") or "America/Chicago",
        # Public address of the site, e.g. https://smart-scheduler.onrender.com. Behind a
        # proxy that ends HTTPS (Render) Flask sees http://, so OAuth redirect URLs use this.
        PUBLIC_URL=os.environ.get("PUBLIC_URL", ""),
    )
    if overrides:
        app.config.update(overrides)
    app.config["SQLALCHEMY_DATABASE_URI"] = _with_driver(app.config["SQLALCHEMY_DATABASE_URI"])

    missing = [name for name in REQUIRED if not app.config.get(name)]
    if missing:
        raise RuntimeError(f"Missing required setting(s): {', '.join(missing)}. "
                           "Copy .env.example to .env and fill them in.")
