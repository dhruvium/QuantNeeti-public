"""Tests for the robustness scorecard (PSR/DSR/MinTRL), pre-run linter, trial ledger, and export notice."""
from __future__ import annotations

import json
import zlib

import numpy as np
import pandas as pd
import pytest

import core.utils as _cu
from core.backtester import Backtester
from core.bias_engine import (
    benchmark_buy_hold,
    count_strategy_trials,
    deflated_sharpe,
    lint_strategy_config,
    min_track_record_length,
    probabilistic_sharpe,
    random_entry_baseline,
    robustness_scorecard,
)


def _returns(n, mu, sigma, seed=3):
    rng = np.random.default_rng(seed)
    return (rng.normal(mu, sigma, n)).tolist()


# Sharpe-family math

def test_psr_high_for_clearly_positive_returns():
    assert probabilistic_sharpe(_returns(500, 0.001, 0.01)) > 0.95

def test_psr_low_for_negative_returns():
    assert probabilistic_sharpe(_returns(500, -0.002, 0.01)) < 0.05

def test_psr_needs_enough_observations():
    assert probabilistic_sharpe([0.01] * 3) is None

def test_dsr_decreases_with_trial_count():
    returns = _returns(500, 0.0005, 0.01)
    few = deflated_sharpe(returns, trials=2)
    many = deflated_sharpe(returns, trials=100)
    assert few is not None and many is not None
    assert many < few
    # one trial reduces to plain PSR at zero benchmark
    assert deflated_sharpe(returns, trials=1) == pytest.approx(
        probabilistic_sharpe(returns, 0.0))

def test_min_tract_record_positive_and_shorter_for_stronger_edge():
    weak = min_track_record_length(_returns(2000, 0.0003, 0.01, seed=4))
    strong = min_track_record_length(_returns(2000, 0.002, 0.01, seed=4))
    assert weak is not None and strong is not None
    assert strong < weak
    assert min_track_record_length(_returns(500, -0.001, 0.01)) is None


# scorecard on real engine output

@pytest.fixture(scope="module")
def engine_result():
    cfg = {"rulesets": [{
        "id": "r1", "name": "RSI", "action": "buy",
        "entry_rules": {"op": ">", "left": {"indicator": "RSI", "params": {"period": 14}},
                        "right": {"constant": 45}},
        "exit_rules": [{"id": "x", "name": "Hi", "exit_pct": 100,
                        "rules": {"op": ">", "left": {"indicator": "RSI", "params": {"period": 14}},
                                  "right": {"constant": 60}}}]}],
        "settings": {"benchmark": None, "initial_capital": 10_000,
                     "position_sizing": "fixed_pct", "position_size_value": 25,
                     "commission_bps": 10, "slippage_bps": 5}}
    rng = np.random.default_rng(5)
    closes = 100.0 * np.cumprod(1 + rng.normal(0.0004, 0.015, 300))
    frame = pd.DataFrame({
        "date": [f"2024-{i // 30 + 1:02d}-{i % 30 + 1:02d}" for i in range(300)],
        "open": closes, "high": closes * 1.005, "low": closes * 0.995,
        "close": closes, "volume": [1e6] * 300})
    return Backtester(cfg, frame).run(), cfg["settings"], closes


def test_scorecard_components_present_and_consistent(engine_result):
    result, settings, closes = engine_result
    sc = robustness_scorecard(result, trials=8, settings=settings,
                              price_closes=closes.tolist())
    assert sc["trials"] == 8
    assert 0.0 <= sc["psr"] <= 1.0
    assert sc["deflated_sharpe"] <= sc["psr"]        # deflation only punishes
    assert sc["trade_count"] == len(result.trade_log)
    mc = sc["monte_carlo_reshuffle"]
    assert len(mc["bands"]["50"]) == len(result.trade_log)
    assert mc["bands"]["5"][-1] <= mc["bands"]["95"][-1]
    cost = sc["cost_sensitivity"]
    assert cost["total_pnl"] == pytest.approx(sum(t["pnl"] for t in result.trade_log), abs=0.05)
    assert cost["total_pnl_at_2x_costs"] < cost["total_pnl"]
    rnd = sc["random_entry_baseline"]
    assert rnd["trades"] == len(result.trade_log)
    # deterministic seed → identical baseline on recompute
    again = random_entry_baseline(closes.tolist(), len(result.trade_log),
                                  10_000, settings)
    assert again["total_pnl"] == rnd["total_pnl"]


