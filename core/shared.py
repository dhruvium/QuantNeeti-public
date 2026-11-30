"""Shared helpers for the Flask application."""
from __future__ import annotations

import datetime as dt
import logging
import os
import sqlite3

from flask import jsonify, request

from core.env import is_development, is_production
from core.utils import db_connection

logger = logging.getLogger(__name__)

# pricing_config re-exports (single import source for blueprints)
from config.pricing_config import (  # noqa: E402,F401
    SUBSCRIPTIONS_ENABLED,
    PLAN_LIMITS,
    PLAN_PRICES_FLAT as PLAN_PRICES,
    CREDIT_COSTS,
    TOPUP_PACKS,
    PLAN_PRICES as PLAN_PRICES_FULL,
    NEWS_CONFIG,
    apply_overrides,
    get_defaults,
    reset_to_defaults,
    get_public_plan_prices,
    get_user_facing_limits,
    public_user_dict,
)

PLAN_VAT_RATE = 0.0


def _resolve_session_secure() -> bool:
    secure_env = os.environ.get("SESSION_COOKIE_SECURE")
    if secure_env is None:
        return is_production()
    return secure_env.strip().lower() in ("1", "true", "yes")


SESSION_COOKIE_SECURE = _resolve_session_secure()


def csrf_json_guard():
    if request.method not in ("POST", "PUT", "DELETE", "PATCH"):
        return None
    if not request.path.startswith("/api/"):
        return None
    if request.headers.get("Sec-Fetch-Site") == "cross-site":
        return jsonify({"error": "Cross-site request rejected"}), 403
    origin = request.headers.get("Origin")
    if origin:
        from urllib.parse import urlparse

        try:
            origin_host = (urlparse(origin).hostname or "").lower()
        except ValueError:
            origin_host = None
        request_host = (request.host or "").partition(":")[0].lower()
        if not origin_host or origin_host != request_host:
            return jsonify({"error": "Cross-origin request rejected"}), 403
    ct = (request.content_type or "").lower()
    if "application/json" in ct or "multipart/form-data" in ct:
        return None
    if request.method in ("POST", "DELETE", "PATCH") and not request.data:
        return None
    return jsonify({"error": "Invalid content type"}), 415


def client_ip():
    try:
        forwarded = request.headers.get("X-Forwarded-For")
        if forwarded:
            ip = forwarded.split(",")[-1].strip()
            if ip.startswith("[") and "]" in ip:
                ip = ip[: ip.index("]") + 1]
            elif ip.count(":") == 1:
                ip = ip.rsplit(":", 1)[0]
            if ip:
                return ip
        return request.remote_addr or "127.0.0.1"
    except Exception:
        return ""


def log_activity(
    user_id: int,
    username: str,
    activity_type: str,
    details: str = "",
    conn: sqlite3.Connection | None = None,
):
    owns_connection = conn is None
    if owns_connection:
        conn = db_connection()
    try:
        conn.execute(
            "INSERT INTO activity_logs (user_id, username, activity_type, details, ip_address, created_at) VALUES (?, ?, ?, ?, ?, ?)",
            (
                user_id,
                username,
                activity_type,
                details,
                client_ip(),
                dt.datetime.now(dt.timezone.utc).replace(tzinfo=None).isoformat(timespec="seconds"),
            ),
        )
        if owns_connection:
            conn.commit()
    finally:
        if owns_connection:
            conn.close()


from core.utils import (  # noqa: E402,F401
    check_limit,
    get_user_plan,
    reset_usage_if_new_day,
)
