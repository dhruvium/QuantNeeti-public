"""
Quantitative analysis Blueprint.

Dashboard (GBM analytics), option pricing (Black-Scholes / binomial /
trinomial), strategy expectancy, raw OHLC, and the time-series diagnostics
engine. Routes keep their original full paths.
"""

from __future__ import annotations

import hashlib
import logging
import math
import random

import numpy as np
import pandas as pd
from flask import Blueprint, current_app, jsonify, request, session

from core.market_helpers import (
    exchange_from_symbol,
    fetch_ohlc,
    resolve_asset_name,
    resolve_yfinance_symbol,
)
from core.math_helpers import (
    analytical_gbm_dashboard,
    annualized_stats,
    compute_asset_stats,
)
from core.quota import enforce_daily_cap
from core.rate_limit import enforce_rate_limit
from core.shared import PLAN_LIMITS, get_user_plan
from core.utils import bad_request, login_required_json

quant_bp = Blueprint("quant_bp", __name__)


@quant_bp.post("/api/dashboard")
def dashboard():
    try:
        return build_dashboard_response()
    except (ValueError, TypeError):
        return bad_request("Invalid input.", 400)
    except Exception:
        current_app.logger.exception("Dashboard calculation failed")
        return bad_request("An internal error occurred. Please try again.", 500)


def build_dashboard_response():
    payload = request.get_json(force=True) or {}

    # Accept either `symbol` (new) or `ticker`+`exchange` (legacy)
    symbol = str(payload.get("symbol") or "").strip().upper()
    if not symbol:
        ticker = str(payload.get("ticker") or "").strip().upper()
        exchange = str(payload.get("exchange") or "").strip().upper()
        if ticker:
            symbol = resolve_yfinance_symbol(ticker, exchange)
    if not symbol:
        raise ValueError("Select an instrument, then refresh the dashboard.")

    exchange_name = exchange_from_symbol(symbol)
    # Strip the suffix to get the base ticker for display
    ticker_display = symbol.rsplit(".", 1)[0] if "." in symbol else symbol

    # Fair-use compute protection: burst guard + free daily quota (never spends AI credits).
    uid = session.get("user_id") or 0
    burst_blocked = enforce_rate_limit(
        f"dashboard:{uid}",
        limit=15,
        window_seconds=60,
        block_duration=60,
        message="Too many dashboard refreshes. Please wait {wait} seconds.",
    )
    if burst_blocked:
        return burst_blocked
    blocked = enforce_daily_cap("dashboard_refreshes", label="dashboard refreshes")
    if blocked:
        return blocked

    timeframe = str(payload.get("timeframe") or "1d")
    try:
        lookback = int(payload.get("lookback") or 500)
        simulations = int(payload.get("simulations") or 400)
        horizon = int(payload.get("horizon") or 60)
        input_mu = float(payload.get("drift") or 0.10)
        input_sigma = float(payload.get("volatility") or 0.28)
    except (ValueError, TypeError) as exc:
        raise ValueError(f"Invalid numeric parameter: {exc}")
    # Bounds validation to prevent resource exhaustion
    lookback = max(10, min(lookback, 5000))
    simulations = max(10, min(simulations, 10000))
    horizon = max(1, min(horizon, 365))

    records = fetch_ohlc(symbol, timeframe, lookback)
    closes = [row["close"] for row in records]
    current_price = closes[-1]
    mu, sigma = annualized_stats(closes, input_mu, input_sigma)
    sigma = sigma if sigma > 0 else input_sigma
    seed_key = f"{symbol}|{timeframe}|{lookback}|{horizon}|{simulations}|{mu:.10f}|{sigma:.10f}|{current_price:.10f}"
    analytics = analytical_gbm_dashboard(current_price, mu, sigma, horizon, simulations, seed_key)
    exp_return = analytics["expected_return"]
    prob_gain = analytics["prob_gain"]
    var5_price = analytics["var5_price"]
    cvar_price = analytics["cvar_price"]
    var_loss_pct = (current_price - var5_price) / current_price
    cvar_loss_pct = (current_price - cvar_price) / current_price
    rr = exp_return / var_loss_pct if var_loss_pct > 0 else 0

    plan_data = get_user_plan()
    plan = plan_data["plan"] if plan_data else "free"
    limits = plan_data["limits"] if plan_data else PLAN_LIMITS["free"]

    asset_name = resolve_asset_name(symbol)
    return jsonify(
        {
            "symbol": symbol,
            "ticker": ticker_display,
            "name": asset_name,
            "exchange": exchange_name,
            "ohlc": records,
            "current_price": current_price,
            "annualized_return": mu,
            "annualized_vol": sigma,
            "expected_return": exp_return,
            "prob_gain": prob_gain,
            "var_loss_pct": var_loss_pct,
            "cvar_loss_pct": cvar_loss_pct,
            "risk_reward": rr,
            "asset_stats": compute_asset_stats(records, timeframe),
            "paths": analytics["paths"],
            "mean_path": analytics["mean_path"],
            "terminal": analytics["terminal"],
            "plan": plan,
            "limits": limits,
            "forecast_fan_allowed": True,
        }
    )


# ---------------------------------------------------------------------------
# Pricing Lab v2 helpers
# ---------------------------------------------------------------------------

# Fallback English messages for validation issues; clients localize via
# message_key (i18n) and display these only when a translation is missing.
_VALIDATION_MSGS = {
    "spot_non_positive": "Spot must be a positive number.",
    "strike_non_positive": "Strike must be a positive number.",
    "vol_non_positive": "Volatility must be above zero.",
    "vol_extreme": "Volatility above 500% is unusual; values are capped at 500%.",
    "maturity_non_positive": "Maturity must be a positive number of years.",
    "rate_out_of_range": "Rate outside the supported range (-5% to 20%).",
    "div_yield_out_of_range": "Dividend yield outside the supported range (-10% to 50%).",
    "missing_number": "A required numeric field is missing or invalid.",
    "v0_non_positive": "V0 (initial variance) must be positive.",
    "kappa_non_positive": "Kappa (mean reversion speed) must be positive.",
    "theta_non_positive": "Theta (long-run variance) must be positive.",
    "xi_negative": "Xi (vol of vol) cannot be negative.",
    "rho_out_of_range": "Rho must be between -1 and 1.",
    "steps_too_small": "Steps must be at least 1.",
    "steps_too_large": "Steps exceed the model limit.",
    "steps_slow": "Large tree — may take several seconds.",
    "jump_lambda_negative": "Jump lambda cannot be negative.",
    "jump_sigma_negative": "Jump sigma cannot be negative.",
    "tenor_non_positive": "Tenor must be positive.",
    "feller_violation": "Feller condition violated: volatility can reach zero.",
}


def _num(fields: dict, key: str, default=None) -> float | None:
    raw = fields.get(key, default)
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return None
    return val if math.isfinite(val) else None


def _fld(fields: dict, key: str, default: float) -> float:
    """_num with an explicit None check — NEVER `_num(...) or default`, which
    silently replaces a legitimate zero input (rate=0, rho=0, spot=0) with the
    default. Returns default only when the field is missing/non-numeric."""
    v = _num(fields, key)
    return default if v is None else v


_NUMERIC_FIELDS = [
    "Spot", "Forward", "Strike", "Rate", "Vol", "Maturity", "Div yield",
    "V0", "Kappa", "Theta", "Xi", "Rho",
    "Jump lambda", "Jump mu", "Jump sigma",
    "Short rate", "Mean rev", "Long run", "Tenor", "Curve pts", "Steps",
]


