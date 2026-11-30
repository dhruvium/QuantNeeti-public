"""Local workspace preferences and settings Blueprint."""
from __future__ import annotations

import datetime as dt
import json

from flask import Blueprint, jsonify, request, session

from core.shared import public_user_dict
from core.utils import bad_request, current_user, db_connection

account_bp = Blueprint("account_bp", __name__)


@account_bp.post("/api/account/preferences")
def account_preferences():
    user_id = session.get("user_id") or 1
    payload = request.get_json(force=True) or {}
    theme = str(payload.get("theme") or "dark").strip()
    if theme not in ("dark", "light", "system"):
        theme = "dark"
    with db_connection() as conn:
        conn.execute("UPDATE user_profiles SET theme = ? WHERE user_id = ?", (theme, user_id))
    return jsonify({"user": public_user_dict(current_user())})


@account_bp.get("/api/account/export")
def account_export():
    user_id = session.get("user_id") or 1
    with db_connection() as conn:
        settings_rows = conn.execute(
            "SELECT section, settings_json, updated_at FROM user_settings WHERE user_id = ?",
            (user_id,),
        ).fetchall()
    export = {}
    for row in settings_rows:
        try:
            export[row["section"]] = json.loads(row["settings_json"])
        except json.JSONDecodeError:
            export[row["section"]] = {}
    return jsonify({
        "exported_at": dt.datetime.now(dt.timezone.utc).replace(tzinfo=None).isoformat(timespec="seconds"),
        "settings": export,
    })


@account_bp.get("/api/settings")
def get_settings():
    user_id = session.get("user_id") or 1
    with db_connection() as conn:
        rows = conn.execute(
            "SELECT section, settings_json, updated_at FROM user_settings WHERE user_id = ?",
            (user_id,),
        ).fetchall()
    settings = {}
    updated_at = {}
    for row in rows:
        try:
            settings[row["section"]] = json.loads(row["settings_json"])
        except json.JSONDecodeError:
            settings[row["section"]] = {}
        updated_at[row["section"]] = row["updated_at"]
    return jsonify({"settings": settings, "updated_at": updated_at})


@account_bp.post("/api/settings")
def save_settings():
    user_id = session.get("user_id") or 1
    payload = request.get_json(force=True) or {}
    section = str(payload.get("section") or "app").strip().lower()
    settings = payload.get("settings")
    if not section:
        return bad_request("Settings section is required.")
    if not isinstance(settings, dict):
        return bad_request("Settings payload must be an object.")

    updated_at = dt.datetime.now(dt.timezone.utc).replace(tzinfo=None).isoformat(timespec="seconds")
    with db_connection() as conn:
        conn.execute(
            """
            INSERT INTO user_settings (user_id, section, settings_json, updated_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(user_id, section)
            DO UPDATE SET settings_json = excluded.settings_json, updated_at = excluded.updated_at
            """,
            (user_id, section, json.dumps(settings, separators=(",", ":")), updated_at),
        )
    return jsonify({"saved": True, "section": section, "updated_at": updated_at})
