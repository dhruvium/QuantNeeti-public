"""
Chart layout persistence tests — /api/chart/layout.

Verifies the TradingView layout save/load round-trip, the compressed-storage
requirement (stored row must be much smaller than the raw layout JSON), caps,
and auth.
"""

import json
import uuid

import pytest
from app import app

from core.chart_layout import (
    MAX_CHARTS,
    SECTION,
    pack_layout,
    unpack_layout,
)
from core.utils import db_connection


def _fresh_user():
    """Create a throwaway user; returns (user_id, email). Cleaned up by tests."""
    email = f"chart-test-{uuid.uuid4().hex[:12]}@example.com"
    with db_connection() as conn:
        cur = conn.execute(
            "INSERT INTO users (email, password_hash, created_at) VALUES (?, ?, ?)",
            (email, "x", "2026-01-01T00:00:00"),
        )
        user_id = cur.lastrowid
    return user_id, email


def _cleanup_user(user_id):
    with db_connection() as conn:
        conn.execute("DELETE FROM subscriptions WHERE user_id = ?", (user_id,))
        conn.execute("DELETE FROM user_settings WHERE user_id = ?", (user_id,))
        conn.execute("DELETE FROM users WHERE id = ?", (user_id,))


@pytest.fixture
def client():
    app.config["TESTING"] = True
    app.config["SECRET_KEY"] = "test-secret-key"
    user_id, email = _fresh_user()
    with app.test_client() as client:
        with client.session_transaction() as sess:
            sess["user_id"] = user_id
            sess["email"] = email
            sess["role"] = "user"
            sess["authenticated"] = True
        yield client
    _cleanup_user(user_id)


@pytest.fixture
def authless_client():
    app.config["TESTING"] = True
    app.config["SECRET_KEY"] = "test-secret-key"
    with app.test_client() as c:
        yield c


def _sample_layout():
    return {
        "charts": [
            {
                "id": "chart_1",
                "name": "My Chart",
                "symbol": "AAPL",
                "resolution": "1D",
                "content": '{"studies":[{"id":"MASimple","inputs":{"length":9}}],"timeframe":"1D"}',
                "timestamp": 1700000000000,
            }
        ],
        "studyTemplates": [
            {"name": "MA9 Template", "content": '{"id":"MASimple","inputs":{"length":9}}'}
        ],
        "drawingTemplates": {
            "trend_line": [{"name": "Support", "content": "{}"}]
        },
    }


def test_get_layout_empty_for_new_user(client):
    res = client.get("/api/chart/layout")
    assert res.status_code == 200
    data = res.get_json()
    assert data["has_layout"] is False
    assert data["layout"] == {"charts": [], "studyTemplates": [], "drawingTemplates": {}}
    assert data["updated_at"] == ""


def test_put_get_roundtrip(client):
    layout = _sample_layout()
    res = client.put("/api/chart/layout", json={"layout": layout})
    assert res.status_code == 200
    body = res.get_json()
    assert body["saved"] is True
    assert body["stats"]["charts"] == 1

    res = client.get("/api/chart/layout")
    assert res.status_code == 200
    data = res.get_json()
    assert data["has_layout"] is True
    assert data["layout"]["charts"][0]["id"] == "chart_1"
    assert data["layout"]["charts"][0]["content"] == layout["charts"][0]["content"]
    assert data["layout"]["studyTemplates"][0]["name"] == "MA9 Template"
    assert data["layout"]["drawingTemplates"]["trend_line"][0]["name"] == "Support"


def test_compressed_storage_minimal(client):
    """The stored row must be meaningfully smaller than the raw layout JSON."""
    layout = _sample_layout()
    # A realistic TV layout: repeat the study a few times to mimic verbose state
    layout["charts"][0]["content"] = json.dumps(
        {"studies": [{"id": "MASimple", "inputs": {"length": 9}}] * 40}
    )
    res = client.put("/api/chart/layout", json={"layout": layout})
    assert res.status_code == 200
    stats = res.get_json()["stats"]

    raw_len = stats["raw_chars"]
    stored_len = stats["stored_chars"]
    assert stored_len > 0
    # zlib level 9 + base64: expect at least 2x shrink on repetitive TV JSON
    assert stored_len * 2 < raw_len, (
        f"Expected >2x compression, got raw={raw_len} stored={stored_len}"
    )

    with client.session_transaction() as sess:
        user_id = sess["user_id"]
    with db_connection() as conn:
        row = conn.execute(
            "SELECT length(settings_json) AS stored FROM user_settings "
            "WHERE user_id = ? AND section = ?",
            (user_id, SECTION),
        ).fetchone()
    assert row is not None, "Stored chart layout row not found in user_settings"
    assert row["stored"] < raw_len