def _bad_numeric_field(fields: dict) -> str | None:
    """First provided-but-malformed numeric field, or None. Missing fields are
    fine (they default); provided garbage must be a structured 400, not a
    silent default or a 500."""
    for key in _NUMERIC_FIELDS:
        raw = fields.get(key)
        if raw is None:
            continue
        try:
            float(raw)
        except (TypeError, ValueError):
            return key
    return None


def _model_guard(model: str):
    """Auth, model allowlist, burst rate limit, and daily pricing cap shared
    by all pricing endpoints. Returns None when allowed, otherwise 401/402/429."""
    guard = login_required_json()
    if guard:
        return guard
    plan_data = get_user_plan()
    allowed_models = (plan_data["limits"]["pricing_models"] if plan_data else ["black-scholes"])
    if model not in allowed_models:
        return jsonify({
            "blocked": True,
            "plan": plan_data["plan"] if plan_data else "free",
            "message": "This pricing model is not enabled for your account.",
            "available_models": allowed_models,
        }), 402
    uid = session.get("user_id") or 0
    burst_blocked = enforce_rate_limit(
        f"pricing:{uid}",
        limit=30,
        window_seconds=60,
        block_duration=60,
        message="Too many pricing calculations. Please wait {wait} seconds.",
    )
    if burst_blocked:
        return burst_blocked
    return enforce_daily_cap("pricing_refreshes", label="pricing calculations")


def _display_greeks(g: dict) -> dict:
    """Convert engine greek conventions to display conventions:
    vega /100 (per 1 vol point), theta /365 (per day), rho /100 (per 100bp)."""
    out = {}
    for key, val in g.items():
        if val is None:
            out[key] = None
        elif key == "vega":
            out[key] = val / 100.0
        elif key == "theta":
            out[key] = val / 365.0
        elif key == "rho":
            out[key] = val / 100.0
        else:
            out[key] = val
    return out


def _spot_grid(spot: float, lo: float = 0.7, hi: float = 1.3, pts: int = 31) -> list:
    return [float(x) for x in np.linspace(max(1e-6, spot * lo), spot * hi, pts)]


def _leg_pricer(model: str, fields: dict):
    """Build a per-leg option pricer for the selected model using the shared
    fields. Returns price_fn(spot, strike, expiry, call) -> float. Falls back
    to Black-Scholes only for unknown models (never silently for a known one)."""
    from core.pricing_engine import (
        bsm_price, black76_price, crr_price, trinomial_price,
        merton_price, heston_price,
    )
    r = _fld(fields, "Rate", 0.03)
    q = _fld(fields, "Div yield", 0.0)
    sigma = max(_fld(fields, "Vol", 0.25), 1e-9)

    if model == "black":
        def fn(spot, strike, expiry, call):
            return black76_price(spot, strike, r, sigma, expiry, call)
        return fn
    if model == "merton":
        lam = max(_fld(fields, "Jump lambda", 0.0), 0.0)
        mu_j = _fld(fields, "Jump mu", 0.0)
        sig_j = max(_fld(fields, "Jump sigma", 0.0), 0.0)

        def fn(spot, strike, expiry, call):
            return merton_price(spot, strike, r, sigma, expiry, call, q, lam, mu_j, sig_j)
        return fn
    if model == "heston":
        v0 = max(_fld(fields, "V0", 0.04), 1e-8)
        kappa = max(_fld(fields, "Kappa", 1.5), 1e-6)
        theta = max(_fld(fields, "Theta", 0.04), 1e-8)
        xi = max(_fld(fields, "Xi", 0.3), 0.0)
        rho = min(max(_fld(fields, "Rho", -0.7), -0.999), 0.999)

        def fn(spot, strike, expiry, call):
            return heston_price(spot, strike, r, expiry, v0, kappa, theta, xi, rho, call, q)
        return fn
    if model in ("binomial", "trinomial"):
        steps = int(max(1, min(_fld(fields, "Steps", 50), 500)))
        american = str(fields.get("Style", "American")).lower() == "american"
        pricer = crr_price if model == "binomial" else trinomial_price

        def fn(spot, strike, expiry, call):
            return pricer(spot, strike, r, sigma, expiry, steps, call, american, q)
        return fn

    def fn(spot, strike, expiry, call):
        return bsm_price(spot, strike, r, sigma, expiry, call, q)
    return fn


