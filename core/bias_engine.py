"""Backtest robustness scorecard (PSR, Deflated Sharpe, Monte Carlo reshuffle) and config linter."""
from __future__ import annotations

import math
from statistics import NormalDist
from typing import Any, Dict, List, Optional, Sequence

import numpy as np

from core.capability_registry import get_registry

_EULER_GAMMA = 0.5772156649015329
_MC_SIMULATIONS = 200
_LOW_TRADE_COUNT = 30
_CONCENTRATION_WARN = 0.5
_NORMAL = NormalDist()


# Sharpe-family statistics (per-period returns)

def _return_stats(returns: Sequence[float]) -> Optional[dict]:
    r = np.asarray([x for x in returns if np.isfinite(x)], dtype=float)
    n = len(r)
    if n < 5 or float(r.std(ddof=1)) == 0.0:
        return None
    sd = float(r.std(ddof=1))
    sr = float(r.mean()) / sd
    centered = r - r.mean()
    skew = float((centered ** 3).mean() / sd ** 3)
    kurt = float((centered ** 4).mean() / sd ** 4)
    return {"sr": sr, "skew": skew, "kurt": kurt, "n": n}


def probabilistic_sharpe(returns: Sequence[float], sr_benchmark: float = 0.0) -> Optional[float]:
    """P(true SR > benchmark) accounting for skew and kurtosis."""
    st = _return_stats(returns)
    if st is None or st["sr"] == sr_benchmark:
        return None
    var_term = 1 - st["skew"] * st["sr"] + (st["kurt"] - 1) / 4 * st["sr"] ** 2
    if var_term <= 0:
        return None
    z = (st["sr"] - sr_benchmark) * math.sqrt(st["n"] - 1) / math.sqrt(var_term)
    return _NORMAL.cdf(z)


def deflated_sharpe(returns: Sequence[float], trials: int) -> Optional[float]:
    """PSR evaluated against the expected MAXIMUM Sharpe of *trials* tries —
    the multiple-testing correction fed by the trial ledger."""
    st = _return_stats(returns)
    if st is None:
        return None
    trials = max(1, int(trials))
    if trials < 2:
        return probabilistic_sharpe(returns, 0.0)
    var_sr = (1 - st["skew"] * st["sr"] + (st["kurt"] - 1) / 4 * st["sr"] ** 2) / (st["n"] - 1)
    if var_sr <= 0:
        return None
    sr0 = math.sqrt(var_sr) * (
        (1 - _EULER_GAMMA) * _NORMAL.inv_cdf(1 - 1 / trials)
        + _EULER_GAMMA * _NORMAL.inv_cdf(1 - 1 / (trials * math.e))
    )
    return probabilistic_sharpe(returns, sr0)


def min_track_record_length(returns: Sequence[float], confidence: float = 0.95) -> Optional[float]:
    """Bars of track record needed before the Sharpe is significant at
    *confidence* (vs. a zero benchmark)."""
    st = _return_stats(returns)
    if st is None or st["sr"] <= 0:
        return None
    var_term = 1 - st["skew"] * st["sr"] + (st["kurt"] - 1) / 4 * st["sr"] ** 2
    if var_term <= 0:
        return None
    z = _NORMAL.inv_cdf(confidence)
    return 1 + var_term * (z / st["sr"]) ** 2


# Robustness components

def _equity_returns(equity_curve: List[dict]) -> np.ndarray:
    equities = np.asarray([p["equity"] for p in equity_curve], dtype=float)
    if len(equities) < 2:
        return np.array([])
    return np.diff(equities) / equities[:-1]


def _sub_period_consistency(returns: np.ndarray) -> Optional[dict]:
    if len(returns) < 12:
        return None
    thirds = np.array_split(returns, 3)
    third_returns = [float((1 + t).prod() - 1) for t in thirds]
    signs = [1 if t > 0 else (-1 if t < 0 else 0) for t in third_returns]
    nonflat = [s for s in signs if s != 0]
    consistent = bool(nonflat) and (all(s > 0 for s in nonflat) or all(s < 0 for s in nonflat))
    return {"thirds_return_pct": [round(t * 100, 2) for t in third_returns],
            "consistent": consistent}


