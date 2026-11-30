"""Vectorized signal evaluator and Backtester equivalence tests."""
from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from core.backtester import Backtester
from core.rule_engine import RuleEngine
from core.vector_executor import VectorSignalEvaluator


def ohlcv(n: int = 120, seed: int = 11) -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    steps = rng.normal(0.0005, 0.015, size=n)
    close = 100.0 * np.cumprod(1.0 + steps)
    open_ = np.roll(close, 1)
    open_[0] = 100.0
    spread = np.abs(rng.normal(0.0, 0.008, size=n))
    idx = pd.date_range("2023-01-02", periods=n, freq="B")
    return pd.DataFrame({
        "date": idx.strftime("%Y-%m-%d"),
        "open": open_,
        "high": np.maximum(open_, close) * (1 + spread),
        "low": np.minimum(open_, close) * (1 - spread),
        "close": close,
        "volume": rng.integers(50_000, 500_000, size=n).astype(float),
    })


@pytest.fixture()
def frame() -> pd.DataFrame:
    return ohlcv()


def assert_mirror(ast: dict, df: pd.DataFrame) -> None:
    """Event engine per-bar booleans == vectorized array, element for element."""
    engine = RuleEngine()
    engine.prepare(ast, df)
    expected = [bool(engine.evaluate(ast, df, i)) for i in range(len(df))]
    actual = VectorSignalEvaluator().evaluate(ast, df).tolist()
    mismatches = [i for i in range(len(df)) if expected[i] != actual[i]]
    assert not mismatches, f"{ast['op'] if 'op' in ast else 'leaf'}: bars {mismatches[:5]}"


# layer 1: operator-level semantic mirror

@pytest.mark.parametrize("op", [">", "<", ">=", "<=", "==", "!="])
def test_comparison_mirror(frame, op):
    ast = {"op": op,
           "left": {"indicator": "RSI", "params": {"period": 14}},
           "right": {"field": "close", "offset": 20}}
    assert_mirror(ast, frame)


def test_crossover_and_crossunder_mirror(frame):
    assert_mirror({"op": "CROSSOVER",
                   "left": {"indicator": "MACD", "output": "macd"},
                   "right": {"indicator": "MACD", "output": "signal"}}, frame)
    assert_mirror({"op": "CROSSUNDER",
                   "left": {"indicator": "SMA", "params": {"period": 10}},
                   "right": {"indicator": "SMA", "params": {"period": 50}}}, frame)


def test_between_mirror(frame):
    assert_mirror({"op": "BETWEEN", "value": {"indicator": "RSI"},
                   "lower": {"constant": 35}, "upper": {"field": "open", "offset": 5}}, frame)


def test_logical_mirror(frame):
    rsi_low = {"op": "<", "left": {"indicator": "RSI"}, "right": {"constant": 45}}
    above_sma = {"op": ">", "left": {"field": "close"},
                 "right": {"indicator": "SMA", "params": {"period": 50}}}
    assert_mirror({"op": "AND", "conditions": [rsi_low, above_sma]}, frame)
    assert_mirror({"op": "OR", "conditions": [rsi_low, above_sma]}, frame)
    assert_mirror({"op": "NOT", "condition": above_sma}, frame)
    assert_mirror({"op": "NOT", "condition": {"op": "OR", "conditions": [rsi_low, above_sma]}}, frame)


def test_barssince_mirror_including_never_true_sentinel(frame):
    cross = {"op": "CROSSOVER",
             "left": {"indicator": "SMA", "params": {"period": 10}},
             "right": {"indicator": "SMA", "params": {"period": 50}}}
    ast = {"op": "<", "left": {"op": "BARSSINCE", "condition": cross},
           "right": {"constant": 5}}
    assert_mirror(ast, frame)
    # never-true condition → sentinel len(df) → comparison against a larger
    # constant is True everywhere, against a smaller one False everywhere
    never = {"op": ">", "left": {"field": "high"}, "right": {"constant": 1e9}}
    assert_mirror({"op": "<", "left": {"op": "BARSSINCE", "condition": never},
                   "right": {"constant": 10_000}}, frame)
    assert_mirror({"op": ">", "left": {"op": "BARSSINCE", "condition": never},
                   "right": {"constant": 10_000}}, frame)


def test_indicator_warmup_nan_mirror(frame):
    # SMA(50) is NaN during warm-up: both engines must report False there
    assert_mirror({"op": ">", "left": {"indicator": "SMA", "params": {"period": 50}},
                   "right": {"constant": 0}}, frame)


