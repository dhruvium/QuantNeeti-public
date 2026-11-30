"""Backtester math tests covering long/short accounting, partial exits, Kelly sizing, and benchmark metrics."""
from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from core.backtester import (
    KELLY_MIN_TRADES,
    KELLY_PRIOR_FRACTION,
    Backtester,
    Trade,
)

ALWAYS_ENTER = {"op": ">", "left": {"field": "close"}, "right": {"constant": 0}}


def ohlcv(closes, dates=None, *, high_pad=0.0, low_pad=0.0) -> pd.DataFrame:
    closes = np.asarray(closes, dtype=float)
    n = len(closes)
    if dates is None:
        dates = [f"2024-01-{i + 1:02d}" for i in range(n)]
    return pd.DataFrame({
        "date": list(dates),
        "open": closes,
        "high": closes * (1 + high_pad),
        "low": closes * (1 - low_pad),
        "close": closes,
        "volume": [1_000_000.0] * n,
    })


def make_config(**settings) -> dict:
    base = {"benchmark": None}  # keep unit tests free of benchmark warnings
    base.update(settings)
    return {
        "rulesets": [{
            "id": "r1", "name": "Always", "action": "buy",
            "entry_rules": ALWAYS_ENTER, "exit_rules": [],
        }],
        "settings": base,
    }


def trade(pnl: float) -> Trade:
    return Trade(ticker="X", entry_date="", exit_date="", entry_price=1.0,
                 exit_price=1.0, shares=1.0, side="long", pnl=pnl, pnl_pct=0.0,
                 duration_days=1, exit_reason="", entry_bar=0, exit_bar=1)


# long accounting

def test_long_round_trip_zero_costs():
    cfg = make_config(initial_capital=1000, position_sizing="fixed_pct",
                      position_size_value=100, max_allocation_pct=100,
                      commission_bps=0, slippage_bps=0)
    result = Backtester(cfg, ohlcv([10, 10, 10, 10, 10])).run()
    assert len(result.trade_log) == 1
    t = result.trade_log[0]
    # alloc = min(1000, 1000, 990 cash-buffer) -> 99 shares @ 10
    assert t["shares"] == 99 and t["entry_price"] == 10.0
    assert t["pnl"] == pytest.approx(0.0)
    assert result.metrics["final_equity"] == pytest.approx(1000.0)


def test_long_commissions_charged_exactly_once_per_side():
    cfg = make_config(initial_capital=1000, position_sizing="fixed_pct",
                      position_size_value=100, max_allocation_pct=100,
                      commission_bps=100, slippage_bps=0)
    result = Backtester(cfg, ohlcv([10, 10, 10])).run()
    t = result.trade_log[0]
    # entry commission 9.9 (cost 999.9), exit commission 9.9 on flat price
    assert t["pnl"] == pytest.approx(-19.8)
    # last equity point still marks the position at close: cash 0.1 + 99*10
    assert result.equity_curve[-1]["equity"] == pytest.approx(990.1)


def test_long_slippage_direction():
    cfg = make_config(initial_capital=1000, position_sizing="fixed_pct",
                      position_size_value=100, max_allocation_pct=100,
                      commission_bps=0, slippage_bps=100)
    result = Backtester(cfg, ohlcv([10, 10, 10])).run()
    t = result.trade_log[0]
    assert t["entry_price"] == pytest.approx(10.10)   # buy slippage up
    assert t["exit_price"] == pytest.approx(9.90)     # sell slippage down
    # 98 shares (floor(990/10.10)); pnl = 98 * (9.9 - 10.1)
    assert t["shares"] == 98
    assert t["pnl"] == pytest.approx(98 * (9.90 - 10.10))


# short accounting (margin-only cost basis)

def test_short_round_trip_charges_both_commissions_exactly():
    """Flat price: a short round trip must lose EXACTLY entry+exit
    commission. The old code added the entry commission to the reserved
    margin and refunded it at exit (a free short entry)."""
    cfg = make_config(initial_capital=1000, position_sizing="fixed_pct",
                      position_size_value=100, max_allocation_pct=100,
                      commission_bps=100, slippage_bps=0)
    cfg["rulesets"][0]["action"] = "sell"
    result = Backtester(cfg, ohlcv([10, 10, 10])).run()
    t = result.trade_log[0]
    assert t["side"] == "short"
    assert t["pnl"] == pytest.approx(-9.9)   # exit commission only...
    # ...while the entry commission was expensed immediately: equity after
    # the FILL bar (signal bar 0, fill bar 1) = cash 0.1 + margin 990.
    # Total realized loss across the round trip = 9.9 + 9.9 = 19.8.
    assert result.equity_curve[1]["equity"] == pytest.approx(990.1)