def _build_pricing_response(model: str, fields: dict, warnings: list, started: float):
    """Core pricing dispatch. Returns the full additive response dict.
    Raises ValueError on invalid parameters."""
    import time
    from core.pricing_engine import (
        bsm_price, bsm_greeks, bsm_iv, bsm_intrinsic,
        black76_price, black76_greeks, black76_iv,
        crr_converged_price, crr_american_boundary,
        trinomial_price, merton_price, merton_greeks,
        heston_price, heston_greeks, _bump_greeks,
        vasicek_bond_price,
    )
    from scipy.optimize import brentq

    call = str(fields.get("Option", "Call")).lower() != "put"
    greek_conventions = {"vega": "per 1 vol point", "theta": "per day", "rho": "per 100bp"}
    response: dict = {}

    if model in {"black-scholes", "black"}:
        is_forward = model == "black"
        s = _fld(fields, "Forward" if is_forward else "Spot", 100)
        k = _fld(fields, "Strike", 105)
        r = _fld(fields, "Rate", 0.03)
        sigma = max(_fld(fields, "Vol", 0.25), 1e-9)
        t = max(_fld(fields, "Maturity", 1.0), 1e-9)
        q = _fld(fields, "Div yield", 0.0)
        if is_forward:
            price = black76_price(s, k, r, sigma, t, call)
            g = _display_greeks(black76_greeks(s, k, r, sigma, t, call))
            iv = black76_iv(price, s, k, r, t, call)
            intrinsic = bsm_intrinsic(s, k, call)
        else:
            price = bsm_price(s, k, r, sigma, t, call, q)
            g = _display_greeks(bsm_greeks(s, k, r, sigma, t, call, q))
            iv = bsm_iv(price, s, k, r, t, call, q)
            intrinsic = bsm_intrinsic(s, k, call)
        spot_series = _spot_grid(s)
        price_series = [
            (black76_price(x, k, r, sigma, t, call) if is_forward else bsm_price(x, k, r, sigma, t, call, q))
            for x in spot_series
        ]
        matrix_spot = _spot_grid(s, 0.8, 1.2, 21)
        matrix = {"spot": matrix_spot}
        for key in ("delta", "gamma", "vega", "theta", "rho"):
            matrix[key] = []
        matrix["iv"] = []
        for x in matrix_spot:
            gx = black76_greeks(x, k, r, sigma, t, call) if is_forward else bsm_greeks(x, k, r, sigma, t, call, q)
            gxd = _display_greeks(gx)
            px = black76_price(x, k, r, sigma, t, call) if is_forward else bsm_price(x, k, r, sigma, t, call, q)
            for key in ("delta", "gamma", "vega", "theta", "rho"):
                matrix[key].append(gxd[key])
            try:
                matrix["iv"].append(
                    (black76_iv(px, x, k, r, t, call) if is_forward else bsm_iv(px, x, k, r, t, call, q))
                )
            except ValueError:
                matrix["iv"].append(None)
        response.update({
            "price": price, "intrinsic": intrinsic, "time_value": price - intrinsic,
            "iv": iv, "greeks_matrix": matrix,
            "delta": g["delta"], "gamma": g["gamma"], "vega": g["vega"],
            "theta": g["theta"], "rho": g["rho"],
            "vanna": g["vanna"], "volga": g["volga"], "charm": g["charm"],
            "color": g["color"], "speed": g["speed"], "zomma": g["zomma"],
            "spot_series": spot_series, "price_series": price_series,
            "exercise_boundary": None, "curve": None,
        })

    elif model in {"binomial", "trinomial"}:
        s = _fld(fields, "Spot", 100)
        k = _fld(fields, "Strike", 100)
        r = _fld(fields, "Rate", 0.03)
        sigma = max(_fld(fields, "Vol", 0.25), 1e-9)
        t = max(_fld(fields, "Maturity", 1.0), 1e-9)
        steps = int(max(1, min(_fld(fields, "Steps", 50), 2000)))
        q = _fld(fields, "Div yield", 0.0)
        american = str(fields.get("Style", "American")).lower() == "american"
        if model == "binomial":
            def pricer(sp, st, rr, vv, tt, cc, qq):
                return crr_converged_price(sp, st, rr, vv, tt, steps, cc, american, qq)
        else:
            def pricer(sp, st, rr, vv, tt, cc, qq):
                return trinomial_price(sp, st, rr, vv, tt, steps, cc, american, qq)
        price = pricer(s, k, r, sigma, t, call, q)
        g = _display_greeks(_bump_greeks(pricer, s, k, r, sigma, t, call, q, gamma_bump=0.04))
        try:
            # The CRR risk-neutral probability p stays in [0,1] only when
            # sigma*sqrt(dt) >= |r-q|*dt — lower the bracket accordingly.
            # (No arbitrary 1% floor: r=q=0 trees are valid down to ~0 vol.)
            lo = max(1e-4, abs(r - q) * math.sqrt(t / steps) * 1.05)
            iv = float(brentq(lambda vv: pricer(s, k, r, max(vv, 1e-9), t, call, q) - price,
                              lo, 5.0, xtol=1e-8, maxiter=100))
        except ValueError:
            iv = None
        intrinsic = bsm_intrinsic(s, k, call)
        spot_series = _spot_grid(s)
        price_series = [pricer(x, k, r, sigma, t, call, q) for x in spot_series]
        boundary = None
        if american and model == "binomial":
            boundary = crr_american_boundary(s, k, r, sigma, t, steps, call, q)
        response.update({
            "price": price, "intrinsic": intrinsic, "time_value": price - intrinsic,
            "iv": iv, "greeks_matrix": None, "exercise_boundary": boundary, "curve": None,
            "delta": g["delta"], "gamma": g["gamma"], "vega": g["vega"],
            "theta": g["theta"], "rho": g["rho"],
            "vanna": None, "volga": None, "charm": None, "color": None, "speed": None, "zomma": None,
            "spot_series": spot_series, "price_series": price_series,
        })

    elif model == "heston":
        s = _fld(fields, "Spot", 100)
        k = _fld(fields, "Strike", 100)
        r = _fld(fields, "Rate", 0.03)
        t = max(_fld(fields, "Maturity", 1.0), 1e-9)
        v0 = max(_fld(fields, "V0", 0.04), 1e-8)
        kappa = max(_fld(fields, "Kappa", 1.5), 1e-6)
        theta = max(_fld(fields, "Theta", 0.04), 1e-8)
        xi = max(_fld(fields, "Xi", 0.3), 0.0)
        rho = min(max(_fld(fields, "Rho", -0.7), -0.999), 0.999)
        q = _fld(fields, "Div yield", 0.0)

        price = heston_price(s, k, r, t, v0, kappa, theta, xi, rho, call, q)
        g = _display_greeks(heston_greeks(s, k, r, t, v0, kappa, theta, xi, rho, call, q))
        try:
            iv = float(brentq(lambda vv: heston_price(s, k, r, t, max(vv * vv, 1e-10), kappa, theta, xi, rho, call, q) - price,
                              1e-4, 5.0, xtol=1e-7, maxiter=100))
        except ValueError:
            iv = None
        intrinsic = bsm_intrinsic(s, k, call)
        spot_series = _spot_grid(s)
        price_series = [heston_price(x, k, r, t, v0, kappa, theta, xi, rho, call, q) for x in spot_series]
        response.update({
            "price": price, "intrinsic": intrinsic, "time_value": price - intrinsic,
            "iv": iv, "greeks_matrix": None, "exercise_boundary": None, "curve": None,
            "delta": g["delta"], "gamma": g["gamma"], "vega": g["vega"],
            "theta": g["theta"], "rho": g["rho"],
            "vanna": None, "volga": None, "charm": None, "color": None, "speed": None, "zomma": None,
            "spot_series": spot_series, "price_series": price_series,
        })

    elif model == "merton":
        s = _fld(fields, "Spot", 100)
        k = _fld(fields, "Strike", 100)
        r = _fld(fields, "Rate", 0.03)
        sigma = max(_fld(fields, "Vol", 0.22), 1e-9)
        t = max(_fld(fields, "Maturity", 1.0), 1e-9)
        q = _fld(fields, "Div yield", 0.0)
        lam = max(_fld(fields, "Jump lambda", 0.0), 0.0)
        mu_j = _fld(fields, "Jump mu", 0.0)
        sig_j = max(_fld(fields, "Jump sigma", 0.0), 0.0)

        def merton_price_fn(sp, st, rr, vv, tt, cc, qq):
            return merton_price(sp, st, rr, vv, tt, cc, qq, lam, mu_j, sig_j)

        price = merton_price_fn(s, k, r, sigma, t, call, q)
        g = _display_greeks(merton_greeks(s, k, r, sigma, t, call, q, lam, mu_j, sig_j))
        try:
            iv = float(brentq(lambda vv: merton_price_fn(s, k, r, max(vv, 1e-9), t, call, q) - price,
                              1e-4, 5.0, xtol=1e-8, maxiter=100))
        except ValueError:
            iv = None
        intrinsic = bsm_intrinsic(s, k, call)
        spot_series = _spot_grid(s)
        price_series = [merton_price_fn(x, k, r, sigma, t, call, q) for x in spot_series]
        matrix_spot = _spot_grid(s, 0.8, 1.2, 21)
        matrix = {"spot": matrix_spot, "iv": []}
        for key in ("delta", "gamma", "vega", "theta", "rho"):
            matrix[key] = []
        for x in matrix_spot:
            gx = _display_greeks(merton_greeks(x, k, r, sigma, t, call, q, lam, mu_j, sig_j))
            px = merton_price_fn(x, k, r, sigma, t, call, q)
            for key in ("delta", "gamma", "vega", "theta", "rho"):
                matrix[key].append(gx[key])
            try:
                matrix["iv"].append(float(brentq(lambda vv: merton_price_fn(x, k, r, max(vv, 1e-9), t, call, q) - px,
                                                 1e-4, 5.0, xtol=1e-8, maxiter=100)))
            except ValueError:
                matrix["iv"].append(None)
        response.update({
            "price": price, "intrinsic": intrinsic, "time_value": price - intrinsic,
            "iv": iv, "greeks_matrix": matrix, "exercise_boundary": None, "curve": None,
            "delta": g["delta"], "gamma": g["gamma"], "vega": g["vega"],
            "theta": g["theta"], "rho": g["rho"],
            "vanna": None, "volga": None, "charm": None, "color": None, "speed": None, "zomma": None,
            "spot_series": spot_series, "price_series": price_series,
        })

    elif model == "rates":
        r0 = _fld(fields, "Short rate", 0.03)
        kappa = max(_fld(fields, "Mean rev", 0.8), 1e-6)
        theta = _fld(fields, "Long run", 0.04)
        xi = max(_fld(fields, "Vol", 0.015), 0.0)
        tenor = max(_fld(fields, "Tenor", 5.0), 1e-6)
        curve_pts = int(max(2, min(_fld(fields, "Curve pts", 20), 100)))
        tenors = [float(x) for x in np.linspace(0.0, tenor, curve_pts)]
        discounts = [vasicek_bond_price(r0, kappa, theta, xi, 0.0, max(x, 1e-6)) for x in tenors]
        # Zero rate at t=0 is the short rate r0 by construction (limit as t->0);
        # naive -ln(D)/max(t, 1e-9) at the first knot produces a spurious ~3000% spike.
        zero_rates = [r0 if x <= 1e-9 else -math.log(d) / x for x, d in zip(tenors, discounts)]
        forwards = []
        for i, x in enumerate(tenors):
            if x <= 1e-9:
                forwards.append(zero_rates[1] if len(zero_rates) > 1 else 0.0)
            else:
                h = max(tenor * 1e-4, 1e-6)
                p_lo = vasicek_bond_price(r0, kappa, theta, xi, 0.0, max(x - h, 1e-6))
                p_hi = vasicek_bond_price(r0, kappa, theta, xi, 0.0, x + h)
                forwards.append((math.log(p_lo) - math.log(p_hi)) / (2 * h))
        price = discounts[-1]
        response.update({
            "price": price, "intrinsic": None, "time_value": None,
            "iv": None, "greeks_matrix": None, "exercise_boundary": None,
            "curve": {"tenors": tenors, "discount_factors": discounts,
                      "zero_rates": zero_rates, "forwards": forwards},
            "delta": 0.0, "gamma": 0.0, "vega": 0.0, "theta": 0.0, "rho": 0.0,
            "vanna": None, "volga": None, "charm": None, "color": None, "speed": None, "zomma": None,
            "spot_series": tenors, "price_series": discounts,
        })

    else:
        raise ValueError(f"Unsupported pricing model: {model}")

    response["warnings"] = warnings
    response["meta"] = {
        "model": model,
        "elapsed_ms": round((time.time() - started) * 1000, 1),
        "greek_conventions": greek_conventions,
    }
    return response


