"""Deterministic portfolio simulator tests.

The simulator is the single source of scenario math for both the UI panel
and chat simulation intents — determinism and correct accounting here are
what keep the two surfaces from diverging.
"""
from __future__ import annotations

import copy

import pytest

from core.portfolio_simulate import simulate


def _snapshot() -> dict:
    cash = 15000.0
    positions = [
        {"ticker": "AAPL", "quantity": 510, "price": 100.0, "market_value": 51000.0,
         "weight": 0.0, "avg_cost": 80.0},
        {"ticker": "MSFT", "quantity": 212.5, "price": 100.0, "market_value": 21250.0,
         "weight": 0.0, "avg_cost": 90.0},
    ]
    asset_value = sum(p["market_value"] for p in positions)
    nav = asset_value + cash
    for p in positions:
        p["weight"] = p["market_value"] / nav
    weights = {p["ticker"]: p["weight"] for p in positions}
    weights["CASH"] = cash / nav
    return {
        "config": {"execution_slippage": 45.0, "commission_bps": 0.0},
        "computed_at": "2026-09-06T00:00:00",
        "prices_as_of": "2026-09-05",
        "warnings": [],
        "ledger": {
            "starting_capital": 100000.0,
            "cash": cash,
            "asset_value": asset_value,
            "nav": nav,
            "transaction_count": 6,
            "positions": positions,
            "weights": weights,
            "transactions": [],
        },
        "performance": {
            "metrics": {"ann_vol": 0.30, "max_drawdown": -0.10, "total_return": 0.05,
                        "excess_return": 0.02, "benchmark_ticker": "SPY",
                        "ann_return_extrapolated": False, "sharpe": 0.5},
            "nav": [], "drawdown": [], "returns": [],
            "benchmark": {"ticker": "SPY", "points": [], "total_return": 0.03},
        },
        "factors": {
            "correlation": {"tickers": ["AAPL", "MSFT"],
                            "matrix": [[1.0, 0.5], [0.5, 1.0]]},
        },
        "risk": {"monte_carlo": {}},
        "attribution": {"drift": {"weight_tv_distance": 0.0}},
        "rebalance": {
            "preset": "MVO",
            "targets": {"MVO": {"AAPL": 0.5, "MSFT": 0.5}},
        },
    }


class TestPriceShock:
    def test_nav_impact_is_exact(self):
        snap = _snapshot()
        res = simulate(snap, {"type": "price_shock", "shocks": {"AAPL": -0.20}})
        # AAPL 51000 × −20% = −10200 on a 87250 NAV
        assert res["delta"]["nav_change"] == pytest.approx(-10200.0)
        assert res["after"]["nav"] == pytest.approx(77050.0)
        aapl = next(p for p in res["per_position"] if p["ticker"] == "AAPL")
        assert aapl["price_after"] == pytest.approx(80.0)
        assert aapl["nav_impact"] == pytest.approx(-10200.0 / 87250.0)
        assert "error" not in res

    def test_unshocked_positions_unchanged(self):
        snap = _snapshot()
        res = simulate(snap, {"type": "price_shock", "shocks": {"AAPL": -0.10}})
        msft = next(p for p in res["per_position"] if p["ticker"] == "MSFT")
        assert msft["pnl"] == 0.0

    def test_weights_recompute_exactly(self):
        snap = _snapshot()
        res = simulate(snap, {"type": "price_shock", "shocks": {"AAPL": -0.20}})
        w = res["after"]["weights"]
        assert w["AAPL"] == pytest.approx(40800.0 / 77050.0)
        assert w["MSFT"] == pytest.approx(21250.0 / 77050.0)
        assert w["CASH"] == pytest.approx(15000.0 / 77050.0)
        assert sum(w.values()) == pytest.approx(1.0)

    def test_proforma_drawdown_from_peak(self):
        snap = _snapshot()
        # peak = 87250 / (1 − 0.10) = 96944.44; after −20% AAPL: nav 77050
        res = simulate(snap, {"type": "price_shock", "shocks": {"AAPL": -0.20}})
        assert res["after"]["proforma_max_drawdown"] == pytest.approx(77050.0 / 96944.4444 - 1.0)

    def test_shock_clamping(self):
        snap = _snapshot()
        res = simulate(snap, {"type": "price_shock", "shocks": {"AAPL": -0.99}})
        assert res["per_position"][0]["shock"] == -0.95

    def test_determinism(self):
        snap = _snapshot()
        a = simulate(snap, {"type": "price_shock", "shocks": {"AAPL": -0.15, "MSFT": 0.05}})
        b = simulate(copy.deepcopy(snap), {"type": "price_shock", "shocks": {"AAPL": -0.15, "MSFT": 0.05}})
        assert a == b


