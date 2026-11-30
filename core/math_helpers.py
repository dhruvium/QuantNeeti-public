"""Pure statistical, GBM simulation, and binomial/trinomial option pricing helpers."""

from __future__ import annotations

import datetime as dt_lib
import hashlib
import math
from typing import Any

import numpy as np


# Calculation: Gaussian cumulative distribution function used by pricing models and statistics
def normal_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def normal_pdf(x: float) -> float:
    return math.exp(-0.5 * x * x) / math.sqrt(2 * math.pi)


def normal_ppf(p: float) -> float:
    p = min(max(p, 1e-12), 1 - 1e-12)
    a = [-3.969683028665376e01, 2.209460984245205e02, -2.759285104469687e02,
         1.383577518672690e02, -3.066479806614716e01, 2.506628277459239e00]
    b = [-5.447609879822406e01, 1.615858368580409e02, -1.556989798598866e02,
         6.680131188771972e01, -1.328068155288572e01]
    c = [-7.784894002430293e-03, -3.223964580411365e-01, -2.400758277161838e00,
         -2.549732539343734e00, 4.374664141464968e00, 2.938163982698783e00]
    d = [7.784695709041462e-03, 3.224671290700398e-01, 2.445134137142996e00,
         3.754408661907416e00]
    plow = 0.02425
    phigh = 1 - plow
    if p < plow:
        q = math.sqrt(-2 * math.log(p))
        return (((((c[0] * q + c[1]) * q + c[2]) * q + c[3]) * q + c[4]) * q + c[5]) / (
            (((d[0] * q + d[1]) * q + d[2]) * q + d[3]) * q + 1
        )
    if p > phigh:
        q = math.sqrt(-2 * math.log(1 - p))
        return -(((((c[0] * q + c[1]) * q + c[2]) * q + c[3]) * q + c[4]) * q + c[5]) / (
            (((d[0] * q + d[1]) * q + d[2]) * q + d[3]) * q + 1
        )
    q = p - 0.5
    r = q * q
    return (((((a[0] * r + a[1]) * r + a[2]) * r + a[3]) * r + a[4]) * r + a[5]) * q / (
        ((((b[0] * r + b[1]) * r + b[2]) * r + b[3]) * r + b[4]) * r + 1
    )


# Calculation: percentile helper used for VaR / quantile computations
def percentile(values: list[float], p: float) -> float:
    if not values:
        return 0.0
    return float(np.percentile(np.array(values, dtype=float), p * 100))


# Calculation: convert close prices into log returns for statistical estimates
def returns_from_closes(closes: list[float]) -> np.ndarray:
    values = np.array([x for x in closes if x and x > 0], dtype=float)
    if len(values) < 2:
        return np.array([], dtype=float)
    return np.diff(np.log(values))


# Calculation: compute annualized return (mu) and volatility (sigma) from closes
def annualized_stats(closes: list[float], fallback_mu: float, fallback_sigma: float):
    log_returns = returns_from_closes(closes)
    if len(log_returns) < 2:
        return fallback_mu, fallback_sigma
    return float(np.mean(log_returns) * 252), float(np.std(log_returns, ddof=1) * math.sqrt(252))


# Bar counts per trading period for each non-intraday timeframe; used by
# compute_asset_stats for the 1W/1M/3M/6M/1Y return chips (None = no
# meaningful bar count for that period on this timeframe).
_PERIOD_BARS: dict[str, dict[str, int | None]] = {
    "1d": {"w1": 5, "m1": 21, "m3": 63, "m6": 126, "y1": 252},
    "1wk": {"w1": 1, "m1": 4, "m3": 13, "m6": 26, "y1": 52},
    "1mo": {"w1": None, "m1": 1, "m3": 3, "m6": 6, "y1": 12},
}


