"""Tests for backtest get_job_status DB fallback."""
import time

import core.utils as _cu
from api.backtests import init_backtest_tables
from workers.tasks import get_job_status, _jobs, _jobs_lock


def test_backtest_db_fallback_and_memory_precedence(monkeypatch, tmp_path):
    temp_db = str(tmp_path / "test_fallback.sqlite3")
    monkeypatch.setattr(_cu, "DATABASE_PATH", temp_db)

    conn = _cu.db_connection()
    init_backtest_tables(conn)
    conn.execute(
        """INSERT INTO backtest_runs (strategy_id, user_id, status, progress, job_id, created_at, heartbeat)
           VALUES (1, 999, 'running', 42, 'fake-job-123', '2026-08-06T00:00:00+00:00', ?)""",
        (time.time(),),  # fresh heartbeat: a live run must survive the reaper
    )
    conn.commit()
    conn.close()

    # 1) In-memory registry is empty for this id -> DB fallback must answer
    status = get_job_status("fake-job-123")
    assert status is not None, "DB fallback returned None"
    assert status["status"] == "running" and status["progress"] == 42
    assert status["user_id"] == 999 and status["run_id"] is not None

    # 2) Unknown job -> None (drives 404)
    assert get_job_status("no-such-job") is None

    # 3) In-memory entry takes precedence over DB row
    with _jobs_lock:
        _jobs["fake-job-123"] = {
            "status": "completed",
            "progress": 100,
            "result": {},
            "error": None,
            "run_id": 7,
            "user_id": 999,
        }
    try:
        status = get_job_status("fake-job-123")
        assert status["status"] == "completed" and status["progress"] == 100
    finally:
        with _jobs_lock:
            _jobs.pop("fake-job-123", None)
