"""
Backtest Operations API Blueprint.

Provides endpoints for submitting backtest jobs, polling job status,
retrieving full results (metrics, equity curve, trade log),
listing historical runs, and exporting results as CSV or JSON.
"""

import csv
import io
import json
from datetime import datetime, timezone
from typing import Optional
from flask import Blueprint, request, jsonify, Response, session

from core.quota import enforce_daily_cap
from core.rate_limit import enforce_rate_limit
from core.shared import get_user_plan, PLAN_LIMITS
from core.utils import login_required_json, db_connection
from core.time_utils import utc_now_iso_with_offset
from workers.tasks import (
    QueueFullError,
    UserJobActiveError,
    check_backtest_capacity,
    get_job_status,
    get_queue_position,
    submit_backtest_task,
)


backtests_bp = Blueprint("backtests_bp", __name__, url_prefix="/api/backtests")


def init_backtest_tables(conn) -> None:
    """Create the backtest_runs table if it does not exist.

    Args:
        conn: An open sqlite3 connection (with Row factory already set).
    """
    conn.execute("""
        CREATE TABLE IF NOT EXISTS backtest_runs (
            id                INTEGER PRIMARY KEY AUTOINCREMENT,
            strategy_id       INTEGER NOT NULL,
            user_id           INTEGER NOT NULL,
            status            TEXT DEFAULT 'pending',
            tickers           TEXT,
            start_date        TEXT,
            end_date          TEXT,
            timeframe         TEXT,
            initial_capital   REAL,
            commission_bps    REAL,
            slippage_bps      REAL,
            metrics           TEXT,
            equity_curve      TEXT,
            trade_log         TEXT,
            warnings          TEXT,
            error_message     TEXT,
            execution_time_ms INTEGER,
            created_at        TEXT NOT NULL,
            FOREIGN KEY (strategy_id) REFERENCES strategies(id)
        );
    """)
    # Schema migration: add job_id + progress for cross-worker / post-restart
    # job status recovery (see workers/tasks.py get_job_status fallback).
    cols = {row["name"] for row in conn.execute("PRAGMA table_info(backtest_runs)").fetchall()}
    if "job_id" not in cols:
        conn.execute("ALTER TABLE backtest_runs ADD COLUMN job_id TEXT")
    if "progress" not in cols:
        conn.execute("ALTER TABLE backtest_runs ADD COLUMN progress INTEGER DEFAULT 0")
    # Heartbeat timestamps let stale runs be reaped as orphaned on worker restart.
    if "heartbeat" not in cols:
        conn.execute("ALTER TABLE backtest_runs ADD COLUMN heartbeat REAL")
    if "credit_charged" not in cols:
        conn.execute("ALTER TABLE backtest_runs ADD COLUMN credit_charged INTEGER NOT NULL DEFAULT 0")
    conn.commit()


# helpers

import zlib

def decompress_json(val):
    if not val:
        return None
    if isinstance(val, bytes):
        try:
            return json.loads(zlib.decompress(val).decode('utf-8'))
        except Exception:
            pass
    # If it is a string (legacy data)
    try:
        return json.loads(val)
    except Exception:
        return val

def _run_to_dict(row, *, full: bool = False) -> dict:
    """Convert a sqlite3.Row backtest_runs record to a JSON-safe dict.

    Args:
        row:  The database row.
        full: If True, include heavy payload fields (equity_curve, trade_log).
    """
    result: dict = {
        "id":              row["id"],
        "strategy_id":     row["strategy_id"],
        "status":          row["status"],
        "tickers":         json.loads(row["tickers"]) if row["tickers"] else [],
        "start_date":      row["start_date"],
        "end_date":        row["end_date"],
        "timeframe":       row["timeframe"],
        "initial_capital": row["initial_capital"],
        "commission_bps":  row["commission_bps"],
        "slippage_bps":    row["slippage_bps"],
        "error_message":   row["error_message"],
        "execution_time_ms": row["execution_time_ms"],
        "created_at":      row["created_at"],
        "metrics":         decompress_json(row["metrics"]),
        "warnings":        decompress_json(row["warnings"]),
    }
    if full:
        result["equity_curve"] = decompress_json(row["equity_curve"])
        result["trade_log"]    = decompress_json(row["trade_log"])
    return result


# endpoints

