#!/usr/bin/env python3
"""Generate deterministic indicator parity fixtures (`python scripts/generate_parity_fixtures.py [--out DIR] [--bars N]`)."""
from __future__ import annotations

import argparse
import inspect
import json
import math
import sys
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.backtester import Backtester  # noqa: E402
from core.indicators import IndicatorRegistry  # noqa: E402
from scipy.optimize import brentq  # noqa: E402
from core.pricing_engine import (  # noqa: E402
    bsm_price, bsm_greeks, bsm_iv,
    black76_price, black76_greeks, black76_iv,
    crr_converged_price, trinomial_price, _bump_greeks,
    merton_price, merton_greeks, heston_price, heston_greeks,
    vasicek_bond_price,
)


def _display_greeks(g: dict) -> dict:
    """api/quant._display_greeks: vega /100, theta /365, rho /100."""
    out = dict(g)
    out["vega"] = g["vega"] / 100.0
    out["theta"] = g["theta"] / 365.0
    out["rho"] = g["rho"] / 100.0
    return out

MVP_15 = [
    "SMA", "EMA", "WMA", "RSI", "MACD", "BBANDS", "ATR", "STOCHASTIC",
    "ADX", "PARABOLICSAR", "OBV", "MFI", "CCI", "VWMA", "SUPERTREND",
]


def build_ohlcv(n: int, freq: str = "h", seed: int = 20260911) -> pd.DataFrame:
    """Deterministic synthetic bars (seeded; no network, no files)."""
    rng = np.random.default_rng(seed)
    returns = rng.normal(0.0005, 0.02, n)
    close = 100.0 * np.cumprod(1.0 + returns)
    open_ = np.concatenate([[close[0]], close[:-1]])
    wick_up = rng.uniform(0.05, 0.9, n)
    wick_dn = rng.uniform(0.05, 0.9, n)
    high = np.maximum(open_, close) + wick_up
    low = np.minimum(open_, close) - wick_dn
    volume = rng.uniform(5_000.0, 500_000.0, n)
    idx = pd.date_range("2026-01-05", periods=n, freq=freq)
    return pd.DataFrame(
        {"open": open_, "high": high, "low": low, "close": close,
         "volume": volume},
        index=idx,
    )


def num_or_none(v) -> float | None:
    if v is None:
        return None
    v = float(v)
    return None if math.isnan(v) else v


# golden strategies (backtest parity)

def _ind(name: str, period: int | None = None, output: str | None = None,
         params: dict | None = None) -> dict:
    node: dict = {"indicator": name}
    if params is not None:
        node["params"] = params
    elif period is not None:
        node["params"] = {"period": period}
    if output:
        node["output"] = output
    return node


def _const(v: float) -> dict:
    return {"constant": v}


def _field(f: str) -> dict:
    return {"field": f}


def _xover(left: dict, right: dict) -> dict:
    return {"op": "CROSSOVER", "left": left, "right": right}


def _xunder(left: dict, right: dict) -> dict:
    return {"op": "CROSSUNDER", "left": left, "right": right}


def _cmp(op: str, left: dict, right: dict) -> dict:
    return {"op": op, "left": left, "right": right}