def test_short_price_pnl_zero_costs():
    cfg = make_config(initial_capital=1000, position_sizing="fixed_pct",
                      position_size_value=100, max_allocation_pct=100,
                      commission_bps=0, slippage_bps=0)
    cfg["rulesets"][0]["action"] = "sell"
    result = Backtester(cfg, ohlcv([10, 10, 8])).run()
    t = result.trade_log[0]
    assert t["pnl"] == pytest.approx(99 * (10 - 8))    # 198 on 99 shares
    assert t["pnl_pct"] == pytest.approx((10 / 8 - 1) * 100)  # 25%


# partial exits

def test_partial_exit_closes_half_and_keeps_rest():
    cfg = make_config(initial_capital=1000, position_sizing="fixed_pct",
                      position_size_value=100, max_allocation_pct=100,
                      commission_bps=0, slippage_bps=0)
    cfg["rulesets"][0]["exit_rules"] = [{
        "id": "x1", "name": "Half", "exit_pct": 50,
        "rules": {"op": ">", "left": {"field": "close"}, "right": {"constant": 11}},
    }]
    # 4 bars: signal on bar 2 fills at bar 3's open (next-bar execution)
    result = Backtester(cfg, ohlcv([10, 10, 12, 12])).run()
    assert len(result.trade_log) == 2
    first, second = result.trade_log
    assert first["exit_reason"] == "Half (50%)"
    assert first["shares"] == 49                            # floor(99 * 50%)
    assert first["pnl"] == pytest.approx(49 * (12 - 10))
    assert second["exit_reason"] == "end_of_data"
    assert second["shares"] == 50                           # the remaining half
    assert second["pnl"] == pytest.approx(50 * (12 - 10))
    assert result.metrics["total_pnl"] == pytest.approx(198.0)


# multi-ticker portfolios

def _two_ticker_frame():
    aaa = ohlcv([10, 10, 10], dates=["2024-01-01", "2024-01-02", "2024-01-03"])
    bbb = ohlcv([20, 20, 20], dates=["2024-01-01", "2024-01-02", "2024-01-03"])
    aaa["ticker"] = "AAA"
    bbb["ticker"] = "BBB"
    return pd.concat([aaa, bbb], ignore_index=True)


def test_multi_ticker_opens_both_symbols_one_per_bar():
    cfg = make_config(initial_capital=10_000, position_sizing="fixed_pct",
                      position_size_value=50, max_allocation_pct=100,
                      max_concurrent_positions=5,
                      commission_bps=0, slippage_bps=0)
    result = Backtester(cfg, _two_ticker_frame()).run()
    assert {t["ticker"] for t in result.trade_log} == {"AAA", "BBB"}
    by_ticker = {t["ticker"]: t for t in result.trade_log}
    # Signal bar 0 fills at bar 1's open: AAA (alphabetical priority)
    # takes 50% of equity at 10 → 500 shares
    assert by_ticker["AAA"]["shares"] == 500
    assert by_ticker["AAA"]["entry_date"] == "2024-01-02"
    # BBB signals bar 0/1, fills bar 2 — alloc capped by the 1% cash buffer
    assert by_ticker["BBB"]["shares"] == 247
    assert by_ticker["BBB"]["entry_date"] == "2024-01-03"
    # one fill per timeline bar — never two on the same date
    entry_dates = sorted(t["entry_date"] for t in result.trade_log)
    assert entry_dates == ["2024-01-02", "2024-01-03"]
    # portfolio equity aggregates both positions at each symbol's own close
    assert max(p["n_positions"] for p in result.equity_curve) == 2
    assert result.metrics["total_pnl"] == pytest.approx(0.0)  # flat prices, no costs


