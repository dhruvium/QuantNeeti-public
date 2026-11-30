"""Deterministic portfolio health engine tests.

Every rule must fire on a snapshot engineered for it and stay silent on a
healthy one. The score must stay in bounds, the breakdown must reflect the
deductions, and the snapshot hash must be stable across re-computes but
change when portfolio data changes.
"""
from __future__ import annotations

import copy

import pytest

from core.portfolio_health import (
    evaluate_health,
    hhi,
    snapshot_hash,
)


def _healthy_snapshot() -> dict:
    """A diversified, boring book that should score high and fire little.

    Dates are relative to today — a hardcoded past date rots the moment it
    crosses the staleness threshold (which is exactly how this test first
    failed, 8 days after it was written)."""
    import datetime as dt

    yesterday = (dt.date.today() - dt.timedelta(days=1)).isoformat()
    weights = {"AAPL": 0.20, "MSFT": 0.20, "JNJ": 0.15, "XOM": 0.15, "NVDA": 0.15, "CASH": 0.15}
    return {
        "config": {"execution_slippage": 45.0},
        "computed_at": f"{yesterday}T00:00:00",
        "prices_as_of": yesterday,
        "warnings": [],
        "ledger": {
            "starting_capital": 100000.0,
            "cash": 15000.0,
            "asset_value": 85000.0,
            "nav": 100000.0,
            "transaction_count": 12,
            "positions": [
                {"ticker": t, "quantity": w * 1000, "price": 100.0, "market_value": w * 100000.0,
                 "weight": w, "avg_cost": 90.0, "unrealized_pnl": 100.0, "unrealized_pct": 0.1,
                 "price_as_of": yesterday}
                for t, w in weights.items() if t != "CASH"
            ],
            "weights": weights,
            "transactions": [],
        },
        "performance": {
            "metrics": {
                "total_return": 0.12, "ann_return": 0.10, "ann_vol": 0.18,
                "sharpe": 0.9, "sortino": 1.2, "calmar": 0.8, "max_drawdown": -0.08,
                "ending_nav": 112000.0, "starting_nav": 100000.0,
                "period_years": 1.2, "ann_return_extrapolated": False,
                "excess_return": 0.03, "benchmark_ticker": "SPY",
            },
            "nav": [], "drawdown": [], "returns": [],
            "benchmark": {"ticker": "SPY", "points": [], "total_return": 0.09},
        },
        "factors": {
            "alpha": 0.0001, "alpha_ann": 0.02, "alpha_t": 1.1, "alpha_p": 0.27,
            "r_squared": 0.72, "loadings": {"Mkt (SPY)": 0.9},
            "t_stats": {"Mkt (SPY)": 4.0}, "p_values": {"Mkt (SPY)": 0.0001},
            "residuals_vol": 0.1, "n_obs": 250, "significant": ["Mkt (SPY)"],
            "correlation": {"tickers": ["AAPL", "MSFT"], "matrix": [[1.0, 0.4], [0.4, 1.0]]},
        },
        "risk": {"monte_carlo": {"var": 5000.0, "cvar": 7000.0, "var_pct": 0.05,
                                 "cvar_pct": 0.07, "horizon": 10, "confidence": 0.95},
                 "stress": []},
        "attribution": {"brinson": {}, "drift": {"weight_tv_distance": 0.01},
                        "meta": {"benchmark": "SPY"}},
        "rebalance": {"preset": "MVO", "target_weights": {"AAPL": 0.2, "MSFT": 0.2, "JNJ": 0.15,
                                                          "XOM": 0.15, "NVDA": 0.15},
                      "targets": {}, "gaps": [], "current_weights": {}},
    }


def _rule_ids(result: dict) -> set[str]:
    return {r["id"] for r in result["rules"]}


class TestHealthyBook:
    def test_healthy_book_scores_high_and_fires_little(self):
        result = evaluate_health(_healthy_snapshot())
        assert result["status"] == "ok"
        assert result["score"] >= 85
        assert result["counts"]["critical"] == 0
        # nothing at all should fire on this engineered book
        assert result["rules"] == []

    def test_score_bounds_and_structure(self):
        result = evaluate_health(_healthy_snapshot())
        assert 0 <= result["score"] <= 100
        assert result["score_version"] == 1
        assert set(result["sub_scores"]) == {"concentration", "risk", "performance",
                                             "discipline", "data_quality"}
        assert len(result["snapshot_hash"]) == 64

    def test_empty_ledger_has_null_score(self):
        snap = _healthy_snapshot()
        snap["ledger"]["transaction_count"] = 0
        snap["ledger"]["positions"] = []
        snap["ledger"]["weights"] = {"CASH": 1.0}
        result = evaluate_health(snap)
        assert result["status"] == "empty"
        assert result["score"] is None
        assert result["rules"] == []


