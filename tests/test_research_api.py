"""Research API tests — data layers stubbed, no network.

Contracts pinned: 200/400/401/402-free (scorecards are free)/429/502/503;
batch caps and per-symbol degradation; compare arity; global cache means
one compute for repeated hits; unconfigured EDGAR surfaces as 503; unknown
symbols as 502.
"""

from __future__ import annotations

import pytest

from core.utils import db_connection
import json
import re

from services import research_service as svc


def _strong_facts() -> dict:
    """Minimal distilled facts — enough for the engine to score."""
    def _pt(end, val):
        return {"end": end, "val": val, "accn": "A", "filed": "2025-02-01"}

    def _dur(y1, y0):
        return {"annual": [_pt("2023-12-31", y0), _pt("2024-12-31", y1)],
                "quarters": [], "ttm": None, "tag": "T"}

    def _inst(y1, y0):
        return {"annual": [_pt("2023-12-31", y0), _pt("2024-12-31", y1)],
                "latest": _pt("2024-12-31", y1), "tag": "T"}

    return {
        "taxonomy": "us-gaap", "ifrs": False, "entity_name": "Strong Co",
        "vintage": "2025-02-01",
        "metrics": {
            "revenue": _dur(500, 440), "gross_profit": _dur(220, 180),
            "operating_income": _dur(90, 70), "net_income": _dur(70, 55),
            "cfo": _dur(110, 85), "capex": _dur(25, 20),
            "depreciation": _dur(20, 18), "sga": _dur(60, 55),
            "interest_expense": _dur(5, 5), "shares_basic": _inst(100, 100),
            "total_assets": _inst(600, 560), "current_assets": _inst(250, 230),
            "current_liabilities": _inst(100, 95),
            "total_liabilities": _inst(220, 210),
            "retained_earnings": _inst(300, 250), "equity": _inst(380, 350),
            "ppe_net": _inst(200, 190), "receivables": _inst(50, 48),
            "cash": _inst(80, 70), "debt_lt": _inst(60, 60),
            "debt_st": _inst(10, 10),
        },
    }


class _Stubs:
    def __init__(self):
        self.facts_calls = 0

    def facts(self, symbol):
        self.facts_calls += 1
        return _strong_facts()

    @staticmethod
    def profile(symbol):
        return {"symbol": symbol, "sector": "Technology", "industry": "Widgets",
                "market_cap": 1800.0, "beta": 1.1}

    @staticmethod
    def candles(symbol, days=430):
        import math
        out, price = [], 100.0
        for i in range(300):
            price *= 1.001 + 0.004 * math.sin(i * 0.7)
            out.append({"date": f"2026-01-{(i % 28) + 1:02d}", "close": round(price, 4)})
        factor = 18.0 / out[-1]["close"]
        for bar in out:
            bar["close"] = round(bar["close"] * factor, 6)
        return out

    @staticmethod
    def news(symbol):
        return [{"title": "Strong quarter", "sentiment": "POSITIVE", "date": "2026-08-01"}]


@pytest.fixture()
def research_client(monkeypatch):
    from app import app

    app.config["TESTING"] = True
    stubs = _Stubs()
    monkeypatch.setattr(svc, "fetch_facts", stubs.facts)
    monkeypatch.setattr(svc, "fetch_profile", _Stubs.profile)
    monkeypatch.setattr(svc, "fetch_candles", _Stubs.candles)
    monkeypatch.setattr(svc, "fetch_news", _Stubs.news)
    # Phase-1 signal fetchers + rf: stubbed so equity tests stay hermetic
    # (the real adapters hit Finnhub/EDGAR/yfinance — covered by their own
    # suites with synthetic payloads).
    monkeypatch.setattr(svc, "fetch_rf", lambda: None)
    monkeypatch.setattr(svc, "fetch_signals", lambda s: {})
    monkeypatch.setenv("RESEARCH_EDGAR_USER_AGENT", "Test admin@test.com")
    with app.test_client() as client:
        with client.session_transaction() as sess:
            sess["user_id"] = 1
        yield client, stubs