def compute_asset_stats(records: list[dict[str, Any]], timeframe: str) -> dict[str, Any]:
    """Descriptive price/volume statistics over the loaded OHLC window.

    Computed purely from ``records`` (no extra fetches). Period returns are
    only meaningful for daily-or-coarser bars; intraday windows report None
    so the UI shows a dash. 52-week high/low are cut to the trailing 365
    calendar days of the window.
    """
    stats: dict[str, Any] = {
        "last_change_abs": None,
        "last_change_pct": None,
        "returns": {"w1": None, "m1": None, "m3": None, "m6": None, "ytd": None, "y1": None},
        "max_drawdown": None,
        "atr14": None,
        "atr_pct": None,
        "avg_vol_20": None,
        "last_vol": None,
        "up_day_share": None,
        "high_52w": None,
        "low_52w": None,
        "window_bars": len(records),
    }
    if not records:
        return stats

    closes = np.array([float(r["close"]) for r in records], dtype=float)
    highs = np.array([float(r["high"]) for r in records], dtype=float)
    lows = np.array([float(r["low"]) for r in records], dtype=float)
    volumes = np.array([float(r.get("volume") or 0) for r in records], dtype=float)
    last = float(closes[-1])

    parsed_dates: list[dt_lib.datetime | None] = []
    for rec in records:
        try:
            parsed_dates.append(dt_lib.datetime.strptime(str(rec.get("datetime")), "%Y-%m-%d %H:%M:%S"))
        except (TypeError, ValueError):
            parsed_dates.append(None)

    if len(closes) >= 2 and closes[-2] > 0:
        stats["last_change_abs"] = last - float(closes[-2])
        stats["last_change_pct"] = last / float(closes[-2]) - 1

    # Period returns: close now vs close N bars ago (baseline bar must exist).
    period_bars = _PERIOD_BARS.get(timeframe)
    returns = stats["returns"]
    if period_bars:
        for key, bars in period_bars.items():
            if bars is not None and len(closes) > bars and closes[-bars - 1] > 0:
                returns[key] = last / float(closes[-bars - 1]) - 1
        # YTD: baseline is the last close of the previous calendar year when
        # the window reaches back that far, else the first bar of this year.
        last_dt = next((d for d in reversed(parsed_dates) if d is not None), None)
        if last_dt is not None:
            for i, d in enumerate(parsed_dates):
                if d is not None and d.year == last_dt.year:
                    if i > 0 and closes[i - 1] > 0:
                        returns["ytd"] = last / float(closes[i - 1]) - 1
                    elif closes[i] > 0:
                        returns["ytd"] = last / float(closes[i]) - 1
                    break

    if len(closes) >= 2:
        # Max drawdown over the valid (positive-close) prefix of the window.
        valid = closes[(closes > 0).argmax():] if (closes > 0).any() else closes[:0]
        if valid.size >= 2:
            running_max = np.maximum.accumulate(valid)
            stats["max_drawdown"] = float(np.min(valid / running_max - 1))

        # Wilder-smoothed ATR over the loaded bars (14-bar RMA).
        tr = np.maximum(
            highs[1:] - lows[1:],
            np.maximum(np.abs(highs[1:] - closes[:-1]), np.abs(lows[1:] - closes[:-1])),
        )
        if tr.size:
            atr = float(tr[0])
            alpha = 1.0 / 14
            for value in tr[1:]:
                atr += alpha * (float(value) - atr)
            stats["atr14"] = atr
            stats["atr_pct"] = atr / last if last > 0 else None

        moves = np.diff(closes)
        stats["up_day_share"] = float(np.mean(moves > 0))

    if float(volumes.sum()) > 0:
        stats["avg_vol_20"] = float(np.mean(volumes[-20:]))
        stats["last_vol"] = float(volumes[-1])

    # Trailing-365-calendar-day slice of the window for the 52W range.
    last_dt = next((d for d in reversed(parsed_dates) if d is not None), None)
    if last_dt is not None:
        cutoff = last_dt - dt_lib.timedelta(days=365)
        window = [
            (highs[i], lows[i])
            for i, d in enumerate(parsed_dates)
            if d is not None and d >= cutoff
        ]
        if window:
            stats["high_52w"] = float(max(h for h, _ in window))
            stats["low_52w"] = float(min(lo for _, lo in window))

    return stats


def gbm_price_at_quantile(current_price: float, mu: float, sigma: float, years: float, p: float) -> float:
    if years <= 0 or sigma <= 0:
        return current_price * math.exp(mu * max(years, 0))
    z = normal_ppf(p)
    return current_price * math.exp((mu - 0.5 * sigma * sigma) * years + sigma * math.sqrt(years) * z)


def seeded_gbm_paths(current_price: float, mu: float, sigma: float, horizon: int, simulations: int, seed_key: str):
    path_count = min(35, max(5, simulations))
    seed = int.from_bytes(hashlib.sha256(seed_key.encode()).digest()[:8], "big")
    rng = np.random.default_rng(seed)
    dt_step = 1 / 252
    paths = []
    for _ in range(path_count):
        price = current_price
        path = [float(price)]
        for _day in range(horizon):
            z = rng.standard_normal()
            price *= math.exp((mu - 0.5 * sigma * sigma) * dt_step + sigma * math.sqrt(dt_step) * z)
            path.append(float(price))
        paths.append(path)
    return paths


