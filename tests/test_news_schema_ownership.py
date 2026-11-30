"""Ensure `init_db()` news schema is complete so `init_news_table()` adds no missing columns."""
from __future__ import annotations

import core.utils as _cu
from quantlab.database.schema import init_db
from workers.news_worker import init_news_table


def _columns(conn, table: str) -> set[str]:
    return {row["name"] for row in conn.execute(f"PRAGMA table_info({table})")}


def test_init_db_creates_the_full_news_schema(monkeypatch, tmp_path):
    monkeypatch.setattr(_cu, "DATABASE_PATH", str(tmp_path / "news_ownership.sqlite3"))

    init_db()

    with _cu.db_connection() as conn:
        before = _columns(conn, "news")

    init_news_table()

    with _cu.db_connection() as conn:
        after = _columns(conn, "news")
        hashes_exist = bool(conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='news_hashes'"
        ).fetchone())

    assert after == before, (
        "init_db() must create the superset of the news schema — the worker's "
        f"init_news_table() had to add {sorted(after - before)}, which will not "
        "happen when WEB_EMBEDDED_WORKERS=0"
    )
    assert {"sentiment_confidence", "affected_tickers", "status", "rejection_reason"} <= before
    assert hashes_exist, "init_db() must also create news_hashes"