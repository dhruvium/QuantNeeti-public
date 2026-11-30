"""Research service regression tests covering schema migration and degraded scorecard caching."""
from __future__ import annotations

import json

import pytest

from core.utils import db_connection
from services import research_service as svc


@pytest.fixture()
def clean_cache():
    def _wipe():
        with db_connection() as conn:
            conn.execute("DELETE FROM research_scorecards")
        with svc._guard:
            svc._proc_cache.clear()
    _wipe()
    yield
    _wipe()


class TestSchemaMigration:
    def test_credits_used_column_added_to_old_shape_table(self):
        """Ensure init_research_tables migrates pre-existing research_jobs tables missing credits_used."""
        with db_connection() as conn:
            conn.execute("DROP TABLE IF EXISTS research_jobs")
            conn.execute(
                """CREATE TABLE research_jobs (
                       job_id TEXT PRIMARY KEY,
                       user_id INTEGER NOT NULL,
                       symbol TEXT NOT NULL,
                       data_hash TEXT NOT NULL DEFAULT '',
                       report_id INTEGER,
                       status TEXT NOT NULL DEFAULT 'queued',
                       stage TEXT NOT NULL DEFAULT 'queued',
                       progress INTEGER NOT NULL DEFAULT 0,
                       error TEXT,
                       heartbeat REAL NOT NULL DEFAULT 0,
                       created_at TEXT NOT NULL,
                       updated_at TEXT NOT NULL
                   )"""
            )
            svc.init_research_tables(conn)
            cols = {r["name"] for r in conn.execute("PRAGMA table_info(research_jobs)")}
            assert "credits_used" in cols
            # the exact INSERT that used to crash with OperationalError
            conn.execute(
                """INSERT INTO research_jobs
                   (job_id, user_id, symbol, status, stage, progress, error,
                    credits_used, heartbeat, created_at, updated_at)
                   VALUES ('j1', 1, 'AAPL', 'queued', 'queued', 0, NULL, 4, 0, 'x', 'x')"""
            )

    def test_init_is_idempotent(self):
        with db_connection() as conn:
            svc.init_research_tables(conn)
            svc.init_research_tables(conn)


class TestCacheHealing:
    def test_prefix_era_rows_without_marker_are_ignored(self, clean_cache):
        now = "2099-01-01 00:00:00"  # far future: TTL can't be the reason
        with db_connection() as conn:
            conn.execute(
                """INSERT INTO research_scorecards (symbol, data_hash, payload, computed_at)
                   VALUES ('AAPL', 'h', ?, ?)""",
                (json.dumps({"symbol": "AAPL", "filing_vintage": "2025-10-31",
                             "cache_schema": 1}), now),
            )
        assert svc._load_cached("AAPL") is None  # marker mismatch → recompute

    def test_facts_less_rows_are_never_served(self, clean_cache):
        with db_connection() as conn:
            conn.execute(
                """INSERT INTO research_scorecards (symbol, data_hash, payload, computed_at)
                   VALUES ('AAPL', 'h', ?, ?)""",
                (json.dumps({"symbol": "AAPL", "filing_vintage": "",
                             "cache_schema": svc._CACHE_SCHEMA}), "2099-01-01 00:00:00"),
            )
        assert svc._load_cached("AAPL") is None

    def test_current_schema_rows_are_served(self, clean_cache):
        with db_connection() as conn:
            conn.execute(
                """INSERT INTO research_scorecards (symbol, data_hash, payload, computed_at)
                   VALUES ('AAPL', 'h', ?, ?)""",
                (json.dumps({"symbol": "AAPL", "filing_vintage": "2025-10-31",
                             "cache_schema": svc._CACHE_SCHEMA}), "2099-01-01 00:00:00"),
            )
        card = svc._load_cached("AAPL")
        assert card is not None and card["filing_vintage"] == "2025-10-31"
        assert "cache_schema" not in card  # marker stays out of the API payload

    def test_degraded_cards_are_not_stored(self, clean_cache):
        svc._store("AAPL", {"symbol": "AAPL", "filing_vintage": "",
                            "data_hash": "h"})
        with db_connection() as conn:
            row = conn.execute(
                "SELECT payload FROM research_scorecards WHERE symbol = 'AAPL'"
            ).fetchone()
        assert row is None

    def test_real_cards_carry_the_marker_in_db_only(self, clean_cache):
        svc._store("AAPL", {"symbol": "AAPL", "filing_vintage": "2025-10-31",
                            "data_hash": "h"})
        with db_connection() as conn:
            row = conn.execute(
                "SELECT payload FROM research_scorecards WHERE symbol = 'AAPL'"
            ).fetchone()
        assert row is not None
        assert json.loads(row["payload"])["cache_schema"] == svc._CACHE_SCHEMA


