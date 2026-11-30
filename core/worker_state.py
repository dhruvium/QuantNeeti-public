"""SQLite-backed worker state snapshots and ring-buffer log persistence."""
from __future__ import annotations

import json
import logging
import random

from core.utils import db_connection

_LOG_CAP_DEFAULT = 300
_PURGE_ODDS = 0.05  # ~1 in 20 emits trims the ring table


def _ensure_tables(conn) -> None:
    conn.execute(
        """CREATE TABLE IF NOT EXISTS worker_logs (
               id INTEGER PRIMARY KEY AUTOINCREMENT,
               worker TEXT NOT NULL,
               ts TEXT NOT NULL,
               level TEXT NOT NULL,
               message TEXT NOT NULL
           )"""
    )
    conn.execute(
        """CREATE TABLE IF NOT EXISTS worker_state (
               worker TEXT PRIMARY KEY,
               state_json TEXT NOT NULL,
               updated_at TEXT NOT NULL
           )"""
    )


def log_message(worker: str, ts: str, level: str, message: str,
                capacity: int = _LOG_CAP_DEFAULT) -> None:
    """Append one log line to the ring table (and occasionally trim it)."""
    try:
        conn = db_connection()
        try:
            _ensure_tables(conn)
            conn.execute(
                "INSERT INTO worker_logs (worker, ts, level, message) VALUES (?, ?, ?, ?)",
                (worker, ts, level, message),
            )
            if random.random() < _PURGE_ODDS:
                conn.execute(
                    """DELETE FROM worker_logs WHERE worker = ? AND id NOT IN (
                           SELECT id FROM worker_logs WHERE worker = ?
                           ORDER BY id DESC LIMIT ?)""",
                    (worker, worker, capacity),
                )
            conn.commit()
        finally:
            conn.close()
    except Exception:
        # Telemetry must never break the worker.
        pass


def set_state(worker: str, updated_at: str, **state) -> None:
    """Upsert a JSON state snapshot for a worker."""
    try:
        conn = db_connection()
        try:
            _ensure_tables(conn)
            conn.execute(
                """INSERT INTO worker_state (worker, state_json, updated_at)
                   VALUES (?, ?, ?)
                   ON CONFLICT(worker) DO UPDATE SET
                       state_json = excluded.state_json,
                       updated_at = excluded.updated_at""",
                (worker, json.dumps(state), updated_at),
            )
            conn.commit()
        finally:
            conn.close()
    except Exception:
        pass


def get_state(worker: str) -> dict | None:
    try:
        conn = db_connection()
        try:
            _ensure_tables(conn)
            row = conn.execute(
                "SELECT state_json FROM worker_state WHERE worker = ?", (worker,)
            ).fetchone()
        finally:
            conn.close()
        if row is None:
            return None
        return json.loads(row["state_json"])
    except Exception:
        return None


def get_logs(worker: str, limit: int = 200) -> list[dict]:
    """Newest-first persisted log lines for an admin endpoint."""
    try:
        conn = db_connection()
        try:
            _ensure_tables(conn)
            rows = conn.execute(
                "SELECT ts, level, message FROM worker_logs WHERE worker = ? "
                "ORDER BY id DESC LIMIT ?",
                (worker, int(limit)),
            ).fetchall()
        finally:
            conn.close()
        return [{"timestamp": r["ts"], "level": r["level"], "message": r["message"]}
                for r in rows]
    except Exception:
        return []


class SqliteLogHandler(logging.Handler):
    """Persist INFO+ records for one worker into the ring table."""

    def __init__(self, worker: str, capacity: int = _LOG_CAP_DEFAULT):
        super().__init__(level=logging.INFO)
        self.worker = worker
        self.capacity = capacity

    def emit(self, record: logging.LogRecord) -> None:
        from datetime import datetime, timezone

        ts = datetime.now(timezone.utc).replace(tzinfo=None).isoformat(timespec="seconds")
        log_message(self.worker, ts, record.levelname, record.getMessage(),
                    capacity=self.capacity)