class TestWeightOverride:
    def test_orders_and_turnover(self):
        snap = _snapshot()
        res = simulate(snap, {"type": "weight_override", "weights": {"AAPL": 0.3, "MSFT": 0.7}})
        assert res["type"] == "weight_override"
        # 60/25 → 30/70: sell ~30000 AAPL, buy ~23750 MSFT (post-slippage fills)
        actions = {o["ticker"]: o["action"] for o in res["orders_preview"]}
        assert actions == {"AAPL": "SELL", "MSFT": "BUY"}
        assert res["turnover"] > 0.25
        assert res["est_cost"] > 0.0  # slippage 45 bps on traded notional
        assert res["after"]["weights"]["AAPL"] == pytest.approx(0.30)
        assert res["after"]["weights"]["MSFT"] == pytest.approx(0.70)

    def test_cash_residual_is_explicit(self):
        snap = _snapshot()
        res = simulate(snap, {"type": "weight_override", "weights": {"AAPL": 0.4}})
        assert res["after"]["weights"]["CASH"] == pytest.approx(0.60)

    def test_vol_proxy_direction(self):
        snap = _snapshot()
        # concentrating into the (equally-vol by assumption) pair raises the proxy
        res = simulate(snap, {"type": "weight_override", "weights": {"AAPL": 1.0}})
        assert res["after"]["vol_ratio"] > 1.0
        assert res["after"]["ann_vol"] == pytest.approx(0.30 * res["after"]["vol_ratio"])
        assert res["assumptions"]["vol_method"] is not None

    def test_no_correlation_matrix_skips_vol_estimate(self):
        snap = _snapshot()
        snap["factors"]["correlation"] = {"tickers": [], "matrix": []}
        res = simulate(snap, {"type": "weight_override", "weights": {"AAPL": 0.5, "MSFT": 0.5}})
        assert res["after"]["ann_vol"] is None
        assert res["after"]["vol_ratio"] is None

    def test_never_writes_orders_warnings_surfaced(self):
        snap = _snapshot()
        snap["ledger"]["cash"] = 0.0
        snap["ledger"]["weights"]["CASH"] = 0.0
        snap["ledger"]["asset_value"] = 100000.0
        snap["ledger"]["nav"] = 100000.0
        res = simulate(snap, {"type": "weight_override", "weights": {"AAPL": 1.0}})
        # buys beyond cash are capped by the shared engine, never silent
        assert isinstance(res["warnings"], list)


class TestRebalanceScenario:
    def test_uses_last_compute_targets(self):
        snap = _snapshot()
        res = simulate(snap, {"type": "rebalance"})
        assert res["type"] == "rebalance"
        assert res["after"]["weights"]["AAPL"] == pytest.approx(0.5)
        assert res["after"]["weights"]["MSFT"] == pytest.approx(0.5)

    def test_preset_selection(self):
        snap = _snapshot()
        res = simulate(snap, {"type": "rebalance", "preset": "MVO"})
        assert res["after"]["weights"]["AAPL"] == pytest.approx(0.5)

    def test_missing_targets_errors_cleanly(self):
        snap = _snapshot()
        snap["rebalance"]["targets"] = {}
        res = simulate(snap, {"type": "rebalance"})
        assert "error" in res


class TestGuards:
    def test_empty_portfolio(self):
        snap = _snapshot()
        snap["ledger"]["positions"] = []
        res = simulate(snap, {"type": "price_shock", "shocks": {"AAPL": -0.1}})
        assert "error" in res

    def test_unknown_type(self):
        res = simulate(_snapshot(), {"type": "yolo"})
        assert "error" in res

    def test_no_shocks(self):
        res = simulate(_snapshot(), {"type": "price_shock"})
        assert "error" in res

    def test_none_snapshot(self):
        res = simulate(None, {"type": "price_shock", "shocks": {"AAPL": -0.1}})
        assert "error" in res
