"""Tests for the DB-backed portfolio job store and schema migrations."""
import time
import uuid
import core.utils as _cu
from api.portfolio import (
    init_portfolio_tables,
    _create_job,
    _update_job,
    _get_job,
    _reap_stale_jobs,
    _purge_old_jobs,
)
from api.backtests import init_backtest_tables


def test_portfolio_job_store_lifecycle(monkeypatch, tmp_path):
    temp_db = str(tmp_path / "test_job_store.sqlite3")
    monkeypatch.setattr(_cu, "DATABASE_PATH", temp_db)

    conn = _cu.db_connection()
    init_portfolio_tables(conn)
    conn.close()

    # 1) create -> running -> completed with result
    job_id = str(uuid.uuid4())
    _create_job(job_id, 999)
    _update_job(job_id, status="running", progress=10)
    _update_job(
        job_id,
        status="completed",
        progress=100,
        result={"a": 1, "b": [1, 2, 3], "c": "hello", "metrics": {"sharpe": 1.23}},
    )
    j = _get_job(job_id)
    assert j is not None
    assert j["status"] == "completed" and j["progress"] == 100
    assert j["result"] == {"a": 1, "b": [1, 2, 3], "c": "hello", "metrics": {"sharpe": 1.23}}
    assert j["user_id"] == 999

    # 2) unknown job -> None
    assert _get_job(str(uuid.uuid4())) is None

    # 3) stale reaper -> orphaned
    old_id = str(uuid.uuid4())
    _create_job(old_id, 999)
    conn = _cu.db_connection()
    conn.execute(
        "UPDATE portfolio_jobs SET heartbeat = ? WHERE job_id = ?",
        (time.time() - 99999, old_id),
    )
    conn.commit()
    conn.close()
    _reap_stale_jobs()
    j2 = _get_job(old_id)
    assert j2 is not None
    assert j2["status"] == "orphaned" and "re-run" in j2["error"].lower()

    # 4) fresh running job NOT reaped
    fresh_id = str(uuid.uuid4())
    _create_job(fresh_id, 999)
    _update_job(fresh_id, status="running", progress=10)
    _reap_stale_jobs()
    assert _get_job(fresh_id)["status"] == "running"

    # 5) TTL purge removes old rows only
    _purge_old_jobs()
    assert _get_job(old_id) is None
    assert _get_job(job_id) is not None

    # 6) backtest_runs migration adds job_id + progress columns
    conn = _cu.db_connection()
    init_backtest_tables(conn)
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(backtest_runs)").fetchall()}
    assert {"job_id", "progress"} <= cols
    conn.close()
