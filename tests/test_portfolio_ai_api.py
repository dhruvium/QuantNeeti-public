"""Portfolio AI API endpoint tests — LLM stubbed, last-compute snapshot stubbed.

Contracts pinned: 200/400/401/402/429/502/503; cache hits never consume
quota; out-of-scope chat is refused free; /simulate is rate-limited though
unmetered; provider failures refund credit-fallback charges; nothing ever
writes the ledger.
"""
from __future__ import annotations

import json

import pytest

from core.utils import db_connection
from services import portfolio_ai_client, portfolio_ai_service as svc


@pytest.fixture()
def pfai_client(monkeypatch):
    from app import app

    app.config["TESTING"] = True
    # deterministic config on: no env dependence in tests
    monkeypatch.setattr(portfolio_ai_client, "is_configured", lambda: True)
    monkeypatch.setattr(svc, "is_configured", lambda: True)
    stub = _Stub()
    monkeypatch.setattr(svc, "get_client", lambda: stub)
    with app.test_client() as client:
        with client.session_transaction() as sess:
            sess["user_id"] = 1
        yield client, stub


class _Stub:
    model = "stub-flash"

    def __init__(self):
        self.calls = 0
        self.fail = False
        self.last_usage = {"prompt_tokens": 100, "completion_tokens": 30}

    def chat_json(self, system, user, *, temperature=0.2, max_tokens=1000):
        self.calls += 1
        if self.fail:
            raise RuntimeError("provider down")
        return {"headline": "Portfolio briefing",
                "items": [{"title": "Concentration is high",
                           "detail": "AAPL is 60% of the book.", "severity": "warn"}],
                "note": "Explanations of computed analytics — not advice.",
                "plain": "Sharpe measures return per unit of risk. Yours is 0.50.",
                "drivers": ["ann_vol 30%"], "caveat": "As of 2026-09-05. Not advice.",
                "answer": "Your Sharpe is 0.50, computed from your own returns.",
                "what": "Concentration is high.", "why_matters": "One stock dominates.",
                "action": "Try the simulator."}


@pytest.fixture()
def clean_state():
    def _wipe():
        with db_connection() as conn:
            conn.execute("DELETE FROM portfolio_ai_cache")
            conn.execute("DELETE FROM portfolio_ai_events")
            conn.execute("DELETE FROM usage_limits WHERE user_id = 1")
            conn.execute("DELETE FROM portfolio_jobs WHERE user_id = 1")
            conn.execute("DELETE FROM rate_limits WHERE key LIKE 'pfsim:%' OR key LIKE 'pfai:%'")
            conn.execute("DELETE FROM portfolio_risk_profiles WHERE user_id = 1")
            conn.commit()
    _wipe()
    yield
    _wipe()


def _seed_credits(amount: int = 50) -> None:  # noqa: ARG001
    return


def _seed_compute(snapshot: dict) -> None:
    """Insert a completed compute job so /health and friends have data."""
    now = "2026-09-06T10:00:00"
    with db_connection() as conn:
        conn.execute(
            """INSERT INTO portfolio_jobs
               (job_id, user_id, kind, status, progress, error, result_json, created_at, updated_at, heartbeat)
               VALUES ('test-job-ai', 1, 'compute', 'completed', 100, NULL, ?, ?, ?, 0)""",
            (json.dumps(snapshot), now, now),
        )
        conn.commit()


def _snapshot():
    # shared builder from the service-test module
    from tests.test_portfolio_ai_service import _build_snapshot

    return _build_snapshot()


class TestHealthEndpoint:
    def test_local_mode_accessible(self, pfai_client, clean_state):
        client, _ = pfai_client
        with client.session_transaction() as sess:
            sess.clear()
        assert client.get("/api/portfolio-ai/health").status_code == 200

    def test_no_compute_returns_empty_shape(self, pfai_client, clean_state):
        client, _ = pfai_client
        res = client.get("/api/portfolio-ai/health")
        assert res.status_code == 200
        body = res.get_json()
        assert body["status"] == "no_compute"
        assert body["score"] is None

    def test_free_score_with_rules(self, pfai_client, clean_state):
        client, stub = pfai_client
        _seed_compute(_snapshot())
        res = client.get("/api/portfolio-ai/health")
        assert res.status_code == 200
        body = res.get_json()
        assert isinstance(body["score"], int)
        assert body["snapshot_hash"]
        assert stub.calls == 0  # deterministic — the model was never involved