@pytest.fixture()
def clean_state():
    def _wipe():
        conn = db_connection()
        for table in ("research_scorecards", "research_reports",
                      "research_jobs", "research_ai_events"):
            conn.execute(f"DELETE FROM {table}")
        conn.execute("DELETE FROM rate_limits WHERE key LIKE 'rsr:%'")
        conn.commit()
        conn.close()
        with svc._guard:
            svc._proc_cache.clear()
    _wipe()
    yield
    _wipe()


class TestHealth:
    def test_health_probe(self, research_client):
        client, _ = research_client
        res = client.get("/api/research/health")
        assert res.status_code == 200
        body = res.get_json()
        assert body["ok"] is True
        assert {"edgar_configured", "ai_enabled", "ai_configured"} <= set(body)

    def test_local_mode_accessible(self):
        from app import app

        with app.test_client() as anon:
            res = anon.get("/api/research/health")
            assert res.status_code == 200


class TestScorecard:
    def test_scorecard_ok(self, research_client, clean_state):
        client, _ = research_client
        res = client.get("/api/research/scorecard?symbol=aapl")
        assert res.status_code == 200
        card = res.get_json()["scorecard"]
        assert card["symbol"] == "AAPL"
        assert card["quality"]["value"] == 9
        assert card["underwriting_score"]["value"] == 100
        assert card["context"]["news_sentiment"]["pos"] == 1

    def test_global_cache_single_compute(self, research_client, clean_state):
        client, stubs = research_client
        for _ in range(3):
            res = client.get("/api/research/scorecard?symbol=MSFT")
            assert res.status_code == 200
        assert stubs.facts_calls == 1  # single-flight + cache

    def test_bad_symbol_400(self, research_client):
        client, _ = research_client
        assert client.get("/api/research/scorecard").status_code == 400
        assert client.get("/api/research/scorecard?symbol=123BAD").status_code == 400

    def test_unconfigured_503(self, research_client, clean_state, monkeypatch):
        client, _ = research_client

        def _boom(symbol):
            raise svc.ResearchUnavailable("RESEARCH_EDGAR_USER_AGENT is not set")
        monkeypatch.setattr(svc, "fetch_facts", _boom)
        res = client.get("/api/research/scorecard?symbol=AAPL")
        assert res.status_code == 503
        assert "unconfigured" in res.get_json()["status"]

    def test_unknown_symbol_502(self, research_client, clean_state, monkeypatch):
        client, _ = research_client
        monkeypatch.setattr(svc, "fetch_facts", lambda s: None)
        monkeypatch.setattr(svc, "fetch_profile", lambda s: None)
        monkeypatch.setattr(svc, "fetch_candles", lambda s: None)
        res = client.get("/api/research/scorecard?symbol=ZZZZZ")
        assert res.status_code == 502


class TestBatch:
    def test_batch_ok_with_degradation(self, research_client, clean_state):
        client, _ = research_client
        res = client.post("/api/research/scorecards",
                          json={"symbols": ["aapl", "msft", "not a symbol!"]})
        assert res.status_code == 200
        results = res.get_json()["results"]
        assert len(results) == 3
        assert results[0]["ok"] and results[0]["scorecard"]["symbol"] == "AAPL"
        assert results[2]["ok"] is False

    def test_batch_caps(self, research_client):
        client, _ = research_client
        assert client.post("/api/research/scorecards", json={"symbols": []}).status_code == 400
        assert client.post("/api/research/scorecards", json={}).status_code == 400
        too_many = [f"S{i}" for i in range(11)]
        assert client.post("/api/research/scorecards",
                           json={"symbols": too_many}).status_code == 400

    def test_compare_endpoint_removed(self, research_client):
        """GET /compare was a wrapper over POST /scorecards (v2 P1) — the
        duplicate must not quietly come back."""
        client, _ = research_client
        assert client.get("/api/research/compare?symbols=AAPL,MSFT").status_code == 404

    def test_compare_uses_the_batch_endpoint(self, research_client, clean_state):
        client, _ = research_client
        res = client.post("/api/research/scorecards", json={"symbols": ["aapl", "msft"]})
        assert res.status_code == 200
        assert len(res.get_json()["results"]) == 2


