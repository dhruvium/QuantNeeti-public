"""Database startup migrations for the local workbench."""
from __future__ import annotations

import datetime as dt
import sqlite3
import time

from core.utils import db_connection

_MAX_ATTEMPTS = 5


def run_migrations() -> None:
    for attempt in range(_MAX_ATTEMPTS):
        try:
            with db_connection() as conn:
                _ensure_local_workspace_user(conn)
            break
        except sqlite3.OperationalError as e:
            if "locked" in str(e).lower() and attempt < _MAX_ATTEMPTS - 1:
                time.sleep(0.5 * (attempt + 1))
            else:
                raise


def _ensure_local_workspace_user(conn) -> None:
    """Ensure the default single-user local workspace record exists."""
    now_iso = dt.datetime.now(dt.timezone.utc).replace(tzinfo=None).isoformat(timespec="seconds")
    conn.execute(
        "INSERT OR IGNORE INTO users (id, email, password_hash, role, status, created_at) "
        "VALUES (1, 'local@localhost', '!', 'user', 'active', ?)",
        (now_iso,),
    )
    conn.execute(
        "INSERT OR IGNORE INTO user_profiles (user_id, full_name, username, theme, language) "
        "VALUES (1, 'Local Workspace', 'local', 'dark', 'en')"
    )
    conn.execute(
        "INSERT OR IGNORE INTO subscriptions (user_id, plan, plan_expiry, status, created_at, updated_at) "
        "VALUES (1, 'unlimited', '', 'active', ?, ?)",
        (now_iso, now_iso),
    )
