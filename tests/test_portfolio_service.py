"""Portfolio compute service regression tests.

History: _fetch_price_panel crashed with "module 'datetime' has no attribute
'strptime'" (module-vs-class import confusion) on every Compute / Rebalance /
Slippage action. These tests pin that fix and the 2026-09 reconciliation
round: unified spot marks with as-of dates, stale-vintage cache rebuilds,
one weight definition (value/NAV incl. cash), cash-sufficiency guards,
bps slippage units, sub-year annualization flags, factor significance
stats, currency validation, and paper-order booking.
"""
from __future__ import annotations

import time

import pytest

import numpy as np
import pandas as pd

from core.utils import db_connection
from services.portfolio_service import _fetch_price_panel


@pytest.fixture()
def cache_db():
    conn = db_connection()
    conn.execute(
        "CREATE TABLE IF NOT EXISTS portfolio_historical_prices ("
        "ticker TEXT NOT NULL, date TEXT NOT NULL, close REAL NOT NULL, "
        "adjusted_at REAL, PRIMARY KEY (ticker, date))"
    )
    conn.execute(
        "CREATE TABLE IF NOT EXISTS portfolio_latest_prices ("
        "ticker TEXT PRIMARY KEY, price REAL NOT NULL, last_updated REAL NOT NULL, "
        "price_date TEXT NOT NULL DEFAULT '', currency TEXT)"
    )
    yield conn
    conn.close()


def _seed_cache(conn, ticker: str, dates: list[str], closes: list[float],
                adjusted_at: float | None = None) -> None:
    """Seed the historical cache. adjusted_at=None leaves rows with a NULL
    stamp (legacy vintage — treated as stale and rebuilt on next fetch)."""
    if adjusted_at is None:
        conn.executemany(
            "INSERT OR REPLACE INTO portfolio_historical_prices (ticker, date, close) "
            "VALUES (?, ?, ?)",
            [(ticker, d, c) for d, c in zip(dates, closes)],
        )
    else:
        conn.executemany(
            "INSERT OR REPLACE INTO portfolio_historical_prices (ticker, date, close, adjusted_at) "
            "VALUES (?, ?, ?, ?)",
            [(ticker, d, c, adjusted_at) for d, c in zip(dates, closes)],
        )
    conn.commit()


def test_price_panel_parses_dates_and_builds_from_cache(monkeypatch, cache_db):
    """The 2026-08 incident: datetime.strptime raised AttributeError before
    any row was read. The panel must return a DataFrame built from cached
    rows, with no network fetch required."""
    import data.pipeline as pipeline

    dates = [f"2024-01-{d:02d}" for d in range(1, 11)]
    closes = [100.0 + i for i in range(10)]
    _seed_cache(cache_db, "SPY", dates, closes, adjusted_at=time.time())

    # Cache is complete AND fresh-vintage for the range → no yfinance fetch;
    # fail the test if the code path tries to go to the network.
    def _no_fetch(**kwargs):
        raise AssertionError("network fetch attempted though cache covers the range")

    monkeypatch.setattr(pipeline, "fetch_ohlcv", _no_fetch)

    panel = _fetch_price_panel(["SPY"], start="2024-01-01", end="2024-01-10")
    assert isinstance(panel, pd.DataFrame)
    assert "SPY" in panel.columns
    assert len(panel["SPY"].dropna()) == 10


def test_price_panel_tolerates_stale_cache_via_fetch_stub(monkeypatch, cache_db):
    """When the cache does not cover up to the last business day the code
    fetches fresh bars — that path must also survive date parsing."""
    import data.pipeline as pipeline
    import services.portfolio_service as svc

    _seed_cache(cache_db, "SPY", ["2024-01-01", "2024-01-02"], [100.0, 101.0],
                adjusted_at=time.time())

    fetched = {"called": 0}

    def _fake_fetch_ohlcv(ticker=None, start=None, end=None, interval=None, validate=None):
        fetched["called"] += 1
        idx = pd.to_datetime(["2024-01-03", "2024-01-04", "2024-01-05"])
        return pd.DataFrame({"close": [102.0, 103.0, 104.0]}, index=idx)

    # svc imported the function into its namespace at module load — patch
    # both the pipeline source and the local reference.
    monkeypatch.setattr(pipeline, "fetch_ohlcv", _fake_fetch_ohlcv)
    monkeypatch.setattr(svc, "fetch_ohlcv", _fake_fetch_ohlcv, raising=False)

    panel = _fetch_price_panel(["SPY"], start="2024-01-01", end="2024-01-05")
    assert fetched["called"] >= 1
    assert len(panel["SPY"].dropna()) >= 3