def golden_strategies() -> list[dict]:
    """Five long-only strategies, one per engine path (plan D2/D3 scope).

    The C++ v1 subset is: AND/OR/NOT + comparisons + CROSSOVER/CROSSUNDER,
    fixed_pct / fixed_shares / volatility_adjusted / kelly sizing, SL/TP +
    trailing + max-holding exits, long-only, exit_pct=100 signal exits.
    """
    ema9, ema21 = _ind("EMA", 9), _ind("EMA", 21)
    return [
        {
            "name": "ema_cross_maxholding",
            "config": {
                "settings": {"max_holding_days": 20},
                "rulesets": [{
                    "id": "r1", "name": "EMA cross", "action": "buy",
                    "entry_rules": _xover(ema9, ema21),
                    "exit_rules": [{"id": "x1", "name": "Exit Signal",
                                    "exit_pct": 100,
                                    "rules": _xunder(ema9, ema21)}],
                }],
            },
        },
        {
            "name": "sma_rsi_stops",
            "config": {
                "settings": {"stop_loss_pct": 5.0, "take_profit_pct": 10.0},
                "rulesets": [{
                    "id": "r1", "name": "Trend", "action": "buy",
                    "entry_rules": {"op": "AND", "conditions": [
                        _cmp(">", _ind("SMA", 20), _ind("SMA", 50)),
                        _cmp("<", _ind("RSI", 14), _const(70)),
                    ]},
                    "exit_rules": [{"id": "x1", "name": "Exit Signal",
                                    "exit_pct": 100,
                                    "rules": _cmp(">", _ind("RSI", 14),
                                                  _const(65))}],
                }],
            },
        },
        {
            "name": "bb_trailing",
            "config": {
                "settings": {"trailing_stop_pct": 3.0},
                "rulesets": [{
                    "id": "r1", "name": "BB breakout", "action": "buy",
                    "entry_rules": _xover(_field("close"),
                                          _ind("BBANDS", output="upper",
                                               params={"period": 20,
                                                       "std_dev": 2.0})),
                    "exit_rules": [],
                }],
            },
        },
        {
            "name": "stoch_volatility_adjusted",
            "config": {
                "settings": {"position_sizing": "volatility_adjusted",
                             "position_size_value": 2.0},
                "rulesets": [{
                    "id": "r1", "name": "Stoch", "action": "buy",
                    "entry_rules": _xunder(_ind("STOCHASTIC", output="k",
                                               params={"k_period": 14,
                                                       "d_period": 3}),
                                           _const(20)),
                    "exit_rules": [{"id": "x1", "name": "Exit Signal",
                                    "exit_pct": 100,
                                    "rules": _xover(_ind("STOCHASTIC",
                                                         output="k",
                                                         params={"k_period": 14,
                                                                 "d_period": 3}),
                                                    _const(80))}],
                }],
            },
        },
        {
            "name": "macd_kelly",
            "config": {
                "settings": {"position_sizing": "kelly",
                             "position_size_value": 50.0},
                "rulesets": [{
                    "id": "r1", "name": "MACD", "action": "buy",
                    "entry_rules": _xover(_ind("MACD", output="macd",
                                               params={"fast": 12, "slow": 26,
                                                       "signal": 9}),
                                          _ind("MACD", output="signal",
                                               params={"fast": 12, "slow": 26,
                                                       "signal": 9})),
                    "exit_rules": [{"id": "x1", "name": "Exit Signal",
                                    "exit_pct": 100,
                                    "rules": _xunder(_ind("MACD", output="macd",
                                                          params={"fast": 12,
                                                                  "slow": 26,
                                                                  "signal": 9}),
                                                     _ind("MACD", output="signal",
                                                          params={"fast": 12,
                                                                  "slow": 26,
                                                                  "signal": 9}))}],
                }],
            },
        },
    ]


