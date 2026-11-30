"""Market-signal adapter tests — synthetic payloads, no network.

Contracts pinned: Form 4 XML transaction math (open-market codes only),
the submissions-listing flow, Finnhub analyst distillation, the news tone
delta, the kill switch, and the per-(symbol, kind) SQLite cache."""

from __future__ import annotations

import datetime as dt_lib

import pytest

from data import research_signals as rs


@pytest.fixture(autouse=True)
def _clean_signal_cache():
    from core.utils import db_connection

    def _wipe():
        rs._ensure_tables()
        with db_connection() as conn:
            conn.execute("DELETE FROM research_signals")

    _wipe()
    yield
    _wipe()


class _FakeResponse:
    def __init__(self, payload, status=200):
        self._payload = payload
        self.status_code = status
        self.text = payload if isinstance(payload, str) else ""

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")

    def json(self):
        return self._payload


_FORM4_XML = """<?xml version="1.0"?>
<ownershipDocument>
  <reportingOwner><reportingOwnerId><rptOwnerName>JANE INSIDER</rptOwnerName></reportingOwnerId></reportingOwner>
  <nonDerivativeTable>
    <nonDerivativeTransaction>
      <transactionCode>P</transactionCode>
      <transactionAmounts>
        <transactionShares><value>10000</value></transactionShares>
        <transactionPricePerShare><value>50.0</value></transactionPricePerShare>
      </transactionAmounts>
    </nonDerivativeTransaction>
    <nonDerivativeTransaction>
      <transactionCode>S</transactionCode>
      <transactionAmounts>
        <transactionShares><value>4000</value></transactionShares>
        <transactionPricePerShare><value>60.0</value></transactionPricePerShare>
      </transactionAmounts>
    </nonDerivativeTransaction>
    <nonDerivativeTransaction>
      <transactionCode>F</transactionCode>
      <transactionAmounts>
        <transactionShares><value>2000</value></transactionShares>
        <transactionPricePerShare><value>55.0</value></transactionPricePerShare>
      </transactionAmounts>
    </nonDerivativeTransaction>
  </nonDerivativeTable>
</ownershipDocument>"""


class TestForm4Parsing:
    def test_open_market_math(self):
        buy, sell, n_buy, n_sell = rs._form4_net_flow(_FORM4_XML)
        assert buy == pytest.approx(500_000.0)   # P: 10k × $50
        assert sell == pytest.approx(350_000.0)  # S: 4k × $60 + F: 2k × $55
        assert (n_buy, n_sell) == (1, 2)

    def test_garbage_xml_returns_none(self):
        assert rs._form4_net_flow("not xml <<") is None

    def test_empty_document(self):
        assert rs._form4_net_flow("<ownershipDocument/>") == (0.0, 0.0, 0, 0)


class TestInsiderFlow:
    def test_submissions_flow(self, monkeypatch):
        import data.edgar_client as ec

        monkeypatch.setenv("RESEARCH_EDGAR_USER_AGENT", "Test admin@test.com")
        monkeypatch.setattr(ec, "resolve_cik", lambda symbol: 1234567)

        today = dt_lib.date.today()
        recent_filed = (today - dt_lib.timedelta(days=5)).isoformat()
        old_filed = (today - dt_lib.timedelta(days=200)).isoformat()
        submissions = {"filings": {"recent": {
            "form": ["4", "4", "4", "10-K"],
            "filingDate": [recent_filed, recent_filed, old_filed, recent_filed],
            "accessionNumber": ["0000000001-26-000001", "0000000001-26-000002",
                                "0000000001-25-000003", "0000000001-26-000004"],
            "primaryDocument": ["x1.xml", "x2.xml", "x3.xml", "x4.xml"],
        }}}

        def _fake_get(url, headers=None, timeout=None):
            if "submissions" in url:
                return _FakeResponse(submissions)
            # archive URL — which filing doc?
            return _FakeResponse(_FORM4_XML, status=200) if "x" in url.rsplit("/", 1)[-1] \
                else _FakeResponse({}, status=404)

        monkeypatch.setattr(rs.requests, "get", _fake_get)
        out = rs.fetch_insider("AAPL")
        assert out is not None
        assert out["filings"] == 2          # the 200-day-old Form 4 is outside the window
        assert out["as_of"] == recent_filed
        # two filings × (buy 500k, sell 350k) each
        assert out["buy_usd"] == pytest.approx(1_000_000.0)
        assert out["sell_usd"] == pytest.approx(700_000.0)
        assert out["net_usd"] == pytest.approx(300_000.0)

    def test_no_form4_returns_none(self, monkeypatch):
        import data.edgar_client as ec

        monkeypatch.setenv("RESEARCH_EDGAR_USER_AGENT", "Test admin@test.com")
        monkeypatch.setattr(ec, "resolve_cik", lambda symbol: 1234567)
        monkeypatch.setattr(rs.requests, "get", lambda *a, **k: _FakeResponse(
            {"filings": {"recent": {"form": ["10-K"],
                                    "filingDate": ["2026-01-01"],
                                    "accessionNumber": ["A"],
                                    "primaryDocument": ["d"]}}}))
        assert rs.fetch_insider("AAPL") is None

    def test_no_cik_returns_none(self, monkeypatch):
        import data.edgar_client as ec

        monkeypatch.setenv("RESEARCH_EDGAR_USER_AGENT", "Test admin@test.com")
        monkeypatch.setattr(ec, "resolve_cik", lambda symbol: None)
        assert rs.fetch_insider("SPY") is None