def test_price_panel_rebuilds_stale_vintage(monkeypatch, cache_db):
    """Rows cached before a yfinance auto_adjust re-basing keep the old
    vintage; mixing them with fresh rows manufactures fake jump days in the
    NAV series (the 146% volatility bug). A range with pre-re-basing stamps
    must be re-downloaded IN FULL, not just topped up from max_date - 2d."""
    import data.pipeline as pipeline
    import services.portfolio_service as svc

    week_ago = time.time() - 8 * 24 * 3600
    _seed_cache(cache_db, "SPY", ["2024-01-01", "2024-01-02"], [100.0, 101.0],
                adjusted_at=week_ago)

    calls = []

    def _fake_fetch_ohlcv(ticker=None, start=None, end=None, interval=None, validate=None):
        calls.append(start)
        idx = pd.to_datetime(["2024-01-01", "2024-01-02", "2024-01-03"])
        return pd.DataFrame({"close": [50.0, 50.5, 51.0]}, index=idx)

    monkeypatch.setattr(pipeline, "fetch_ohlcv", _fake_fetch_ohlcv)
    monkeypatch.setattr(svc, "fetch_ohlcv", _fake_fetch_ohlcv, raising=False)

    panel = _fetch_price_panel(["SPY"], start="2024-01-01", end="2024-01-03")
    assert calls, "stale-vintage cache must trigger a rebuild fetch"
    assert calls[0] == "2024-01-01", "rebuild must re-download the full range"
    # re-based prices replaced the stale vintage
    assert abs(float(panel["SPY"].iloc[0]) - 50.0) < 1e-9


def test_price_panel_legacy_rows_without_stamp_are_rebuilt(monkeypatch, cache_db):
    """Pre-migration rows carry no adjusted_at stamp at all — the very data
    that produced mixed vintages. They must be rebuilt once."""
    import data.pipeline as pipeline
    import services.portfolio_service as svc

    _seed_cache(cache_db, "SPY", ["2024-01-01"], [100.0], adjusted_at=None)

    calls = []

    def _fake_fetch_ohlcv(ticker=None, start=None, end=None, interval=None, validate=None):
        calls.append(start)
        idx = pd.to_datetime(["2024-01-01"])
        return pd.DataFrame({"close": [99.0]}, index=idx)

    monkeypatch.setattr(pipeline, "fetch_ohlcv", _fake_fetch_ohlcv)
    monkeypatch.setattr(svc, "fetch_ohlcv", _fake_fetch_ohlcv, raising=False)

    _fetch_price_panel(["SPY"], start="2024-01-01", end="2024-01-01")
    assert calls == ["2024-01-01"]


# engine unit tests

class TestParseDate:
    def test_iso(self):
        from core.portfolio_engine import _parse_date
        assert str(_parse_date("2024-01-05")) == "2024-01-05"

    def test_day_first_resolved_by_magnitude(self):
        from core.portfolio_engine import _parse_date
        assert str(_parse_date("15/01/2024")) == "2024-01-15"

    def test_month_first_resolved_by_magnitude(self):
        from core.portfolio_engine import _parse_date
        assert str(_parse_date("01/25/2024")) == "2024-01-25"

    def test_ambiguous_defaults_us_month_first(self):
        from core.portfolio_engine import _parse_date
        assert str(_parse_date("03/04/2024")) == "2024-03-04"

    def test_compact_ibkr_style(self):
        from core.portfolio_engine import _parse_date
        assert str(_parse_date("20240105;143000")) == "2024-01-05"


class TestWeights:
    def test_weights_include_cash_and_sum_to_one(self):
        from core.portfolio_engine import portfolio_weights_from_holdings
        w = portfolio_weights_from_holdings({"AAPL": 1.0}, {"AAPL": 90.0}, 10.0)
        assert w["AAPL"] == pytest.approx(0.9)
        assert w["CASH"] == pytest.approx(0.1)
        assert sum(w.values()) == pytest.approx(1.0)

    def test_negative_cash_still_one_definition(self):
        from core.portfolio_engine import portfolio_weights_from_holdings
        w = portfolio_weights_from_holdings({"AAPL": 10.0}, {"AAPL": 100.0}, -6.61)
        assert w["CASH"] == pytest.approx(-6.61 / 993.39)
        assert sum(w.values()) == pytest.approx(1.0)