def test_same_ruleset_holds_multiple_symbols_but_never_duplicates_one():
    """The dedup key is (ruleset, symbol): r1 may hold AAA and BBB together,
    but never two AAA positions."""
    cfg = make_config(initial_capital=100_000, position_sizing="fixed_pct",
                      position_size_value=10, max_allocation_pct=100,
                      max_concurrent_positions=10,
                      commission_bps=0, slippage_bps=0)
    result = Backtester(cfg, _two_ticker_frame()).run()
    tickers = [t["ticker"] for t in result.trade_log]
    assert tickers.count("AAA") == 1 and tickers.count("BBB") == 1


def test_max_concurrent_positions_zero_blocks_entries():
    cfg = make_config(initial_capital=1000, max_concurrent_positions=0)
    result = Backtester(cfg, ohlcv([10, 10, 10])).run()
    # the old int(x or 999) bug turned 0 into 999 and traded anyway
    assert result.trade_log == []
    assert result.metrics["final_equity"] == pytest.approx(1000.0)


def test_max_concurrent_positions_none_means_unlimited():
    cfg = make_config(initial_capital=10_000, position_sizing="fixed_pct",
                      position_size_value=50, max_allocation_pct=100,
                      max_concurrent_positions=None,
                      commission_bps=0, slippage_bps=0)
    result = Backtester(cfg, _two_ticker_frame()).run()
    assert len(result.trade_log) == 2


def test_staggered_timelines_forward_fill_valuation():
    """BBB stops printing a day early: its position must stay valued at its
    last known close and be closed at that bar's close/date."""
    aaa = ohlcv([10, 10, 10], dates=["2024-01-01", "2024-01-02", "2024-01-03"])
    bbb = ohlcv([20, 30, 40], dates=["2024-01-01", "2024-01-02", "2024-01-03"])
    aaa["ticker"] = "AAA"
    bbb["ticker"] = "BBB"
    cfg = make_config(initial_capital=10_000, position_sizing="fixed_pct",
                      position_size_value=50, max_allocation_pct=100,
                      max_concurrent_positions=5,
                      commission_bps=0, slippage_bps=0)
    result = Backtester(cfg, pd.concat([aaa, bbb], ignore_index=True)).run()
    bbb_trade = next(t for t in result.trade_log if t["ticker"] == "BBB")
    assert bbb_trade["entry_date"] == "2024-01-03"  # fills at bar-2 open (40)
    assert bbb_trade["exit_date"] == "2024-01-03"   # force-closed on its last bar
    assert bbb_trade["exit_price"] == pytest.approx(40.0)
    # last equity point values both positions at their own closes
    # (cash 80 + AAA 500*10 + BBB 123*40)
    last_point = result.equity_curve[-1]
    assert last_point["n_positions"] == 2
    assert last_point["equity"] == pytest.approx(80 + 5000 + 4920)


# monthly returns baseline fix

def test_monthly_returns_baseline_is_initial_capital_and_prior_month_close():
    curve = [
        {"date": "2024-01-05", "equity": 105.0},
        {"date": "2024-01-31", "equity": 110.0},
        {"date": "2024-02-15", "equity": 99.0},
    ]
    mr = Backtester._monthly_returns(curve, initial_capital=100.0)
    assert mr == [
        {"month": "2024-01", "return_pct": pytest.approx(10.0)},   # vs capital
        {"month": "2024-02", "return_pct": pytest.approx(-10.0)},  # vs Jan close
    ]


# Kelly criterion

def test_kelly_prior_before_minimum_history():
    cfg = make_config(position_sizing="kelly", position_size_value=50)
    bt = Backtester(cfg, ohlcv([10, 10, 10]))
    frame = bt._frames["TICKER"]
    # 9 trades is one short of the minimum → conservative prior applies
    size = bt._calc_position_size(1000.0, 10.0, frame, 20, [trade(100)] * 9)
    assert size == pytest.approx(1000 * KELLY_PRIOR_FRACTION * 0.50)


def test_kelly_uses_real_estimated_fraction():
    cfg = make_config(position_sizing="kelly", position_size_value=50)
    bt = Backtester(cfg, ohlcv([10, 10, 10]))
    frame = bt._frames["TICKER"]
    # W=0.6, R=2 → f* = 0.6 − 0.4/2 = 0.4 → deploy 50% of full Kelly
    history = [trade(100)] * 6 + [trade(-50)] * 4
    assert len(history) == KELLY_MIN_TRADES
    size = bt._calc_position_size(1000.0, 10.0, frame, 20, history)
    assert size == pytest.approx(1000 * 0.4 * 0.50)