class TestConcentrationRules:
    def test_single_position_critical(self):
        snap = _healthy_snapshot()
        snap["ledger"]["weights"] = {"AAPL": 0.89, "MSFT": 0.06, "CASH": 0.05}
        snap["ledger"]["positions"] = snap["ledger"]["positions"][:2]
        result = evaluate_health(snap)
        assert "single_position_concentration" in _rule_ids(result)
        rule = next(r for r in result["rules"] if r["id"] == "single_position_concentration")
        assert rule["severity"] == "critical"
        assert rule["tickers"] == ["AAPL"]
        # summary quantifies the 10% move impact (weight 0.89 → ~8.9%)
        assert "8.9%" in rule["summary"]

    def test_hhi_fires_on_concentrated_book(self):
        snap = _healthy_snapshot()
        snap["ledger"]["weights"] = {"AAPL": 0.85, "MSFT": 0.10, "CASH": 0.05}
        assert hhi({"AAPL": 0.85, "MSFT": 0.10, "CASH": 0.05}) > 0.65
        result = evaluate_health(snap)
        assert "hhi_concentration" in _rule_ids(result)

    def test_hhi_ignores_cash_and_renormalizes(self):
        # 50/50 book is HHI 0.5 regardless of the cash slice
        assert hhi({"AAPL": 0.45, "MSFT": 0.45, "CASH": 0.10}) == pytest.approx(0.5)

    def test_few_positions_info(self):
        snap = _healthy_snapshot()
        snap["ledger"]["weights"] = {"AAPL": 0.5, "MSFT": 0.45, "CASH": 0.05}
        snap["ledger"]["positions"] = snap["ledger"]["positions"][:2]
        result = evaluate_health(snap)
        rule = next(r for r in result["rules"] if r["id"] == "few_positions")
        assert rule["severity"] == "info"

    def test_sector_rule_fail_open_without_lookup(self):
        snap = _healthy_snapshot()
        result = evaluate_health(snap, sector_lookup=None)
        assert "sector_concentration" not in _rule_ids(result)

    def test_sector_rule_fires_with_lookup(self):
        snap = _healthy_snapshot()
        snap["ledger"]["weights"] = {"AAPL": 0.35, "MSFT": 0.30, "JNJ": 0.30, "CASH": 0.05}
        lookup = {"AAPL": "Technology", "MSFT": "Technology", "JNJ": "Healthcare"}.get
        result = evaluate_health(snap, sector_lookup=lookup)
        rule = next((r for r in result["rules"] if r["id"] == "sector_concentration"), None)
        assert rule is not None
        assert rule["data"]["sector"] == "Technology"

    def test_sector_rule_skips_when_coverage_low(self):
        snap = _healthy_snapshot()
        # lookup only covers 1 of 5 tickers → below the 50% coverage gate
        result = evaluate_health(snap, sector_lookup={"AAPL": "Technology"}.get)
        assert "sector_concentration" not in _rule_ids(result)


class TestRiskRules:
    def test_high_volatility(self):
        snap = _healthy_snapshot()
        snap["performance"]["metrics"]["ann_vol"] = 0.92
        result = evaluate_health(snap)
        assert "high_volatility" in _rule_ids(result)

    def test_deep_drawdown(self):
        snap = _healthy_snapshot()
        snap["performance"]["metrics"]["max_drawdown"] = -0.45
        result = evaluate_health(snap)
        assert "deep_drawdown" in _rule_ids(result)

    def test_var_exposure(self):
        snap = _healthy_snapshot()
        snap["risk"]["monte_carlo"]["var_pct"] = 0.25
        result = evaluate_health(snap)
        assert "var_exposure" in _rule_ids(result)

    def test_correlation_cluster(self):
        snap = _healthy_snapshot()
        snap["factors"]["correlation"] = {"tickers": ["AAPL", "MSFT"],
                                          "matrix": [[1.0, 0.93], [0.93, 1.0]]}
        result = evaluate_health(snap)
        rule = next((r for r in result["rules"] if r["id"] == "correlation_cluster"), None)
        assert rule is not None
        assert set(rule["tickers"]) == {"AAPL", "MSFT"}


class TestPerformanceRules:
    def test_benchmark_underperformance(self):
        snap = _healthy_snapshot()
        snap["performance"]["metrics"]["excess_return"] = -0.12
        result = evaluate_health(snap)
        assert "benchmark_underperformance" in _rule_ids(result)

    def test_negative_sharpe(self):
        snap = _healthy_snapshot()
        snap["performance"]["metrics"]["sharpe"] = -0.4
        result = evaluate_health(snap)
        assert "negative_sharpe" in _rule_ids(result)

    def test_short_history_flag(self):
        snap = _healthy_snapshot()
        snap["performance"]["metrics"]["ann_return_extrapolated"] = True
        snap["performance"]["metrics"]["period_years"] = 0.4
        result = evaluate_health(snap)
        rule = next(r for r in result["rules"] if r["id"] == "short_history")
        assert rule["severity"] == "info"

    def test_idle_cash(self):
        snap = _healthy_snapshot()
        snap["ledger"]["weights"]["CASH"] = 0.40
        result = evaluate_health(snap)
        assert "idle_cash" in _rule_ids(result)