class TestRateLimit:
    def test_scorecard_rate_limited(self, research_client, clean_state):
        client, _ = research_client
        codes = [client.get("/api/research/scorecard?symbol=AAPL").status_code
                 for _ in range(31)]
        assert 429 in codes


class TestSchema:
    def test_tables_exist(self):
        with db_connection() as conn:
            for table in ("research_scorecards", "research_reports",
                          "research_jobs", "research_ai_events"):
                row = conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name=?",
                    (table,),
                ).fetchone()
                assert row, f"{table} missing"


# ── report endpoints (regression: the reversed check_limit_or_credit
# unpacking shipped as a 500 on the first real click — these pin it)

class TestReportEndpoints:
    @pytest.fixture()
    def report_client(self, research_client, clean_state, monkeypatch):

        from services import research_ai_client, research_ai_service as ras

        client, _ = research_client
        monkeypatch.setattr(research_ai_client, "is_configured", lambda: True)
        calls = {"started": []}
        monkeypatch.setattr(ras, "find_fresh_report",
                            lambda uid, sym, dh: None)
        monkeypatch.setattr(ras, "active_job_for", lambda uid, sym: None)

        def _start(uid, sym, *, credits_used=0):
            calls["started"].append((uid, sym, credits_used))
            return "job-123", True
        monkeypatch.setattr(ras, "start_report_job", _start)

        # deterministic metering preconditions: free plan + fresh daily quota
        # (other suite files may have upgraded user 1's plan or granted credits)
        with db_connection() as conn:
            conn.execute("UPDATE subscriptions SET plan = 'free' WHERE user_id = 1")
            conn.execute(
                "DELETE FROM usage_limits WHERE user_id = 1 AND limit_type = 'research_report'")
            conn.commit()
        yield client, calls, monkeypatch

    def test_report_starts_job_202(self, report_client):
        client, calls, _ = report_client
        res = client.post("/api/research/report", json={"symbol": "aapl"})
        assert res.status_code == 202, res.get_json()
        body = res.get_json()
        assert body["job_id"] == "job-123"
        assert calls["started"] == [(1, "AAPL", 0)]

    def test_report_unconfigured_503(self, report_client):
        client, _, monkeypatch = report_client
        from services import research_ai_client
        monkeypatch.setattr(research_ai_client, "is_configured", lambda: False)
        res = client.post("/api/research/report", json={"symbol": "AAPL"})
        assert res.status_code == 503

    def test_report_bad_symbol_400(self, report_client):
        client, _, _ = report_client
        res = client.post("/api/research/report", json={"symbol": "123X!"})
        assert res.status_code == 400

    def test_report_cached_200_no_charge(self, report_client):
        client, calls, monkeypatch = report_client
        from services import research_ai_service as ras
        monkeypatch.setattr(
            ras, "find_fresh_report",
            lambda uid, sym, dh: {"id": 7, "symbol": sym, "sections": {}})
        res = client.post("/api/research/report", json={"symbol": "AAPL"})
        assert res.status_code == 200
        assert res.get_json()["cached"] is True
        assert calls["started"] == []

    def test_report_active_job_202_no_charge(self, report_client):
        client, calls, monkeypatch = report_client
        from services import research_ai_service as ras
        monkeypatch.setattr(
            ras, "active_job_for",
            lambda uid, sym: {"job_id": "existing", "status": "running",
                              "stage": "sections (2/6)", "progress": 35})
        res = client.post("/api/research/report", json={"symbol": "AAPL"})
        assert res.status_code == 202
        assert res.get_json()["job_id"] == "existing"
        assert calls["started"] == []

    def test_report_job_owner_check(self, research_client):
        client, _ = research_client
        assert client.get("/api/research/report/job/nope").status_code == 404