PRICING_CASES = [
    # (name, model, inputs) — inputs use the normalized C++ field names.
    ("bs_call_base", "black-scholes",
     {"spot": 100, "strike": 105, "rate": 0.03, "vol": 0.25, "maturity": 1.0,
      "div_yield": 0.0, "call": True}),
    ("bs_put_div", "black-scholes",
     {"spot": 100, "strike": 95, "rate": 0.03, "vol": 0.30, "maturity": 0.5,
      "div_yield": 0.02, "call": False}),
    ("bs_call_itm_long", "black-scholes",
     {"spot": 120, "strike": 100, "rate": 0.025, "vol": 0.18, "maturity": 2.0,
      "div_yield": 0.01, "call": True}),
    ("bs_put_otm_short", "black-scholes",
     {"spot": 90, "strike": 100, "rate": 0.04, "vol": 0.40, "maturity": 0.25,
      "div_yield": 0.0, "call": False}),
    ("black_call_base", "black",
     {"spot": 105, "strike": 100, "rate": 0.03, "vol": 0.20, "maturity": 1.0,
      "call": True}),
    ("black_put_base", "black",
     {"spot": 95, "strike": 100, "rate": 0.02, "vol": 0.25, "maturity": 0.75,
      "call": False}),
    ("black_call_otm", "black",
     {"spot": 100, "strike": 110, "rate": 0.05, "vol": 0.35, "maturity": 0.25,
      "call": True}),
    ("crr_american_put", "binomial",
     {"spot": 100, "strike": 100, "rate": 0.03, "vol": 0.25, "maturity": 1.0,
      "steps": 100, "american": True, "div_yield": 0.0, "call": False}),
    ("crr_european_call", "binomial",
     {"spot": 100, "strike": 105, "rate": 0.03, "vol": 0.25, "maturity": 1.0,
      "steps": 150, "american": False, "div_yield": 0.02, "call": True}),
    ("crr_american_call_div", "binomial",
     {"spot": 110, "strike": 105, "rate": 0.03, "vol": 0.30, "maturity": 0.75,
      "steps": 120, "american": True, "div_yield": 0.03, "call": True}),
    ("trinomial_american_put", "trinomial",
     {"spot": 100, "strike": 100, "rate": 0.03, "vol": 0.25, "maturity": 1.0,
      "steps": 80, "american": True, "div_yield": 0.0, "call": False}),
    ("trinomial_european_call", "trinomial",
     {"spot": 100, "strike": 110, "rate": 0.03, "vol": 0.20, "maturity": 1.5,
      "steps": 100, "american": False, "div_yield": 0.0, "call": True}),
    ("heston_base", "heston",
     {"spot": 100, "strike": 100, "rate": 0.03, "maturity": 1.0, "v0": 0.04,
      "kappa": 1.5, "theta": 0.04, "xi": 0.3, "rho": -0.7, "div_yield": 0.0,
      "call": True}),
    ("heston_put_pos_rho", "heston",
     {"spot": 100, "strike": 110, "rate": 0.03, "maturity": 1.0, "v0": 0.02,
      "kappa": 1.5, "theta": 0.04, "xi": 0.4, "rho": 0.5, "div_yield": 0.01,
      "call": False}),
    ("heston_call_high_xi", "heston",
     {"spot": 120, "strike": 115, "rate": 0.02, "maturity": 0.75, "v0": 0.05,
      "kappa": 2.0, "theta": 0.06, "xi": 0.6, "rho": -0.3, "div_yield": 0.0,
      "call": True}),
    ("merton_base", "merton",
     {"spot": 100, "strike": 105, "rate": 0.03, "vol": 0.22, "maturity": 1.0,
      "div_yield": 0.0, "jump_lambda": 3.0, "jump_mu": -0.05,
      "jump_sigma": 0.10, "call": True}),
    ("merton_put_heavy_jumps", "merton",
     {"spot": 100, "strike": 90, "rate": 0.03, "vol": 0.22, "maturity": 1.0,
      "div_yield": 0.0, "jump_lambda": 8.0, "jump_mu": -0.10,
      "jump_sigma": 0.25, "call": False}),
    ("merton_no_jumps_is_bsm", "merton",
     {"spot": 100, "strike": 100, "rate": 0.03, "vol": 0.25, "maturity": 1.0,
      "div_yield": 0.0, "jump_lambda": 0.0, "jump_mu": 0.0,
      "jump_sigma": 0.0, "call": True}),
    ("vasicek_base", "rates",
     {"short_rate": 0.03, "mean_rev": 0.8, "long_run": 0.04,
      "vol_of_rate": 0.015, "tenor": 5.0}),
    ("vasicek_fast_mr", "rates",
     {"short_rate": 0.05, "mean_rev": 2.0, "long_run": 0.03,
      "vol_of_rate": 0.02, "tenor": 10.0}),
]


