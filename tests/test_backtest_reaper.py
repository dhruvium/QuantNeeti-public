"""Tests for workers.tasks.reap_stale_backtests (B1 orphan reaper)."""
from __future__ import annotations

import sqlite3
import time

import pytest


@pytest.fixture()
def jobs_db(tmp_path, monkeypatch):
    """Minimal backtest_runs table in a throwaway DB, patched into place."""
    import core.utils as cu

    db = tmp_path / "jobs.sqlite3"
    conn = sqlite3.connect(str(db))
    conn.execute(
        """CREATE TABLE backtest_runs (
               id INTEGER PRIMARY KEY AUTOINCREMENT,
               user_id INTEGER,
               status TEXT DEFAULT 'pending',
               progress INTEGER DEFAULT 0,
               error_message TEXT,
               job_id TEXT,
               heartbeat REAL,
               credit_charged INTEGER NOT NULL DEFAULT 0
           )"""
    )
    now = time.time()
    rows = [
        # id, user_id, status, heartbeat, credit_charged -> expected
        (1, 7, "running", now, 50),            # fresh heartbeat → untouched
        (2, 7, "running", now - 3600, 50),     # stale + charged → orphaned + refund
        (3, 8, "pending", now - 3600, 0),      # stale, quota-only      → orphaned, no refund
        (9, 9, "running", now, 10),            # fresh                  → untouched
    ]
    for rid, uid, status, beat, charged in rows:
        conn.execute(
            "INSERT INTO backtest_runs (id, user_id, status, heartbeat, credit_charged) "
            "VALUES (?, ?, ?, ?, ?)",
            (rid, uid, status, beat, charged),
        )
    conn.commit()
    conn.close()

    monkeypatch.setattr(cu, "DATABASE_PATH", str(db))

    import workers.tasks as T

    monkeypatch.setattr(T, "_reap_last_ts", 0.0)  # defeat throttle
    return db


def _status(db, rid: int) -> str:
    conn = sqlite3.connect(str(db))
    try:
        return conn.execute("SELECT status FROM backtest_runs WHERE id = ?", (rid,)).fetchone()[0]
    finally:
        conn.close()


def test_reap_orphans_stale_and_spares_fresh(jobs_db, monkeypatch):
    import workers.tasks as T

    refunds = []
    monkeypatch.setattr(
        "core.utils.refund_credits",
        lambda **kw: refunds.append(kw) or {"refunded": kw["amount"]},
    )

    T.reap_stale_backtests()

    assert _status(jobs_db, 1) == "running"
    assert _status(jobs_db, 2) == "orphaned"
    assert _status(jobs_db, 3) == "orphaned"
    assert _status(jobs_db, 9) == "running"

    # Exactly one refund: the stale charged run.
    assert len(refunds) == 1
    assert refunds[0]["user_id"] == 7
    assert refunds[0]["amount"] == 50
    assert refunds[0]["run_id"] == 2


def test_reap_is_throttled(jobs_db, monkeypatch):
    import workers.tasks as T

    calls = []
    monkeypatch.setattr("core.utils.refund_credits", lambda **kw: calls.append(kw))
    T.reap_stale_backtests()
    first = T._reap_last_ts
    T.reap_stale_backtests()  # within 30s window → no-op
    assert T._reap_last_ts == first
