"""Portfolio AI narration service tests — LLM always stubbed.

Pins: the distiller's pre-computed sensitivities, the deterministic intent
router, cache hit/miss/expiry, the no-charge out-of-scope path, chat
simulation routing through the REAL simulator, unconfigured degradation,
and spend telemetry.
"""
from __future__ import annotations

import json
import time

import pytest

from core.portfolio_health import evaluate_health
from core.utils import db_connection
from services import portfolio_ai_service as svc


@pytest.fixture()
def ai_tables():
    conn = db_connection()
    svc.init_portfolio_ai_tables(conn)
    # session-scoped DB: clear state so cache-hits can't leak between tests
    conn.execute("DELETE FROM portfolio_ai_cache")
    conn.execute("DELETE FROM portfolio_ai_events")
    conn.commit()
    conn.close()


def _build_snapshot() -> dict:
    """Shared snapshot builder (also imported by the API tests)."""
    weights = {"AAPL": 0.60, "MSFT": 0.25, "CASH": 0.15}
    positions = [
        {"ticker": "AAPL", "quantity": 510, "price": 100.0, "market_value": 51000.0,
         "weight": weights["AAPL"], "avg_cost": 80.0, "unrealized_pct": 0.25,
         "price_as_of": "2026-09-05"},
        {"ticker": "MSFT", "quantity": 212.5, "price": 100.0, "market_value": 21250.0,
         "weight": weights["MSFT"], "avg_cost": 90.0, "unrealized_pct": 0.11,
         "price_as_of": "2026-09-05"},
    ]
    asset_value = sum(p["market_value"] for p in positions)
    nav = asset_value + 15000.0
    return {
        "config": {"execution_slippage": 45.0, "commission_bps": 0.0},
        "computed_at": "2026-09-06T10:00:00",
        "prices_as_of": "2026-09-05",
        "warnings": [],
        "ledger": {
            "starting_capital": 100000.0, "cash": 15000.0,
            "asset_value": asset_value, "nav": nav, "transaction_count": 6,
            "positions": positions, "weights": weights, "transactions": [],
        },
        "performance": {
            "metrics": {"ann_vol": 0.30, "max_drawdown": -0.10, "total_return": 0.05,
                        "ann_return": 0.048, "sharpe": 0.5, "ann_return_extrapolated": False,
                        "period_years": 1.3, "excess_return": 0.02, "benchmark_ticker": "SPY"},
            "nav": [], "drawdown": [], "returns": [],
            "benchmark": {"ticker": "SPY", "points": [], "total_return": 0.03},
        },
        "factors": {"r_squared": 0.72, "n_obs": 250,
                    "loadings": {"Mkt (SPY)": 1.1}, "t_stats": {"Mkt (SPY)": 5.0},
                    "p_values": {"Mkt (SPY)": 0.001}, "significant": ["Mkt (SPY)"],
                    "correlation": {"tickers": ["AAPL", "MSFT"],
                                    "matrix": [[1.0, 0.5], [0.5, 1.0]]}},
        "risk": {"monte_carlo": {"var_pct": 0.06, "cvar_pct": 0.08, "horizon": 10,
                                 "confidence": 0.95}},
        "attribution": {"drift": {"weight_tv_distance": 0.01}},
        "rebalance": {"preset": "MVO", "target_weights": {"AAPL": 0.5, "MSFT": 0.5},
                      "targets": {"MVO": {"AAPL": 0.4, "MSFT": 0.6},
                                  "Risk Parity": {"AAPL": 0.45, "MSFT": 0.55},
                                  "Black-Litterman": {"AAPL": 0.35, "MSFT": 0.65}},
                      "gaps": [], "current_weights": {}},
    }


@pytest.fixture()
def snapshot():
    return _build_snapshot()


class _StubClient:
    model = "stub-flash"

    def __init__(self, responses=None):
        self.responses = list(responses or [])
        self.calls = 0
        self.last_prompt = None
        self.last_usage = {"prompt_tokens": 120, "completion_tokens": 40}

    def chat_json(self, system, user, *, temperature=0.2, max_tokens=1000):
        self.calls += 1
        self.last_prompt = user
        if not self.responses:
            return {"headline": "h", "items": [{"title": "t", "detail": "d", "severity": "warn"}],
                    "note": "n", "plain": "x" * 30, "answer": "a" * 20,
                    "what": "w" * 20, "why_matters": "m" * 20, "caveat": "c"}
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