class TestAssetRouting:
    """Phase-2 router: macro symbols get their engines; equities without
    SEC statements answer ResearchUnsupportedAsset; unknown junk stays a
    fetch error."""

    @staticmethod
    def _candles():
        import math
        out, price = [], 2.0
        for i in range(300):
            price *= 1.001 + 0.003 * math.sin(i * 0.6)
            out.append({"date": f"2026-{(i // 28) % 12 + 1:02d}-{i % 28 + 1:02d}",
                        "close": round(price, 6)})
        return out

    def test_crypto_symbol_routes_to_macro_engine(self, monkeypatch, clean_cache):
        monkeypatch.setattr(svc, "fetch_profile", lambda s: {"name": "Bitcoin",
                                                            "quote_type": "CRYPTOCURRENCY"})
        monkeypatch.setattr(svc, "fetch_candles", lambda s, days=430: self._candles())
        monkeypatch.setattr(svc, "_assemble_macro_market", lambda cls, display: {
            "funding": None, "oi": None, "fear_greed": None})
        card = svc.get_scorecard("BTCUSD")
        assert card["asset_class"] == "crypto"
        assert card["symbol"] == "BTCUSD"
        items = {i["item"] for i in card["checklist"]}
        # v3 graded engine: six layers, coverage-honest composite
        assert {"trend_200d", "funding_regime", "oi_quadrant",
                "fear_greed_contrarian", "mvrv_z", "etf_flow",
                "dxy_trend"} <= items
        assert card["score_version"] == 3

    def test_fx_symbol_routes_and_carries_rates(self, monkeypatch, clean_cache):
        monkeypatch.setattr(svc, "fetch_profile", lambda s: {"name": "Euro / Dollar"})
        monkeypatch.setattr(svc, "fetch_candles", lambda s, days=430: self._candles())
        monkeypatch.setattr(svc, "_assemble_macro_market", lambda cls, display: {
            "base_rate": 2.15, "quote_rate": 4.33, "cot": None})
        card = svc.get_scorecard("EURUSD")
        assert card["asset_class"] == "fx"
        by_item = {i["item"]: i for i in card["checklist"]}
        assert by_item["carry"]["status"] == "fail"  # negative EUR carry

    def test_macro_card_cached_not_recomputed(self, monkeypatch, clean_cache):
        calls = {"n": 0}

        def _candles(symbol, days=430):
            calls["n"] += 1
            return self._candles()

        monkeypatch.setattr(svc, "fetch_profile", lambda s: {"name": "Bitcoin"})
        monkeypatch.setattr(svc, "fetch_candles", _candles)
        monkeypatch.setattr(svc, "_assemble_macro_market", lambda cls, display: {})
        first = svc.get_scorecard("BTCUSD")
        second = svc.get_scorecard("BTCUSD")
        assert first == second
        assert calls["n"] == 1  # SQLite row served on the second hit

    def test_macro_kill_switch_answers_unsupported(self, monkeypatch, clean_cache):
        monkeypatch.setenv("RESEARCH_CRYPTO_ENABLED", "0")
        with pytest.raises(svc.ResearchUnsupportedAsset):
            svc.get_scorecard("BTCUSD")

    def test_etf_without_facts_is_unsupported(self, monkeypatch, clean_cache):
        monkeypatch.setattr(svc, "fetch_facts", lambda s: None)
        monkeypatch.setattr(svc, "fetch_profile",
                            lambda s: {"quote_type": "ETF", "name": "S&P 500 ETF"})
        monkeypatch.setattr(svc, "fetch_candles", lambda s, days=430: self._candles())
        with pytest.raises(svc.ResearchUnsupportedAsset) as exc:
            svc.get_scorecard("SPY")
        assert "fund" in exc.value.message
        assert exc.value.quote_type == "ETF"

    def test_non_sec_equity_message(self, monkeypatch, clean_cache):
        monkeypatch.setattr(svc, "fetch_facts", lambda s: None)
        monkeypatch.setattr(svc, "fetch_profile",
                            lambda s: {"quote_type": "EQUITY", "name": "Reliance"})
        monkeypatch.setattr(svc, "fetch_candles", lambda s, days=430: self._candles())
        with pytest.raises(svc.ResearchUnsupportedAsset) as exc:
            svc.get_scorecard("RELIANCE.NS")
        assert "SEC-registered operating company" in exc.value.message

    def test_unknown_junk_stays_fetch_error(self, monkeypatch, clean_cache):
        monkeypatch.setattr(svc, "fetch_facts", lambda s: None)
        monkeypatch.setattr(svc, "fetch_profile", lambda s: None)
        monkeypatch.setattr(svc, "fetch_candles", lambda s: None)
        with pytest.raises(svc.ResearchFetchError):
            svc.get_scorecard("ZZZZZZ")