def _trade_concentration(trade_log: List[dict]) -> Optional[float]:
    wins = sorted((t["pnl"] for t in trade_log if t.get("pnl", 0) > 0), reverse=True)
    gross = sum(wins)
    if not wins or gross <= 0:
        return None
    return sum(wins[:10]) / gross


def _monte_carlo_reshuffle(trade_log: List[dict], initial_capital: float) -> Optional[dict]:
    """Equity-path percentiles from reshuffling the ORDER of realized trade
    PnLs — order-insensitivity is cheap robustness evidence."""
    pnls = np.asarray([t["pnl"] for t in trade_log], dtype=float)
    if len(pnls) < 5:
        return None
    rng = np.random.default_rng(42)
    paths = np.empty((_MC_SIMULATIONS, len(pnls)))
    for i in range(_MC_SIMULATIONS):
        paths[i] = initial_capital + np.cumsum(rng.permutation(pnls))
    percentiles = [5, 25, 50, 75, 95]
    bands = {str(p): np.percentile(paths, p, axis=0).round(2).tolist()
             for p in percentiles}
    finals = paths[:, -1]
    return {
        "simulations": _MC_SIMULATIONS,
        "bands": bands,
        "final_equity_percentiles": {str(p): round(float(np.percentile(finals, p)), 2)
                                     for p in percentiles},
    }


def _cost_sensitivity(trade_log: List[dict], settings: dict, initial_capital: float) -> Optional[dict]:
    """Total PnL recomputed with 2x commission AND slippage (trade-level
    approximation of a full re-run)."""
    comm = (settings.get("commission_bps") or 0) / 10_000
    slip = (settings.get("slippage_bps") or 0) / 10_000
    if not trade_log:
        return None
    extra = sum(t["shares"] * (t["entry_price"] + t["exit_price"]) * (comm + slip)
                for t in trade_log)
    pnl = sum(t["pnl"] for t in trade_log)
    return {
        "total_pnl": round(pnl, 2),
        "total_pnl_at_2x_costs": round(pnl - extra, 2),
        "delta_pct_of_capital": round(-extra / initial_capital * 100, 2) if initial_capital else None,
    }


def benchmark_buy_hold(benchmark_closes: Dict[str, float],
                       equity_dates: List[str], initial_capital: float,
                       settings: dict) -> Optional[dict]:
    """Cost-matched buy-and-hold of the benchmark, normalized to the
    strategy's initial capital (one round-trip of commission + slippage)."""
    if not benchmark_closes or len(equity_dates) < 2:
        return None
    import bisect
    dates = sorted(benchmark_closes)
    cost = ((settings.get("commission_bps") or 0) + (settings.get("slippage_bps") or 0)) / 10_000
    series: List[Optional[float]] = []
    first = None
    for d in equity_dates:
        i = bisect.bisect_right(dates, str(d)[:10]) - 1
        if i < 0:
            series.append(None)
            continue
        close = benchmark_closes[dates[i]]
        if first is None:
            first = close
        series.append(round(initial_capital * (close / first) * (1 - cost), 2))
    if first is None or len([s for s in series if s is not None]) < 2:
        return None
    # forward-fill leading Nones with the initial capital
    out = [initial_capital if s is None else s for s in series]
    return {"series": out, "total_return_pct": round((out[-1] / initial_capital - 1) * 100, 2)}