def test_kelly_negative_edge_suspends_entries_with_warning():
    cfg = make_config(position_sizing="kelly", position_size_value=50)
    bt = Backtester(cfg, ohlcv([10, 10, 10]))
    frame = bt._frames["TICKER"]
    # W=0.3, R=0.1 → f* = 0.3 − 0.7/0.1 = −6.7 → no new entries
    history = [trade(10)] * 3 + [trade(-100)] * 7
    size = bt._calc_position_size(1000.0, 10.0, frame, 20, history)
    assert size == 0.0
    assert any("Kelly" in w for w in bt.warnings)


def test_kelly_degenerate_history_falls_back_to_prior():
    cfg = make_config(position_sizing="kelly", position_size_value=100)
    bt = Backtester(cfg, ohlcv([10, 10, 10]))
    frame = bt._frames["TICKER"]
    # all wins: R cannot be estimated → prior (never a deadlock: sizing must
    # stay > 0 or no trades could ever accumulate)
    size = bt._calc_position_size(1000.0, 10.0, frame, 20, [trade(50)] * 20)
    assert size == pytest.approx(1000 * KELLY_PRIOR_FRACTION * 1.0)


# benchmark-relative metrics

def _bench_frame(closes, dates) -> pd.DataFrame:
    return ohlcv(closes, dates=dates)


def test_benchmark_perfect_correlation_beta_one_alpha_zero():
    dates = ["2024-01-01", "2024-01-02", "2024-01-03"]
    cfg = make_config(benchmark="BENCH")
    bt = Backtester(cfg, ohlcv([10, 10, 10], dates=dates),
                    benchmark_data=_bench_frame([50, 55, 66], dates))
    # strategy and benchmark share the same (non-constant) return stream
    curve = [
        {"date": d, "equity": e} for d, e in zip(dates, [100.0, 110.0, 132.0])
    ]
    m = bt._benchmark_metrics(curve)
    assert m["benchmark"] == "BENCH"
    assert m["benchmark_total_return_pct"] == pytest.approx(32.0)
    assert m["beta"] == pytest.approx(1.0)
    assert m["alpha_annual_pct"] == pytest.approx(0.0, abs=1e-6)
    assert m["tracking_error_annual_pct"] == pytest.approx(0.0, abs=1e-6)


def test_benchmark_flat_strategy_against_volatile_benchmark():
    dates = ["2024-01-01", "2024-01-02", "2024-01-03"]
    cfg = make_config(benchmark="BENCH")
    bt = Backtester(cfg, ohlcv([10, 10, 10], dates=dates),
                    benchmark_data=_bench_frame([50, 60, 50], dates))
    curve = [{"date": d, "equity": 100.0} for d in dates]
    m = bt._benchmark_metrics(curve)
    assert m["benchmark_total_return_pct"] == pytest.approx(0.0)
    assert m["beta"] == pytest.approx(0.0)
    assert m["alpha_annual_pct"] == pytest.approx(0.0)
    assert m["tracking_error_annual_pct"] > 0


def test_benchmark_missing_data_warns_and_omits_metrics():
    cfg = make_config(benchmark="SPY")
    result = Backtester(cfg, ohlcv([10, 11, 12])).run()
    assert any("SPY" in w and "unavailable" in w for w in result.warnings)
    assert "beta" not in result.metrics
    assert "benchmark_total_return_pct" not in result.metrics


def test_benchmark_aligned_from_its_own_start():
    """Equity dates before the benchmark begins are skipped; the baseline is
    the benchmark's first aligned close, not its first row."""
    cfg = make_config(benchmark="BENCH")
    bt = Backtester(cfg, ohlcv([10, 10, 10, 10],
                               dates=["2024-01-01", "2024-01-02", "2024-01-03", "2024-01-04"]),
                    benchmark_data=_bench_frame(
                        [100, 110], dates=["2024-01-02", "2024-01-04"]))
    curve = [{"date": d, "equity": 100.0} for d in
             ["2024-01-01", "2024-01-02", "2024-01-03", "2024-01-04"]]
    m = bt._benchmark_metrics(curve)
    assert m["benchmark_total_return_pct"] == pytest.approx(10.0)