def build_pricing_fixture() -> dict:
    """Golden pricing cases (plan D1/D3): replicate the /api/pricing dispatch
    per model and serialize price + display Greeks + IV as the oracle."""
    payload = {"cases": []}
    for name, model, inp in PRICING_CASES:
        call = bool(inp.get("call", True))
        expected = {}
        if model == "black-scholes":
            s, k = inp["spot"], inp["strike"]
            r, vol, t, q = inp["rate"], inp["vol"], inp["maturity"], inp["div_yield"]
            price = bsm_price(s, k, r, vol, t, call, q)
            g = _display_greeks(bsm_greeks(s, k, r, vol, t, call, q))
            try:
                iv = bsm_iv(price, s, k, r, t, call, q)
            except ValueError:
                iv = None
        elif model == "black":
            f, k = inp["spot"], inp["strike"]
            r, vol, t = inp["rate"], inp["vol"], inp["maturity"]
            price = black76_price(f, k, r, vol, t, call)
            g = _display_greeks(black76_greeks(f, k, r, vol, t, call))
            try:
                iv = black76_iv(price, f, k, r, t, call)
            except ValueError:
                iv = None
        elif model in ("binomial", "trinomial"):
            s, k = inp["spot"], inp["strike"]
            r, vol, t, q = inp["rate"], inp["vol"], inp["maturity"], inp.get("div_yield", 0.0)
            steps, american = inp["steps"], inp["american"]

            def pricer(sp, st, rr, vv, tt, cc, qq):
                if model == "binomial":
                    return crr_converged_price(
                        sp, st, rr, vv, tt, steps, cc, american, qq)
                return trinomial_price(
                    sp, st, rr, vv, tt, steps, cc, american, qq)

            price = pricer(s, k, r, vol, t, call, q)
            g = _display_greeks(_bump_greeks(pricer, s, k, r, vol, t, call, q,
                                             gamma_bump=0.04))
            lo = max(1e-4, abs(r - q) * np.sqrt(t / steps) * 1.05)
            try:
                iv = float(brentq(lambda vv: pricer(s, k, r, max(vv, 1e-9), t, call, q) - price,
                                  lo, 5.0, xtol=1e-8, maxiter=100))
            except ValueError:
                iv = None  # half-step tree raises at the low bracket (r != q)
        elif model == "heston":
            s, k = inp["spot"], inp["strike"]
            r, t = inp["rate"], inp["maturity"]
            price = heston_price(s, k, r, t, inp["v0"], inp["kappa"],
                                 inp["theta"], inp["xi"], inp["rho"], call,
                                 inp.get("div_yield", 0.0))
            g = _display_greeks(heston_greeks(s, k, r, t, inp["v0"],
                                              inp["kappa"], inp["theta"],
                                              inp["xi"], inp["rho"], call,
                                              inp.get("div_yield", 0.0)))
            try:
                iv = float(brentq(
                    lambda vv: heston_price(s, k, r, t, max(vv * vv, 1e-10),
                                            inp["kappa"], inp["theta"], inp["xi"],
                                            inp["rho"], call,
                                            inp.get("div_yield", 0.0)) - price,
                    1e-4, 5.0, xtol=1e-7, maxiter=100))
            except ValueError:
                iv = None
        elif model == "merton":
            s, k = inp["spot"], inp["strike"]
            r, vol, t, q = inp["rate"], inp["vol"], inp["maturity"], inp["div_yield"]
            price = merton_price(s, k, r, vol, t, call, q, inp["jump_lambda"],
                                 inp["jump_mu"], inp["jump_sigma"])
            g = _display_greeks(merton_greeks(s, k, r, vol, t, call, q,
                                              inp["jump_lambda"],
                                              inp["jump_mu"],
                                              inp["jump_sigma"]))
            try:
                iv = float(brentq(
                    lambda vv: merton_price(s, k, r, max(vv, 1e-9), t, call, q,
                                            inp["jump_lambda"], inp["jump_mu"],
                                            inp["jump_sigma"]) - price,
                    1e-4, 5.0, xtol=1e-8, maxiter=100))
            except ValueError:
                iv = None
        elif model == "rates":
            price = vasicek_bond_price(inp["short_rate"], inp["mean_rev"],
                                       inp["long_run"], inp["vol_of_rate"],
                                       0.0, inp["tenor"])
            g = {"delta": 0.0, "gamma": 0.0, "vega": 0.0, "theta": 0.0,
                 "rho": 0.0}
            iv = None
        else:
            raise ValueError(model)

        expected = {
            "price": price,
            "delta": g["delta"], "gamma": g["gamma"], "vega": g["vega"],
            "theta": g["theta"], "rho": g["rho"],
            "iv": iv,
        }
        payload["cases"].append({"name": name, "model": model,
                                 "inputs": inp, "expected": expected})
        print(f"pricing {name:<24} price={price:.6f} iv={iv}")
    return payload


