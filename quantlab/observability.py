"""Observability primitives: error tracking, request correlation, health.

* :func:`init_error_tracking` — opt-in Sentry via ``SENTRY_DSN`` (no DSN ⇒
  complete no-op). Performance tracing stays off; this is error tracking only.
* Request-ID correlation — every request gets an id stored in a ContextVar,
  mirrored onto responses as ``X-Request-ID``, injected into JSON log records,
  and tagged in Sentry events.
* :func:`build_health_snapshot` — the data behind the admin health endpoint.
"""
from __future__ import annotations

import logging
import os
import time
import uuid
from contextvars import ContextVar
from pathlib import Path

_REQUEST_ID: ContextVar[str] = ContextVar("request_id", default="")
_PROCESS_START = time.time()
_ROOT = Path(__file__).resolve().parent.parent
_VERSION_CACHE: str | None = None


# error tracking

def init_error_tracking(service: str) -> bool:
    """Initialise Sentry when SENTRY_DSN is configured. Returns whether the
    SDK became active. Safe to call in any process (web or worker)."""
    dsn = os.environ.get("SENTRY_DSN", "").strip()
    if not dsn:
        return False
    try:
        import sentry_sdk
        from sentry_sdk.integrations.flask import FlaskIntegration

        sentry_sdk.init(
            dsn=dsn,
            integrations=[FlaskIntegration()],
            traces_sample_rate=0.0,   # error tracking only
            send_default_pii=False,
        )
        sentry_sdk.set_tag("service", service)
        return True
    except Exception:
        logging.getLogger(__name__).warning(
            "SENTRY_DSN configured but Sentry initialisation failed", exc_info=True
        )
        return False


# request correlation

def new_request_id() -> str:
    return uuid.uuid4().hex[:16]


def get_request_id() -> str:
    return _REQUEST_ID.get()


def register_request_correlation(app) -> None:
    """Attach id assignment + response header to a Flask app."""
    from flask import g

    @app.before_request
    def _assign_request_id():
        rid = new_request_id()
        _REQUEST_ID.set(rid)
        g.request_id = rid
        try:
            import sentry_sdk

            sentry_sdk.set_tag("request_id", rid)
        except Exception:
            pass

    @app.after_request
    def _echo_request_id(response):
        rid = getattr(g, "request_id", "") or _REQUEST_ID.get()
        if rid:
            response.headers["X-Request-ID"] = rid
        return response


# health snapshot

def app_version() -> str:
    global _VERSION_CACHE
    if _VERSION_CACHE is None:
        try:
            import tomllib

            data = tomllib.loads((_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
            _VERSION_CACHE = data.get("project", {}).get("version", "unknown")
        except Exception:
            _VERSION_CACHE = "unknown"
    return _VERSION_CACHE


def build_health_snapshot() -> dict:
    """Aggregate operational vitals for the admin health endpoint."""
    from core.utils import DATABASE_PATH, db_connection

    db_path = Path(DATABASE_PATH)
    db_size = db_path.stat().st_size if db_path.exists() else 0

    jobs: dict[str, int] = {}
    news_rows = 0
    users = 0
    try:
        with db_connection() as conn:
            for row in conn.execute(
                "SELECT status, COUNT(*) AS c FROM backtest_runs GROUP BY status"
            ).fetchall():
                jobs[row["status"]] = row["c"]
            news_rows = conn.execute("SELECT COUNT(*) AS c FROM news").fetchone()["c"]
            users = conn.execute("SELECT COUNT(*) AS c FROM users").fetchone()["c"]
    except Exception:
        pass

    workers: dict = {}
    try:
        from core.worker_state import get_state

        workers["news"] = get_state("news") or {}
        workers["blogger"] = get_state("blogger") or {}
    except Exception:
        pass

    return {
        "version": app_version(),
        "uptime_seconds": int(time.time() - _PROCESS_START),
        "db": {
            "path": str(db_path),
            "size_bytes": db_size,
            "users": users,
            "news_rows": news_rows,
        },
        "backtest_runs": jobs,
        "workers": workers,
    }