def analytical_gbm_dashboard(current_price: float, mu: float, sigma: float, horizon: int, simulations: int, seed_key: str):
    horizon_years = max(horizon, 1) / 252
    mean_terminal = current_price * math.exp(mu * horizon_years)
    exp_return = mean_terminal / current_price - 1

    if sigma <= 0:
        prob_gain = 1.0 if mean_terminal > current_price else 0.0
        var5_price = mean_terminal
        cvar_price = mean_terminal
    else:
        terminal_std = sigma * math.sqrt(horizon_years)
        terminal_mean_log = math.log(current_price) + (mu - 0.5 * sigma * sigma) * horizon_years
        prob_gain = normal_cdf((terminal_mean_log - math.log(current_price)) / terminal_std)
        var5_price = gbm_price_at_quantile(current_price, mu, sigma, horizon_years, 0.05)
        cvar_price = mean_terminal * normal_cdf((math.log(var5_price) - terminal_mean_log - terminal_std ** 2) / terminal_std) / 0.05

    n_terminal = max(100, min(2000, simulations))
    terminal = [
        float(gbm_price_at_quantile(current_price, mu, sigma, horizon_years, (i + 0.5) / n_terminal))
        for i in range(n_terminal)
    ]
    mean_path = [float(current_price * math.exp(mu * (day / 252))) for day in range(horizon + 1)]

    return {
        "expected_return": exp_return,
        "prob_gain": prob_gain,
        "var5_price": var5_price,
        "cvar_price": cvar_price,
        "paths": seeded_gbm_paths(current_price, mu, sigma, horizon, simulations, seed_key),
        "mean_path": mean_path,
        "terminal": terminal,
    }


def is_call_option(fields: dict[str, Any]) -> bool:
    return str(fields.get("Option", "Call")).lower() != "put"


def binomial_option_price(s: float, k: float, r: float, sigma: float, maturity: float, steps: int, call: bool, american: bool):
    steps = max(1, min(2000, steps))
    dt_step = maturity / steps
    if sigma <= 0 or dt_step <= 0:
        intrinsic = max(0.0, s - k) if call else max(0.0, k - s)
        return intrinsic if american else max(0.0, (s - k if call else k - s) * math.exp(-r * maturity))
    u = math.exp(sigma * math.sqrt(dt_step))
    d = 1 / u
    disc = math.exp(-r * dt_step)
    p = (math.exp(r * dt_step) - d) / (u - d)
    p = min(max(p, 0.0), 1.0)
    values = []
    for i in range(steps + 1):
        spot = s * (u ** (steps - i)) * (d ** i)
        values.append(max(0.0, spot - k) if call else max(0.0, k - spot))
    for step in range(steps - 1, -1, -1):
        next_values = []
        for i in range(step + 1):
            hold = disc * (p * values[i] + (1 - p) * values[i + 1])
            if american:
                spot = s * (u ** (step - i)) * (d ** i)
                exercise = max(0.0, spot - k) if call else max(0.0, k - spot)
                hold = max(hold, exercise)
            next_values.append(hold)
        values = next_values
    return float(values[0])


def trinomial_option_price(s: float, k: float, r: float, sigma: float, maturity: float, steps: int, call: bool, american: bool):
    steps = max(1, min(1000, steps))
    dt_step = maturity / steps
    if sigma <= 0 or dt_step <= 0:
        intrinsic = max(0.0, s - k) if call else max(0.0, k - s)
        return intrinsic if american else max(0.0, (s - k if call else k - s) * math.exp(-r * maturity))
    u = math.exp(sigma * math.sqrt(2 * dt_step))
    1 / u
    disc = math.exp(-r * dt_step)
    a = math.exp(r * dt_step / 2)
    b = math.exp(sigma * math.sqrt(dt_step / 2))
    pu = ((a - 1 / b) / (b - 1 / b)) ** 2
    pd = ((b - a) / (b - 1 / b)) ** 2
    pm = max(0.0, 1 - pu - pd)
    total = pu + pm + pd
    pu, pm, pd = pu / total, pm / total, pd / total
    values = []
    for j in range(-steps, steps + 1):
        spot = s * (u ** j)
        values.append(max(0.0, spot - k) if call else max(0.0, k - spot))
    for step in range(steps - 1, -1, -1):
        next_values = []
        for idx, j in enumerate(range(-step, step + 1)):
            hold = disc * (pd * values[idx] + pm * values[idx + 1] + pu * values[idx + 2])
            if american:
                spot = s * (u ** j)
                exercise = max(0.0, spot - k) if call else max(0.0, k - spot)
                hold = max(hold, exercise)
            next_values.append(hold)
        values = next_values
    return float(values[0])
