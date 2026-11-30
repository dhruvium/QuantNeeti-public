"""Deterministic portfolio what-if simulator.

The ONLY implementation of scenario math for both the simulator panel
(``POST /api/portfolio-ai/simulate``) and chat simulation intents — the two
surfaces must never diverge. Zero LLM, zero ledger writes: every function
takes a compute snapshot plus a scenario and returns before/after numbers.

Volatility estimates under weight changes use a variance PROXY (pairwise
correlations under an equal-pairwise-volatility assumption) because the
compute snapshot carries the correlation matrix but not the full
covariance. It is reported as a directional estimate with the assumption
stated — never as a precise forecast.
"""

from __future__ import annotations

from typing import Any

from core import portfolio_engine as pe
from core.portfolio_health import hhi


def _fmt_pct(v: float | None, digits: int = 1) -> str:
    if v is None:
        return "—"
    return f"{v * 100:.{digits}f}%"


def _positions_map(snapshot: dict) -> tuple[dict[str, float], dict[str, float]]:
    positions = (snapshot.get("ledger") or {}).get("positions") or []
    holdings: dict[str, float] = {}
    prices: dict[str, float] = {}
    for p in positions:
        t = str(p.get("ticker", "")).upper()
        if t:
            holdings[t] = float(p.get("quantity") or 0.0)
            prices[t] = float(p.get("price") or 0.0)
    return holdings, prices


def _variance_proxy(weights: dict[str, float], corr: dict) -> float | None:
    """Σᵢ Σⱼ wᵢwⱼρᵢⱼ under an equal-pairwise-volatility assumption.

    Monotone in portfolio variance, so its square root is a valid
    RELATIVE vol scale between two weight vectors over the same universe.
    """
    tickers = corr.get("tickers") or []
    matrix = corr.get("matrix") or []
    index = {t: i for i, t in enumerate(tickers)}
    total = 0.0
    pairs = 0
    for a, wa in weights.items():
        ia = index.get(a)
        if ia is None:
            return None
        for b, wb in weights.items():
            ib = index.get(b)
            if ib is None:
                return None
            try:
                rho = float(matrix[ia][ib])
            except (IndexError, TypeError, ValueError):
                return None
            total += wa * wb * rho
            pairs += 1
    if pairs == 0 or total <= 0:
        return None
    return total


def _baseline(snapshot: dict) -> dict[str, Any]:
    ledger = snapshot.get("ledger") or {}
    metrics = (snapshot.get("performance") or {}).get("metrics") or {}
    weights = ledger.get("weights") or {}
    return {
        "nav": float(ledger.get("nav") or 0.0),
        "cash": float(ledger.get("cash") or 0.0),
        "asset_value": float(ledger.get("asset_value") or 0.0),
        "weights": dict(weights),
        "hhi": hhi(weights),
        "ann_vol": metrics.get("ann_vol"),
        "max_drawdown": metrics.get("max_drawdown"),
        "excess_return": metrics.get("excess_return"),
    }


def _assumptions(snapshot: dict, vol_method: str | None) -> dict[str, Any]:
    cfg = snapshot.get("config") or {}
    return {
        "prices_as_of": snapshot.get("prices_as_of") or "",
        "slippage_bps": float(cfg.get("execution_slippage", 45.0)),
        "commission_bps": float(cfg.get("commission_bps", 0.0)),
        "vol_method": vol_method,
    }


def _simulate_price_shock(snapshot: dict, shocks: dict[str, float]) -> dict[str, Any]:
    holdings, prices = _positions_map(snapshot)
    before = _baseline(snapshot)

    per_position = []
    asset_delta = 0.0
    for t, qty in holdings.items():
        px = prices.get(t, 0.0)
        value = qty * px
        shock = float(shocks.get(t, 0.0))
        delta = value * shock
        asset_delta += delta
        per_position.append({
            "ticker": t,
            "price_before": px,
            "price_after": px * (1.0 + shock),
            "shock": shock,
            "value_before": value,
            "value_after": value * (1.0 + shock),
            "pnl": delta,
            "nav_impact": (delta / before["nav"]) if before["nav"] else None,
        })
    per_position.sort(key=lambda r: (r["pnl"] or 0.0))

    nav_after = before["nav"] + asset_delta
    peak = before["nav"]
    if before["max_drawdown"] is not None and before["max_drawdown"] < 0:
        peak = before["nav"] / (1.0 + before["max_drawdown"])
    proforma_dd = ((nav_after / peak) - 1.0) if peak > 0 and nav_after < peak else 0.0

    after_weights = {}
    if nav_after > 0:
        for row in per_position:
            after_weights[row["ticker"]] = row["value_after"] / nav_after
        after_weights["CASH"] = before["cash"] / nav_after

    return {
        "type": "price_shock",
        "before": before,
        "after": {
            "nav": nav_after,
            "cash": before["cash"],
            "asset_value": before["asset_value"] + asset_delta,
            "weights": after_weights,
            "hhi": hhi(after_weights),
            "proforma_max_drawdown": proforma_dd,
        },
        "delta": {
            "nav_change": asset_delta,
            "nav_change_pct": (asset_delta / before["nav"]) if before["nav"] else None,
        },
        "per_position": per_position,
        "orders_preview": [],
        "turnover": 0.0,
        "est_cost": 0.0,
        "warnings": [],
        "assumptions": _assumptions(snapshot, None),
    }


