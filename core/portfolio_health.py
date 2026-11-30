"""Deterministic portfolio health engine scoring compute snapshots into insights (0-100)."""

from __future__ import annotations

import hashlib
import json
from datetime import date, datetime
from typing import Any, Callable

from core import portfolio_engine as pe
from config.portfolio_ai_config import PORTFOLIO_AI_CONFIG as CFG

SCORE_VERSION = 1

SEVERITY_DEDUCTION = {"critical": 30.0, "warn": 15.0, "info": 5.0}
SUB_SCORE_WEIGHTS = {
    "concentration": 0.25,
    "risk": 0.30,
    "performance": 0.20,
    "discipline": 0.15,
    "data_quality": 0.10,
}


# helpers

def _fmt_pct(v: float | None, digits: int = 1) -> str:
    if v is None:
        return "—"
    return f"{v * 100:.{digits}f}%"


def _fmt_money(v: float | None) -> str:
    if v is None:
        return "—"
    return f"{v:,.2f}"


def _non_cash_weights(weights: dict[str, float]) -> dict[str, float]:
    return {k: float(v) for k, v in (weights or {}).items() if k != "CASH" and float(v) > 0}


def _asset_weights_renormalized(weights: dict[str, float]) -> dict[str, float]:
    """Non-cash weights renormalized to sum 1 (HHI wants a proper distribution)."""
    w = _non_cash_weights(weights)
    s = sum(w.values())
    if s <= 0:
        return {}
    return {k: v / s for k, v in w.items()}


def hhi(weights: dict[str, float]) -> float:
    """Herfindahl–Hirschman index of non-cash weights (1.0 = single stock)."""
    w = _asset_weights_renormalized(weights)
    if not w:
        return 0.0
    return float(sum(v * v for v in w.values()))


def _parse_day(value: str | None) -> date | None:
    if not value:
        return None
    try:
        return datetime.strptime(str(value)[:10], "%Y-%m-%d").date()
    except ValueError:
        return None


