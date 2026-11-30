"""
SQLite-backed cache for instrument profile snapshots.

Profiles (sector, market cap, 52-week range, ...) change slowly, so each
Yahoo ``.info`` fetch is cached for ``PROFILE_TTL_HOURS``.  When a refresh
fails the stale snapshot is still served (fail-open) so the dashboard
asset-overview panel never breaks on a transient network error.

All access funnels through ``core.utils.db_connection`` (architecture guard:
no direct ``sqlite3.connect`` outside the choke points), so the table lives
in the project's main ``quant_lab.sqlite3`` database.
"""

import datetime as dt_lib
import json
import logging

from core.utils import db_connection

logger = logging.getLogger(__name__)

PROFILE_TTL_HOURS = 24

_ensured = False


def _ensure_table() -> None:
    """Create the ``instrument_profile`` table on first use (idempotent)."""
    global _ensured
    if _ensured:
        return
    with db_connection() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS instrument_profile (
                symbol     TEXT PRIMARY KEY,
                payload    TEXT NOT NULL,
                fetched_at TEXT NOT NULL
            )
        """)
    _ensured = True
    logger.info("instrument_profile table ready.")


def get_cached_profile(symbol: str, max_age_hours: int = PROFILE_TTL_HOURS):
    """
    Return ``(profile_dict | None, fetched_at_str | None, is_stale)``.

    ``profile_dict`` is None when nothing (valid) is stored for the symbol;
    ``is_stale`` is True when a row exists but is older than the TTL.
    """
    _ensure_table()
    with db_connection() as conn:
        row = conn.execute(
            "SELECT payload, fetched_at FROM instrument_profile WHERE symbol = ?",
            (symbol.upper(),),
        ).fetchone()
    if row is None:
        return None, None, False
    try:
        profile = json.loads(row["payload"])
    except (TypeError, ValueError):
        return None, None, False
    if not isinstance(profile, dict):
        return None, None, False
    try:
        fetched_at = dt_lib.datetime.strptime(row["fetched_at"], "%Y-%m-%d %H:%M:%S")
        age_hours = (dt_lib.datetime.now() - fetched_at).total_seconds() / 3600
        is_stale = age_hours >= max_age_hours
    except (TypeError, ValueError):
        is_stale = True
    return profile, row["fetched_at"], is_stale


def save_profile(symbol: str, profile: dict) -> None:
    """Insert or replace the cached profile snapshot for ``symbol``."""
    _ensure_table()
    payload = json.dumps(profile)
    fetched_at = dt_lib.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with db_connection() as conn:
        conn.execute(
            """
            INSERT INTO instrument_profile (symbol, payload, fetched_at)
            VALUES (?, ?, ?)
            ON CONFLICT(symbol) DO UPDATE SET payload=excluded.payload,
                                              fetched_at=excluded.fetched_at
            """,
            (symbol.upper(), payload, fetched_at),
        )