# misc regressions

def test_position_side_normalized_to_long_short():
    """The engine formerly stored the ruleset action ("buy"/"sell") in
    Position.side while every stop/exit/valuation branch compared against
    "long" — so ALL positions, longs included, ran through short-side math
    (a stop-loss on a long could book a PROFIT). Side must be normalized."""
    cfg = make_config(initial_capital=1000, position_sizing="fixed_pct",
                      position_size_value=100, max_allocation_pct=100,
                      commission_bps=0, slippage_bps=0)
    result = Backtester(cfg, ohlcv([10, 9, 9, 9])).run()
    assert all(t["side"] == "long" for t in result.trade_log)


def test_insufficient_data_returns_empty_result():
    result = Backtester(make_config(), ohlcv([10])).run()
    assert result.trade_log == [] and result.equity_curve == []
    assert result.metrics == {}
    assert result.warnings == ["Insufficient data (< 2 bars)."]


def test_stop_loss_triggers_at_level_with_long_position():
    cfg = make_config(initial_capital=1000, position_sizing="fixed_pct",
                      position_size_value=100, max_allocation_pct=100,
                      commission_bps=0, slippage_bps=0, stop_loss_pct=10)
    # fill at bar-1 open (10), stop 9 touched on bar 2
    result = Backtester(cfg, ohlcv([10, 10, 9])).run()
    t = result.trade_log[0]
    assert t["exit_reason"] == "stop_loss"
    assert t["exit_price"] == pytest.approx(9.0)   # 10 * (1 - 10%)
    assert t["pnl"] == pytest.approx(99 * (9 - 10))


# universe filter + risk guards

def _two_ticker_frame_paths():
    """AAA trends up, BBB trends down — same 4 dates."""
    dates = ["2024-01-01", "2024-01-02", "2024-01-03", "2024-01-04"]
    aaa = ohlcv([10, 12, 14, 16], dates=dates)
    bbb = ohlcv([20, 19, 18, 17], dates=dates)
    aaa["ticker"] = "AAA"
    bbb["ticker"] = "BBB"
    return pd.concat([aaa, bbb], ignore_index=True)


def test_universe_filter_top1_enters_only_the_leader():
    cfg = make_config(initial_capital=10_000, position_sizing="fixed_pct",
                      position_size_value=20, max_allocation_pct=100,
                      max_concurrent_positions=5,
                      commission_bps=0, slippage_bps=0)
    # rank by raw close: BBB (20..17) always outranks AAA (10..16)
    cfg["rulesets"][0]["universe_filter"] = {
        "operand": {"field": "close"}, "top_n": 1}
    result = Backtester(cfg, _two_ticker_frame_paths()).run()
    tickers = {t["ticker"] for t in result.trade_log}
    assert tickers == {"BBB"}   # AAA never ranks top-1, never enters


def test_universe_filter_without_filter_enters_both():
    cfg = make_config(initial_capital=10_000, position_sizing="fixed_pct",
                      position_size_value=20, max_allocation_pct=100,
                      max_concurrent_positions=5,
                      commission_bps=0, slippage_bps=0)
    result = Backtester(cfg, _two_ticker_frame_paths()).run()
    assert {t["ticker"] for t in result.trade_log} == {"AAA", "BBB"}


def test_universe_filter_excludes_nan_operands_from_ranking():
    # ROC needs 12+ bars: with 4 bars it is NaN everywhere → nothing ranks,
    # so no symbol is in the top-N set and no entries fire.
    cfg = make_config(initial_capital=10_000, commission_bps=0, slippage_bps=0,
                      max_concurrent_positions=5, position_sizing="fixed_pct",
                      position_size_value=20, max_allocation_pct=100)
    cfg["rulesets"][0]["universe_filter"] = {
        "operand": {"indicator": "ROC", "params": {"period": 12}}, "top_n": 2}
    result = Backtester(cfg, _two_ticker_frame_paths()).run()
    assert result.trade_log == []