class TestNoInfraLeaks:
    """Internal vocabulary (env vars, provider identity, account state) must never reach clients."""

    LEAK_RE = re.compile(r"DEEPSEEK|EDGAR_USER_AGENT|balance|api key|provider|"
                         r"Insufficient|XBRL", re.IGNORECASE)

    def test_scorecard_unconfigured_has_no_leak(self, research_client, clean_state, monkeypatch):
        client, _ = research_client

        def _boom(symbol):
            raise svc.ResearchUnavailable(
                "RESEARCH_EDGAR_USER_AGENT is not set — SEC requires an "
                "identifying User-Agent (format: \"Name contact@email\")")
        monkeypatch.setattr(svc, "fetch_facts", _boom)
        res = client.get("/api/research/scorecard?symbol=AAPL")
        assert res.status_code == 503
        body = res.get_json()
        assert not self.LEAK_RE.search(json.dumps(body)), body
        assert "temporarily unavailable" in body["error"]
    def test_unknown_symbol_has_no_leak(self, research_client, clean_state, monkeypatch):
        client, _ = research_client
        monkeypatch.setattr(svc, "fetch_facts", lambda s: None)
        monkeypatch.setattr(svc, "fetch_profile", lambda s: None)
        monkeypatch.setattr(svc, "fetch_candles", lambda s: None)
        res = client.get("/api/research/scorecard?symbol=ZZZZZ")
        assert res.status_code == 502
        body = res.get_json()
        assert not self.LEAK_RE.search(json.dumps(body)), body


class TestReportState:
    """Refresh must preserve completed reports and active jobs via the state endpoint."""

    def test_state_returns_latest_report(self, research_client, clean_state, monkeypatch):
        client, _ = research_client
        from services import research_ai_service as ras
        monkeypatch.setattr(ras, "latest_report_for", lambda uid, sym: {
            "id": 3, "symbol": sym, "status": "complete",
            "sections": {"sections": {}}})
        res = client.get("/api/research/report/state?symbol=aapl")
        assert res.status_code == 200
        body = res.get_json()
        assert body["report"]["id"] == 3
        assert body["active_job"] is None

    def test_state_returns_active_job(self, research_client, clean_state, monkeypatch):
        client, _ = research_client
        from services import research_ai_service as ras
        monkeypatch.setattr(ras, "active_job_for", lambda uid, sym: {
            "job_id": "abc", "status": "running", "stage": "sections (3/6)",
            "progress": 45})
        res = client.get("/api/research/report/state?symbol=AAPL")
        body = res.get_json()
        assert body["active_job"]["job_id"] == "abc"
        assert body["report"] is None

    def test_state_empty_when_nothing_ever_ran(self, research_client, clean_state):
        client, _ = research_client
        res = client.get("/api/research/report/state?symbol=AAPL")
        assert res.status_code == 200
        assert res.get_json()["active_job"] is None
        assert res.get_json()["report"] is None

    def test_state_requires_symbol(self, research_client):
        client, _ = research_client
        assert client.get("/api/research/report/state").status_code == 400


