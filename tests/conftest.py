"""Test suite isolation for the local public workbench."""
from __future__ import annotations

import datetime as dt
import json
import os
import sys
import tempfile
from pathlib import Path

import pytest

_ROOT = str(Path(__file__).resolve().parent.parent)
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

os.environ["FLASK_ENV"] = "development"

_TEST_DB_DIR = tempfile.mkdtemp(prefix="quant_lab-tests-")
os.environ["QUANT_LAB_DB"] = os.path.join(_TEST_DB_DIR, "quant_lab_test.sqlite3")
os.environ["WEB_EMBEDDED_WORKERS"] = "0"


@pytest.fixture(scope="session", autouse=True)
def _ensure_session_test_user():
    """Guarantee seeded local workspace user (id=1) and user_id=2 for tests."""
    import app as _app  # noqa: F401
    from core.utils import db_connection

    ts = "2026-01-01T00:00:00"
    with db_connection() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO users (id, email, password_hash, role, status, created_at) "
            "VALUES (1, 'local@localhost', '!', 'user', 'active', ?)",
            (ts,),
        )
        conn.execute(
            "INSERT OR IGNORE INTO user_profiles (user_id, full_name, username) "
            "VALUES (1, 'Local Workspace', 'local')"
        )
        conn.execute(
            "INSERT OR IGNORE INTO subscriptions (user_id, plan, created_at, updated_at) "
            "VALUES (1, 'unlimited', ?, ?)",
            (ts, ts),
        )
        conn.execute(
            "INSERT OR IGNORE INTO users (id, email, password_hash, role, status, created_at) "
            "VALUES (2, 'test-user-2@example.com', '!', 'user', 'active', ?)",
            (ts,),
        )
        conn.execute(
            "INSERT OR IGNORE INTO user_profiles (user_id, full_name, username) "
            "VALUES (2, 'Test User 2', 'testuser2')"
        )
        conn.execute(
            "INSERT OR IGNORE INTO subscriptions (user_id, plan, created_at, updated_at) "
            "VALUES (2, 'unlimited', ?, ?)",
            (ts, ts),
        )
        conn.commit()


@pytest.fixture
def fake_calendar_seed(monkeypatch, tmp_path):
    """Deterministic, date-relative economic-calendar seed."""
    import core.macro_helpers as macro

    today = dt.date.today()

    def _event(i, offset, impact):
        return {
            "date": (today + dt.timedelta(days=offset)).isoformat(),
            "time": "%02d:30" % (6 + (i % 12)),
            "currency": "US",
            "region": "United States",
            "name": "Synthetic event %d" % i,
            "actual": None,
            "forecast": None,
            "previous": None,
            "impact": impact,
        }

    def _impact(i):
        return "high" if i < 10 else ("medium" if i < 30 else "low")

    events = [_event(i, i % 14, _impact(i)) for i in range(40)]
    extras = [
        _event(40, -2, "high"),
        _event(41, -1, "low"),
        _event(42, 16, "medium"),
        _event(43, 18, "low"),
        _event(44, 20, "high"),
        _event(45, 25, "low"),
    ]

    seed_dir = tmp_path / "macro_data"
    seed_dir.mkdir()
    (seed_dir / "calendar_fallback.json").write_text(
        json.dumps({"seed_updated_at": "1970-01-01T00:00:00+00:00", "events": events + extras}),
        encoding="utf-8",
    )

    monkeypatch.setattr(macro, "SEED_DIR", str(seed_dir))
    macro._CACHE._store.clear()
    macro._CACHE._fail_until.clear()