class TestSignalWiring:
    def test_signals_flow_into_equity_card(self, monkeypatch, clean_cache):
        from tests.test_research_api import _Stubs  # the strong-facts fixture

        monkeypatch.setattr(svc, "fetch_facts", _Stubs().facts)
        monkeypatch.setattr(svc, "fetch_profile", _Stubs.profile)
        monkeypatch.setattr(svc, "fetch_candles", _Stubs.candles)
        monkeypatch.setattr(svc, "fetch_news", _Stubs.news)
        monkeypatch.setattr(svc, "fetch_rf", lambda: None)
        monkeypatch.setattr(svc, "fetch_signals", lambda s: {
            "insider": {"net_usd": 2.5e6, "buy_usd": 3e6, "sell_usd": 5e5,
                        "filings": 6, "window_days": 90, "as_of": "2026-09-10"},
            "short": {"pct_float": 18.0, "days_to_cover": 8.5,
                      "as_of": "2026-09-13"},
            "analyst": {"consensus": "buy", "n_analysts": 22, "target_mean": 210.5,
                        "surprise_pct": 4.0, "as_of": "2026-09-13"},
            "options": {"iv_atm": 0.42, "pc_oi": 1.8, "expiry": "2026-09-18",
                        "as_of": "2026-09-13"},
        })
        card = svc.get_scorecard("AAPL")
        by_item = {i["item"]: i for i in card["checklist"]}
        assert by_item["insider_net_flow"]["status"] == "pass"   # net buying
        assert by_item["short_interest"]["status"] == "fail"     # 18% > 10% cap
        assert card["context"]["analyst"]["consensus"] == "buy"
        assert card["context"]["options"]["pc_oi"] == 1.8
        trig = {t["metric"]: t for t in card["triggers"]}
        assert trig["short_days_to_cover"]["state"] == "tripped"  # 8.5 > 7
        assert trig["put_call_oi"]["state"] == "tripped"          # 1.8 > 1.5

    def test_no_signals_keeps_legacy_checklist_only(self, monkeypatch, clean_cache):
        from tests.test_research_api import _Stubs

        monkeypatch.setattr(svc, "fetch_facts", _Stubs().facts)
        monkeypatch.setattr(svc, "fetch_profile", _Stubs.profile)
        monkeypatch.setattr(svc, "fetch_candles", _Stubs.candles)
        monkeypatch.setattr(svc, "fetch_news", _Stubs.news)
        monkeypatch.setattr(svc, "fetch_rf", lambda: None)
        monkeypatch.setattr(svc, "fetch_signals", lambda s: {})
        card = svc.get_scorecard("MSFT")
        by_item = {i["item"]: i for i in card["checklist"]}
        assert by_item["insider_net_flow"]["status"] == "na"
        assert by_item["short_interest"]["status"] == "na"
        # identical score to the pre-enrichment engine: na items drop out
        assert card["underwriting_score"]["value"] == 100
        assert card["asset_class"] == "equity"

    def test_data_hash_moves_with_signal_vintage(self):
        from core.stock_scorecard import compute_scorecard
        from tests.test_research_api import _Stubs

        facts = _Stubs().facts("AAPL")
        candles = _Stubs.candles("AAPL")
        base_signals = {"insider": {"net_usd": 1e6, "filings": 4,
                                    "window_days": 90, "as_of": "2026-09-01"}}
        a = compute_scorecard(facts, {}, candles, [], signals=base_signals)
        b = compute_scorecard(facts, {}, candles, [], signals=base_signals)
        c = compute_scorecard(facts, {}, candles, [], signals={
            "insider": {"net_usd": 1e6, "filings": 4, "window_days": 90,
                        "as_of": "2026-09-10"}})
        assert a["data_hash"] == b["data_hash"]  # deterministic
        assert a["data_hash"] != c["data_hash"]  # new signal vintage → new report