def random_entry_baseline(price_closes: Sequence[float], n_trades: int,
                          initial_capital: float, settings: dict,
                          holding_bars: int = 5, seed: int = 7) -> Optional[dict]:
    """Seeded random-entry baseline with the SAME trade count, holding
    period and per-trade cost drag — the 'could luck do this?' line."""
    closes = np.asarray([c for c in price_closes if np.isfinite(c)], dtype=float)
    if len(closes) < 20 or n_trades < 1:
        return None
    comm = ((settings.get("commission_bps") or 0) + (settings.get("slippage_bps") or 0)) / 10_000
    exposure = min(1.0, (settings.get("max_allocation_pct") or 100) / 100)
    rng = np.random.default_rng(seed)
    entries = rng.integers(0, len(closes) - holding_bars - 1, size=n_trades)
    rets = closes[entries + holding_bars] / closes[entries] - 1
    pnls = initial_capital * exposure * rets - initial_capital * exposure * comm * 2
    return {
        "total_pnl": round(float(pnls.sum()), 2),
        "total_return_pct": round(float(pnls.sum()) / initial_capital * 100, 2),
        "trades": int(n_trades),
        "holding_bars": int(holding_bars),
    }


# The scorecard

def robustness_scorecard(result, *, trials: int = 1,
                         settings: Optional[dict] = None,
                         benchmark_closes: Optional[Dict[str, float]] = None,
                         price_closes: Optional[Sequence[float]] = None) -> Dict[str, Any]:
    """Build the Tier B scorecard for a completed BacktestResult."""
    metrics = result.metrics
    settings = settings or {}
    initial = float(metrics.get("initial_capital", 100_000.0))
    returns = _equity_returns(result.equity_curve)
    trade_log = result.trade_log
    out: Dict[str, Any] = {"trials": int(trials)}
    verdicts: List[str] = []

    st = _return_stats(returns)
    if st is not None:
        out["sharpe_per_period"] = round(st["sr"], 5)
        out["psr"] = round(probabilistic_sharpe(returns, 0.0) or 0.0, 4)
        dsr = deflated_sharpe(returns, trials)
        out["deflated_sharpe"] = round(dsr, 4) if dsr is not None else None
        mtrl = min_track_record_length(returns)
        if mtrl is not None:
            out["min_track_record_bars"] = round(mtrl, 0)
            out["observed_bars"] = st["n"]
            if mtrl > st["n"]:
                verdicts.append(
                    f"Track record too short: {st['n']:.0f} bars observed vs "
                    f"~{mtrl:.0f} needed for a statistically significant Sharpe.")
        if dsr is not None and dsr < 0.05 and trials > 1:
            verdicts.append(
                f"After deflation for {trials} tried configurations, the "
                "Sharpe ratio is not statistically distinguishable from luck "
                "(DSR < 5%).")
    else:
        out["psr"] = None
        out["deflated_sharpe"] = None

    sub = _sub_period_consistency(returns)
    if sub is not None:
        out["sub_period_consistency"] = sub
        if not sub["consistent"]:
            verdicts.append(
                "Performance is not consistent across sub-periods "
                f"({', '.join(f'{t:+.1f}%' for t in sub['thirds_return_pct'])}) — "
                "the edge may be concentrated in one regime.")

    n_trades = len(trade_log)
    out["trade_count"] = n_trades
    if 0 < n_trades < _LOW_TRADE_COUNT:
        verdicts.append(
            f"Only {n_trades} closed trades (fewer than {_LOW_TRADE_COUNT}) — "
            "win rate and Sharpe estimates are dominated by noise.")

    conc = _trade_concentration(trade_log)
    if conc is not None:
        out["top10_win_concentration"] = round(conc, 3)
        if conc > _CONCENTRATION_WARN:
            verdicts.append(
                f"The 10 largest winners account for {conc:.0%} of gross profit — "
                "remove them and little edge may remain.")

    mc = _monte_carlo_reshuffle(trade_log, initial)
    if mc is not None:
        out["monte_carlo_reshuffle"] = mc

    cost = _cost_sensitivity(trade_log, settings, initial)
    if cost is not None:
        out["cost_sensitivity"] = cost
        if cost["delta_pct_of_capital"] is not None and abs(cost["delta_pct_of_capital"]) > 5:
            verdicts.append(
                f"Doubling costs changes the outcome by "
                f"{cost['delta_pct_of_capital']:+.1f}% of capital — the edge is "
                "thin relative to frictions.")

    if benchmark_closes:
        bh = benchmark_buy_hold(benchmark_closes,
                                [p["date"] for p in result.equity_curve],
                                initial, settings)
        if bh is not None:
            out["benchmark_buy_hold"] = bh
            strat_ret = metrics.get("total_return_pct")
            if strat_ret is not None and bh["total_return_pct"] > strat_ret:
                verdicts.append(
                    f"Cost-matched buy-and-hold of the benchmark returned "
                    f"{bh['total_return_pct']:.1f}% vs the strategy's "
                    f"{strat_ret:.1f}% — the simpler alternative won.")

    if price_closes is not None and n_trades:
        rnd = random_entry_baseline(price_closes, n_trades, initial, settings)
        if rnd is not None:
            out["random_entry_baseline"] = rnd
            strat_pnl = sum(t["pnl"] for t in trade_log)
            if rnd["total_pnl"] >= strat_pnl:
                verdicts.append(
                    "A seeded random-entry baseline with the same trade count "
                    f"matched or beat the strategy ({rnd['total_pnl']:.0f} vs "
                    f"{strat_pnl:.0f} PnL).")

    out["verdicts"] = verdicts
    return out