@quant_bp.post("/api/pricing")
def pricing():
    guard = login_required_json()
    if guard:
        return guard

    payload = request.get_json(force=True) or {}
    model = str(payload.get("model", "black-scholes"))

    blocked = _model_guard(model)
    if blocked:
        return blocked

    fields = payload.get("fields") or {}
    if not isinstance(fields, dict):
        return bad_request("Invalid 'fields' parameter: expected an object.", 400)
    bad_field = _bad_numeric_field(fields)
    if bad_field:
        return bad_request(f"Invalid value for field '{bad_field}'.", 400)

    import time
    started = time.time()

    # Structured validation (errors block, warnings surface in the response)
    from core.pricing_engine import validate_pricing_inputs
    issues = validate_pricing_inputs(model, fields)
    errors = [i for i in issues if i["level"] == "error"]
    if errors:
        msg = _VALIDATION_MSGS.get(errors[0]["code"], "Invalid input parameters.")
        return jsonify({"error": msg, "errors": issues}), 400
    warnings = [i for i in issues if i["level"] == "warning"]

    try:
        response = _build_pricing_response(model, fields, warnings, started)
    except (ValueError, TypeError, KeyError, ZeroDivisionError):
        return bad_request("Invalid input parameters.", 400)
    except Exception:
        current_app.logger.exception("Pricing calculation failed for model %s", model)
        return bad_request("An internal error occurred during pricing.", 500)

    return jsonify(response)


@quant_bp.post("/api/pricing/payoff")
def pricing_payoff():
    """Multi-leg strategy payoff diagram. Legs: [{side: buy|sell, type:
    call|put|stock, strike, expiry, qty}]. Prices each option leg with the
    selected model (shared fields), evaluates payoff over a spot scan, and
    returns per-leg curves + summary (net cost, max profit/loss, breakevens,
    probability of profit)."""
    import time
    from core.pricing_engine import mc_terminal_distribution
    guard = login_required_json()
    if guard:
        return guard
    payload = request.get_json(force=True) or {}
    model = str(payload.get("model", "black-scholes"))
    blocked = _model_guard(model)
    if blocked:
        return blocked
    fields = payload.get("fields") or {}
    if not isinstance(fields, dict):
        return bad_request("Invalid 'fields' parameter: expected an object.", 400)
    bad_field = _bad_numeric_field(fields)
    if bad_field:
        return bad_request(f"Invalid value for field '{bad_field}'.", 400)
    legs = payload.get("legs") or []
    if not isinstance(legs, list) or not (1 <= len(legs) <= 8):
        return bad_request("Provide between 1 and 8 legs.", 400)

    started = time.time()
    try:
        spot = _fld(fields, "Spot", 100)
        if fields.get("Spot") is None and fields.get("Forward") is not None:
            spot = _fld(fields, "Forward", 100)
        points = int(min(max(payload.get("points", 241), 81), 401))
        lo = float(payload.get("spot_lo", 0.4))
        hi = float(payload.get("spot_hi", 2.5))
        spots = [float(x) for x in np.linspace(max(1e-6, spot * lo), spot * hi, points)]
        leg_pricer = _leg_pricer(model, fields)

        leg_results = []
        total_payoff = np.zeros(points)
        net_cost = 0.0
        leg_payoff_fns = []
        expiries = []
        for idx, leg in enumerate(legs):
            side = 1.0 if str(leg.get("side", "buy")).lower() == "buy" else -1.0
            ltype = str(leg.get("type", "call")).lower()
            qty = float(leg.get("qty", 1))
            if qty <= 0 or qty > 100:
                return bad_request(f"Leg {idx + 1}: quantity must be between 1 and 100.", 400)
            if ltype == "stock":
                entry = float(leg.get("strike", spot))
                curve = [side * qty * (x - entry) for x in spots]
                leg_payoff_fns.append(lambda x, entry=entry, side=side, qty=qty: side * qty * (x - entry))
                leg_results.append({"label": f"{'Buy' if side > 0 else 'Sell'} Stock",
                                    "type": "stock", "qty": qty, "x": spots, "y": curve,
                                    "price": entry, "needs_pricing": False})
            else:
                is_call = ltype != "put"
                strike = float(leg.get("strike", spot))
                expiry = float(leg.get("expiry", 1.0))
                expiries.append(expiry)
                if strike <= 0 or expiry <= 0:
                    return bad_request(f"Leg {idx + 1}: strike and expiry must be positive.", 400)
                try:
                    leg_price = leg_pricer(spot, strike, expiry, is_call)
                except ValueError:
                    return bad_request(f"Leg {idx + 1}: invalid option parameters.", 400)
                net_cost += side * qty * leg_price
                curve = [side * qty * ((max(0.0, x - strike) if is_call else max(0.0, strike - x)) - leg_price) for x in spots]
                leg_payoff_fns.append(
                    lambda x, strike=strike, is_call=is_call, leg_price=leg_price, side=side, qty=qty:
                    side * qty * ((max(0.0, x - strike) if is_call else max(0.0, strike - x)) - leg_price)
                )
                leg_results.append({"label": f"{'Buy' if side > 0 else 'Sell'} {'Call' if is_call else 'Put'} {strike:g}",
                                    "type": "call" if is_call else "put", "strike": strike,
                                    "expiry": expiry, "qty": qty, "x": spots, "y": curve,
                                    "price": leg_price, "needs_pricing": False})
            total_payoff = total_payoff + np.array(curve)

        def total_payoff_at(x: float) -> float:
            return float(sum(fn(x) for fn in leg_payoff_fns))

        # Summary analytics
        total = total_payoff.tolist()
        # Exact extrema: the piecewise-linear payoff attains its max/min at a leg
        # strike (kink) or at the domain ends — never sample-only the grid, which
        # can miss the exact ATM kink (e.g. a straddle's max loss at S == K).
        critical = [lo * spot, hi * spot]
        for leg in legs:
            if str(leg.get("type", "call")).lower() != "stock":
                kink = float(leg.get("strike", spot))
                if lo * spot <= kink <= hi * spot:
                    critical.append(kink)
        values_at_critical = [total_payoff_at(x) for x in critical]
        max_profit = float(max(values_at_critical))
        max_loss = float(min(values_at_critical))
        breakevens = []
        for i in range(1, len(total)):
            if (total[i - 1] <= 0 < total[i]) or (total[i - 1] >= 0 > total[i]):
                if total[i] != total[i - 1]:
                    frac = (0 - total[i - 1]) / (total[i] - total[i - 1])
                    breakevens.append(spots[i - 1] + frac * (spots[i] - spots[i - 1]))
        multi_expiry = len({round(e, 6) for e in expiries}) > 1
    except (ValueError, TypeError, ZeroDivisionError):
        return bad_request("Invalid input parameters.", 400)

    # Probability of profit from the model's terminal distribution (fast MC);
    # uses the same leg premiums that built the payoff curves. For multi-expiry
    # strategies the payoff is evaluated at the LATEST expiry (approximation,
    # flagged in the summary).
    prob_profit = None
    try:
        mc_fields = dict(fields)
        mc_fields["Maturity"] = max([float(leg.get("expiry", 1.0)) for leg in legs] + [1e-6])
        dist = mc_terminal_distribution(model if model != "rates" else "black-scholes", mc_fields, paths=8000)
        term = dist["terminal"]
        premiums = [lr.get("price") if lr.get("type") != "stock" else 0.0 for lr in leg_results]

        def leg_payoff(price_t: float, idx: int) -> float:
            leg = legs[idx]
            side = 1.0 if str(leg.get("side", "buy")).lower() == "buy" else -1.0
            qty = float(leg.get("qty", 1))
            if str(leg.get("type", "call")).lower() == "stock":
                return side * qty * (price_t - float(leg.get("strike", spot)))
            strike = float(leg.get("strike", spot))
            is_call = str(leg.get("type", "call")).lower() != "put"
            intrinsic = max(0.0, price_t - strike) if is_call else max(0.0, strike - price_t)
            return side * qty * (intrinsic - premiums[idx])

        prob_profit = float(np.mean([sum(leg_payoff(p_t, i) for i in range(len(legs))) > 0 for p_t in term]))
    except Exception as exc:
        # prob_profit stays absent from the response — say so instead of
        # silently shipping degraded analytics.
        logging.getLogger(__name__).warning(
            "probability-profit estimation failed for model %r: %s",
            request.get_json(silent=True).get("model", "?") if request.get_json(silent=True) else "?",
            exc,
        )

    return jsonify({
        "spots": spots,
        "payoff": total,
        "legs": leg_results,
        "summary": {
            "net_cost": net_cost,
            "max_profit": max_profit,
            "max_loss": max_loss,
            "breakevens": [float(b) for b in breakevens],
            "prob_profit": prob_profit,
            "multi_expiry": multi_expiry,
        },
        "meta": {"model": model, "elapsed_ms": round((time.time() - started) * 1000, 1)},
    })