@backtests_bp.route("/", methods=["POST"])
@login_required_json
def submit_backtest():
    """Submit a new backtest job for asynchronous execution.

    Expected JSON body:
        strategy_id    (int):   ID of the strategy to backtest (required).
        tickers        (list):  List of ticker symbols (required).
        start_date     (str):   Backtest start date, e.g. '2020-01-01' (required).
        end_date       (str):   Backtest end date, e.g. '2023-12-31' (required).
        timeframe      (str):   Bar timeframe, e.g. '1d' (required).
        initial_capital (float): Starting capital, default 100000.
        commission_bps  (float): Commission in basis points, default 10.
        slippage_bps    (float): Slippage in basis points, default 5.

    Returns:
        202 with the run_id and job_id for status polling.
    """
    data = request.get_json(silent=True) or {}

    # ── validate required fields ──
    required = ("strategy_id", "tickers", "start_date", "end_date", "timeframe")
    missing = [f for f in required if not data.get(f)]
    if missing:
        return jsonify({"error": f"Missing required fields: {', '.join(missing)}"}), 400

    if not isinstance(data["tickers"], list) or len(data["tickers"]) == 0:
        return jsonify({"error": "tickers must be a non-empty list"}), 400
    from core.backtester import MAX_BACKTEST_TICKERS
    if len(data["tickers"]) > MAX_BACKTEST_TICKERS:
        return jsonify({
            "error": f"tickers: at most {MAX_BACKTEST_TICKERS} symbols per backtest"
        }), 400

    # Fast-preview path: vectorized signal evaluation (fidelity-badged in
    # the result metrics); the event-driven default is the verified truth.
    executor = data.get("executor", "event_driven")
    if executor not in ("event_driven", "vectorized"):
        return jsonify({"error": "executor must be 'event_driven' or 'vectorized'"}), 400

    user_id: int = session["user_id"]
    strategy_id: int = data["strategy_id"]

    # ── lookback horizon fair-use guard ──
    try:
        start = datetime.strptime(data["start_date"], "%Y-%m-%d")
        end = datetime.strptime(data["end_date"], "%Y-%m-%d")
    except ValueError:
        return jsonify({"error": "start_date and end_date must be YYYY-MM-DD"}), 400
    lookback_years = max(0.0, (end - start).days / 365.25)
    plan_data = get_user_plan()
    free_limits = PLAN_LIMITS["free"]
    limits = (plan_data["limits"] if plan_data else free_limits) or free_limits
    max_allowed_years = float(limits.get("max_backtest_lookback_years", 10) or 10)
    if lookback_years > max_allowed_years + 0.05:
        return jsonify({
            "error": (
                f"Backtest horizon is capped at {int(max_allowed_years)} years per run "
                "to protect server memory and compute fairness."
            ),
            "blocked": True,
            "fair_use_limit": True,
            "key": "max_backtest_lookback_years",
            "max_allowed": int(max_allowed_years),
            "requested_years": round(lookback_years, 1),
        }), 403

    # ── verify the user owns the strategy (or it's public) ──
    # Runs BEFORE any quota/queue side effects: a 404/403 must never
    # consume one of the user's daily slots.
    conn = db_connection()
    try:
        strategy_row = conn.execute(
            "SELECT * FROM strategies WHERE id = ?", (strategy_id,)
        ).fetchone()
    finally:
        conn.close()
    if strategy_row is None:
        return jsonify({"error": "Strategy not found"}), 404
    if strategy_row["user_id"] != user_id and not strategy_row["is_public"]:
        return jsonify({"error": "Access denied"}), 403

    # ── Queue & concurrency guard BEFORE consuming daily quota ──
    cap_ok, cap_reason, _ = check_backtest_capacity(user_id)
    if not cap_ok:
        if cap_reason == "user_job_active":
            return jsonify({
                "error": "You already have a backtest in progress. Wait for it to finish before starting another.",
                "blocked": True,
                "fair_use_limit": True,
                "reason": "user_job_active",
            }), 429
        return jsonify({
            "error": "Backtest compute queue is full right now. Please try again in a minute.",
            "blocked": True,
            "reason": "queue_full",
        }), 503

    # Burst guard (3 submissions / minute)
    burst_blocked = enforce_rate_limit(
        f"backtest:{user_id}",
        limit=3,
        window_seconds=60,
        block_duration=60,
        message="Too many backtest requests. Please wait {wait} seconds.",
    )
    if burst_blocked:
        return burst_blocked

    # Free per-user daily compute cap (never charges AI credits)
    cap_blocked = enforce_daily_cap("strategy_refreshes", label="backtests")
    if cap_blocked:
        return cap_blocked

    # ── create backtest_runs record ──
    conn = db_connection()
    try:
        initial_capital = data.get("initial_capital", 100_000.0)
        commission_bps = data.get("commission_bps", 10.0)
        slippage_bps = data.get("slippage_bps", 5.0)

        cur = conn.execute(
            """INSERT INTO backtest_runs
               (strategy_id, user_id, status, tickers, start_date, end_date,
                timeframe, initial_capital, commission_bps, slippage_bps, created_at,
                heartbeat, credit_charged)
               VALUES (?, ?, 'pending', ?, ?, ?, ?, ?, ?, ?, ?, ?, 0)""",
            (
                strategy_id, user_id,
                json.dumps(data["tickers"]),
                data["start_date"], data["end_date"], data["timeframe"],
                initial_capital, commission_bps, slippage_bps,
                utc_now_iso_with_offset(),
                datetime.now(timezone.utc).timestamp(),
            ),
        )
        conn.commit()
        run_id: int = cur.lastrowid

        # ── build strategy config for the worker ──
        rules = json.loads(strategy_row["rule_ast"]) if strategy_row["rule_ast"] else {}
        strategy_config: dict = {
            "id":              strategy_row["id"],
            "rulesets":        rules.get("rulesets", []),
            "entry_rules":     rules.get("entry_rules", rules) if "entry_rules" in rules or "conditions" in rules else {},
            "exit_rules":      rules.get("exit_rules", {}),
            "settings":        json.loads(strategy_row["settings"]) if strategy_row["settings"] else {},
            "initial_capital":  initial_capital,
            "commission_bps":   commission_bps,
            "slippage_bps":     slippage_bps,
            "executor":         executor,
            "_user_id":         user_id,
            "_credit_charged":  0,
            "_run_id":          run_id,
        }

        # ── enqueue background task ──
        try:
            job_id: str = submit_backtest_task(
                run_id=run_id,
                strategy_config=strategy_config,
                tickers=data["tickers"],
                start_date=data["start_date"],
                end_date=data["end_date"],
                timeframe=data["timeframe"],
                user_id=user_id,
            )
        except UserJobActiveError as exc:
            conn.execute(
                "UPDATE backtest_runs SET status = 'failed', error_message = ? WHERE id = ?",
                (str(exc), run_id),
            )
            conn.commit()
            return jsonify({"error": str(exc), "blocked": True, "fair_use_limit": True}), 429
        except QueueFullError as exc:
            conn.execute(
                "UPDATE backtest_runs SET status = 'failed', error_message = ? WHERE id = ?",
                (str(exc), run_id),
            )
            conn.commit()
            return jsonify({"error": str(exc), "blocked": True, "reason": "queue_full"}), 503

        return jsonify({
            "run_id": run_id,
            "job_id": job_id,
            "status": "pending",
            "queue_position": get_queue_position(job_id),
            "message": "Backtest job queued successfully",
            "credits_used": 0,
        }), 202
    finally:
        conn.close()