class TestRebalanceOrders:
    def test_sells_first_and_fund_buys(self):
        from core.portfolio_engine import rebalance_orders
        orders, warnings = rebalance_orders(
            {"AAPL": 15.0, "NVDA": 5.0}, {"AAPL": 100.0, "NVDA": 100.0},
            cash=0.0, target_weights={"AAPL": 0.5, "NVDA": 0.5}, nav=2000.0,
        )
        assert orders[0]["action"] == "SELL"
        assert orders[-1]["action"] == "BUY"
        assert warnings == []
        # sells fund buys: no order overdraws the running cash
        cash = 0.0
        for o in orders:
            cash += (o["notional"] - o["commission"]) if o["action"] == "SELL" else -(o["notional"] + o["commission"])
        assert cash >= -1e-9

    def test_buy_capped_at_cash_with_warning(self):
        from core.portfolio_engine import rebalance_orders
        orders, warnings = rebalance_orders(
            {"AAPL": 1.0}, {"AAPL": 100.0},
            cash=50.0, target_weights={"AAPL": 0.9}, nav=1000.0,
        )
        assert len(orders) == 1 and orders[0]["action"] == "BUY"
        assert orders[0]["notional"] <= 50.0 + 1e-9
        assert any("capped" in w for w in warnings)

    def test_buy_skipped_when_cash_below_minimum(self):
        from core.portfolio_engine import rebalance_orders
        orders, warnings = rebalance_orders(
            {}, {"AAPL": 100.0},
            cash=0.0, target_weights={"AAPL": 1.0}, nav=1000.0,
        )
        assert orders == []
        assert any("skipped" in w for w in warnings)

    def test_slippage_is_bps(self):
        from core.portfolio_engine import rebalance_orders
        orders, _ = rebalance_orders(
            {}, {"AAPL": 100.0},
            cash=1000.0, target_weights={"AAPL": 1.0}, nav=1000.0,
            slippage_bps=50.0,
        )
        # 50 bps = 0.5% — not the old 50/10000 = 0.005%
        assert orders[0]["price"] == pytest.approx(100.0 * 1.005)


class TestPerformanceMetrics:
    def _nav(self, days: int, daily: float = 0.001) -> pd.Series:
        idx = pd.bdate_range("2024-01-01", periods=days)
        return pd.Series(np.cumprod(1 + daily * np.ones(days)), index=idx)

    def test_sub_year_flagged_as_extrapolated(self):
        from core.portfolio_engine import performance_metrics
        m = performance_metrics(self._nav(100))
        assert m["ann_return_extrapolated"] is True
        assert m["period_years"] < 1.0

    def test_full_year_not_flagged(self):
        from core.portfolio_engine import performance_metrics
        # 260 business days spans only 363 calendar days — still under a year;
        # 265 spans past it.
        m = performance_metrics(self._nav(265))
        assert m["ann_return_extrapolated"] is False

    def test_annualizes_on_calendar_span(self):
        from core.portfolio_engine import performance_metrics
        idx = pd.to_datetime(["2024-01-01", "2025-01-01", "2026-01-01"])
        nav = pd.Series([100.0, 110.0, 121.0], index=idx)  # +21% over ~2y
        m = performance_metrics(nav)
        # (1.21)^(1/2) - 1 ≈ 10% — not (1.21)^(252/2) ≈ astronomic
        assert m["ann_return"] == pytest.approx(1.21 ** 0.5 - 1, rel=0.05)
        assert m["ann_return_extrapolated"] is False


class TestFactorRegression:
    def _factor_frame(self, n: int = 200, seed: int = 7) -> pd.DataFrame:
        rng = np.random.default_rng(seed)
        mkt = rng.normal(0.0004, 0.01, n)
        return pd.DataFrame({
            "Mkt (SPY)": mkt,
            "SMB (IWM−SPY)": rng.normal(0, 0.005, n),
        }, index=pd.bdate_range("2024-01-01", periods=n))

    def test_tstats_pvalues_and_known_beta(self):
        from core.portfolio_engine import factor_regression
        f = self._factor_frame()
        rng = np.random.default_rng(11)
        y = 0.0001 + 1.2 * f["Mkt (SPY)"] + rng.normal(0, 0.001, len(f))
        y.index = f.index
        res = factor_regression(y, f)
        assert res["n_obs"] == len(f)
        assert res["loadings"]["Mkt (SPY)"] == pytest.approx(1.2, abs=0.05)
        assert res["t_stats"]["Mkt (SPY)"] > 10
        assert res["p_values"]["Mkt (SPY)"] < 0.001
        assert "Mkt (SPY)" in res["significant"]
        # the noise term swamps the tiny true alpha → not significant
        assert res["alpha_p"] > 0.05

    def test_too_few_observations_returns_empty(self):
        from core.portfolio_engine import factor_regression
        f = self._factor_frame(30)
        y = pd.Series(0.001 * np.ones(30), index=f.index)
        res = factor_regression(y, f)
        assert res["loadings"] == {}
        assert res["n_obs"] == 30

    def test_negative_alpha_annualized_geometrically(self):
        from core.portfolio_engine import factor_regression, _ann_factor
        f = self._factor_frame()
        rng = np.random.default_rng(3)
        alpha_daily = -0.0005
        y = alpha_daily + 1.0 * f["Mkt (SPY)"] + rng.normal(0, 0.0005, len(f))
        y.index = f.index
        res = factor_regression(y, f)
        # geometric compounding, consistent with performance_metrics —
        # for a negative alpha this is SMALLER in magnitude than the old
        # linear alpha_daily * 252 that produced the −93% headline
        assert res["alpha_ann"] == pytest.approx((1 + alpha_daily) ** _ann_factor() - 1, rel=0.35)
        assert res["alpha_ann"] > alpha_daily * _ann_factor()


