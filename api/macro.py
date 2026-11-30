"""Macro Economics terminal Blueprint (seed/catalog/calendar endpoints)."""

from __future__ import annotations

from flask import Blueprint, jsonify, request

import core.macro_helpers as macro
from core.macro_helpers import RATING_TIERS
from core.utils import login_required_json

macro_bp = Blueprint("macro_bp", __name__)


def _refresh() -> bool:
    return request.args.get("refresh") == "1"


def _ok(payload: dict):
    return jsonify(payload)


@macro_bp.get("/api/macro/us-indicators")
def us_indicators():
    """The 8-card overview grid. source: "fred" | "seed"."""
    guard = login_required_json()
    if guard:
        return guard
    payload = macro.safe_build(macro.build_us_indicators, macro.seed_us_indicators, _refresh())
    return _ok(payload)


@macro_bp.get("/api/macro/series-groups")
def series_groups():
    """Grouped series catalog metadata (static — no upstream calls)."""
    guard = login_required_json()
    if guard:
        return guard
    return _ok(macro.series_groups_payload())


@macro_bp.get("/api/macro/series")
def series_group():
    """Live grouped FRED panel. ?group=<id> (see /api/macro/series-groups).

    Non-headline groups carry no fabricated seed data: on total upstream
    failure they serve {"source": "seed", "series": []} and the UI renders
    the section with a retry button.
    """
    guard = login_required_json()
    if guard:
        return guard
    group_id = (request.args.get("group") or "").strip()
    if not group_id or not macro.has_series_group(group_id):
        known = ", ".join(g["id"] for g in macro.MACRO_CATALOG_GROUPS)
        return jsonify({"error": f"Unknown series group {group_id!r}. Known groups: {known}."}), 400
    payload = macro.safe_build(
        lambda refresh=False: macro.build_series_group(group_id, refresh=refresh),
        lambda: macro.seed_series_group(group_id),
        _refresh(),
    )
    return _ok(payload)


@macro_bp.get("/api/macro/calendar")
def calendar():
    """Upcoming economic calendar. ?days=1..30 (default 14), ?impact=high|medium|all."""
    guard = login_required_json()
    if guard:
        return guard
    try:
        days = max(1, min(int(request.args.get("days", 14)), 30))
    except (TypeError, ValueError):
        days = 14
    payload = macro.safe_build(
        lambda refresh=False: macro.build_calendar(days, refresh=refresh),
        lambda: macro.seed_calendar(days),
        _refresh(),
    )
    impact = (request.args.get("impact", "all") or "all").strip().lower()
    if impact == "high":
        payload["events"] = [e for e in payload.get("events", []) if e.get("impact") == "high"]
    elif impact == "medium":
        # "medium" means HIGH + MEDIUM (mirrors the UI toggle); only low is excluded.
        payload["events"] = [e for e in payload.get("events", []) if e.get("impact") in ("high", "medium")]
    elif impact != "all":
        # unknown impact filter → behave like "all" (never error)
        pass
    return _ok(payload)


@macro_bp.get("/api/macro/central-bank-rates")
def central_bank_rates():
    """Major central bank policy rates. source: "wgb" | "seed"."""
    guard = login_required_json()
    if guard:
        return guard
    payload = macro.safe_build(macro.build_central_bank_rates, macro.seed_central_bank_rates, _refresh())
    return _ok(payload)


@macro_bp.get("/api/macro/sovereign-yields")
def sovereign_yields():
    """Sovereign 10Y/2Y/5Y yields + curve spreads (powers yields + inversions tables)."""
    guard = login_required_json()
    if guard:
        return guard
    payload = macro.safe_build(macro.build_sovereign_yields, macro.seed_sovereign_yields, _refresh())
    return _ok(payload)


@macro_bp.get("/api/macro/credit-ratings")
def credit_ratings():
    """74-country ratings. ?query= substring (case-insensitive), ?tier= pill class."""
    guard = login_required_json()
    if guard:
        return guard
    payload = macro.safe_build(macro.build_ratings, macro.seed_ratings, _refresh())
    query = (request.args.get("query") or "").strip().lower()
    tier = (request.args.get("tier") or "").strip().lower()
    ratings = payload.get("ratings", [])
    if query:
        ratings = [r for r in ratings if query in r.get("country", "").lower()]
    if tier and tier in RATING_TIERS:
        ratings = [r for r in ratings if r.get("tier") == tier]
    payload["ratings"] = ratings
    return _ok(payload)


@macro_bp.get("/api/macro/cds-risk")
def cds_risk():
    """Sovereign 5Y CDS spreads with risk tiers. source: "wgb" | "seed"."""
    guard = login_required_json()
    if guard:
        return guard
    payload = macro.safe_build(macro.build_cds_risk, macro.seed_cds_risk, _refresh())
    return _ok(payload)


@macro_bp.get("/api/macro/surprises")
def surprises():
    """Release surprise z-scores from stored history. ?currency= (default all),
    ?limit=1..30 (default 12). Series appear as their history accrues."""
    guard = login_required_json()
    if guard:
        return guard
    try:
        limit = max(1, min(int(request.args.get("limit", 12)), 30))
    except (TypeError, ValueError):
        limit = 12
    currency = (request.args.get("currency") or "").strip().upper() or None
    from data import macro_market_data as mmd

    return _ok(mmd.release_surprises(currency=currency, limit=limit))