def test_scorecard_warns_when_buy_and_hold_wins(engine_result):
    result, settings, closes = engine_result
    rising = {f"2024-{i // 30 + 1:02d}-{i % 30 + 1:02d}": 100.0 + i for i in range(300)}
    sc = robustness_scorecard(result, trials=1, settings=settings,
                              benchmark_closes=rising)
    assert sc["benchmark_buy_hold"]["total_return_pct"] > 0
    assert any("buy-and-hold" in v for v in sc["verdicts"])


def test_buy_hold_series_matches_equity_dates_and_carries_costs():
    closes = {"2024-01-01": 100.0, "2024-01-02": 110.0, "2024-01-03": 121.0}
    bh = benchmark_buy_hold(closes, ["2024-01-01", "2024-01-02", "2024-01-03"],
                            1000.0, {"commission_bps": 100, "slippage_bps": 100})
    # +21% price move less the 2% round-trip cost: 1.21 * 0.98 - 1 = 18.58%
    assert bh["total_return_pct"] == pytest.approx(18.58)
    assert bh["series"][0] == pytest.approx(980.0)
    assert bh["series"][-1] == pytest.approx(1210.0 * 0.98)


# pre-run linter

def _ast_with_entry(entry):
    return {"rulesets": [{"id": "r1", "name": "R", "action": "buy",
                          "entry_rules": entry, "exit_rules": []}]}


def test_linter_flags_zero_costs():
    ast = _ast_with_entry({"op": ">", "left": {"field": "close"}, "right": {"constant": 1}})
    warns = lint_strategy_config(ast, {"commission_bps": 0, "slippage_bps": 0})
    assert any("Zero commission" in w for w in warns)
    assert any("Zero slippage" in w for w in warns)


def test_linter_flags_lookahead_indicator_in_entry_rules():
    ast = _ast_with_entry({"op": ">", "left": {"indicator": "ZIGZAG", "params": {"period": 20}},
                           "right": {"constant": 0}})
    warns = lint_strategy_config(ast, {"commission_bps": 10, "slippage_bps": 5})
    assert any("ZIGZAG" in w and "lookahead-prone" in w for w in warns)
    # the same indicator OUTSIDE entry rules is a disclosure, not a lint error
    ast_exit = {"rulesets": [{"id": "r1", "name": "R", "action": "buy",
                              "entry_rules": {"op": ">", "left": {"field": "close"},
                                              "right": {"constant": 1}},
                              "exit_rules": [{"id": "x", "name": "E", "exit_pct": 100,
                                              "rules": {"op": "<", "left": {"indicator": "ZIGZAG"},
                                                        "right": {"constant": 0}}}]}]}
    assert not lint_strategy_config(ast_exit, {"commission_bps": 10, "slippage_bps": 5})


def test_linter_flags_insufficient_warmup_and_single_symbol():
    ast = _ast_with_entry({"op": ">", "left": {"indicator": "SMA", "params": {"period": 50}},
                           "right": {"constant": 1}})
    warns = lint_strategy_config(ast, {"commission_bps": 10, "slippage_bps": 5},
                                 bars=100, tickers=1)
    assert any("warm-up" in w for w in warns)
    assert any("Single-symbol" in w for w in warns)
    # enough bars and multiple symbols → clean
    assert not lint_strategy_config(ast, {"commission_bps": 10, "slippage_bps": 5},
                                    bars=300, tickers=3)


# trial ledger

def test_trial_ledger_counts_completed_runs_and_never_resets(monkeypatch, tmp_path):
    monkeypatch.setattr(_cu, "DATABASE_PATH", str(tmp_path / "ledger.sqlite3"))
    from api.backtests import init_backtest_tables

    conn = _cu.db_connection()
    init_backtest_tables(conn)
    for status in ("completed", "completed", "failed", "running"):
        conn.execute(
            "INSERT INTO backtest_runs (strategy_id, user_id, status, tickers, "
            "start_date, end_date, timeframe, created_at) "
            "VALUES (7, 1, ?, '[]', '2020-01-01', '2021-01-01', '1d', '2026-01-01')",
            (status,))
    conn.commit()
    assert count_strategy_trials(7, conn) == 3   # 2 completed + this run
    assert count_strategy_trials(999, conn) == 1
    conn.close()