# Pre-run config linter (Tier A/C gates)

def lint_strategy_config(rule_ast: Optional[dict], settings: Optional[dict],
                         *, bars: Optional[int] = None,
                         tickers: Optional[int] = None,
                         registry: Optional[dict] = None) -> List[str]:
    """Plain-language warnings for configurations that invite biased or
    meaningless backtests. Pure function — no I/O."""
    reg = registry if registry is not None else get_registry()
    settings = settings or {}
    warnings: List[str] = []

    if not (settings.get("commission_bps") or 0):
        warnings.append("Zero commission: real fills always cost something — "
                        "add costs before trusting any metric.")
    if not (settings.get("slippage_bps") or 0):
        warnings.append("Zero slippage: fills at exact prices overstate "
                        "executable performance.")

    # Lookahead-prone indicators in ENTRY rules (registry notes are the
    # single source of truth for which ones are flagged).
    def _entry_nodes(node, in_entry: bool):
        if not isinstance(node, dict):
            return
        if in_entry and "indicator" in node:
            name = str(node["indicator"]).upper()
            for note in reg["indicators"].get(name, {}).get("notes", []):
                if "lookahead-prone" in note:
                    warnings.append(
                        f"{name} in an ENTRY rule is lookahead-prone ({note}) — "
                        "results may overstate live performance.")
                    return
        for value in node.values():
            _entry_nodes(value, in_entry)

    for rset in (rule_ast or {}).get("rulesets") or []:
        _entry_nodes(rset.get("entry_rules"), True)

    # Warm-up: the longest lookback used vs bars actually available.
    if bars:
        longest = 0
        for rset in (rule_ast or {}).get("rulesets") or []:
            def _max_period(node):
                nonlocal longest
                if isinstance(node, dict):
                    params = node.get("params") or {}
                    for p in params.values():
                        if isinstance(p, (int, float)) and 1 <= p <= 500:
                            longest = max(longest, int(p))
                    for value in node.values():
                        _max_period(value)
                elif isinstance(node, list):
                    for item in node:
                        _max_period(item)
            _max_period(rset)
        if longest and bars < longest * 3:
            warnings.append(
                f"Only ~{bars} bars available but indicators need up to "
                f"{longest}-bar windows — most of the test runs on warm-up "
                "NaNs; extend the date range.")

    if tickers == 1:
        warnings.append(
            "Single-symbol universe: results say nothing about portfolio "
            "construction or cross-sectional selection.")

    return warnings


def count_strategy_trials(strategy_id: int, conn) -> int:
    """Trial ledger: completed backtests for this strategy (+1 for the run
    in flight). Counted from immutable backtest_runs history — users cannot
    reset it, so multiple-testing deflation only ever grows."""
    row = conn.execute(
        "SELECT COUNT(*) AS n FROM backtest_runs "
        "WHERE strategy_id = ? AND status = 'completed'",
        (strategy_id,),
    ).fetchone()
    return int(row["n"]) + 1