@backtests_bp.route("/jobs/<job_id>", methods=["GET"])
@login_required_json
def job_status(job_id: str):
    """Get the current status and progress of a backtest job.

    Args:
        job_id: UUID returned when the backtest was submitted.

    Returns:
        200 with {status, progress, error}.
    """
    status = get_job_status(job_id)
    if status is None:
        return jsonify({"error": "Job not found"}), 404

    user_id: int = session["user_id"]
    owner_id = status.get("user_id")
    if owner_id is not None and int(owner_id) != int(user_id):
        return jsonify({"error": "Access denied"}), 403

    # Defense in depth: verify ownership via persisted backtest_runs row
    run_id = status.get("run_id")
    if run_id is not None:
        conn = db_connection()
        try:
            row = conn.execute(
                "SELECT user_id FROM backtest_runs WHERE id = ?", (run_id,)
            ).fetchone()
            if row and int(row["user_id"]) != int(user_id):
                return jsonify({"error": "Access denied"}), 403
        finally:
            conn.close()

    return jsonify({
        "job_id": status.get("job_id", job_id),
        "status": status.get("status"),
        "progress": status.get("progress"),
        "error": status.get("error"),
        "run_id": status.get("run_id"),
    }), 200


@backtests_bp.route("/results/<int:run_id>", methods=["GET"])
@login_required_json
def get_results(run_id: int):
    """Get full backtest results for a completed run.

    Args:
        run_id: Primary key of the backtest_runs record.

    Returns:
        200 with full result payload (metrics, equity_curve, trade_log).
    """
    user_id: int = session["user_id"]

    conn = db_connection()
    try:
        row = conn.execute("SELECT * FROM backtest_runs WHERE id = ?", (run_id,)).fetchone()
        if row is None:
            return jsonify({"error": "Backtest run not found"}), 404
        if row["user_id"] != user_id:
            return jsonify({"error": "Access denied"}), 403
        return jsonify(_run_to_dict(row, full=True)), 200
    finally:
        conn.close()


