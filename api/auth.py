"""Local workspace session & dashboard bootstrap Blueprint."""
from __future__ import annotations

import json

from flask import Blueprint, jsonify, session

from core.market_helpers import TRENDING_INSTRUMENTS
from core.shared import (
    get_public_plan_prices,
    get_user_facing_limits,
    get_user_plan,
    public_user_dict,
)
from core.utils import current_user, db_connection, get_user_credits

auth_bp = Blueprint("auth_bp", __name__)


@auth_bp.get("/api/auth/me")
def auth_me():
    if "user_id" not in session:
        session["user_id"] = 1
    user = current_user()
    return jsonify({
        "authenticated": True,
        "user": public_user_dict(user),
    })


@auth_bp.get("/api/pricing")
def local_pricing_limits():
    """Return unlimited local workbench limits for UI capability checks."""
    return jsonify({
        "plan": "unlimited",
        "plan_expiry": "",
        "limits": get_user_facing_limits("unlimited"),
        "plan_prices": get_public_plan_prices(),
        "usage": {
            "dashboard_tickers": 0,
            "dashboard_refreshes": 0,
            "risk_refreshes": 0,
            "strategy_refreshes": 0,
            "timeseries_refreshes": 0,
            "watchlist_symbols": 0,
        },
    })


@auth_bp.get("/api/credits")
def local_credits():
    return jsonify({"purchased_credits": 0, "total_credits": 0})


@auth_bp.post("/api/v1/dashboard/init")
def dashboard_init():
    """BFF: single payload for workbench bootstrap in single-user local mode."""
    if "user_id" not in session:
        session["user_id"] = 1
    user = current_user()
    user_id = session["user_id"]
    plan_data = get_user_plan()
    plan_name = plan_data["plan"] if plan_data else "unlimited"
    credits = get_user_credits(user_id)

    with db_connection() as conn:
        wl_used_row = conn.execute(
            "SELECT COUNT(*) AS cnt FROM watchlist_items WHERE user_id = ?",
            (user_id,),
        ).fetchone()
        settings_rows = conn.execute(
            "SELECT section, settings_json, updated_at FROM user_settings WHERE user_id = ?",
            (user_id,),
        ).fetchall()
        strategy_rows = conn.execute(
            "SELECT id, name, version, updated_at, is_public FROM strategies "
            "WHERE user_id = ? ORDER BY updated_at DESC LIMIT 50",
            (user_id,),
        ).fetchall()
        group_rows = conn.execute(
            "SELECT g.id, g.name, g.sort_order, "
            "COUNT(i.id) AS item_count "
            "FROM watchlist_groups g "
            "LEFT JOIN watchlist_items i ON i.group_id = g.id AND i.user_id = g.user_id "
            "WHERE g.user_id = ? "
            "GROUP BY g.id "
            "ORDER BY g.sort_order ASC, g.id ASC",
            (user_id,),
        ).fetchall()

    settings = {}
    settings_updated = {}
    for row in settings_rows:
        try:
            settings[row["section"]] = json.loads(row["settings_json"])
        except (json.JSONDecodeError, TypeError):
            settings[row["section"]] = {}
        settings_updated[row["section"]] = row["updated_at"]

    return jsonify({
        "user": public_user_dict(user),
        "pricing": {
            "plan": plan_name,
            "plan_expiry": "",
            "limits": get_user_facing_limits(plan_name),
            "plan_prices": get_public_plan_prices(),
            "usage": {
                "dashboard_tickers": 0,
                "dashboard_refreshes": 0,
                "risk_refreshes": 0,
                "strategy_refreshes": 0,
                "timeseries_refreshes": 0,
                "watchlist_symbols": int(wl_used_row["cnt"] if wl_used_row else 0),
            },
        },
        "credits": credits,
        "settings": {"settings": settings, "updated_at": settings_updated},
        "trending_instruments": TRENDING_INSTRUMENTS,
        "strategies": [
            {
                "id": r["id"],
                "name": r["name"],
                "version": r["version"],
                "updated_at": r["updated_at"],
                "is_public": bool(r["is_public"]),
            }
            for r in strategy_rows
        ],
        "watchlist_groups": [
            {
                "id": r["id"],
                "name": r["name"],
                "sort_order": r["sort_order"],
                "item_count": int(r["item_count"] or 0),
            }
            for r in group_rows
        ],
    })