class TestCostBasis:
    def test_average_cost_with_sells(self):
        from core.portfolio_engine import cost_basis
        txs = [
            {"ticker": "AAPL", "action": "BUY", "quantity": 10, "price": 100, "commission": 0, "timestamp": "2024-01-02"},
            {"ticker": "AAPL", "action": "BUY", "quantity": 10, "price": 200, "commission": 0, "timestamp": "2024-01-03"},
            {"ticker": "AAPL", "action": "SELL", "quantity": 5, "price": 250, "commission": 0, "timestamp": "2024-01-04"},
        ]
        b = cost_basis(txs)
        assert b["AAPL"]["quantity"] == pytest.approx(15)
        assert b["AAPL"]["avg_cost"] == pytest.approx(150.0)


class TestEventMapping:
    def test_weekend_trade_applied_to_next_panel_day(self):
        from core.portfolio_engine import build_daily_share_matrix, build_daily_cash_series
        # 2024-01-06 is a Saturday; panel covers the following Monday
        dates = pd.to_datetime(["2024-01-08"])
        txs = [{"ticker": "AAPL", "action": "BUY", "quantity": 2, "price": 100,
                "commission": 0, "timestamp": "2024-01-06"}]
        shares = build_daily_share_matrix(txs, dates)
        assert shares["AAPL"].iloc[0] == 2.0
        cash = build_daily_cash_series(txs, 1000.0, dates)
        assert cash.iloc[0] == pytest.approx(800.0)


class TestParameterDrift:
    def test_bps_threshold(self):
        from core.portfolio_engine import parameter_drift
        d = parameter_drift(95.0, 45.0, {"AAPL": 0.9}, {"AAPL": 0.9})
        assert d["slippage_gap"] == 50.0
        assert d["warning"] is True
        assert any("bps" in a for a in d["alerts"])

    def test_no_alert_when_within_threshold(self):
        from core.portfolio_engine import parameter_drift
        d = parameter_drift(50.0, 45.0, {"AAPL": 0.9}, {"AAPL": 0.9})
        assert d["warning"] is False


class TestCurrencyInference:
    def test_suffix_detection(self, monkeypatch):
        import services.portfolio_service as svc
        monkeypatch.setattr(svc, "_detect_currency", lambda t: None)
        cur, basis = svc._infer_currency("RELIANCE.NS")
        assert cur == "INR"
        assert "suffix" in basis

    def test_unknown_defaults_to_usd(self, monkeypatch):
        import services.portfolio_service as svc
        monkeypatch.setattr(svc, "_detect_currency", lambda t: None)
        cur, _ = svc._infer_currency("AAPL")
        assert cur is None


# endpoint tests (hermetic: price + currency lookups stubbed)

@pytest.fixture()
def pf_client():
    from app import app
    app.config["TESTING"] = True
    with app.test_client() as client:
        with client.session_transaction() as sess:
            sess["user_id"] = 1
        yield client


@pytest.fixture()
def no_network_currency(monkeypatch):
    import services.portfolio_service as svc
    monkeypatch.setattr(svc, "_detect_currency", lambda t: None)


def _clean_ledger():
    conn = db_connection()
    conn.execute("DELETE FROM portfolio_transactions WHERE user_id = 1")
    conn.commit()
    conn.close()