@quant_bp.post("/api/pricing/convergence")
def pricing_convergence():
    """Lattice convergence: price vs steps for binomial/trinomial, with the
    Black-Scholes closed-form benchmark for comparison."""
    import time
    from core.pricing_engine import bsm_price, crr_price, trinomial_price
    guard = login_required_json()
    if guard:
        return guard
    payload = request.get_json(force=True) or {}
    model = str(payload.get("model", "binomial"))
    if model not in {"binomial", "trinomial"}:
        return bad_request("Convergence chart requires model 'binomial' or 'trinomial'.", 400)
    blocked = _model_guard(model)
    if blocked:
        return blocked
    fields = payload.get("fields") or {}
    if not isinstance(fields, dict):
        return bad_request("Invalid 'fields' parameter: expected an object.", 400)
    bad_field = _bad_numeric_field(fields)
    if bad_field:
        return bad_request(f"Invalid value for field '{bad_field}'.", 400)
    started = time.time()
    try:
        s = _fld(fields, "Spot", 100)
        k = _fld(fields, "Strike", 100)
        r = _fld(fields, "Rate", 0.03)
        sigma = max(_fld(fields, "Vol", 0.25), 1e-9)
        t = max(_fld(fields, "Maturity", 1.0), 1e-9)
        q = _fld(fields, "Div yield", 0.0)
        call = str(fields.get("Option", "Call")).lower() != "put"
        american = str(fields.get("Style", "American")).lower() == "american"
        ns = payload.get("ns") or [10, 20, 50, 100, 200, 500, 1000]
        ns = [int(n) for n in ns if 2 <= int(n) <= 2000][:12]
        if not ns:
            return bad_request("Provide step counts between 2 and 2000.", 400)
    except (ValueError, TypeError):
        return bad_request("Invalid input parameters.", 400)
    try:
        pricer = crr_price if model == "binomial" else trinomial_price
        prices = [pricer(s, k, r, sigma, t, n, call, american, q) for n in ns]
        bs = bsm_price(s, k, r, sigma, t, call, q)
    except (ValueError, TypeError, ZeroDivisionError):
        return bad_request("Invalid input parameters.", 400)
    return jsonify({
        "model": model, "ns": ns, "prices": prices, "bs": bs,
        "meta": {"elapsed_ms": round((time.time() - started) * 1000, 1)},
    })