def snapshot_hash(snapshot: dict) -> str:
    """Stable hash of the portfolio's NUMERIC state.

    Deliberately excludes ``computed_at`` (changes every compute) so the AI
    narration cache invalidates only when the portfolio data itself changes.
    """
    ledger = snapshot.get("ledger") or {}
    perf = (snapshot.get("performance") or {}).get("metrics") or {}
    target = (snapshot.get("rebalance") or {}).get("target_weights") or {}
    stable = {
        "nav": round(float(ledger.get("nav") or 0.0), 4),
        "cash": round(float(ledger.get("cash") or 0.0), 4),
        "asset_value": round(float(ledger.get("asset_value") or 0.0), 4),
        "starting_capital": round(float(ledger.get("starting_capital") or 0.0), 4),
        "tx_count": int(ledger.get("transaction_count") or 0),
        "positions": sorted(
            (str(p.get("ticker")), round(float(p.get("quantity") or 0.0), 6),
             round(float(p.get("avg_cost") or 0.0), 4))
            for p in (ledger.get("positions") or [])
        ),
        "weights": sorted((k, round(float(v), 6)) for k, v in (ledger.get("weights") or {}).items()),
        "metrics": {k: round(float(v), 6) for k, v in perf.items() if isinstance(v, (int, float))},
        "target_weights": sorted((k, round(float(v), 6)) for k, v in target.items()),
        "prices_as_of": snapshot.get("prices_as_of") or "",
    }
    blob = json.dumps(stable, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def _rule(rule_id: str, category: str, severity: str, title: str, summary: str,
          numbers: dict[str, str], *, tickers: list[str] | None = None,
          data: dict[str, Any] | None = None,
          actions: list[str] | None = None) -> dict[str, Any]:
    return {
        "id": rule_id,
        "category": category,
        "severity": severity,
        "title": title,
        "summary": summary,
        "numbers": numbers,
        "tickers": tickers or [],
        "data": data or {},
        "actions": actions or ["explain", "dismiss"],
    }


# rule groups

def _concentration_rules(ledger: dict, cfg: dict,
                         sector_lookup: Callable[[str], str | None] | None) -> list[dict]:
    rules: list[dict] = []
    weights = ledger.get("weights") or {}
    assets = _non_cash_weights(weights)
    if not assets:
        return rules

    top_ticker, top_weight = max(assets.items(), key=lambda kv: kv[1])
    severity = None
    if top_weight * 100 > cfg["single_position_crit_pct"]:
        severity = "critical"
    elif top_weight * 100 > cfg["single_position_warn_pct"]:
        severity = "warn"
    if severity:
        rules.append(_rule(
            "single_position_concentration", "concentration", severity,
            f"{top_ticker} is { _fmt_pct(top_weight)} of the portfolio",
            f"A single holding dominates the book. A 10% price move in {top_ticker} "
            f"moves the whole portfolio by roughly {_fmt_pct(top_weight * 0.10)} on its own.",
            {"weight": _fmt_pct(top_weight),
             "warn_threshold": _fmt_pct(cfg["single_position_warn_pct"] / 100),
             "crit_threshold": _fmt_pct(cfg["single_position_crit_pct"] / 100)},
            tickers=[top_ticker],
            data={"ticker": top_ticker, "weight": top_weight},
            actions=["explain", "show_holdings", "simulate", "dismiss"],
        ))

    h = hhi(weights)
    if h > cfg["hhi_crit"]:
        severity = "critical"
    elif h > cfg["hhi_warn"]:
        severity = "warn"
    if severity:
        equiv = int(round(1.0 / h)) if h > 0 else len(assets)
        rules.append(_rule(
            "hhi_concentration", "concentration", severity,
            f"Concentration is high (diversification ≈ {equiv} equal slots)",
            "The Herfindahl index of your holdings weights measures how concentrated "
            "the portfolio is; 1.0 means everything sits in one stock.",
            {"hhi": f"{h:.3f}", "effective_positions": str(equiv),
             "warn_threshold": f"{cfg['hhi_warn']:.2f}", "crit_threshold": f"{cfg['hhi_crit']:.2f}"},
            data={"hhi": h},
            actions=["explain", "dismiss"],
        ))

    if len(assets) < cfg["min_positions_warn"]:
        rules.append(_rule(
            "few_positions", "concentration", "info",
            f"Only {len(assets)} distinct holding(s)",
            "Small portfolios cannot diversify away single-stock risk; each position "
            "carries the full weight of its own surprises.",
            {"positions": str(len(assets)), "suggested_min": str(cfg["min_positions_warn"])},
            actions=["explain", "dismiss"],
        ))

    # Sector concentration — fail open: skipped unless the injected lookup
    # covers at least half the asset value.
    if sector_lookup is not None:
        sectors: dict[str, float] = {}
        covered = 0.0
        for ticker, w in assets.items():
            try:
                sector = sector_lookup(ticker)
            except Exception:
                sector = None
            if sector:
                sectors[sector] = sectors.get(sector, 0.0) + w
                covered += w
        total = sum(assets.values())
        if total > 0 and covered / total >= 0.5:
            sector, w = max(sectors.items(), key=lambda kv: kv[1])
            if w / max(covered, 1e-9) > 0.6 and len(sectors) > 1:
                rules.append(_rule(
                    "sector_concentration", "concentration", "warn",
                    f"{_fmt_pct(w / max(covered, 1e-9))} of covered holdings sit in {sector}",
                    "Sector bets stack: correlated businesses fall together, so a "
                    "sector-heavy book can drop as one even with many tickers.",
                    {"sector": sector, "share_of_covered": _fmt_pct(w / max(covered, 1e-9)),
                     "coverage": _fmt_pct(covered / total)},
                    data={"sector": sector, "sectors": sectors},
                    actions=["explain", "show_holdings", "dismiss"],
                ))
    return rules


def _risk_rules(snapshot: dict, cfg: dict) -> list[dict]:
    rules: list[dict] = []
    metrics = (snapshot.get("performance") or {}).get("metrics") or {}
    mc = (snapshot.get("risk") or {}).get("monte_carlo") or {}
    corr = (snapshot.get("factors") or {}).get("correlation") or {}

    ann_vol = metrics.get("ann_vol")
    if ann_vol is not None and ann_vol > 0.80:
        severity = "critical"
    elif ann_vol is not None and ann_vol > 0.45:
        severity = "warn"
    else:
        severity = None
    if severity:
        rules.append(_rule(
            "high_volatility", "risk", severity,
            f"Annualized volatility is {_fmt_pct(ann_vol)}",
            "Volatility this far above broad-market levels (~15–20%) means large "
            "day-to-day swings are normal for this portfolio, not an anomaly.",
            {"ann_vol": _fmt_pct(ann_vol)},
            data={"ann_vol": ann_vol},
            actions=["explain", "simulate", "dismiss"],
        ))

    mdd = metrics.get("max_drawdown")
    if mdd is not None and mdd < -0.40:
        severity = "critical"
    elif mdd is not None and mdd < -0.20:
        severity = "warn"
    else:
        severity = None
    if severity:
        rules.append(_rule(
            "deep_drawdown", "risk", severity,
            f"Max drawdown reached {_fmt_pct(mdd)}",
            "The worst peak-to-trough decline on record. Recovery needed to get back "
            "to the prior peak grows faster than the loss itself.",
            {"max_drawdown": _fmt_pct(mdd)},
            data={"max_drawdown": mdd},
            actions=["explain", "dismiss"],
        ))

    var_pct = mc.get("var_pct")
    if var_pct is not None and var_pct > 0.20:
        severity = "critical"
    elif var_pct is not None and var_pct > 0.10:
        severity = "warn"
    else:
        severity = None
    if severity:
        horizon = mc.get("horizon")
        conf = mc.get("confidence")
        rules.append(_rule(
            "var_exposure", "risk", severity,
            f"Simulated {_fmt_pct(conf, 0) if conf else '95%'} VaR is {_fmt_pct(var_pct)} of value",
            "Over the simulated horizon, losses at least this large are expected "
            "roughly one in twenty times under the model's assumptions.",
            {"var_pct": _fmt_pct(var_pct), "cvar_pct": _fmt_pct(mc.get("cvar_pct")),
             "horizon_days": str(horizon or "")},
            data={"var_pct": var_pct, "cvar_pct": mc.get("cvar_pct")},
            actions=["explain", "dismiss"],
        ))

    tickers = corr.get("tickers") or []
    matrix = corr.get("matrix") or []
    pairs = []
    for i in range(len(tickers)):
        for j in range(i + 1, len(tickers)):
            try:
                c = float(matrix[i][j])
            except (ValueError, IndexError, TypeError):
                continue
            if c > cfg["correlation_warn"]:
                pairs.append((tickers[i], tickers[j], c))
    if pairs:
        top = max(pairs, key=lambda p: p[2])
        rules.append(_rule(
            "correlation_cluster", "risk", "warn",
            f"{top[0]} and {top[1]} move together (correlation {top[2]:.2f})",
            "Holdings with very high correlation behave like one larger position: "
            "diversification between them is mostly an illusion.",
            {"pairs": ", ".join(f"{a}/{b} {c:.2f}" for a, b, c in pairs[:3]),
             "threshold": f"{cfg['correlation_warn']:.2f}"},
            tickers=[t for a, b, _ in pairs for t in (a, b)],
            data={"pairs": pairs},
            actions=["explain", "show_holdings", "dismiss"],
        ))
    return rules


def _performance_rules(snapshot: dict, cfg: dict) -> list[dict]:
    rules: list[dict] = []
    metrics = (snapshot.get("performance") or {}).get("metrics") or {}

    excess = metrics.get("excess_return")
    if excess is not None and excess < -0.05:
        rules.append(_rule(
            "benchmark_underperformance", "performance", "warn",
            f"Trailing the {metrics.get('benchmark_ticker') or 'benchmark'} by {_fmt_pct(abs(excess))}",
            "Over the same window the portfolio returned less than simply holding the "
            "benchmark; fees, timing, and concentration all count against you.",
            {"excess_return": _fmt_pct(excess),
             "total_return": _fmt_pct(metrics.get("total_return"))},
            data={"excess_return": excess},
            actions=["explain", "dismiss"],
        ))

    sharpe = metrics.get("sharpe")
    if sharpe is not None and sharpe < 0:
        rules.append(_rule(
            "negative_sharpe", "performance", "warn",
            f"Risk-adjusted return is negative (Sharpe {sharpe:.2f})",
            "The portfolio is not being paid for the risk it takes: negative Sharpe "
            "means the return did not even cover a zero-cash-rate baseline.",
            {"sharpe": f"{sharpe:.2f}", "ann_vol": _fmt_pct(metrics.get("ann_vol"))},
            data={"sharpe": sharpe},
            actions=["explain", "dismiss"],
        ))

    if metrics.get("ann_return_extrapolated"):
        years = metrics.get("period_years")
        rules.append(_rule(
            "short_history", "performance", "info",
            "History is too short for reliable annualized figures",
            "Annualizing less than a year of data multiplies noise into a headline. "
            "Treat the annualized return as an extrapolation, and the cumulative "
            "return as the honest number.",
            {"period_years": f"{years:.2f}" if years else "—",
             "total_return": _fmt_pct(metrics.get("total_return"))},
            data={"period_years": years},
            actions=["explain", "dismiss"],
        ))

    cash_weight = float((snapshot.get("ledger") or {}).get("weights", {}).get("CASH") or 0.0)
    if cash_weight * 100 > cfg["idle_cash_warn_pct"]:
        rules.append(_rule(
            "idle_cash", "performance", "info",
            f"{_fmt_pct(cash_weight)} of the portfolio is idle cash",
            "Cash above your deployment level drags on returns when markets rise; "
            "decide deliberately whether it is a buffer or an accident.",
            {"cash_weight": _fmt_pct(cash_weight)},
            data={"cash_weight": cash_weight},
            actions=["explain", "simulate", "dismiss"],
        ))
    return rules


def _discipline_rules(snapshot: dict, cfg: dict) -> list[dict]:
    rules: list[dict] = []
    ledger = snapshot.get("ledger") or {}
    cash = float(ledger.get("cash") or 0.0)

    if cash < 0:
        rules.append(_rule(
            "negative_cash", "discipline", "critical",
            f"Cash balance is negative ({_fmt_money(cash)})",
            "A BUY overdrawed the ledger. Every downstream number currently treats "
            "the shortfall as leverage — clear it by raising starting capital or "
            "selling before trusting risk figures.",
            {"cash": _fmt_money(cash)},
            data={"cash": cash},
            actions=["explain", "view", "dismiss"],
        ))

    drift = ((snapshot.get("attribution") or {}).get("drift") or {})
    tv = drift.get("weight_tv_distance")
    if tv is not None and tv > 0.15:
        severity = "critical"
    elif tv is not None and tv > 0.05:
        severity = "warn"
    else:
        severity = None
    if severity:
        rules.append(_rule(
            "target_drift", "discipline", severity,
            f"Allocation drifted {_fmt_pct(tv)} from target (total-variation)",
            "Weights wander as prices move. Past the tolerance band, the portfolio "
            "no longer matches the risk profile the targets were chosen for.",
            {"tv_distance": _fmt_pct(tv), "tolerance": "5%"},
            data={"tv_distance": tv},
            actions=["explain", "simulate", "dismiss"],
        ))

    # Turnover / cost estimate — uses the same engine the booking flow uses.
    target = (snapshot.get("rebalance") or {}).get("target_weights") or {}
    positions = ledger.get("positions") or []
    nav = float(ledger.get("nav") or 0.0)
    if target and positions and nav > 0:
        holdings = {str(p["ticker"]).upper(): float(p.get("quantity") or 0.0) for p in positions}
        prices = {str(p["ticker"]).upper(): float(p.get("price") or 0.0) for p in positions}
        orders, warnings = pe.rebalance_orders(
            holdings, prices, cash, {k: v for k, v in target.items() if k != "CASH"}, nav=nav,
        )
        if orders:
            turnover = sum(float(o.get("notional") or 0.0) for o in orders) / nav
            est_cost = sum(
                float(o.get("commission") or 0.0)
                + float(o.get("notional") or 0.0) * (float(cfg.get("_slippage_bps", 45.0)) / 10_000.0)
                for o in orders
            )
            if turnover > 0.20:
                rules.append(_rule(
                    "rebalance_turnover", "discipline", "info",
                    f"Rebalancing to target would trade {_fmt_pct(turnover)} of NAV",
                    "Large rebalances pay spreads, slippage and (if set) commissions. "
                    "Simulate first and check whether the risk reduction justifies the cost.",
                    {"turnover": _fmt_pct(turnover), "est_cost": _fmt_money(est_cost),
                     "orders": str(len(orders)),
                     "warnings": "; ".join(warnings) if warnings else "—"},
                    data={"turnover": turnover, "est_cost": est_cost, "order_count": len(orders)},
                    actions=["explain", "simulate", "dismiss"],
                ))
    return rules


def _data_quality_rules(snapshot: dict, cfg: dict) -> list[dict]:
    rules: list[dict] = []
    factors = snapshot.get("factors") or {}
    prices_as_of = _parse_day(snapshot.get("prices_as_of"))

    if prices_as_of:
        age_days = (date.today() - prices_as_of).days
        if age_days > cfg["stale_price_days"]:
            rules.append(_rule(
                "stale_prices", "data_quality", "warn",
                f"Price data is {age_days} days old (as of {snapshot.get('prices_as_of')})",
                "Marks this old make every valuation and risk number lag the market. "
                "Check connectivity or the data source before acting on them.",
                {"prices_as_of": str(snapshot.get("prices_as_of")), "age_days": str(age_days)},
                data={"age_days": age_days},
                actions=["explain", "dismiss"],
            ))

    r2 = factors.get("r_squared")
    n_obs = factors.get("n_obs")
    if n_obs and n_obs > 0 and ((r2 is not None and r2 < cfg["factor_r2_min"]) or n_obs < cfg["factor_min_obs"]):
        rules.append(_rule(
            "weak_factor_fit", "data_quality", "info",
            f"Factor model explains only {_fmt_pct(r2) if r2 is not None else '—'} of returns",
            "With a weak fit the factor loadings are mostly noise — read them as "
            "descriptive, not diagnostic, until the history or model improves.",
            {"r_squared": _fmt_pct(r2) if r2 is not None else "—", "n_obs": str(n_obs or 0),
             "min_obs": str(cfg["factor_min_obs"])},
            data={"r_squared": r2, "n_obs": n_obs},
            actions=["explain", "dismiss"],
        ))

    relayed = [w for w in (snapshot.get("warnings") or [])
               if not (cash_is_negative(snapshot) and "negative" in str(w).lower())]
    if relayed:
        rules.append(_rule(
            "data_warning", "data_quality", "warn",
            "Analytics raised data warnings",
            "Warnings attached to the last analytics run — resolve them before "
            "trusting the numbers on the other tabs.",
            {"warnings": " · ".join(relayed)},
            data={"warnings": relayed},
            actions=["explain", "dismiss"],
        ))
    return rules


def cash_is_negative(snapshot: dict) -> bool:
    return float((snapshot.get("ledger") or {}).get("cash") or 0.0) < 0


# score

def _sub_scores(rules: list[dict]) -> dict[str, float]:
    out = {cat: 100.0 for cat in SUB_SCORE_WEIGHTS}
    for rule in rules:
        out[rule["category"]] = max(
            0.0, out[rule["category"]] - SEVERITY_DEDUCTION.get(rule["severity"], 5.0))
    return {k: round(v) for k, v in out.items()}


def _total_score(sub: dict[str, float]) -> int:
    if not sub:
        return 100
    weighted = sum(sub[cat] * weight for cat, weight in SUB_SCORE_WEIGHTS.items())
    return int(round(weighted))


# entry point

def evaluate_health(snapshot: dict | None, *,
                    sector_lookup: Callable[[str], str | None] | None = None) -> dict[str, Any]:
    """Evaluate all rules and the Health Score for a compute snapshot.

    Returns ``{"score", "score_version", "status", "sub_scores", "rules",
    "snapshot_hash", "counts"}``. ``score`` is None for an empty ledger.
    """
    cfg = dict(CFG)
    cfg["_slippage_bps"] = float(((snapshot or {}).get("config") or {}).get("execution_slippage", 45.0))
    snapshot = snapshot or {}
    ledger = snapshot.get("ledger") or {}

    rules: list[dict] = []
    rules += _concentration_rules(ledger, cfg, sector_lookup)
    rules += _risk_rules(snapshot, cfg)
    rules += _performance_rules(snapshot, cfg)
    rules += _discipline_rules(snapshot, cfg)
    rules += _data_quality_rules(snapshot, cfg)

    severity_rank = {"critical": 0, "warn": 1, "info": 2}
    rules.sort(key=lambda r: (severity_rank.get(r["severity"], 3), r["category"], r["id"]))

    counts = {
        "critical": sum(1 for r in rules if r["severity"] == "critical"),
        "warn": sum(1 for r in rules if r["severity"] == "warn"),
        "info": sum(1 for r in rules if r["severity"] == "info"),
    }

    empty = int(ledger.get("transaction_count") or 0) == 0
    if empty:
        return {
            "score": None,
            "score_version": SCORE_VERSION,
            "status": "empty",
            "sub_scores": {cat: 100 for cat in SUB_SCORE_WEIGHTS},
            "rules": [],
            "counts": counts,
            "snapshot_hash": snapshot_hash(snapshot),
        }

    sub = _sub_scores(rules)
    return {
        "score": _total_score(sub),
        "score_version": SCORE_VERSION,
        "status": "ok",
        "sub_scores": sub,
        "rules": rules,
        "counts": counts,
        "snapshot_hash": snapshot_hash(snapshot),
    }


def portfolio_vol_contribution(snapshot: dict, ticker: str) -> float | None:
    """Rough single-name volatility share: weight × its own daily vol.

    A first-order approximation for narration ("AAPL contributes roughly X
    of your volatility") — the covariance-aware number needs the full
    matrix; this is honest about being per-name, not portfolio-level.
    """
    ledger = snapshot.get("ledger") or {}
    weights = ledger.get("weights") or {}
    w = float(weights.get(ticker, 0.0))
    # per-asset vol would need the asset panel; use portfolio vol × weight as
    # the narratable first-order share.
    metrics = (snapshot.get("performance") or {}).get("metrics") or {}
    ann_vol = metrics.get("ann_vol")
    if w <= 0 or ann_vol is None:
        return None
    return float(w * ann_vol)