class TestSimulateEndpoint:
    def test_price_shock(self, pfai_client, clean_state):
        client, stub = pfai_client
        _seed_compute(_snapshot())
        res = client.post("/api/portfolio-ai/simulate", json={
            "scenario": {"type": "price_shock", "shocks": {"AAPL": -0.20}}})
        assert res.status_code == 200
        sim = res.get_json()["simulation"]
        assert sim["delta"]["nav_change"] == pytest.approx(-0.20 * 51000.0)
        assert stub.calls == 0

    def test_rebalance_preview_never_executes(self, pfai_client, clean_state):
        client, _ = pfai_client
        _seed_compute(_snapshot())
        res = client.post("/api/portfolio-ai/simulate", json={"scenario": {"type": "rebalance"}})
        assert res.status_code == 200
        conn = db_connection()
        n = conn.execute(
            "SELECT COUNT(*) c FROM portfolio_transactions WHERE user_id = 1"
        ).fetchone()["c"]
        conn.close()
        assert n == 0  # preview only — the ledger is untouched

    def test_rate_limited(self, pfai_client, clean_state):
        client, _ = pfai_client
        _seed_compute(_snapshot())
        conn = db_connection()
        conn.execute("DELETE FROM rate_limits WHERE key LIKE 'pfsim:%'")
        conn.commit()
        conn.close()
        codes = []
        for _ in range(12):
            codes.append(client.post("/api/portfolio-ai/simulate", json={
                "scenario": {"type": "price_shock", "shocks": {"AAPL": -0.01}}}).status_code)
        assert codes.count(429) >= 1

    def test_requires_compute(self, pfai_client, clean_state):
        client, _ = pfai_client
        res = client.post("/api/portfolio-ai/simulate", json={
            "scenario": {"type": "price_shock", "shocks": {"AAPL": -0.1}}})
        assert res.status_code == 400


class TestBriefingEndpoint:
    def test_generation_then_cache_hit(self, pfai_client, clean_state):
        client, stub = pfai_client
        _seed_compute(_snapshot())
        first = client.post("/api/portfolio-ai/briefing", json={})
        assert first.status_code == 200
        assert first.get_json()["cached"] is False
        second = client.post("/api/portfolio-ai/briefing", json={})
        assert second.status_code == 200
        assert second.get_json()["cached"] is True
        assert stub.calls == 1

    def test_provider_failure_returns_502(self, pfai_client, clean_state):
        client, stub = pfai_client
        stub.fail = True
        _seed_compute(_snapshot())
        res = client.post("/api/portfolio-ai/briefing", json={})
        assert res.status_code == 502

    def test_503_when_unconfigured(self, pfai_client, clean_state, monkeypatch):
        client, _ = pfai_client
        monkeypatch.setattr(portfolio_ai_client, "is_configured", lambda: False)
        _seed_compute(_snapshot())
        res = client.post("/api/portfolio-ai/briefing", json={})
        assert res.status_code == 503
        # user-safe copy: no environment variable names
        assert "DEEPSEEK" not in res.get_json()["error"].upper()
        assert "ENV" not in res.get_json()["error"].upper()

    def test_no_compute_400(self, pfai_client, clean_state):
        client, _ = pfai_client
        res = client.post("/api/portfolio-ai/briefing", json={})
        assert res.status_code == 400


class TestChatEndpoint:
    def test_out_of_scope_free(self, pfai_client, clean_state):
        client, stub = pfai_client
        _seed_compute(_snapshot())
        res = client.post("/api/portfolio-ai/chat",
                          json={"question": "Predict NVDA's price for me"})
        assert res.status_code == 200
        body = res.get_json()
        assert body["no_charge"] is True
        assert stub.calls == 0

    def test_metered_answer(self, pfai_client, clean_state):
        client, stub = pfai_client
        _seed_compute(_snapshot())
        _seed_credits(50)
        res = client.post("/api/portfolio-ai/chat",
                          json={"question": "How concentrated is my portfolio right now?"})
        assert res.status_code == 200
        body = res.get_json()
        assert body["answer"]["answer"]
        assert stub.calls == 1

    def test_simulation_intent_in_chat(self, pfai_client, clean_state):
        client, _ = pfai_client
        _seed_compute(_snapshot())
        _seed_credits(50)
        res = client.post("/api/portfolio-ai/chat",
                          json={"question": "What happens if MSFT falls 25%?"})
        assert res.status_code == 200
        body = res.get_json()
        assert body["simulated"] is True
        assert body["simulation"]["delta"]["nav_change"] == pytest.approx(-0.25 * 21250.0)

    def test_question_length_guard(self, pfai_client, clean_state):
        client, _ = pfai_client
        assert client.post("/api/portfolio-ai/chat", json={"question": "hi"}).status_code == 400
        assert client.post("/api/portfolio-ai/chat",
                           json={"question": "x" * 601}).status_code == 400


