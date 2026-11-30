"""
Strategy CRUD API Blueprint.

Provides endpoints for creating, reading, updating, deleting,
cloning, and versioning trading strategies. Supports public
strategy browsing and paginated listing.
"""

import json
from flask import Blueprint, request, jsonify, session

from core.quota import reserve_quota
from core.rate_limit import enforce_rate_limit
from core.rule_engine import RuleEngine
from core.time_utils import utc_now_iso_with_offset
from core.utils import db_connection, login_required_json


strategies_bp = Blueprint("strategies_bp", __name__, url_prefix="/api/strategies")


def init_strategy_tables(conn) -> None:
    """Create the strategies and strategy_versions tables if they don't exist.

    Args:
        conn: An open sqlite3 connection (with Row factory already set).
    """
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS strategies (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id     INTEGER NOT NULL,
            name        TEXT NOT NULL,
            description TEXT,
            rule_ast    TEXT,
            settings    TEXT,
            is_public   INTEGER DEFAULT 0,
            version     INTEGER DEFAULT 1,
            created_at  TEXT NOT NULL,
            updated_at  TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS strategy_versions (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            strategy_id INTEGER NOT NULL,
            version     INTEGER NOT NULL,
            rule_ast    TEXT,
            settings    TEXT,
            created_at  TEXT NOT NULL,
            FOREIGN KEY (strategy_id) REFERENCES strategies(id) ON DELETE CASCADE
        );
    """)


# helpers

def _strategy_to_dict(row) -> dict:
    """Convert a sqlite3.Row strategy record to a JSON-safe dict."""
    return {
        "id":          row["id"],
        "user_id":     row["user_id"],
        "name":        row["name"],
        "description": row["description"],
        "rule_ast":    json.loads(row["rule_ast"]) if row["rule_ast"] else None,
        "settings":    json.loads(row["settings"]) if row["settings"] else None,
        "is_public":   bool(row["is_public"]),
        "version":     row["version"],
        "created_at":  row["created_at"],
        "updated_at":  row["updated_at"],
    }


def _rule_ast_validation_error(rule_ast):
    """Return a 400 (response, status) for an invalid rule AST, else None.

    rule_ast=None ("no rules yet") is always allowed. Everything else must
    pass the RuleEngine structural validator (operators/fields/indicators,
    depth cap, total-node cap, bounded indicator params) BEFORE anything is
    written to the DB — stored ASTs are consumed as-is by the backtest
    worker, so unvalidated JSON must never reach the strategies table.
    """
    if rule_ast is None:
        return None
    if not isinstance(rule_ast, dict):
        return jsonify({"error": "Invalid rule set.", "details": ["rule_ast must be an object."]}), 400
    errors = RuleEngine().validate(rule_ast)
    if errors:
        return jsonify({"error": "Invalid rule set.", "details": errors}), 400
    return None


# endpoints

@strategies_bp.route("/generate", methods=["POST"])
@login_required_json
def generate_from_nl():
    """Natural language → proposed rule AST (five-stage pipeline).

    Body:
        text   (str): Plain-English strategy description (10–2000 chars).
        answer (str): Optional answer to a previous clarifying question.

    Returns 200 with status proposed|clarify|refused (nothing persisted —
    the user applies the proposal in the builder and saves explicitly),
    422 for status=error (validation exhausted), 502 on provider failure
    (credit-fallback charges refunded), 503 when unconfigured.
    """
    from core import nl_pipeline

    data = request.get_json(silent=True) or {}
    text = (data.get("text") or "").strip()
    answer = (data.get("answer") or "").strip()
    if len(text) < 10:
        return jsonify({"error": "Describe the strategy in at least 10 characters."}), 400
    if len(text) > nl_pipeline.MAX_INPUT_CHARS:
        return jsonify({"error": f"Description exceeds {nl_pipeline.MAX_INPUT_CHARS} characters."}), 400
    if not nl_pipeline.is_configured():
        return jsonify({"error": "AI strategy generation is not configured "
                                 "(missing DEEPSEEK_BACKTEST_API_KEY)."}), 503

    blocked = enforce_rate_limit(
        f"nlgen:{session['user_id']}", limit=6, window_seconds=60, block_duration=60
    )
    if blocked:
        return blocked

    reservation, blocked = reserve_quota("nl_strategy_generation")
    if blocked:
        return blocked

    try:
        outcome = nl_pipeline.generate_strategy(text, follow_up=answer or None)
    except nl_pipeline.NLPipelineError as exc:
        reservation.refund(f"generation failed ({str(exc)[:100]})")
        return jsonify({"error": f"Generation failed: {exc}"}), 502

    body = {
        "status": outcome.status,
        "interpretation": outcome.interpretation,
        "assumptions": outcome.assumptions,
        "warnings": outcome.warnings,
        "manifest": outcome.manifest,
    }
    if outcome.status == "proposed":
        body["rule_ast"] = outcome.rule_ast
        body["settings"] = outcome.settings
    elif outcome.status == "clarify":
        body["question"] = outcome.question
    else:  # refused / error
        body["reason"] = outcome.reason
        body["alternatives"] = outcome.alternatives
        body["roadmap_features"] = outcome.roadmap_features
    return jsonify(body), 200 if outcome.status != "error" else 422


@strategies_bp.route("/code-preview", methods=["POST"])
@login_required_json
def code_preview():
    """Read-only AST → Python projection of the (unsaved) builder state.

    Body: rule_ast (dict), settings (dict) — typically collected from the
    builder form so the preview mirrors exactly what Save would store.
    The AST stays canonical; the code is never parsed back or executed.
    """
    from core.codegen import generate_strategy_code

    data = request.get_json(silent=True) or {}
    invalid_ast = _rule_ast_validation_error(data.get("rule_ast"))
    if invalid_ast:
        return invalid_ast
    blocked = enforce_rate_limit(
        f"codeview:{session['user_id']}", limit=30, window_seconds=60, block_duration=60
    )
    if blocked:
        return blocked
    try:
        code = generate_strategy_code(data.get("rule_ast"), data.get("settings") or {})
    except (KeyError, TypeError, ValueError) as exc:
        return jsonify({"error": f"Could not project this strategy: {exc}"}), 400
    return jsonify({"code": code}), 200


# Both spellings are registered ("", "/") so /api/strategies never 308s to
# /api/strategies/. Behind TLS proxies that redirect carries an absolute
# Location URL, and without ProxyFix Flask built it as http:// — a
# mixed-content downgrade the browser refuses to follow, killing every
# strategy load/save on the hosted site (2026-08 incident; local dev was
# unaffected because everything is plain http there).
@strategies_bp.route("", methods=["GET"])
@strategies_bp.route("/", methods=["GET"])
@login_required_json
def list_strategies():
    """List the authenticated user's strategies with pagination.

    Query params:
        page     (int): Page number, default 1.
        per_page (int): Items per page, default 20, max 100.

    Returns:
        JSON list of strategy objects plus pagination metadata.
    """
    user_id: int = session["user_id"]
    page: int = max(1, request.args.get("page", 1, type=int))
    per_page: int = min(100, max(1, request.args.get("per_page", 20, type=int)))
    offset: int = (page - 1) * per_page

    conn = db_connection()
    try:
        total = conn.execute(
            "SELECT COUNT(*) AS cnt FROM strategies WHERE user_id = ?",
            (user_id,),
        ).fetchone()["cnt"]

        rows = conn.execute(
            "SELECT * FROM strategies WHERE user_id = ? ORDER BY updated_at DESC LIMIT ? OFFSET ?",
            (user_id, per_page, offset),
        ).fetchall()

        return jsonify({
            "strategies": [_strategy_to_dict(r) for r in rows],
            "page": page,
            "per_page": per_page,
            "total": total,
            "total_pages": max(1, -(-total // per_page)),  # ceil division
        }), 200
    finally:
        conn.close()


@strategies_bp.route("", methods=["POST"])
@strategies_bp.route("/", methods=["POST"])
@login_required_json
def create_strategy():
    """Create a new strategy for the authenticated user.

    Expected JSON body:
        name        (str):  Strategy name (required).
        description (str):  Free-text description.
        rule_ast    (dict): Rule AST as a JSON-serialisable object.
        settings    (dict): Strategy settings as a JSON-serialisable object.
        is_public   (bool): Whether the strategy is publicly visible.

    Returns:
        201 with the newly created strategy object.
    """
    data = request.get_json(silent=True) or {}
    name: str | None = data.get("name")
    if not name or not name.strip():
        return jsonify({"error": "Strategy name is required"}), 400

    invalid_ast = _rule_ast_validation_error(data.get("rule_ast"))
    if invalid_ast:
        return invalid_ast

    user_id: int = session["user_id"]
    now = utc_now_iso_with_offset()
    rule_ast_str = json.dumps(data.get("rule_ast")) if data.get("rule_ast") is not None else None
    settings_str = json.dumps(data.get("settings")) if data.get("settings") is not None else None
    is_public = 1 if data.get("is_public") else 0

    conn = db_connection()
    try:
        cur = conn.execute(
            """INSERT INTO strategies
               (user_id, name, description, rule_ast, settings, is_public, version, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, 1, ?, ?)""",
            (user_id, name.strip(), data.get("description", ""), rule_ast_str, settings_str, is_public, now, now),
        )
        conn.commit()
        row = conn.execute("SELECT * FROM strategies WHERE id = ?", (cur.lastrowid,)).fetchone()
        return jsonify(_strategy_to_dict(row)), 201
    finally:
        conn.close()


@strategies_bp.route("/<int:strategy_id>", methods=["GET"])
@login_required_json
def get_strategy(strategy_id: int):
    """Get a single strategy by ID.

    Accessible if the caller owns the strategy or if it is public.

    Args:
        strategy_id: Primary key of the strategy.

    Returns:
        200 with strategy object, or 404 / 403.
    """
    user_id: int = session["user_id"]

    conn = db_connection()
    try:
        row = conn.execute("SELECT * FROM strategies WHERE id = ?", (strategy_id,)).fetchone()
        if row is None:
            return jsonify({"error": "Strategy not found"}), 404
        if row["user_id"] != user_id and not row["is_public"]:
            return jsonify({"error": "Access denied"}), 403
        return jsonify(_strategy_to_dict(row)), 200
    finally:
        conn.close()


@strategies_bp.route("/<int:strategy_id>", methods=["PUT"])
@login_required_json
def update_strategy(strategy_id: int):
    """Update a strategy, creating a version snapshot beforehand.

    Only the owner may update. The previous rule_ast and settings are
    saved to the strategy_versions table and the version counter is
    incremented.

    Args:
        strategy_id: Primary key of the strategy.

    Returns:
        200 with the updated strategy object.
    """
    user_id: int = session["user_id"]
    data = request.get_json(silent=True) or {}

    # Validate BEFORE any DB write — a rejected update must not create a
    # version snapshot of itself either.
    invalid_ast = _rule_ast_validation_error(data.get("rule_ast"))
    if invalid_ast:
        return invalid_ast

    conn = db_connection()
    try:
        row = conn.execute("SELECT * FROM strategies WHERE id = ?", (strategy_id,)).fetchone()
        if row is None:
            return jsonify({"error": "Strategy not found"}), 404
        if row["user_id"] != user_id:
            return jsonify({"error": "Access denied"}), 403

        now = utc_now_iso_with_offset()
        current_version: int = row["version"]

        # Snapshot the current version before overwriting
        conn.execute(
            """INSERT INTO strategy_versions
               (strategy_id, version, rule_ast, settings, created_at)
               VALUES (?, ?, ?, ?, ?)""",
            (strategy_id, current_version, row["rule_ast"], row["settings"], now),
        )

        # Build SET clause dynamically for supplied fields
        allowed_fields = {"name", "description", "rule_ast", "settings", "is_public"}
        updates: list[str] = []
        params: list = []
        for field in allowed_fields:
            if field in data:
                if field in ("rule_ast", "settings"):
                    updates.append(f"{field} = ?")
                    params.append(json.dumps(data[field]) if data[field] is not None else None)
                elif field == "is_public":
                    updates.append(f"{field} = ?")
                    params.append(1 if data[field] else 0)
                else:
                    updates.append(f"{field} = ?")
                    params.append(data[field])

        new_version = current_version + 1
        updates.append("version = ?")
        params.append(new_version)
        updates.append("updated_at = ?")
        params.append(now)
        params.append(strategy_id)

        conn.execute(
            f"UPDATE strategies SET {', '.join(updates)} WHERE id = ?",
            params,
        )
        conn.commit()

        updated = conn.execute("SELECT * FROM strategies WHERE id = ?", (strategy_id,)).fetchone()
        return jsonify(_strategy_to_dict(updated)), 200
    finally:
        conn.close()


@strategies_bp.route("/<int:strategy_id>", methods=["DELETE"])
@login_required_json
def delete_strategy(strategy_id: int):
    """Delete a strategy owned by the current user.

    Args:
        strategy_id: Primary key of the strategy.

    Returns:
        200 confirmation or 404 / 403.
    """
    user_id: int = session["user_id"]

    conn = db_connection()
    try:
        row = conn.execute("SELECT * FROM strategies WHERE id = ?", (strategy_id,)).fetchone()
        if row is None:
            return jsonify({"error": "Strategy not found"}), 404
        if row["user_id"] != user_id:
            return jsonify({"error": "Access denied"}), 403

        conn.execute("DELETE FROM strategy_versions WHERE strategy_id = ?", (strategy_id,))
        conn.execute("DELETE FROM strategies WHERE id = ?", (strategy_id,))
        conn.commit()
        return jsonify({"message": "Strategy deleted"}), 200
    finally:
        conn.close()


@strategies_bp.route("/<int:strategy_id>/clone", methods=["POST"])
@login_required_json
def clone_strategy(strategy_id: int):
    """Clone an accessible strategy for the current user.

    The strategy must be owned by the caller or be public.

    Args:
        strategy_id: Primary key of the source strategy.

    Returns:
        201 with the newly cloned strategy object.
    """
    user_id: int = session["user_id"]

    conn = db_connection()
    try:
        row = conn.execute("SELECT * FROM strategies WHERE id = ?", (strategy_id,)).fetchone()
        if row is None:
            return jsonify({"error": "Strategy not found"}), 404
        if row["user_id"] != user_id and not row["is_public"]:
            return jsonify({"error": "Access denied"}), 403

        # The source AST normally passed validation when it was written, but
        # rows created before write-time validation (or hand-edited) have not.
        # Cloning must not propagate an unvalidated AST, so re-validate —
        # cheap (already-bounded node count) and it keeps stored data clean.
        source_ast = None
        if row["rule_ast"]:
            try:
                source_ast = json.loads(row["rule_ast"])
            except (json.JSONDecodeError, TypeError):
                source_ast = "unparseable"  # forces a validation failure below
        invalid_ast = _rule_ast_validation_error(source_ast)
        if invalid_ast:
            return invalid_ast

        now = utc_now_iso_with_offset()
        cloned_name = f"{row['name']} (Clone)"

        cur = conn.execute(
            """INSERT INTO strategies
               (user_id, name, description, rule_ast, settings, is_public, version, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, 0, 1, ?, ?)""",
            (user_id, cloned_name, row["description"], row["rule_ast"], row["settings"], now, now),
        )
        conn.commit()
        cloned = conn.execute("SELECT * FROM strategies WHERE id = ?", (cur.lastrowid,)).fetchone()
        return jsonify(_strategy_to_dict(cloned)), 201
    finally:
        conn.close()


@strategies_bp.route("/<int:strategy_id>/versions", methods=["GET"])
@login_required_json
def list_versions(strategy_id: int):
    """List version history for a strategy.

    Only the owner may view version history.

    Args:
        strategy_id: Primary key of the strategy.

    Returns:
        200 with a list of version snapshot objects.
    """
    user_id: int = session["user_id"]

    conn = db_connection()
    try:
        row = conn.execute("SELECT * FROM strategies WHERE id = ?", (strategy_id,)).fetchone()
        if row is None:
            return jsonify({"error": "Strategy not found"}), 404
        if row["user_id"] != user_id:
            return jsonify({"error": "Access denied"}), 403

        versions = conn.execute(
            "SELECT * FROM strategy_versions WHERE strategy_id = ? ORDER BY version DESC",
            (strategy_id,),
        ).fetchall()

        return jsonify({
            "strategy_id": strategy_id,
            "current_version": row["version"],
            "versions": [
                {
                    "id":         v["id"],
                    "version":    v["version"],
                    "rule_ast":   json.loads(v["rule_ast"]) if v["rule_ast"] else None,
                    "settings":   json.loads(v["settings"]) if v["settings"] else None,
                    "created_at": v["created_at"],
                }
                for v in versions
            ],
        }), 200
    finally:
        conn.close()


@strategies_bp.route("/public", methods=["GET"])
@login_required_json
def list_public_strategies():
    """Browse publicly shared strategies with pagination.

    Query params:
        page     (int): Page number, default 1.
        per_page (int): Items per page, default 20, max 100.
        search   (str): Optional name search (LIKE match).

    Returns:
        JSON list of public strategy objects plus pagination metadata.
    """
    page: int = max(1, request.args.get("page", 1, type=int))
    per_page: int = min(100, max(1, request.args.get("per_page", 20, type=int)))
    offset: int = (page - 1) * per_page
    search: str | None = request.args.get("search")

    conn = db_connection()
    try:
        if search:
            like_pattern = f"%{search}%"
            total = conn.execute(
                "SELECT COUNT(*) AS cnt FROM strategies WHERE is_public = 1 AND name LIKE ?",
                (like_pattern,),
            ).fetchone()["cnt"]
            rows = conn.execute(
                "SELECT * FROM strategies WHERE is_public = 1 AND name LIKE ? ORDER BY updated_at DESC LIMIT ? OFFSET ?",
                (like_pattern, per_page, offset),
            ).fetchall()
        else:
            total = conn.execute(
                "SELECT COUNT(*) AS cnt FROM strategies WHERE is_public = 1",
            ).fetchone()["cnt"]
            rows = conn.execute(
                "SELECT * FROM strategies WHERE is_public = 1 ORDER BY updated_at DESC LIMIT ? OFFSET ?",
                (per_page, offset),
            ).fetchall()

        return jsonify({
            "strategies": [_strategy_to_dict(r) for r in rows],
            "page": page,
            "per_page": per_page,
            "total": total,
            "total_pages": max(1, -(-total // per_page)),
        }), 200
    finally:
        conn.close()
