"""Tests for split-mode worker telemetry in `core/worker_state.py`."""
from __future__ import annotations

import sqlite3

import pytest


@pytest.fixture()
def telemetry_db(tmp_path, monkeypatch):
    import core.utils as cu

    db = tmp_path / "telemetry.sqlite3"
    conn = sqlite3.connect(str(db))
    conn.execute("SELECT 1")  # force file creation
    conn.close()
    monkeypatch.setattr(cu, "DATABASE_PATH", str(db))
    return db


def _rows(db, table):
    conn = sqlite3.connect(str(db))
    try:
        return conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
    finally:
        conn.close()


def test_state_roundtrip_and_log_ring(telemetry_db):
    from core import worker_state as ws

    ws.set_state("news", "2026-08-22T00:00:00", is_refreshing=False,
                 next_update_timestamp=123.5)
    state = ws.get_state("news")
    assert state == {"is_refreshing": False, "next_update_timestamp": 123.5}

    for i in range(25):
        ws.log_message("news", f"2026-08-22T00:{i:02d}:00", "INFO", f"line {i}")

    logs = ws.get_logs("news", limit=10)
    assert len(logs) == 10
    assert logs[0]["message"] == "line 24"  # newest first
    assert logs[0]["level"] == "INFO"


def test_unknown_worker_returns_none_and_empty(telemetry_db):
    from core import worker_state as ws

    assert ws.get_state("ghost") is None
    assert ws.get_logs("ghost") == []
