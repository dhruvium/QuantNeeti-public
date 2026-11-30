"""Shared utilities for the local Flask workbench."""
from __future__ import annotations

import datetime as dt
import json
import os
import sqlite3
import time
from functools import wraps
from pathlib import Path

from email_validator import EmailNotValidError, validate_email
from flask import jsonify, session

from config.pricing_config import PLAN_LIMITS

ROOT = Path(__file__).resolve().parent.parent
DATABASE_PATH = Path(os.environ.get("QUANT_LAB_DB", ROOT / "instance" / "quant_lab.sqlite3"))


def verify_user_email(email_input: str, is_signup: bool = False) -> dict:
    """Validate and normalize an email string."""
    try:
        email_info = validate_email(email_input, check_deliverability=is_signup)
        return {"valid": True, "email": email_info.normalized, "error": None}
    except EmailNotValidError as e:
        return {"valid": False, "email": email_input, "error": str(e)}


def bad_request(message: str, status: int = 400):
    return jsonify({"error": message}), status


def db_connection():
    db_path = Path(DATABASE_PATH)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    return conn


def current_user():
    """Return the active local workspace user (defaults to id=1)."""
    user_id = session.get("user_id") or 1
    with db_connection() as conn:
        row = conn.execute("""
            SELECT u.id, u.email, u.role, u.created_at,
                   p.full_name, p.username, p.phone, p.address, p.theme,
                   s.plan, s.plan_expiry
            FROM users u
            LEFT JOIN user_profiles p ON p.user_id = u.id
            LEFT JOIN subscriptions s ON s.user_id = u.id
            WHERE u.id = ?
        """, (user_id,)).fetchone()
    if not row:
        return {
            "id": 1,
            "email": "local@localhost",
            "role": "user",
            "is_admin": False,
            "created_at": "",
            "full_name": "Local Workspace",
            "username": "local",
            "first_name": "Local",
            "last_name": "Workspace",
            "phone": "",
            "address": {"line1": "", "line2": "", "postal": "", "district": "", "city": "", "country": ""},
            "theme": "dark",
            "plan": "unlimited",
            "plan_expiry": "",
        }
    user = dict(row)
    user["is_admin"] = False
    user["plan"] = "unlimited"
    user["first_name"], user["last_name"] = "", ""
    if user.get("full_name"):
        parts = user["full_name"].split(" ", 1)
        user["first_name"] = parts[0]
        user["last_name"] = parts[1] if len(parts) > 1 else ""
    if user.get("address"):
        try:
            user["address"] = json.loads(user["address"])
        except (json.JSONDecodeError, TypeError):
            user["address"] = {"line1": "", "line2": "", "postal": "", "district": "", "city": "", "country": ""}
    else:
        user["address"] = {"line1": "", "line2": "", "postal": "", "district": "", "city": "", "country": ""}
    return user


def login_required_json(f=None):
    """Ensure local session user_id is populated and pass through."""
    if f is None:
        if "user_id" not in session:
            session["user_id"] = 1
        return None

    @wraps(f)
    def decorated(*args, **kwargs):
        if "user_id" not in session:
            session["user_id"] = 1
        return f(*args, **kwargs)

    return decorated


def admin_required_json():
    """Single-user local workspace guard."""
    if "user_id" not in session:
        session["user_id"] = 1
    return None


def check_rate_limit(
    key: str,
    limit: int = 60,
    window_seconds: int = 600,
    block_duration: int = 900,
) -> tuple[bool, int]:
    """Rate limit helper backed by SQLite."""
    now = int(time.time())
    with db_connection() as conn:
        conn.execute(
            "DELETE FROM rate_limits WHERE last_attempt < ? AND blocked_until < ?",
            (now - window_seconds, now),
        )
        row = conn.execute(
            "SELECT attempts, last_attempt, blocked_until FROM rate_limits WHERE key = ?",
            (key,),
        ).fetchone()
        if row:
            attempts = row["attempts"]
            last_attempt = row["last_attempt"]
            blocked_until = row["blocked_until"]
            if now < blocked_until:
                return False, blocked_until - now
            if now - last_attempt < window_seconds:
                new_attempts = attempts + 1
                if new_attempts > limit:
                    new_blocked_until = now + block_duration
                    conn.execute(
                        "UPDATE rate_limits SET attempts = ?, last_attempt = ?, blocked_until = ? WHERE key = ?",
                        (new_attempts, now, new_blocked_until, key),
                    )
                    return False, block_duration
                conn.execute(
                    "UPDATE rate_limits SET attempts = ?, last_attempt = ? WHERE key = ?",
                    (new_attempts, now, key),
                )
                return True, 0
            conn.execute(
                "UPDATE rate_limits SET attempts = 1, last_attempt = ?, blocked_until = 0 WHERE key = ?",
                (now, key),
            )
            return True, 0
        conn.execute(
            "INSERT INTO rate_limits (key, last_attempt, blocked_until) VALUES (?, ?, 0)",
            (key, now),
        )
        return True, 0


def get_user_credits(user_id: int = 1) -> dict:  # noqa: ARG001
    return {"purchased_credits": 0, "total_credits": 0}


def refund_credits(
    user_id: int,  # noqa: ARG001
    amount: int,  # noqa: ARG001
    feature_name: str,  # noqa: ARG001
    description: str = "",  # noqa: ARG001
    run_id: int = None,  # noqa: ARG001
) -> dict:
    return {"refunded": 0}


def get_user_plan():
    user_id = session.get("user_id") or 1
    return {
        "user_id": user_id,
        "plan": "unlimited",
        "plan_expiry": "",
        "status": "active",
        "limits": PLAN_LIMITS["unlimited"],
    }


def reset_usage_if_new_day(user_id: int):  # noqa: ARG001
    return


def check_limit(limit_key: str, increment: bool = False):  # noqa: ARG001
    limits = PLAN_LIMITS["unlimited"]
    return True, {
        "plan": "unlimited",
        "key": limit_key,
        "used": 0,
        "max": limits.get(limit_key, 999999),
    }


def check_limit_or_credit(
    limit_key: str,
    credit_cost: int,  # noqa: ARG001
    feature_name: str,  # noqa: ARG001
    run_id: int = None,  # noqa: ARG001
) -> tuple[bool, dict]:
    _, limit_info = check_limit(limit_key, increment=False)
    return True, {
        "source": "local_unlimited",
        "credits_used": 0,
        "limit_info": limit_info,
    }