def build_backtest_fixture(bars: int) -> dict:
    """Run the golden strategies on DAILY bars (the engine's native grain —
    the timeline is unique dates) and serialize oracle results."""
    df = build_ohlcv(bars, freq="d", seed=20260912)
    payload = {
        "bars": bars,
        "candles": [
            [int(ts.timestamp()), float(r.open), float(r.high), float(r.low),
             float(r.close), float(r.volume)]
            for ts, r in df.iterrows()
        ],
        "strategies": [],
    }
    for spec in golden_strategies():
        result = Backtester(spec["config"], df.copy()).run()
        metrics = {k: v for k, v in result.metrics.items()
                   if k not in ("monthly_returns", "executor",
                                "execution_time_ms")}
        payload["strategies"].append({
            "name": spec["name"],
            "config": spec["config"],
            "expected": {
                "metrics": metrics,
                "trade_log": result.trade_log,
                "equity_curve": result.equity_curve,
                "warnings": result.warnings,
            },
        })
        print(f"backtest {spec['name']:<28} trades={len(result.trade_log):>3} "
              f"final={result.metrics.get('final_equity')}")
    return payload


def default_params(ind) -> dict:
    sig = inspect.signature(ind.compute)
    out = {}
    for name, p in sig.parameters.items():
        if name in ("self", "df", "kw"):
            continue
        if p.default is inspect.Parameter.empty:
            continue
        if isinstance(p.default, (int, float)):
            out[name] = p.default
    return out


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path,
                        default=ROOT.parent / "quant-neeti-desktop-app" / "tests" / "fixtures")
    parser.add_argument("--bars", type=int, default=300)
    args = parser.parse_args()

    df = build_ohlcv(args.bars)
    payload = {
        "description": (
            "Indicator parity fixture: pandas/numpy oracle vs the C++ port. "
            "null = NaN (warm-up or undefined). Tolerance asserted: 1e-6."
        ),
        "seed": 20260911,
        "bars": args.bars,
        "candles": [
            [int(ts.timestamp()), float(r.open), float(r.high), float(r.low),
             float(r.close), float(r.volume)]
            for ts, r in df.iterrows()
        ],
        "indicators": {},
    }

    for name in MVP_15:
        ind = IndicatorRegistry.get(name)
        if ind is None:
            print(f"error: {name} not found in registry", file=sys.stderr)
            return 1
        params = default_params(ind)
        result = ind.compute(df.copy(), **params)
        entry = {"params": params, "lines": {}}
        if isinstance(result, pd.DataFrame):
            for colname in result.columns:
                entry["lines"][colname] = [num_or_none(v) for v in result[colname]]
        else:  # plain Series
            entry["lines"]["value"] = [num_or_none(v) for v in result]
        payload["indicators"][name] = entry
        counts = {k: sum(1 for v in vals if v is not None)
                  for k, vals in entry["lines"].items()}
        print(f"{name:<14} params={params} defined={counts}")

    args.out.mkdir(parents=True, exist_ok=True)
    out_path = args.out / "indicators_parity.json"
    out_path.write_text(json.dumps(payload, allow_nan=False, indent=1),
                        encoding="utf-8")
    print(f"\nwrote {out_path} ({out_path.stat().st_size} bytes)")

    bt_payload = build_backtest_fixture(args.bars)
    bt_path = args.out / "backtest_parity.json"
    bt_path.write_text(json.dumps(bt_payload, allow_nan=False, indent=1),
                       encoding="utf-8")
    print(f"wrote {bt_path} ({bt_path.stat().st_size} bytes)")

    px_payload = build_pricing_fixture()
    px_path = args.out / "pricing_parity.json"
    px_path.write_text(json.dumps(px_payload, allow_nan=False, indent=1),
                       encoding="utf-8")
    print(f"wrote {px_path} ({px_path.stat().st_size} bytes)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