@pytest.fixture()
def stub_llm(monkeypatch):
    stub = _StubClient()
    monkeypatch.setattr(svc, "get_client", lambda: stub)
    monkeypatch.setattr(svc, "is_configured", lambda: True)
    return stub


def _health(snapshot):
    return evaluate_health(snapshot)


class TestDistiller:
    def test_sensitivities_precomputed(self, snapshot):
        ctx = svc.distill_snapshot(snapshot, _health(snapshot))
        aapl = next(s for s in ctx["sensitivities"] if s["ticker"] == "AAPL")
        # weight 60% → a −10% move = −6.0% portfolio impact, computed HERE
        assert aapl["weight_pct"] == 60.0
        assert aapl["impact_of_-10pct_move_pct"] == -6.0

    def test_context_carries_verified_flags(self, snapshot):
        ctx = svc.distill_snapshot(snapshot, _health(snapshot))
        assert ctx["as_of"]["prices"] == "2026-09-05"
        assert ctx["portfolio"]["health_score"] == _health(snapshot)["score"]
        assert ctx["performance"]["annualized_is_extrapolated"] is False
        assert ctx["risk"]["var_pct"] == "6.0%"

    def test_context_size_is_bounded(self, snapshot):
        blob = json.dumps(svc.distill_snapshot(snapshot, _health(snapshot)))
        assert len(blob) < 8_000  # distillation, not a snapshot dump


class TestIntentRouter:
    def test_price_shock_negative(self):
        route = svc.classify_intent("What happens to my portfolio if NVDA falls 20%?")
        assert route["intent"] == "simulate_price_shock"
        assert route["ticker"] == "NVDA"
        assert route["shock_pct"] == -20.0

    def test_price_shock_positive(self):
        route = svc.classify_intent("what if AAPL rises 15%")
        assert route["intent"] == "simulate_price_shock"
        assert route["shock_pct"] == 15.0

    def test_negative_verb_positive_number_is_negative_shock(self):
        route = svc.classify_intent("NVDA down 30% — how bad?")
        assert route["shock_pct"] == -30.0

    def test_weight_intent(self):
        route = svc.classify_intent("Should I reduce AAPL to 50% of my portfolio?")
        # "should I reduce" is a sizing question, not a buy/sell instruction
        assert route["intent"] == "simulate_weight"
        assert route["ticker"] == "AAPL"
        assert route["target_pct"] == 50.0

    def test_explain_metric(self):
        route = svc.classify_intent("Explain my Sharpe ratio")
        assert route["intent"] == "explain_metric"
        assert route["metric"] == "sharpe"

    def test_out_of_scope(self):
        assert svc.classify_intent("Predict NVDA's price next month")["intent"] == "out_of_scope"
        assert svc.classify_intent("Should I buy more AAPL?")["intent"] == "out_of_scope"
        assert svc.classify_intent("What's a hot stock right now?")["intent"] == "out_of_scope"

    def test_general_question(self):
        assert svc.classify_intent("How is my portfolio doing overall?")["intent"] == "portfolio_question"


class TestCache:
    def test_roundtrip(self, ai_tables):
        svc.cache_put(1, "k1", {"a": 1}, "hash")
        assert svc.cache_get(1, "k1") == {"a": 1}

    def test_user_scoped(self, ai_tables):
        svc.cache_put(1, "k", {"a": 1}, "hash")
        assert svc.cache_get(2, "k") is None

    def test_expiry(self, ai_tables):
        svc.cache_put(1, "k2", {"a": 1}, "hash")
        conn = db_connection()
        conn.execute("UPDATE portfolio_ai_cache SET created_at = ? WHERE cache_key = 'k2'",
                     (time.time() - 13 * 3600,))
        conn.commit()
        conn.close()
        assert svc.cache_get(1, "k2") is None

    def test_snapshot_hash_changes_invalidate_key(self, ai_tables):
        k1 = svc._cache_key("briefing", "hash-A")
        k2 = svc._cache_key("briefing", "hash-B")
        svc.cache_put(1, k1, {"old": True}, "hash-A")
        assert svc.cache_get(1, k2) is None