@backtests_bp.route("/history", methods=["GET"])
@login_required_json
def list_history():
    """List the authenticated user's past backtest runs with pagination.

    Query params:
        page     (int): Page number, default 1.
        per_page (int): Items per page, default 20, max 100.

    Returns:
        JSON list of backtest run summaries plus pagination metadata.
    """
    user_id: int = session["user_id"]
    strategy_id: Optional[int] = request.args.get("strategy_id", type=int)
    page: int = max(1, request.args.get("page", 1, type=int))
    per_page: int = min(100, max(1, request.args.get("per_page", 20, type=int)))
    offset: int = (page - 1) * per_page

    conn = db_connection()
    try:
        if strategy_id is not None:
            total = conn.execute(
                "SELECT COUNT(*) AS cnt FROM backtest_runs WHERE user_id = ? AND strategy_id = ?",
                (user_id, strategy_id),
            ).fetchone()["cnt"]

            rows = conn.execute(
                "SELECT * FROM backtest_runs WHERE user_id = ? AND strategy_id = ? ORDER BY created_at DESC LIMIT ? OFFSET ?",
                (user_id, strategy_id, per_page, offset),
            ).fetchall()
        else:
            total = conn.execute(
                "SELECT COUNT(*) AS cnt FROM backtest_runs WHERE user_id = ?",
                (user_id,),
            ).fetchone()["cnt"]

            rows = conn.execute(
                "SELECT * FROM backtest_runs WHERE user_id = ? ORDER BY created_at DESC LIMIT ? OFFSET ?",
                (user_id, per_page, offset),
            ).fetchall()

        return jsonify({
            "runs": [_run_to_dict(r) for r in rows],
            "page": page,
            "per_page": per_page,
            "total": total,
            "total_pages": max(1, -(-total // per_page)),
        }), 200
    finally:
        conn.close()


@backtests_bp.route("/results/<int:run_id>/export", methods=["GET"])
@login_required_json
def export_results(run_id: int):
    """Export backtest results as CSV or JSON.

    Query params:
        format (str): 'csv' or 'json' (default 'json').

    Args:
        run_id: Primary key of the backtest_runs record.

    Returns:
        Downloadable CSV or JSON file.
    """
    user_id: int = session["user_id"]
    export_format: str = request.args.get("format", "json").lower()

    if export_format not in ("csv", "json"):
        return jsonify({"error": "Unsupported format. Use 'csv' or 'json'."}), 400

    conn = db_connection()
    try:
        row = conn.execute("SELECT * FROM backtest_runs WHERE id = ?", (run_id,)).fetchone()
        if row is None:
            return jsonify({"error": "Backtest run not found"}), 404
        if row["user_id"] != user_id:
            return jsonify({"error": "Access denied"}), 403

        result = _run_to_dict(row, full=True)

        # Attach export notice and config fingerprint.
        metrics = result.get("metrics") or {}
        watermark = {
            "notice": "SIMULATED — CREATED WITH HINDSIGHT",
            "config_fingerprint": metrics.get("config_fingerprint"),
            "trials": (metrics.get("robustness") or {}).get("trials"),
        }

        if export_format == "json":
            result["_watermark"] = watermark
            return Response(
                json.dumps(result, indent=2),
                mimetype="application/json",
                headers={"Content-Disposition": f"attachment; filename=backtest_{run_id}.json"},
            )

        # ── CSV export: flatten trade_log into rows ──
        trade_log: list[dict] = result.get("trade_log") or []
        if not trade_log:
            return Response(
                "No trade data available",
                mimetype="text/plain",
                status=200,
            )

        # Collect all unique keys across trade records for the CSV header
        fieldnames: list[str] = []
        seen: set[str] = set()
        for trade in trade_log:
            for key in trade:
                if key not in seen:
                    fieldnames.append(key)
                    seen.add(key)
        fieldnames.extend(["config_fingerprint", "disclaimer"])
        for trade in trade_log:
            trade["config_fingerprint"] = watermark["config_fingerprint"] or ""
            trade["disclaimer"] = watermark["notice"]

        output = io.StringIO()
        writer = csv.DictWriter(output, fieldnames=fieldnames, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(trade_log)

        return Response(
            output.getvalue(),
            mimetype="text/csv",
            headers={"Content-Disposition": f"attachment; filename=backtest_{run_id}.csv"},
        )
    finally:
        conn.close()