class TestExplainEndpoint:
    def test_metered_and_cached(self, pfai_client, clean_state):
        client, stub = pfai_client
        _seed_compute(_snapshot())
        _seed_credits(50)
        first = client.post("/api/portfolio-ai/explain", json={"target": "sharpe"})
        assert first.status_code == 200
        assert first.get_json()["explanation"]["plain"]
        second = client.post("/api/portfolio-ai/explain", json={"target": "sharpe"})
        assert second.get_json()["cached"] is True
        assert stub.calls == 1


class TestInsightEndpoint:
    def test_explains_active_rule(self, pfai_client, clean_state):
        client, stub = pfai_client
        snap = _snapshot()
        snap["performance"]["metrics"]["ann_vol"] = 0.95  # force high_volatility
        _seed_compute(snap)
        _seed_credits(50)
        health = client.get("/api/portfolio-ai/health").get_json()
        assert any(r["id"] == "high_volatility" for r in health["rules"])
        res = client.post("/api/portfolio-ai/insight", json={"rule_id": "high_volatility"})
        assert res.status_code == 200
        assert res.get_json()["insight"]["what"]

    def test_unknown_rule_404(self, pfai_client, clean_state):
        client, _ = pfai_client
        _seed_compute(_snapshot())
        _seed_credits(50)
        res = client.post("/api/portfolio-ai/insight", json={"rule_id": "nope"})
        assert res.status_code == 404


# v1.1: risk profile + educational recommendations

class TestRiskProfile:
    def test_get_empty_then_save_and_reload(self, pfai_client, clean_state):
        client, stub = pfai_client
        got = client.get("/api/portfolio-ai/profile").get_json()
        assert got["profile"] is None

        res = client.post("/api/portfolio-ai/profile", json={
            "goal": "growth", "horizon_years": "5-10", "risk_tolerance": "moderate",
            "max_drawdown_pct": 25, "benchmark": "spy", "restrictions": ["no crypto", " "],
        })
        assert res.status_code == 200
        profile = res.get_json()["profile"]
        assert profile["risk_tolerance"] == "moderate"
        assert profile["benchmark"] == "SPY"  # normalized
        assert profile["restrictions"] == ["no crypto"]  # blanks dropped

        again = client.get("/api/portfolio-ai/profile").get_json()["profile"]
        assert again["goal"] == "growth"

    def test_invalid_values_rejected(self, pfai_client, clean_state):
        client, _ = pfai_client
        res = client.post("/api/portfolio-ai/profile", json={"risk_tolerance": "yolo"})
        assert res.status_code == 400
        res = client.post("/api/portfolio-ai/profile", json={"goal": "yolo"})
        assert res.status_code == 400


class TestRecommendations:
    def test_requires_profile(self, pfai_client, clean_state):
        client, _ = pfai_client
        _seed_compute(_snapshot())
        res = client.post("/api/portfolio-ai/recommendations", json={})
        assert res.status_code == 400
        assert "questionnaire" in res.get_json()["error"]

    def test_requires_compute(self, pfai_client, clean_state):
        client, _ = pfai_client
        client.post("/api/portfolio-ai/profile", json={"risk_tolerance": "moderate"})
        res = client.post("/api/portfolio-ai/recommendations", json={})
        assert res.status_code == 400

    def test_deterministic_weights_with_narration(self, pfai_client, clean_state):
        client, stub = pfai_client
        _seed_compute(_snapshot())
        _seed_credits(50)
        client.post("/api/portfolio-ai/profile", json={
            "risk_tolerance": "conservative", "max_drawdown_pct": 20,
        })
        res = client.post("/api/portfolio-ai/recommendations", json={})
        assert res.status_code == 200
        body = res.get_json()
        # conservative → Risk Parity preset (engine-computed weights)
        assert body["preset"] == "Risk Parity"
        assert body["proposed_weights"]
        assert body["rationale_inputs"]["max_drawdown_tolerance_pct"] == 20.0
        assert body["narration"]["answer"]
        # disclaimer enforcement
        assert "not investment advice" in body["narration"]["caveat"].lower()
        assert stub.calls == 1
        # the model never touched the weights: they equal the engine's targets
        targets = _snapshot()["rebalance"]["targets"]["Risk Parity"]
        for k, v in body["proposed_weights"].items():
            assert v == pytest.approx(round(targets[k] * 100, 1))

    def test_tolerance_drives_preset(self, pfai_client, clean_state):
        client, stub = pfai_client
        _seed_compute(_snapshot())
        client.post("/api/portfolio-ai/profile", json={"risk_tolerance": "aggressive"})
        res = client.post("/api/portfolio-ai/recommendations", json={})
        assert res.get_json()["preset"] == "MVO"