@quant_bp.post("/api/pricing/surface")
def pricing_surface():
    """Greeks surface: greek value across spot x DTE grid (for heatmaps /
    contour plots)."""
    import time
    from core.pricing_engine import (
        bsm_greeks, black76_greeks, crr_price, trinomial_price,
        heston_greeks, merton_greeks, _bump_greeks,
    )
    guard = login_required_json()
    if guard:
        return guard
    payload = request.get_json(force=True) or {}
    model = str(payload.get("model", "black-scholes"))
    if model == "rates":
        return bad_request("The rates model does not expose a Greeks surface.", 400)
    blocked = _model_guard(model)
    if blocked:
        return blocked
    fields = payload.get("fields") or {}
    if not isinstance(fields, dict):
        return bad_request("Invalid 'fields' parameter: expected an object.", 400)
    bad_field = _bad_numeric_field(fields)
    if bad_field:
        return bad_request(f"Invalid value for field '{bad_field}'.", 400)
    greek = str(payload.get("greek", "delta"))
    if greek not in {"delta", "gamma", "vega", "theta", "rho"}:
        return bad_request("greek must be one of delta, gamma, vega, theta, rho.", 400)
    started = time.time()
    try:
        s = _fld(fields, "Spot", 100)
        k = _fld(fields, "Strike", 100)
        r = _fld(fields, "Rate", 0.03)
        sigma = max(_fld(fields, "Vol", 0.25), 1e-9)
        max(_fld(fields, "Maturity", 1.0), 1e-9)
        q = _fld(fields, "Div yield", 0.0)
        call = str(fields.get("Option", "Call")).lower() != "put"
        american = str(fields.get("Style", "American")).lower() == "american"
        steps = int(max(1, min(_fld(fields, "Steps", 50), 500)))

        heavy = model == "heston"
        spot_pts = min(int(payload.get("spot_pts", 7 if heavy else 9)), 15)
        dtes = payload.get("dtes") or ([7, 30, 60, 180, 365] if heavy else [7, 30, 60, 90, 180, 365])
        dtes = [int(d) for d in dtes if 1 <= int(d) <= 3650][:8]
        spot_grid = [float(x) for x in np.linspace(s * 0.7, s * 1.3, max(3, spot_pts))]
    except (ValueError, TypeError):
        return bad_request("Invalid input parameters.", 400)

    # Model params for the greeks evaluation — clamp exactly like the main
    # /api/pricing endpoint (value-range violations must 400, not 500).
    jlam = max(_fld(fields, "Jump lambda", 0.0), 0.0)
    jmu = _fld(fields, "Jump mu", 0.0)
    jsig = max(_fld(fields, "Jump sigma", 0.0), 0.0)
    hv0 = max(_fld(fields, "V0", 0.04), 1e-8)
    hk = max(_fld(fields, "Kappa", 1.5), 1e-6)
    hth = max(_fld(fields, "Theta", 0.04), 1e-8)
    hxi = max(_fld(fields, "Xi", 0.3), 0.0)
    hrho = min(max(_fld(fields, "Rho", -0.7), -0.999), 0.999)

    def greeks_at(spot_i, dte):
        mat = dte / 365.0
        if model == "black-scholes":
            return bsm_greeks(spot_i, k, r, sigma, mat, call, q)
        if model == "black":
            return black76_greeks(spot_i, k, r, sigma, mat, call)
        if model == "merton":
            return merton_greeks(spot_i, k, r, sigma, mat, call, q, jlam, jmu, jsig)
        if model == "heston":
            return heston_greeks(spot_i, k, r, mat, hv0, hk, hth, hxi, hrho, call, q)
        pricer = crr_price if model == "binomial" else trinomial_price
        return _bump_greeks(lambda sp, st, rr, vv, tt, cc, qq: pricer(sp, st, rr, vv, tt, steps, cc, american, qq),
                            spot_i, k, r, sigma, mat, call, q, gamma_bump=0.04)

    z = []
    try:
        for dte in dtes:
            row = []
            for spot_i in spot_grid:
                g = greeks_at(spot_i, dte)
                val = g.get(greek)
                if greek == "vega":
                    val = None if val is None else val / 100.0
                elif greek == "theta":
                    val = None if val is None else val / 365.0
                elif greek == "rho":
                    val = None if val is None else val / 100.0
                row.append(None if val is None else round(val, 6))
            z.append(row)
    except (ValueError, TypeError, ZeroDivisionError):
        return bad_request("Invalid input parameters.", 400)
    return jsonify({
        "greek": greek, "spot": spot_grid, "dtes": dtes, "z": z,
        "meta": {"model": model, "elapsed_ms": round((time.time() - started) * 1000, 1)},
    })


@quant_bp.post("/api/pricing/volsurface")
def pricing_volsurface():
    """Implied volatility surface: IV across strike x tenor, inverted from the
    selected model's prices. Heston is capped to a 5x3 grid for latency."""
    import time
    from core.pricing_engine import bsm_price, black76_price, merton_price, heston_price
    from scipy.optimize import brentq
    guard = login_required_json()
    if guard:
        return guard
    payload = request.get_json(force=True) or {}
    model = str(payload.get("model", "black-scholes"))
    if model not in {"black-scholes", "black", "merton", "heston"}:
        return bad_request("Vol surface requires black-scholes, black, merton or heston.", 400)
    blocked = _model_guard(model)
    if blocked:
        return blocked
    fields = payload.get("fields") or {}
    if not isinstance(fields, dict):
        return bad_request("Invalid 'fields' parameter: expected an object.", 400)
    bad_field = _bad_numeric_field(fields)
    if bad_field:
        return bad_request(f"Invalid value for field '{bad_field}'.", 400)
    started = time.time()
    try:
        s = _fld(fields, "Spot", 100)
        _fld(fields, "Strike", 100)
        r = _fld(fields, "Rate", 0.03)
        max(_fld(fields, "Maturity", 1.0), 1e-9)
        q = _fld(fields, "Div yield", 0.0)
        call = str(fields.get("Option", "Call")).lower() != "put"

        heavy = model == "heston"
        strikes = payload.get("strikes") or [float(x) for x in np.linspace(s * 0.85, s * 1.15, 5 if heavy else 7)]
        tenors = payload.get("tenors") or ([0.25, 0.5, 1.0] if heavy else [0.25, 0.5, 1.0, 2.0])
        strikes = [float(x) for x in strikes[:7]]
        tenors = [float(x) for x in tenors[:4]]
        ref_vol = _fld(fields, "Vol", 0.25 if model != "heston" else 0.2)
    except (ValueError, TypeError):
        return bad_request("Invalid input parameters.", 400)

    def price_fn(spot_i, strike_i, vol_i, tenor_i):
        if model == "black-scholes":
            return bsm_price(spot_i, strike_i, r, vol_i, tenor_i, call, q)
        if model == "black":
            return black76_price(spot_i, strike_i, r, vol_i, tenor_i, call)
        if model == "merton":
            return merton_price(spot_i, strike_i, r, vol_i, tenor_i, call, q,
                                max(_fld(fields, "Jump lambda", 0.0), 0.0),
                                _fld(fields, "Jump mu", 0.0),
                                max(_fld(fields, "Jump sigma", 0.0), 0.0))
        return heston_price(spot_i, strike_i, r, tenor_i, max(vol_i * vol_i, 1e-10),
                            max(_fld(fields, "Kappa", 1.5), 1e-6),
                            max(_fld(fields, "Theta", 0.04), 1e-8),
                            max(_fld(fields, "Xi", 0.3), 0.0),
                            min(max(_fld(fields, "Rho", -0.7), -0.999), 0.999), call, q)

    iv_grid = []
    for tenor in tenors:
        row = []
        for strike_i in strikes:
            try:
                target = price_fn(s, strike_i, ref_vol, tenor)
                row.append(float(brentq(lambda vv: price_fn(s, strike_i, max(vv, 1e-4), tenor) - target,
                                        1e-4, 5.0, xtol=1e-6, maxiter=100)))
            except (ValueError, RuntimeError):
                row.append(None)
        iv_grid.append(row)
    return jsonify({
        "strikes": strikes, "tenors": tenors, "iv": iv_grid,
        "meta": {"model": model, "elapsed_ms": round((time.time() - started) * 1000, 1)},
    })