class TestAssetUnsupported:
    """Phase-0 contract: symbols that resolve but have no SEC statements
    answer 200 with a machine-readable status — the notice, not an error."""

    def test_etf_returns_notice_payload(self, research_client, clean_state, monkeypatch):
        client, _ = research_client
        monkeypatch.setattr(svc, "fetch_facts", lambda s: None)
        monkeypatch.setattr(svc, "fetch_profile",
                            lambda s: {"quote_type": "ETF", "name": "S&P 500 ETF"})
        res = client.get("/api/research/scorecard?symbol=SPY")
        assert res.status_code == 200
        body = res.get_json()
        assert body["ok"] is False
        assert body["status"] == "asset_unsupported"
        assert body["symbol"] == "SPY"
        assert body["quote_type"] == "ETF"
        assert "fund" in body["message"]

    def test_batch_carries_unsupported_rows(self, research_client, clean_state, monkeypatch):
        client, _ = research_client
        stubs = _Stubs()

        def _facts(symbol):
            return stubs.facts(symbol) if symbol == "AAPL" else None

        monkeypatch.setattr(svc, "fetch_facts", _facts)
        monkeypatch.setattr(svc, "fetch_profile",
                            lambda s: {"quote_type": "EQUITY", "name": "X"})
        res = client.post("/api/research/scorecards",
                          json={"symbols": ["RELIANCE.NS", "AAPL"]})
        assert res.status_code == 200
        results = res.get_json()["results"]
        assert results[0]["ok"] is False and results[0]["unsupported"] is True
        assert results[1]["ok"] is True

    def test_report_rejected_without_charging(self, research_client, clean_state, monkeypatch):
        from services import research_ai_client

        client, _ = research_client
        monkeypatch.setattr(research_ai_client, "is_configured", lambda: True)
        monkeypatch.setattr(svc, "fetch_facts", lambda s: None)
        monkeypatch.setattr(svc, "fetch_profile",
                            lambda s: {"quote_type": "ETF", "name": "ETF"})
        res = client.post("/api/research/report", json={"symbol": "SPY"})
        assert res.status_code == 400
        body = res.get_json()
        assert body["status"] == "asset_unsupported"
        assert "scorecard" not in body