def test_max_drawdown_halt_stops_new_entries():
    cfg = make_config(initial_capital=1000, position_sizing="fixed_pct",
                      position_size_value=100, max_allocation_pct=100,
                      max_concurrent_positions=5,
                      commission_bps=0, slippage_bps=0)
    cfg["rulesets"][0]["risk_guards"] = [
        {"type": "max_drawdown_halt", "drawdown_pct": 5}]
    # Fill at bar-1 open (9), ride down to 5: >5% drawdown halts re-entries.
    result = Backtester(cfg, ohlcv([10, 9, 5, 10, 10])).run()
    assert any("entries halted" in w for w in result.warnings)
    # single entry (fill bar 1); held to the end — halt blocks all re-entries
    entries = [t["entry_date"] for t in result.trade_log]
    assert entries == ["2024-01-02"]


def test_loss_cooldown_blocks_entries_after_streak():
    cfg = make_config(initial_capital=1000, position_sizing="fixed_pct",
                      position_size_value=100, max_allocation_pct=100,
                      max_concurrent_positions=5,
                      commission_bps=0, slippage_bps=0)
    cfg["rulesets"][0]["risk_guards"] = [
        {"type": "loss_cooldown", "consecutive_losses": 1, "cooldown_bars": 3}]
    # fills at next open: enter bar1 @10; cut signal bar2 (8<9) fills
    # bar3 @8 for a loss → cooldown bars 4-6; re-signal bar6, fill bar7 @10;
    # second loss fills bar9 → cooldown past the end
    cfg["rulesets"][0]["exit_rules"] = [
        {"id": "cut", "name": "Cut", "exit_pct": 100,
         "rules": {"op": "<", "left": {"field": "close"}, "right": {"constant": 9}}}]
    result = Backtester(cfg, ohlcv([10, 10, 8, 8, 12, 12, 10, 10, 8, 8, 10, 10])).run()
    assert any("loss cooldown engaged" in w for w in result.warnings)
    entries = [t["entry_date"] for t in result.trade_log]
    assert entries == ["2024-01-02", "2024-01-08"]


# -- dateless-frame guard (Aug 2026 heatmap incident) -------------------------

def _index_dated_ohlcv(closes) -> pd.DataFrame:
    """fetch_ohlcv's real shape: dates ONLY as a DatetimeIndex, no column."""
    closes = np.asarray(closes, dtype=float)
    idx = pd.bdate_range("2024-01-01", periods=len(closes))
    df = pd.DataFrame({
        "open": closes, "high": closes, "low": closes, "close": closes,
        "volume": [1_000_000.0] * len(closes),
    }, index=idx)
    df.index.name = "date"
    return df


def test_dateless_frame_warns_instead_of_silent_index_dates():
    df = pd.DataFrame({
        "open": [10.0] * 40, "high": [10.0] * 40, "low": [10.0] * 40,
        "close": [10.0] * 40, "volume": [1_000_000.0] * 40,
    })  # RangeIndex, no date column, no DatetimeIndex
    bt = Backtester(make_config(), df)
    assert any("no dates" in w for w in bt.warnings)
    result = bt.run()
    assert str(result.equity_curve[0]["date"]) == "0"


def test_worker_concat_contract_preserves_dates():
    """Regression: the worker used to pd.concat(fetch_ohlcv frames,
    ignore_index=True), which discards the DatetimeIndex that carries the
    dates - the engine then silently substituted bar indices (heatmap showed
    'years' 0, 1, 10, 100, 1000...). The worker must materialize a date
    column before concat; this pins the round-trip."""
    frames = []
    for sym, closes in (("AAPL", [10.0, 11.0, 12.0, 11.5] * 10),
                        ("MSFT", [20.0, 21.0, 19.0, 20.5] * 10)):
        frame = _index_dated_ohlcv(closes).copy()
        frame["ticker"] = sym
        # worker fix: materialize the date column before concat
        if "date" not in frame.columns:
            frame = frame.reset_index()
        frames.append(frame)
    ohlcv_data = pd.concat(frames, ignore_index=True)

    bt = Backtester(make_config(), ohlcv_data)
    assert not any("no dates" in w for w in bt.warnings)
    result = bt.run()
    first_date = str(result.equity_curve[0]["date"])
    assert first_date.startswith("2024-01"), first_date