@quant_bp.post("/api/pricing/distribution")
def pricing_distribution():
    """Monte-Carlo terminal price distribution with VaR/CVaR overlays."""
    import time
    from core.pricing_engine import mc_terminal_distribution, var_cvar
    guard = login_required_json()
    if guard:
        return guard
    payload = request.get_json(force=True) or {}
    model = str(payload.get("model", "black-scholes"))
    if model == "rates":
        return bad_request("The rates model has no underlying distribution.", 400)
    blocked = _model_guard(model)
    if blocked:
        return blocked
    fields = payload.get("fields") or {}
    if not isinstance(fields, dict):
        return bad_request("Invalid 'fields' parameter: expected an object.", 400)
    bad_field = _bad_numeric_field(fields)
    if bad_field:
        return bad_request(f"Invalid value for field '{bad_field}'.", 400)
    started = time.time()
    try:
        paths = int(min(max(payload.get("paths", 30000), 5000), 100000))
        level = float(payload.get("level", 0.05))
    except (ValueError, TypeError):
        return bad_request("Invalid input parameters.", 400)
    if not (0.01 <= level <= 0.25):
        return bad_request("level must be between 0.01 and 0.25.", 400)
    dist = mc_terminal_distribution(model, fields, paths=paths)
    term = dist["terminal"]
    vc = var_cvar(term, level)
    counts, edges = np.histogram(term, bins=60)
    spot0 = _fld(fields, "Spot", 100)
    strike0 = _fld(fields, "Strike", spot0)
    call = str(fields.get("Option", "Call")).lower() != "put"
    price0 = _fld(fields, "_price", 0.0)  # optional: current model price for P(profit)
    prob_itm = float(np.mean(term > strike0)) if call else float(np.mean(term < strike0))
    if price0 > 0:
        prob_profit = float(np.mean(term > strike0 + price0)) if call else float(np.mean(term < strike0 - price0))
    else:
        prob_profit = None
    return jsonify({
        "bins": [float((edges[i] + edges[i + 1]) / 2) for i in range(len(edges) - 1)],
        "counts": [int(c) for c in counts],
        "mean": dist["mean"],
        "var": vc["var"],
        "cvar": vc["cvar"],
        "prob_gain": float(np.mean(term > spot0)),
        "prob_itm": prob_itm,
        "prob_profit": prob_profit,
        "level": level,
        "n": int(len(term)),
        "meta": {"model": model, "elapsed_ms": round((time.time() - started) * 1000, 1)},
    })


@quant_bp.post("/api/pricing/batch")
def pricing_batch():
    """Batch-price multiple option specs (strategy legs) with one request.
    specs: [{strike, expiry, option, qty}] — returns per-spec price + Greeks."""
    import time
    from core.pricing_engine import (
        bsm_price, bsm_greeks, black76_price, black76_greeks,
        crr_price, trinomial_price, merton_price, merton_greeks,
        heston_price, heston_greeks, _bump_greeks,
    )
    guard = login_required_json()
    if guard:
        return guard
    payload = request.get_json(force=True) or {}
    model = str(payload.get("model", "black-scholes"))
    blocked = _model_guard(model)
    if blocked:
        return blocked
    fields = payload.get("fields") or {}
    specs = payload.get("specs") or []
    if not isinstance(specs, list) or not (1 <= len(specs) <= 12):
        return bad_request("Provide between 1 and 12 specs.", 400)
    started = time.time()
    s = _fld(fields, "Spot", 100)
    r = _fld(fields, "Rate", 0.03)
    sigma = max(_fld(fields, "Vol", 0.25), 1e-9)
    q = _fld(fields, "Div yield", 0.0)
    results = []
    for spec in specs:
        try:
            strike = float(spec.get("strike", s))
            expiry = max(float(spec.get("expiry", 1.0)), 1e-6)
            call = str(spec.get("option", "Call")).lower() != "put"
            if model == "black-scholes":
                price = bsm_price(s, strike, r, sigma, expiry, call, q)
                g = _display_greeks(bsm_greeks(s, strike, r, sigma, expiry, call, q))
            elif model == "black":
                price = black76_price(s, strike, r, sigma, expiry, call)
                g = _display_greeks(black76_greeks(s, strike, r, sigma, expiry, call))
            elif model == "merton":
                price = merton_price(s, strike, r, sigma, expiry, call, q,
                                     _fld(fields, "Jump lambda", 0.0),
                                     _fld(fields, "Jump mu", 0.0),
                                     _fld(fields, "Jump sigma", 0.0))
                g = _display_greeks(merton_greeks(s, strike, r, sigma, expiry, call, q,
                                                  _fld(fields, "Jump lambda", 0.0),
                                                  _fld(fields, "Jump mu", 0.0),
                                                  _fld(fields, "Jump sigma", 0.0)))
            elif model == "heston":
                v0 = _fld(fields, "V0", 0.04)
                kappa = _fld(fields, "Kappa", 1.5)
                theta = _fld(fields, "Theta", 0.04)
                xi = _fld(fields, "Xi", 0.3)
                rho = _fld(fields, "Rho", -0.7)
                price = heston_price(s, strike, r, expiry, v0, kappa, theta, xi, rho, call, q)
                g = _display_greeks(heston_greeks(s, strike, r, expiry, v0, kappa, theta, xi, rho, call, q))
            elif model in {"binomial", "trinomial"}:
                steps = int(max(1, min(_fld(fields, "Steps", 50), 500)))
                american = str(fields.get("Style", "American")).lower() == "american"
                pricer = crr_price if model == "binomial" else trinomial_price
                price = pricer(s, strike, r, sigma, expiry, steps, call, american, q)
                g = _display_greeks(_bump_greeks(pricer, s, strike, r, sigma, expiry, call, q, gamma_bump=0.04))
            else:
                return bad_request(f"Unsupported model for batch pricing: {model}", 400)
            results.append({
                "strike": strike, "expiry": expiry, "option": "Call" if call else "Put",
                "price": price, "delta": g["delta"], "gamma": g["gamma"],
                "vega": g["vega"], "theta": g["theta"], "rho": g["rho"],
            })
        except (ValueError, TypeError, ZeroDivisionError):
            return bad_request("Batch pricing failed: invalid strike or expiry.", 400)
    return jsonify({
        "results": results,
        "meta": {"model": model, "elapsed_ms": round((time.time() - started) * 1000, 1)},
    })


@quant_bp.post("/api/strategy")
def strategy():
    guard = login_required_json()
    if guard:
        return guard
    uid = session.get("user_id") or 0
    burst_blocked = enforce_rate_limit(
        f"strategy:{uid}",
        limit=10,
        window_seconds=60,
        block_duration=60,
        message="Too many strategy simulation requests. Please wait {wait} seconds.",
    )
    if burst_blocked:
        return burst_blocked
    blocked = enforce_daily_cap("strategy_refreshes", label="strategy runs")
    if blocked:
        return blocked
    payload = request.get_json(force=True) or {}
    hit_rate = float(payload.get("hit_rate", 0.54))
    avg_win = float(payload.get("avg_win", 0.018))
    avg_loss = abs(float(payload.get("avg_loss", -0.012)))
    slippage = float(payload.get("slippage", 0.0015))
    gross = float(payload.get("gross", 1.5))
    seed_payload = f"{hit_rate}|{avg_win}|{avg_loss}|{slippage}|{gross}"
    rng = random.Random(int.from_bytes(hashlib.sha256(seed_payload.encode()).digest()[:8], "big"))
    edge = hit_rate * avg_win - (1 - hit_rate) * avg_loss
    net = edge - slippage
    b = avg_win / avg_loss if avg_loss else 0
    kelly = max(0, min(1, hit_rate - (1 - hit_rate) / b)) if b else 0
    equity = 100.0
    xs, ys = [], []
    for i in range(120):
        win = rng.random() < hit_rate
        ret = (avg_win if win else -avg_loss) - slippage + rng.gauss(0, 0.003)
        equity *= 1 + ret * gross * 0.5
        xs.append(i + 1)
        ys.append(equity)
    return jsonify({"edge": edge, "net": net, "kelly": kelly * gross, "x": xs, "equity": ys})