class TestDisciplineRules:
    def test_negative_cash_critical(self):
        snap = _healthy_snapshot()
        snap["ledger"]["cash"] = -6.61
        snap["ledger"]["weights"]["CASH"] = -0.0001
        result = evaluate_health(snap)
        rule = next(r for r in result["rules"] if r["id"] == "negative_cash")
        assert rule["severity"] == "critical"
        # the snapshot warning relay must NOT duplicate the negative-cash rule
        snap["warnings"] = ["Cash balance is negative — a BUY overdrawed the ledger; "
                            "metrics treat it as leverage."]
        result2 = evaluate_health(snap)
        ids = _rule_ids(result2)
        assert "negative_cash" in ids
        assert sum(1 for r in result2["rules"] if "negative" in r["title"].lower()) == 1

    def test_target_drift(self):
        snap = _healthy_snapshot()
        snap["attribution"]["drift"]["weight_tv_distance"] = 0.18
        result = evaluate_health(snap)
        rule = next(r for r in result["rules"] if r["id"] == "target_drift")
        assert rule["severity"] == "critical"

    def test_rebalance_turnover(self):
        snap = _healthy_snapshot()
        # current 20/20/15/15/15 vs target heavily concentrated → big orders
        snap["rebalance"]["target_weights"] = {"AAPL": 0.8, "MSFT": 0.1, "JNJ": 0.05,
                                               "XOM": 0.03, "NVDA": 0.02}
        snap["ledger"]["cash"] = 1000.0
        snap["ledger"]["weights"]["CASH"] = 0.01
        result = evaluate_health(snap)
        rule = next((r for r in result["rules"] if r["id"] == "rebalance_turnover"), None)
        assert rule is not None
        assert float(rule["data"]["turnover"]) > 0.20


class TestDataQualityRules:
    def test_stale_prices(self):
        snap = _healthy_snapshot()
        snap["prices_as_of"] = "2026-08-01"
        result = evaluate_health(snap)
        assert "stale_prices" in _rule_ids(result)

    def test_weak_factor_fit(self):
        snap = _healthy_snapshot()
        snap["factors"]["r_squared"] = 0.09
        result = evaluate_health(snap)
        assert "weak_factor_fit" in _rule_ids(result)

    def test_insufficient_factor_observations(self):
        snap = _healthy_snapshot()
        snap["factors"]["n_obs"] = 30
        result = evaluate_health(snap)
        assert "weak_factor_fit" in _rule_ids(result)


class TestScoring:
    def test_critical_rule_dents_concentration_subscore(self):
        healthy = evaluate_health(_healthy_snapshot())
        snap = _healthy_snapshot()
        snap["ledger"]["weights"] = {"AAPL": 0.95}
        snap["ledger"]["positions"] = snap["ledger"]["positions"][:1]
        concentrated = evaluate_health(snap)
        assert concentrated["sub_scores"]["concentration"] < healthy["sub_scores"]["concentration"]
        assert concentrated["score"] < healthy["score"]

    def test_rules_sorted_by_severity(self):
        snap = _healthy_snapshot()
        snap["ledger"]["weights"] = {"AAPL": 0.89, "CASH": 0.11}
        snap["ledger"]["positions"] = snap["ledger"]["positions"][:1]
        snap["factors"]["r_squared"] = 0.09
        snap["performance"]["metrics"]["ann_vol"] = 0.95
        result = evaluate_health(snap)
        order = [{"critical": 0, "warn": 1, "info": 2}[r["severity"]] for r in result["rules"]]
        assert order == sorted(order)


class TestSnapshotHash:
    def test_stable_across_identical_snapshots(self):
        assert snapshot_hash(_healthy_snapshot()) == snapshot_hash(_healthy_snapshot())

    def test_ignores_computed_at(self):
        a = _healthy_snapshot()
        b = copy.deepcopy(a)
        b["computed_at"] = "2026-09-07T23:59:59"
        assert snapshot_hash(a) == snapshot_hash(b)

    def test_changes_when_positions_change(self):
        a = _healthy_snapshot()
        b = copy.deepcopy(a)
        b["ledger"]["positions"][0]["quantity"] = 99.0
        assert snapshot_hash(a) != snapshot_hash(b)

    def test_changes_when_weights_change(self):
        a = _healthy_snapshot()
        b = copy.deepcopy(a)
        b["ledger"]["weights"]["AAPL"] = 0.21
        b["ledger"]["weights"]["MSFT"] = 0.19
        assert snapshot_hash(a) != snapshot_hash(b)