class TestMacroScorecard:
    def test_crypto_scorecard_via_api(self, research_client, clean_state, monkeypatch):
        client, _ = research_client
        monkeypatch.setattr(svc, "fetch_profile", lambda s: {"name": "Bitcoin"})
        monkeypatch.setattr(svc, "_assemble_macro_market",
                            lambda cls, display: {"funding": None, "oi": None,
                                                  "fear_greed": None})
        res = client.get("/api/research/scorecard?symbol=BTCUSD")
        assert res.status_code == 200
        card = res.get_json()["scorecard"]
        assert card["asset_class"] == "crypto"
        assert card["symbol"] == "BTCUSD"
        assert card["underwriting_score"]["max"] == 100

    def test_fx_scorecard_via_api(self, research_client, clean_state, monkeypatch):
        client, _ = research_client
        monkeypatch.setattr(svc, "fetch_profile", lambda s: {"name": "Euro"})
        monkeypatch.setattr(svc, "_assemble_macro_market",
                            lambda cls, display: {"base_rate": 2.15,
                                                  "quote_rate": 4.33,
                                                  "cot": None})
        res = client.get("/api/research/scorecard?symbol=EURUSD")
        assert res.status_code == 200
        card = res.get_json()["scorecard"]
        assert card["asset_class"] == "fx"

    def test_fx_card_carries_event_context(self, research_client, clean_state, monkeypatch):
        import datetime as dt

        client, _ = research_client
        when = (dt.datetime.now(dt.timezone.utc)
                + dt.timedelta(hours=6)).isoformat(timespec="seconds")
        rows = [{"date": when[:10], "time": when[11:16], "when": when,
                 "currency": "USD", "region": "United States",
                 "name": "FOMC Statement", "actual": None, "forecast": None,
                 "previous": None, "impact": "high"}]
        monkeypatch.setattr(svc, "fetch_profile", lambda s: {"name": "Euro"})
        monkeypatch.setattr(svc, "_assemble_macro_market",
                            lambda cls, display: {"base_rate": 2.15,
                                                  "quote_rate": 4.33,
                                                  "cot": None,
                                                  "calendar_rows": rows})
        res = client.get("/api/research/scorecard?symbol=EURUSD")
        assert res.status_code == 200
        ctx = res.get_json()["scorecard"]["event_context"]
        assert ctx["next_event"]["name"] == "FOMC Statement"
        assert ctx["in_event_window"] is True  # 6h < the 12h window
        assert ctx["events_next_7d"][0]["name"] == "FOMC Statement"

    def test_event_context_degrades_cleanly(self, research_client, clean_state,
                                            monkeypatch):
        client, _ = research_client
        monkeypatch.setattr(svc, "fetch_profile", lambda s: {"name": "Gold"})
        monkeypatch.setattr(svc, "_assemble_macro_market",
                            lambda cls, display: {"cot": None})  # no calendar
        res = client.get("/api/research/scorecard?symbol=GC=F")
        assert res.status_code == 200
        assert "event_context" not in res.get_json()["scorecard"]

    def test_event_risk_kill_switch(self, research_client, clean_state,
                                    monkeypatch):
        import datetime as dt

        client, _ = research_client
        when = (dt.datetime.now(dt.timezone.utc)
                + dt.timedelta(hours=6)).isoformat(timespec="seconds")
        rows = [{"date": when[:10], "time": when[11:16], "when": when,
                 "currency": "USD", "name": "CPI m/m", "impact": "high",
                 "actual": None, "forecast": None, "previous": None}]
        monkeypatch.setattr(svc, "fetch_profile", lambda s: {"name": "Euro"})
        monkeypatch.setattr(svc, "_assemble_macro_market",
                            lambda cls, display: {"base_rate": 2.15,
                                                  "quote_rate": 4.33,
                                                  "cot": None,
                                                  "calendar_rows": rows})
        monkeypatch.setenv("RESEARCH_EVENT_RISK_ENABLED", "0")
        res = client.get("/api/research/scorecard?symbol=EURUSD")
        assert res.status_code == 200
        assert "event_context" not in res.get_json()["scorecard"]

    def test_health_reports_macro_switches(self, research_client):
        client, _ = research_client
        body = client.get("/api/research/health").get_json()
        assert body["signals_enabled"] in (True, False)
        assert set(body["macro_classes"]) == {"crypto", "fx", "commodity"}
        assert body["event_risk_enabled"] in (True, False)


class TestVerdictField:
    """The deterministic one-word verdict ships on every scorecard payload
    (equity and macro) — engine-computed, cached cards refresh via the
    schema bump."""

    def test_equity_scorecard_carries_verdict(self, research_client, clean_state):
        client, _ = research_client
        res = client.get("/api/research/scorecard?symbol=AAPL")
        assert res.status_code == 200
        verdict = res.get_json()["scorecard"]["verdict"]
        assert verdict["word"] == "bullish"  # strong-facts stub scores 100
        assert verdict["tone"] == "good"
        assert verdict["score"] == 100

    def test_macro_scorecard_carries_verdict(self, research_client, clean_state, monkeypatch):
        client, _ = research_client
        monkeypatch.setattr(svc, "fetch_profile", lambda s: {"name": "Euro"})
        monkeypatch.setattr(svc, "_assemble_macro_market",
                            lambda cls, display: {"base_rate": 2.15,
                                                  "quote_rate": 4.33,
                                                  "cot": None})
        res = client.get("/api/research/scorecard?symbol=EURUSD")
        assert res.status_code == 200
        card = res.get_json()["scorecard"]
        assert card["verdict"]["word"] in {
            "bullish", "likely bullish", "mixed", "likely bearish", "bearish"}
        assert card["verdict"]["score"] == card["underwriting_score"]["value"]

    def test_report_digest_carries_verdict(self):
        from services.research_ai_service import distill_scorecard_context

        ctx = distill_scorecard_context({"symbol": "AAPL", "verdict":
                                         {"word": "mixed", "tone": "mid", "score": 50}})
        assert ctx["verdict"]["word"] == "mixed"