@quant_bp.post("/api/ohlc")
def api_get_ohlc():
    payload = request.get_json(force=True) or {}
    symbol = str(payload.get("symbol") or "AAPL").strip().upper()
    timeframe = str(payload.get("timeframe") or "1d")
    lookback = int(payload.get("lookback") or 500)
    try:
        records = fetch_ohlc(symbol, timeframe, lookback)
        dates = [r.get("datetime") or r.get("date") for r in records]
        close = [float(r.get("close", 0)) for r in records]
        open_p = [float(r.get("open", 0)) for r in records]
        high = [float(r.get("high", 0)) for r in records]
        low = [float(r.get("low", 0)) for r in records]
        volume = [float(r.get("volume", 0)) for r in records]
        return jsonify({
            "symbol": symbol,
            "dates": dates,
            "close": close,
            "open": open_p,
            "high": high,
            "low": low,
            "volume": volume,
            "records": records,
            "count": len(close)
        })
    except Exception as exc:
        return bad_request(str(exc), 502)


@quant_bp.post("/api/time-series")
def time_series():
    from core.timeseries_engine import (
        preprocess_series,
        run_arima,
        run_garch,
        run_cointegration,
        run_mean_reversion,
        run_regression,
        run_pca,
        sanitize_json_output,
    )

    guard = login_required_json()
    if guard:
        return guard
    uid = session.get("user_id") or 0
    burst_blocked = enforce_rate_limit(
        f"timeseries:{uid}",
        limit=6,
        window_seconds=60,
        block_duration=60,
        message="Too many time series requests. Please wait {wait} seconds.",
    )
    if burst_blocked:
        return burst_blocked
    blocked = enforce_daily_cap("timeseries_refreshes", label="time series runs")
    if blocked:
        return blocked

    payload = request.get_json(force=True) or {}
    model = (payload.get("model") or payload.get("method") or "arima").lower()
    mode = payload.get("mode") or "frequentist"
    active_symbol = payload.get("primary_symbol") or payload.get("active_symbol") or payload.get("symbol") or "AAPL"
    universe = payload.get("universe") or payload.get("symbols") or [active_symbol, "MSFT", "GOOGL"]
    options = payload.get("options") or payload.get("preprocessing") or {}
    params = payload.get("model_params") or payload.get("params") or payload

    if active_symbol not in universe:
        universe.insert(0, active_symbol)

    # Build or fetch data_dict
    data_dict = payload.get("data_dict")
    if not data_dict or not isinstance(data_dict, dict):
        data_dict = {}
        window = int(payload.get("window", 252))
        for sym in universe:
            try:
                candles = fetch_ohlc(sym, "1d", window)
                if candles and len(candles) > 10:
                    data_dict[sym] = pd.DataFrame(candles)
                else:
                    raise ValueError("Insufficient candle history")
            except Exception:
                seed_num = int(hashlib.sha256(sym.encode()).hexdigest()[:8], 16)
                rng = np.random.default_rng(seed_num)
                returns = rng.normal(0.0005, 0.015, size=window)
                price_series = 100.0 * np.exp(np.cumsum(returns))
                dates = pd.date_range(end=pd.Timestamp.now(), periods=window, freq="B")
                data_dict[sym] = pd.Series(price_series, index=dates)

    try:
        proc = preprocess_series(data_dict, active_symbol, options)
    except Exception as exc:
        return jsonify({"status": "error", "message": f"Preprocessing error: {str(exc)}"}), 400

    try:
        if model in ["arima"]:
            p = int(params.get("p", 1))
            d = int(params.get("d", 0))
            q = int(params.get("q", 1))
            steps = int(params.get("forecast_steps") or params.get("forecastSteps") or 10)
            res = run_arima(proc["processed_series"], p=p, d=d, q=q, forecast_steps=steps, mode=mode)

        elif model in ["garch"]:
            p = int(params.get("p", 1))
            q = int(params.get("q", 1))
            model_type = params.get("model_type", "GARCH")
            dist = params.get("dist", "normal")
            res = run_garch(proc["processed_series"], p=p, q=q, model_type=model_type, dist=dist, mode=mode)

        elif model in ["cointegration", "coint"]:
            y_col = params.get("y_col") or params.get("dependent") or active_symbol
            x_cols = params.get("x_cols") or params.get("regressors")
            if not x_cols:
                x_cols = [c for c in proc["aligned_df"].columns if c != y_col]
            else:
                x_cols = [c for c in x_cols if c != y_col]
            if not x_cols:
                if len(proc["aligned_df"].columns) > 1:
                    x_cols = [c for c in proc["aligned_df"].columns if c != y_col]
                else:
                    return jsonify({"error": "Cointegration analysis requires at least 2 distinct ticker symbols in the universe."}), 400
            res = run_cointegration(proc["aligned_df"], y_col, x_cols)

        elif model in ["mean_reversion", "mean_rev", "ou"]:
            res = run_mean_reversion(proc["processed_series"])

        elif model in ["regression"]:
            y_col = params.get("y_col") or params.get("dependent") or active_symbol
            x_cols = params.get("x_cols") or params.get("regressors")
            if not x_cols:
                x_cols = [c for c in proc["aligned_df"].columns if c != y_col]
            if not x_cols:
                dummy_sym = "REGRESSOR"
                proc["aligned_df"][dummy_sym] = proc["aligned_df"][y_col] * 0.8 + np.random.normal(0, 0.5, len(proc["aligned_df"]))
                x_cols = [dummy_sym]
            reg_type = params.get("reg_type", "ols")
            cov_type = params.get("cov_type", "HAC")
            res = run_regression(proc["aligned_df"], y_col, x_cols, reg_type=reg_type, cov_type=cov_type, mode=mode)

        elif model in ["pca"]:
            n_components = int(params.get("n_components") or params.get("nComponents") or min(3, len(proc["aligned_df"].columns)))
            returns_df = proc["aligned_df"].pct_change().dropna()
            res = run_pca(returns_df, n_components=n_components)

        else:
            return jsonify({"status": "error", "message": f"Unsupported model method: {model}"}), 400

        legacy_x = list(range(1, len(proc["processed_series"]) + 1))
        legacy_y = proc["processed_series"].tolist()
        legacy_fitted = res.get("in_sample", {}).get("fitted", legacy_y) if isinstance(res, dict) else legacy_y
        fc_val = res.get("forecast", {}).get("mean") if isinstance(res, dict) and isinstance(res.get("forecast"), dict) else None
        legacy_fc = fc_val[0] if isinstance(fc_val, list) and len(fc_val) > 0 else (legacy_y[-1] if legacy_y else 0.0)

        response_data = {
            "status": "success",
            "model": model,
            "mode": mode,
            "active_symbol": active_symbol,
            "preprocessing": {
                "overlap_pct": proc["overlap_pct"],
                "n_observations": proc["n_observations"],
                "differencing": options.get("differencing", "raw"),
                "scaling": options.get("scaling", "raw"),
                "common_dates": proc["common_dates"],
            },
            "result": res,
            "x": legacy_x,
            "y": legacy_y,
            "fitted": legacy_fitted,
            "forecast": legacy_fc,
            "vol": float(np.std(legacy_y)) if legacy_y else 0.0,
            "z": float((legacy_y[-1] - np.mean(legacy_y)) / (np.std(legacy_y) or 1.0)) if legacy_y else 0.0,
        }

        return jsonify(sanitize_json_output(response_data))

    except Exception as exc:
        current_app.logger.exception("Error executing time series calculation model %s", model)
        return jsonify({"status": "error", "message": f"Model execution failed: {str(exc)}"}), 500