def test_offset_reaches_before_bar_zero_is_false(frame):
    assert_mirror({"op": ">", "left": {"field": "close", "offset": 500},
                   "right": {"constant": -1e9}}, frame)


# layer 2: full backtest executor equivalence

def _multi_ticker_data(seeds=(11, 23)):
    frames = []
    for i, seed in enumerate(seeds):
        df = ohlcv(150, seed)
        df["ticker"] = f"T{i}"
        frames.append(df)
    return pd.concat(frames, ignore_index=True)


_RSI_DIP = {
    "id": "rs1", "name": "RSI dip", "action": "buy",
    "entry_rules": {"op": "AND", "conditions": [
        {"op": "<", "left": {"indicator": "RSI", "params": {"period": 14}},
         "right": {"constant": 45}},
        {"op": ">", "left": {"field": "close"},
         "right": {"indicator": "SMA", "params": {"period": 50}}},
    ]},
    "exit_rules": [
        {"id": "x1", "name": "Recover", "exit_pct": 100,
         "rules": {"op": ">", "left": {"indicator": "RSI"}, "right": {"constant": 60}}},
        {"id": "x2", "name": "Half", "exit_pct": 50,
         "rules": {"op": "BETWEEN", "value": {"indicator": "RSI"},
                   "lower": {"constant": 45}, "upper": {"constant": 55}}},
    ],
    "risk_guards": [{"type": "loss_cooldown", "consecutive_losses": 3, "cooldown_bars": 5}],
}

_MACD_SHORT = {
    "id": "rs2", "name": "MACD fade", "action": "sell",
    "entry_rules": {"op": "OR", "conditions": [
        {"op": "CROSSUNDER",
         "left": {"indicator": "MACD", "output": "macd"},
         "right": {"indicator": "MACD", "output": "signal"}},
        {"op": "<", "left": {"field": "close"}, "right": {"field": "close", "offset": 10}},
    ]},
    "exit_rules": [{"id": "y1", "name": "Cover", "exit_pct": 100,
                    "rules": {"op": "CROSSOVER",
                              "left": {"indicator": "MACD", "output": "macd"},
                              "right": {"indicator": "MACD", "output": "signal"}}}],
}

_BARSINCE_TREND = {
    "id": "rs3", "name": "Recent breakout", "action": "buy",
    "entry_rules": {"op": "<",
                    "left": {"op": "BARSSINCE", "condition": {
                        "op": ">", "left": {"field": "close"},
                        "right": {"indicator": "SMA", "params": {"period": 20}}}},
                    "right": {"constant": 4}},
    "exit_rules": [],
    "universe_filter": {"operand": {"indicator": "ROC", "params": {"period": 12}},
                        "top_n": 1},
}


@pytest.mark.parametrize("rulesets,label", [
    ([_RSI_DIP], "rsi dip with partial exits + loss cooldown"),
    ([_MACD_SHORT], "short macd fade"),
    ([_BARSINCE_TREND], "barssince breakout with top-1 universe filter"),
    ([_RSI_DIP, _MACD_SHORT, _BARSINCE_TREND], "all rulesets together"),
])
def test_executors_produce_identical_results(rulesets, label):
    data = _multi_ticker_data()
    config = {"rulesets": rulesets, "settings": {
        "benchmark": None, "max_concurrent_positions": 6,
        "position_sizing": "fixed_pct", "position_size_value": 15,
    }}
    truth = Backtester(config, data).run()                       # verified truth
    fast = Backtester(config, data).run(executor="vectorized")   # fast preview

    assert fast.trade_log == truth.trade_log, label
    assert fast.equity_curve == truth.equity_curve, label
    assert fast.warnings == truth.warnings, label
    m_fast, m_truth = dict(fast.metrics), dict(truth.metrics)
    assert m_fast.pop("executor") == "vectorized"
    assert m_truth.pop("executor") == "event_driven"
    m_fast.pop("execution_time_ms"), m_truth.pop("execution_time_ms")
    assert m_fast == m_truth, label


def test_executors_agree_across_seeds():
    for seed in (3, 7, 42):
        data = _multi_ticker_data((seed, seed + 100))
        config = {"rulesets": [_RSI_DIP, _BARSINCE_TREND],
                  "settings": {"benchmark": None, "max_concurrent_positions": 4}}
        truth = Backtester(config, data).run()
        fast = Backtester(config, data).run(executor="vectorized")
        assert fast.trade_log == truth.trade_log, f"seed {seed}"


def test_unknown_executor_rejected():
    config = {"rulesets": [_RSI_DIP], "settings": {"benchmark": None}}
    with pytest.raises(ValueError):
        Backtester(config, ohlcv(30)).run(executor="quantum")