class TestAnalyst:
    def test_finnhub_distillation(self, monkeypatch):
        monkeypatch.setenv("FINNHUB_API_KEY", "test-key")

        def _fake(path, params):
            if path.endswith("/recommendation"):
                return [{"consensus": "buy", "strongBuy": 6, "buy": 10,
                         "hold": 3, "sell": 1, "strongSell": 0, "period": "2026-06-01"}]
            if path.endswith("/price-target"):
                return {"targetMean": 210.5, "targetHigh": 250.0, "targetLow": 180.0}
            if path.endswith("/calendar/earnings"):
                return {"earningsCalendar": [
                    {"epsActual": 1.04, "epsEstimate": 1.00, "periodEnd": "2026-06-30"}]}
            raise AssertionError(path)

        monkeypatch.setattr(rs, "_finnhub_get", _fake)
        out = rs.fetch_analyst("AAPL")
        assert out["consensus"] == "buy"
        assert out["n_analysts"] == 20
        assert out["buy_ratio"] == pytest.approx(16 / 20)
        assert out["target_mean"] == 210.5
        assert out["surprise_pct"] == pytest.approx(4.0)

    def test_unconfigured_returns_none(self, monkeypatch):
        monkeypatch.delenv("FINNHUB_API_KEY", raising=False)
        assert rs.fetch_analyst("AAPL") is None


class TestTone:
    def _seed_news(self):
        from core.utils import db_connection

        now = dt_lib.datetime.now(dt_lib.timezone.utc)

        def _iso(days_ago):
            return (now - dt_lib.timedelta(days=days_ago)).strftime("%Y-%m-%d %H:%M:%S")

        rows = [
            ("Recent good", "POSITIVE", 1), ("Recent bad", "NEGATIVE", 2),
            ("Recent good 2", "POSITIVE", 3),
            ("Old good", "POSITIVE", 14), ("Old bad", "NEGATIVE", 20),
            ("Old bad 2", "NEGATIVE", 25), ("Old bad 3", "NEGATIVE", 30),
        ]
        with db_connection() as conn:
            for i, (title, sent, days) in enumerate(rows):
                conn.execute(
                    """INSERT INTO news (title, link, source, region, asset_class,
                         extracted_at, sentiment, summary, affected_tickers)
                       VALUES (?, ?, 't', '', 'EQUITY', ?, ?, '', ?)""",
                    (title, f"https://test/{i}", _iso(days), sent, '["AAPL"]'))
            conn.commit()

    def _clean(self):
        from core.utils import db_connection

        with db_connection() as conn:
            conn.execute("DELETE FROM news WHERE source = 't'")
            conn.commit()

    def test_tone_delta(self):
        self._clean()
        self._seed_news()
        try:
            out = rs.fetch_tone("AAPL")
            # last 7d: 2 pos + 1 neg -> score +1/3; prior: 1 pos + 3 neg -> −0.5
            assert out["score_7d"] == pytest.approx((2 - 1) / 3, abs=1e-3)
            assert out["score_prior_30d"] == pytest.approx((1 - 3) / 4, abs=1e-3)
            assert out["n_7d"] == 3
            assert out["n_prior_30d"] == 4
        finally:
            self._clean()

    def test_no_news_returns_none(self):
        self._clean()
        assert rs.fetch_tone("ZZZZZ") is None


class TestCacheAndKillSwitch:
    def test_cache_roundtrip(self):
        rs._cache_put("MSFT", "analyst", {"consensus": "buy", "as_of": "2026-09-13"})
        hit = rs._cache_get("MSFT", "analyst")
        assert hit == {"consensus": "buy", "as_of": "2026-09-13"}
        assert rs._cache_get("GOOG", "analyst") is None

    def test_kill_switch_disables_everything(self, monkeypatch):
        monkeypatch.setenv("RESEARCH_SIGNALS_ENABLED", "0")
        monkeypatch.setattr(rs, "_cache_get", lambda *a: None)  # bypass cache

        def _boom():  # would raise if called
            raise AssertionError("adapter must not run under the kill switch")

        monkeypatch.setattr(rs, "fetch_analyst", _boom)
        assert rs._cached("AAPL", "analyst", _boom) is None
        assert rs.signals_enabled() is False

    def test_assemble_signals_swallows_exceptions(self, monkeypatch):
        def _explode(_symbol):
            raise RuntimeError("upstream gone")

        monkeypatch.setattr(rs, "fetch_analyst", _explode)
        monkeypatch.setattr(rs, "fetch_insider", _explode)
        monkeypatch.setattr(rs, "fetch_institutional", _explode)
        monkeypatch.setattr(rs, "fetch_options", _explode)
        monkeypatch.setattr(rs, "fetch_short_interest", _explode)
        monkeypatch.setattr(rs, "fetch_tone", _explode)
        out = rs.assemble_signals("AAPL")
        assert out == {}  # never raises, never fabricates