def test_add_buy_rejected_when_cash_insufficient(pf_client, no_network_currency):
    _clean_ledger()
    res = pf_client.post("/api/portfolio/transaction", json={
        "action_type": "add", "ticker": "AAPL", "action": "BUY",
        "quantity": 2000, "price": 100,  # 200k against 100k starting capital
    })
    assert res.status_code == 400
    assert "Insufficient cash" in res.get_json()["error"]


def test_add_non_usd_ticker_rejected(pf_client, no_network_currency, monkeypatch):
    import services.portfolio_service as svc
    monkeypatch.setattr(svc, "_detect_currency", lambda t: "INR")
    res = pf_client.post("/api/portfolio/transaction", json={
        "action_type": "add", "ticker": "RELIANCE", "action": "BUY",
        "quantity": 10, "price": 1277.94,
    })
    assert res.status_code == 400
    assert "INR" in res.get_json()["error"]


def test_clear_archives_and_audits(pf_client, no_network_currency, monkeypatch):
    import api.portfolio as api_pf
    monkeypatch.setattr(api_pf, "_fetch_price_snapshots", lambda tickers: {})
    _clean_ledger()
    res = pf_client.post("/api/portfolio/transaction", json={
        "action_type": "add", "ticker": "AAPL", "action": "BUY",
        "quantity": 10, "price": 100,
    })
    assert res.status_code == 201

    res = pf_client.post("/api/portfolio/transaction", json={"action_type": "clear"})
    assert res.status_code == 200
    body = res.get_json()
    assert body["archived"] == 1

    conn = db_connection()
    try:
        archived = conn.execute(
            "SELECT COUNT(*) c FROM portfolio_transactions_archive WHERE user_id = 1"
        ).fetchone()["c"]
        live = conn.execute(
            "SELECT COUNT(*) c FROM portfolio_transactions WHERE user_id = 1"
        ).fetchone()["c"]
        audit = conn.execute(
            "SELECT COUNT(*) c FROM activity_logs WHERE activity_type = 'portfolio_clear_ledger'"
        ).fetchone()["c"]
    finally:
        conn.close()
    assert archived == 1 and live == 0 and audit >= 1


def test_ledger_returns_weights_asof_and_cost_basis(pf_client, no_network_currency, monkeypatch):
    import api.portfolio as api_pf
    monkeypatch.setattr(api_pf, "_fetch_price_snapshots", lambda tickers: {
        t: {"price": 100.0, "as_of": "2026-09-05", "currency": "USD"} for t in tickers
    })
    _clean_ledger()
    pf_client.post("/api/portfolio/transaction", json={
        "action_type": "add", "ticker": "AAPL", "action": "BUY",
        "quantity": 10, "price": 60,
    })

    res = pf_client.get("/api/portfolio/ledger")
    assert res.status_code == 200
    body = res.get_json()
    assert body["prices_as_of"] == "2026-09-05"
    # mock mark is 100 → holdings 10×100 = 1000, cash 99400, NAV 100400
    assert body["weights"]["CASH"] == pytest.approx(99400 / 100400)
    assert sum(body["weights"].values()) == pytest.approx(1.0)
    pos = next(p for p in body["positions"] if p["ticker"] == "AAPL")
    assert pos["avg_cost"] == pytest.approx(60.0)
    assert pos["unrealized_pnl"] == pytest.approx(400.0)
    assert pos["unrealized_pct"] == pytest.approx(100 / 60 - 1)


def test_rebalance_books_paper_orders_with_estimates(pf_client, no_network_currency, monkeypatch):
    import api.portfolio as api_pf
    monkeypatch.setattr(api_pf, "_fetch_price_panel", lambda tickers, start, end=None: pd.DataFrame({
        t: [100.0] * 5 for t in tickers
    }, index=pd.bdate_range("2026-08-25", periods=5)))
    _clean_ledger()
    pf_client.post("/api/portfolio/transaction", json={
        "action_type": "add", "ticker": "AAPL", "action": "BUY",
        "quantity": 100, "price": 50,
    })

    res = pf_client.post("/api/portfolio/rebalance", json={
        "execute": True, "preset": "MVO", "target_weights": {"AAPL": 1.0},
        "slippage_bps": 10,
    })
    assert res.status_code == 200
    body = res.get_json()
    assert body["executed"] is True
    assert "warnings" in body and "projected_cash" in body
    assert body["projected_cash"] >= -1e-9
    # orders were booked into the ledger with the paper-trade source
    conn = db_connection()
    try:
        row = conn.execute(
            "SELECT source, commission FROM portfolio_transactions WHERE user_id = 1 AND source = 'rebalance'"
        ).fetchone()
    finally:
        conn.close()
    assert row is not None
    assert row["commission"] >= 0.0
    _clean_ledger()