def test_put_updates_in_place_single_row(client):
    layout = _sample_layout()
    client.put("/api/chart/layout", json={"layout": layout})

    # Same chart id, new content — must upsert, not duplicate
    layout["charts"][0]["content"] = '{"updated": true}'
    res = client.put("/api/chart/layout", json={"layout": layout})
    assert res.status_code == 200

    data = client.get("/api/chart/layout").get_json()
    assert len(data["layout"]["charts"]) == 1
    assert data["layout"]["charts"][0]["content"] == '{"updated": true}'


def test_charts_capped_at_max(client):
    from config.pricing_config import PLAN_LIMITS
    max_free_layouts = int(PLAN_LIMITS["free"]["max_chart_layouts"])

    # Standard free account is capped at max_chart_layouts
    over_free = _sample_layout()
    over_free["charts"] = [
        {"id": f"c{i}", "name": f"C{i}", "symbol": "AAPL", "resolution": "1D",
         "content": "{}", "timestamp": i}
        for i in range(max_free_layouts + 1)
    ]
    blocked_res = client.put("/api/chart/layout", json={"layout": over_free})
    assert blocked_res.status_code == 403
    assert blocked_res.get_json()["key"] == "max_chart_layouts"

    # Unlimited admin account bypasses per-plan cap so storage MAX_CHARTS cap is exercised
    with client.session_transaction() as sess:
        user_id = sess["user_id"]
    with db_connection() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO subscriptions (user_id, plan, plan_expiry, created_at, updated_at) "
            "VALUES (?, 'unlimited', '', '2026-01-01T00:00:00', '2026-01-01T00:00:00')",
            (user_id,),
        )
        conn.commit()

    layout = _sample_layout()
    layout["charts"] = [
        {"id": f"c{i}", "name": f"C{i}", "symbol": "AAPL", "resolution": "1D",
         "content": "{}", "timestamp": i}
        for i in range(50)
    ]
    res = client.put("/api/chart/layout", json={"layout": layout})
    assert res.status_code == 200
    assert res.get_json()["stats"]["charts"] == MAX_CHARTS

    data = client.get("/api/chart/layout").get_json()
    assert len(data["layout"]["charts"]) == MAX_CHARTS


def test_put_oversized_rejected(client):
    layout = _sample_layout()
    layout["charts"][0]["content"] = "x" * 600_000  # over MAX_RAW_CHARS total
    res = client.put("/api/chart/layout", json={"layout": layout})
    assert res.status_code == 413
    assert "too large" in res.get_json()["error"].lower()


def test_put_invalid_payload(client):
    res = client.put("/api/chart/layout", json={"nope": 1})
    assert res.status_code == 400
    res = client.put("/api/chart/layout", json={"layout": [1, 2, 3]})
    assert res.status_code == 400
    res = client.put("/api/chart/layout", json={"layout": {"charts": "nope"}})
    assert res.status_code == 400


def test_layout_local_mode(authless_client):
    assert authless_client.get("/api/chart/layout").status_code == 200
    assert authless_client.put(
        "/api/chart/layout", json={"layout": _sample_layout()}
    ).status_code == 200


def test_corrupt_row_degrades_to_empty(client):
    # Simulate a corrupted row (garbage in the settings_json)
    with client.session_transaction() as sess:
        user_id = sess["user_id"]
    with db_connection() as conn:
        conn.execute(
            "INSERT INTO user_settings (user_id, section, settings_json, updated_at) "
            "VALUES (?, ?, ?, ?)",
            (user_id, SECTION, "not-json-at-all", "2026-01-01T00:00:00"),
        )
    doc = unpack_layout("not-json-at-all")
    assert doc == {"charts": [], "studyTemplates": [], "drawingTemplates": {}}

    # The API must survive the corrupt row too
    res = client.get("/api/chart/layout")
    assert res.status_code == 200
    assert res.get_json()["has_layout"] is False