class TestBriefing:
    def test_generates_then_caches(self, ai_tables, snapshot, stub_llm):
        health = _health(snapshot)
        first = svc.build_briefing(1, snapshot, health)
        assert first["cached"] is False
        assert first["briefing"]["items"]
        second = svc.build_briefing(1, snapshot, health)
        assert second["cached"] is True
        assert stub_llm.calls == 1  # cache absorbed the second call

    def test_force_bypasses_cache(self, ai_tables, snapshot, stub_llm):
        svc.build_briefing(1, snapshot, _health(snapshot))
        forced = svc.build_briefing(1, snapshot, _health(snapshot), force=True)
        assert forced["cached"] is False
        assert stub_llm.calls == 2

    def test_hash_change_generates_fresh(self, ai_tables, snapshot, stub_llm):
        svc.build_briefing(1, snapshot, _health(snapshot))
        snapshot["ledger"]["cash"] += 5000.0
        fresh = svc.build_briefing(1, snapshot, _health(snapshot))
        assert fresh["cached"] is False
        assert stub_llm.calls == 2

    def test_unconfigured_raises_unavailable(self, ai_tables, snapshot, monkeypatch):
        monkeypatch.setattr(svc, "is_configured", lambda: False)
        with pytest.raises(svc.PortfolioAIUnavailable):
            svc.build_briefing(1, snapshot, _health(snapshot))

    def test_telemetry_recorded(self, ai_tables, snapshot, stub_llm):
        svc.build_briefing(7, snapshot, _health(snapshot))
        conn = db_connection()
        row = conn.execute(
            "SELECT user_id, kind, prompt_tokens, key_source FROM portfolio_ai_events "
            "WHERE user_id = 7 ORDER BY id DESC LIMIT 1"
        ).fetchone()
        conn.close()
        assert row is not None
        assert row["kind"] == "briefing"
        assert row["prompt_tokens"] == 120


class TestChat:
    def test_simulation_intent_runs_real_simulator(self, ai_tables, snapshot, stub_llm):
        res = svc.answer_chat(1, snapshot, _health(snapshot),
                              "What happens if AAPL falls 20%?")
        assert res["simulated"] is True
        assert res["intent"] == "simulate_price_shock"
        assert res["simulation"]["delta"]["nav_change"] == pytest.approx(
            -0.20 * 51000.0)

    def test_weight_intent_runs_real_simulator(self, ai_tables, snapshot, stub_llm):
        res = svc.answer_chat(1, snapshot, _health(snapshot),
                              "Reduce AAPL to 30% of the portfolio")
        assert res["simulated"] is True
        assert res["intent"] == "simulate_weight"
        assert res["simulation"]["after"]["weights"]["AAPL"] == pytest.approx(0.30)

    def test_out_of_scope_costs_nothing(self, ai_tables, snapshot, stub_llm):
        before = stub_llm.calls
        res = svc.answer_chat(1, snapshot, _health(snapshot), "Predict NVDA next month")
        assert res["no_charge"] is True
        assert stub_llm.calls == before  # router handled it deterministically
        assert "not investment advice" in res["answer"]["caveat"] or "advice" in res["answer"]["caveat"]

    def test_explain_metric_intent(self, ai_tables, snapshot, stub_llm):
        res = svc.answer_chat(1, snapshot, _health(snapshot), "Explain my Sharpe ratio")
        assert res["intent"] == "explain_metric"
        assert res["answer"]["plain"]

    def test_general_question_uses_history(self, ai_tables, snapshot, stub_llm):
        history = [{"role": "user", "text": "hi"}, {"role": "assistant", "text": "hello"}]
        res = svc.answer_chat(1, snapshot, _health(snapshot), "How concentrated am I?",
                              history=history)
        assert res["intent"] == "portfolio_question"
        assert "Recent conversation" in (stub_llm.last_prompt or "")

    def test_chat_never_cached(self, ai_tables, snapshot, stub_llm):
        svc.answer_chat(1, snapshot, _health(snapshot), "How concentrated am I?")
        svc.answer_chat(1, snapshot, _health(snapshot), "How concentrated am I?")
        assert stub_llm.calls == 2

    def test_simulate_error_is_friendly_and_free(self, ai_tables, snapshot, stub_llm):
        snap = dict(snapshot)
        snap["ledger"]["positions"] = []
        res = svc.answer_chat(1, snap, _health(snap), "What if AAPL falls 20%?")
        assert res["no_charge"] is True
        assert res["simulation_error"]