# Tier A: next-bar-open execution

def test_fills_happen_at_next_bar_open_not_signal_close():
    df = pd.DataFrame({
        "date": ["2024-01-01", "2024-01-02", "2024-01-03"],
        "open": [10.0, 11.0, 12.0],
        "high": [12.0, 13.0, 14.0],
        "low": [9.0, 10.0, 11.0],
        "close": [11.0, 12.0, 13.0],
        "volume": [1e6] * 3})
    cfg = {"rulesets": [{"id": "r1", "name": "R", "action": "buy",
                         "entry_rules": {"op": ">", "left": {"field": "close"},
                                         "right": {"constant": 0}},
                         "exit_rules": []}],
           "settings": {"benchmark": None, "initial_capital": 10_000,
                        "position_sizing": "fixed_pct", "position_size_value": 10,
                        "commission_bps": 0, "slippage_bps": 0,
                        "max_allocation_pct": 100}}
    result = Backtester(cfg, df).run()
    t = result.trade_log[0]
    assert t["entry_date"] == "2024-01-02"          # fill on the NEXT bar
    assert t["entry_price"] == pytest.approx(11.0)  # at its OPEN, not 11→12 close
    assert t["exit_reason"] == "end_of_data"
    assert t["exit_price"] == pytest.approx(13.0)


# regulatory watermark on exports

from app import app  # noqa: E402


@pytest.fixture()
def client():
    app.config["TESTING"] = True
    with app.test_client() as c:
        yield c


def _seed_export_run(monkeypatch, tmp_path):
    monkeypatch.setattr(_cu, "DATABASE_PATH", str(tmp_path / "export.sqlite3"))
    from api.backtests import init_backtest_tables

    def compress(obj):
        return zlib.compress(json.dumps(obj).encode())

    conn = _cu.db_connection()
    init_backtest_tables(conn)
    # the request path authenticates against users — create it in the tmp DB
    from quantlab.database.schema import init_db
    init_db()
    conn.execute(
        "INSERT OR IGNORE INTO users (id, email, password_hash, role, status, created_at) "
        "VALUES (1, 'export@example.com', 'x', 'user', 'active', '2026-01-01')")
    metrics = {"config_fingerprint": "abc123", "total_return_pct": 5.0,
               "robustness": {"trials": 4, "verdicts": []}}
    trades = [{"ticker": "T", "entry_date": "2024-01-02", "exit_date": "2024-01-03",
               "pnl": 1.0}]
    cur = conn.execute(
        "INSERT INTO backtest_runs (strategy_id, user_id, status, tickers, start_date, "
        "end_date, timeframe, metrics, equity_curve, trade_log, warnings, created_at) "
        "VALUES (1, 1, 'completed', '[]', '2020-01-01', '2021-01-01', '1d', ?, ?, ?, ?, '2026-01-01')",
        (compress(metrics), compress([]), compress(trades), compress([])))
    run_id = cur.lastrowid
    conn.commit()
    conn.close()
    return run_id


def test_export_json_carries_watermark(client, monkeypatch, tmp_path):
    run_id = _seed_export_run(monkeypatch, tmp_path)
    with client.session_transaction() as sess:
        sess["user_id"] = 1
    body = client.get(f"/api/backtests/results/{run_id}/export?format=json")
    assert body.status_code == 200
    data = json.loads(body.get_data())
    wm = data["_watermark"]
    assert wm["notice"] == "SIMULATED — CREATED WITH HINDSIGHT"
    assert wm["config_fingerprint"] == "abc123"
    assert wm["trials"] == 4


def test_export_csv_stamps_every_row(client, monkeypatch, tmp_path):
    run_id = _seed_export_run(monkeypatch, tmp_path)
    with client.session_transaction() as sess:
        sess["user_id"] = 1
    body = client.get(f"/api/backtests/results/{run_id}/export?format=csv")
    text = body.get_data(as_text=True)
    assert "config_fingerprint" in text and "disclaimer" in text
    assert "SIMULATED — CREATED WITH HINDSIGHT" in text
    assert "abc123" in text