def test_pack_unpack_roundtrip_unit():
    doc = _sample_layout()
    stored = pack_layout(doc)
    assert unpack_layout(stored) == doc


def test_content_overflow_rejected_not_truncated(client):
    """Per-item content over the cap must be REJECTED (400), never sliced —
    a sliced content string is invalid JSON and would silently break restore."""
    layout = _sample_layout()
    # 450_000 chars content, total doc < 500_000 raw cap → passes pre-check,
    # must then hit the per-item content cap.
    layout["charts"][0]["content"] = "x" * 450_000
    res = client.put("/api/chart/layout", json={"layout": layout})
    assert res.status_code == 400
    assert "content too large" in res.get_json()["error"].lower()
    # Nothing must have been stored
    res = client.get("/api/chart/layout")
    assert res.get_json()["has_layout"] is False


def test_drawing_templates_must_be_object(client):
    layout = _sample_layout()
    layout["drawingTemplates"] = ["not", "an", "object"]
    res = client.put("/api/chart/layout", json={"layout": layout})
    assert res.status_code == 400


def test_drawing_and_study_caps(client):
    layout = _sample_layout()
    layout["studyTemplates"] = [
        {"name": f"s{i}", "content": "{}"} for i in range(60)
    ]
    layout["drawingTemplates"] = {
        f"tool{i}": [{"name": f"d{i}_{j}", "content": "{}"} for j in range(30)]
        for i in range(30)
    }
    res = client.put("/api/chart/layout", json={"layout": layout})
    assert res.status_code == 200
    stats = res.get_json()["stats"]
    assert stats["study_templates"] == 50

    data = client.get("/api/chart/layout").get_json()["layout"]
    assert len(data["studyTemplates"]) == 50
    assert len(data["drawingTemplates"]) == 20          # tools capped
    assert len(data["drawingTemplates"]["tool0"]) == 25  # per-tool capped


def test_optimistic_concurrency_conflict(client):
    layout = _sample_layout()
    res = client.put("/api/chart/layout", json={"layout": layout})
    assert res.status_code == 200
    base_at = res.get_json()["updated_at"]
    assert base_at

    # A save based on the fresh updated_at succeeds
    res = client.put(
        "/api/chart/layout",
        json={"layout": layout, "base_updated_at": base_at},
    )
    assert res.status_code == 200
    new_at = res.get_json()["updated_at"]
    assert new_at != base_at  # updated_at advances on every save

    # A save based on the STALE updated_at is rejected with 409
    res = client.put(
        "/api/chart/layout",
        json={"layout": layout, "base_updated_at": base_at},
    )
    assert res.status_code == 409
    assert res.get_json()["conflict"] is True

    # The stored doc is the survivor (second tab's write), not the stale one
    data = client.get("/api/chart/layout").get_json()
    assert data["updated_at"] == new_at


def test_put_without_base_updated_at_allowed(client):
    """First write (or clients without concurrency support) still work."""
    res = client.put("/api/chart/layout", json={"layout": _sample_layout()})
    assert res.status_code == 200


def test_multi_user_isolation(client, authless_client):
    layout = _sample_layout()
    assert client.put("/api/chart/layout", json={"layout": layout}).status_code == 200

    # A second user must see an empty layout
    user2_id, email2 = _fresh_user()
    try:
        with app.test_client() as c2:
            with c2.session_transaction() as sess:
                sess["user_id"] = user2_id
                sess["email"] = email2
                sess["role"] = "user"
                sess["authenticated"] = True
            data = c2.get("/api/chart/layout").get_json()
            assert data["has_layout"] is False
    finally:
        _cleanup_user(user2_id)


def test_invalid_json_body(client):
    res = client.put("/api/chart/layout", data="{not json", content_type="application/json")
    assert res.status_code == 400


def test_oversized_body_rejected(client):
    """>2MB bodies are rejected before parsing (per-route cap)."""
    huge = "x" * (2 * 1024 * 1024 + 100)
    res = client.put("/api/chart/layout", data=huge, content_type="application/json")
    assert res.status_code == 413