def _normalize_targets(target_weights: dict[str, float]) -> dict[str, float]:
    tw = {k.upper(): max(float(v), 0.0) for k, v in (target_weights or {}).items()
          if k.upper() != "CASH"}
    s = sum(tw.values())
    if s <= 0:
        return {}
    if s > 1.0 + 1e-9:
        tw = {k: v / s for k, v in tw.items()}
    cash = 1.0 - sum(tw.values())
    out = dict(tw)
    out["CASH"] = cash
    return out


def _simulate_weight_change(snapshot: dict, target_weights: dict[str, float],
                            scenario_type: str) -> dict[str, Any]:
    holdings, prices = _positions_map(snapshot)
    before = _baseline(snapshot)
    cfg = snapshot.get("config") or {}

    targets = _normalize_targets(target_weights)
    if not targets:
        return {"type": scenario_type, "error": "No usable target weights after normalization."}

    slip_bps = float(cfg.get("execution_slippage", 45.0))
    commission_bps = float(cfg.get("commission_bps", 0.0))
    orders, warnings = pe.rebalance_orders(
        holdings, prices, before["cash"],
        {k: v for k, v in targets.items() if k != "CASH"},
        nav=before["nav"], slippage_bps=slip_bps, commission_bps=commission_bps,
    )
    turnover = (sum(float(o.get("notional") or 0.0) for o in orders) / before["nav"]) if before["nav"] else 0.0
    est_cost = sum(
        float(o.get("commission") or 0.0)
        + float(o.get("notional") or 0.0) * slip_bps / 10_000.0
        for o in orders
    )
    projected_cash = before["cash"] + sum(
        (float(o["notional"]) - float(o.get("commission") or 0.0))
        if o["action"] == "SELL"
        else -(float(o["notional"]) + float(o.get("commission") or 0.0))
        for o in orders
    )

    # Relative vol estimate under the equal-pairwise-volatility assumption.
    corr = (snapshot.get("factors") or {}).get("correlation") or {}
    asset_targets = {k: v for k, v in targets.items() if k != "CASH"}
    asset_current = {k: v for k, v in before["weights"].items() if k != "CASH"}
    vol_ratio = None
    vol_method = None
    if asset_current:
        v_before = _variance_proxy(asset_current, corr)
        v_after = _variance_proxy(asset_targets, corr)
        if v_before and v_after and before["ann_vol"]:
            vol_ratio = (v_after / v_before) ** 0.5
            vol_method = "correlation-proxy (equal pairwise-volatility assumption)"

    after_vol = (before["ann_vol"] * vol_ratio) if (vol_ratio is not None and before["ann_vol"]) else None

    return {
        "type": scenario_type,
        "before": before,
        "after": {
            "nav": before["nav"],
            "cash": projected_cash,
            "asset_value": before["nav"] - projected_cash,
            "weights": targets,
            "hhi": hhi(targets),
            "ann_vol": after_vol,
            "vol_ratio": vol_ratio,
        },
        "delta": {
            "nav_change": 0.0,
            "nav_change_pct": 0.0,
            "hhi_change": hhi(targets) - before["hhi"],
            "vol_change": (after_vol - before["ann_vol"]) if after_vol is not None else None,
        },
        "per_position": [],
        "orders_preview": orders,
        "turnover": turnover,
        "est_cost": est_cost,
        "warnings": list(warnings),
        "assumptions": _assumptions(snapshot, vol_method),
    }


def simulate(snapshot: dict | None, scenario: dict) -> dict[str, Any]:
    """Run a what-if scenario against a compute snapshot. Pure — never writes.

    Scenarios:
      {"type": "price_shock", "shocks": {"AAPL": -0.20}}   (decimal fractions)
      {"type": "weight_override", "weights": {"AAPL": 0.5, "MSFT": 0.3}}
      {"type": "rebalance", "preset": "MVO"}               (targets from the last compute)
    """
    snapshot = snapshot or {}
    stype = str((scenario or {}).get("type") or "").strip().lower()
    ledger = snapshot.get("ledger") or {}

    if not (ledger.get("positions") or []):
        return {"type": stype or "unknown", "error": "No open positions to simulate."}

    if stype == "price_shock":
        raw = scenario.get("shocks") or {}
        if not isinstance(raw, dict) or not raw:
            single_t = str(scenario.get("ticker") or "").upper()
            shock = scenario.get("shock_pct")
            if single_t and shock is not None:
                raw = {single_t: float(shock) / 100.0}
        shocks: dict[str, float] = {}
        for k, v in raw.items():
            try:
                f = float(v)
            except (TypeError, ValueError):
                continue
            if f < -0.95:
                f = -0.95
            if f > 3.0:
                f = 3.0
            shocks[str(k).upper()] = f
        if not shocks:
            return {"type": stype, "error": "Provide at least one valid shock (e.g. {\"AAPL\": -0.2})."}
        return _simulate_price_shock(snapshot, shocks)

    if stype == "weight_override":
        weights = scenario.get("weights")
        if not isinstance(weights, dict) or not weights:
            return {"type": stype, "error": "Provide target weights, e.g. {\"AAPL\": 0.5}."}
        return _simulate_weight_change(snapshot, weights, stype)

    if stype == "rebalance":
        preset = str(scenario.get("preset") or "").strip()
        targets = (snapshot.get("rebalance") or {}).get("targets") or {}
        chosen = targets.get(preset) if preset else None
        if not chosen:
            preset = str((snapshot.get("rebalance") or {}).get("preset") or "MVO")
            chosen = targets.get(preset)
        if not chosen:
            return {"type": stype, "error": "No optimizer targets available — run a compute first."}
        return _simulate_weight_change(snapshot, chosen, stype)

    return {"type": stype or "unknown",
            "error": "Unknown scenario type — use price_shock, weight_override, or rebalance."}
