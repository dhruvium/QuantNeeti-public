"""Research API blueprint — the equity underwriting workbench.

Endpoints under ``/api/research``. Deterministic features (scorecard,
batch, compare) are free and rate-limited; the AI report (M3) is metered.
The engine computes; nothing here calls a model.
"""

from __future__ import annotations

import logging

from flask import Blueprint, jsonify, request, session

from core.rate_limit import enforce_rate_limit
from core.quota import reserve_quota
from core.utils import login_required_json
from services import research_ai_client
from services.research_service import (
    ResearchFetchError,
    ResearchUnavailable,
    ResearchUnsupportedAsset,
    get_scorecard,
    get_scorecards,
    init_research_tables,  # noqa: F401  (re-exported for quantlab.factory)
    normalize_symbol,
    research_status,
)

logger = logging.getLogger(__name__)

research_bp = Blueprint("research_bp", __name__, url_prefix="/api/research")

# Generic client-facing wording — infrastructure details (provider identity,
# account state, env var names) are logged, never returned.
MSG_BUSY = "The system is busy. Please try again later or contact support."
MSG_UNAVAILABLE = "Research is temporarily unavailable. Please try again later."
MSG_NO_DATA = "No SEC filing data was found for this symbol."


def _rate(key_suffix: str, *, limit: int, message: str, window: int = 600):
    """This blueprint's guard: one key namespace, one call shape.

    The 429 body is ``core.rate_limit``'s; only the sentence differs per
    route, so it stays a required argument rather than a default nobody reads.
    """
    user_id = session.get("user_id") or 0
    return enforce_rate_limit(f"rsr:{key_suffix}:{user_id}", limit=limit,
                              window_seconds=window, block_duration=window,
                              message=message)


def _scorecard_response(symbol: str):
    try:
        card = get_scorecard(symbol)
    except ResearchUnsupportedAsset as exc:
        # 200 with an explicit machine-readable status: the frontend shows
        # the scoped notice instead of a generic error.
        return jsonify({"ok": False, "status": "asset_unsupported",
                        "symbol": exc.symbol, "quote_type": exc.quote_type,
                        "message": exc.message}), 200
    except ResearchUnavailable as exc:
        logger.warning("scorecard unavailable (unconfigured): %s", exc)
        return jsonify({"error": MSG_UNAVAILABLE, "status": "unconfigured"}), 503
    except ResearchFetchError as exc:
        logger.warning("scorecard fetch failed: %s", exc)
        return jsonify({"error": MSG_NO_DATA}), 502
    return jsonify({"ok": True, "scorecard": card}), 200


@research_bp.route("/health", methods=["GET"])
@login_required_json
def health():
    """Config probe — is EDGAR configured, is the AI layer available."""
    return jsonify({"ok": True, **research_status()}), 200


@research_bp.route("/scorecard", methods=["GET"])
@login_required_json
def scorecard():
    """One underwriting scorecard. Free (deterministic), rate-limited,
    globally cached behind a single-flight lock."""
    blocked = _rate("scorecard", limit=30,
                    message="Too many scorecard requests — try again shortly.")
    if blocked:
        return blocked
    symbol = normalize_symbol(request.args.get("symbol") or "")
    if not symbol:
        return jsonify({"error": "Provide a US-listed equity symbol, e.g. AAPL."}), 400
    return _scorecard_response(symbol)


@research_bp.route("/scorecards", methods=["POST"])
@login_required_json
def scorecards():
    """Batch scorecards (compare view + watchlist grid). Cap 10 symbols."""
    blocked = _rate("batch", limit=10,
                    message="Too many batch requests — try again shortly.")
    if blocked:
        return blocked
    data = request.get_json(silent=True) or {}
    symbols = data.get("symbols")
    if not isinstance(symbols, list) or not symbols:
        return jsonify({"error": "Provide {\"symbols\": [\"AAPL\", ...]}"}), 400
    if len(symbols) > 10:
        return jsonify({"error": "At most 10 symbols per batch."}), 400
    return jsonify({"ok": True, "results": get_scorecards(symbols)}), 200


# AI report (M3) — metered paid depth

@research_bp.route("/report", methods=["POST"])
@login_required_json
def create_report():
    """Start (or return the existing) deep-report job. 4 credits, refunded
    on failure; idempotent per (user, symbol, data_hash) — never
    double-charges."""
    user_id: int = session["user_id"]
    if not research_ai_client.is_configured():
        return jsonify({"error": MSG_UNAVAILABLE}), 503

    blocked = _rate("report", limit=5,
                    message="Too many report requests — try again shortly.")
    if blocked:
        return blocked

    data = request.get_json(silent=True) or {}
    symbol = normalize_symbol(str(data.get("symbol") or ""))
    if not symbol:
        return jsonify({"error": "Provide a US-listed equity symbol."}), 400

    from services import research_ai_service as ras

    try:
        card = get_scorecard(symbol)
    except ResearchUnsupportedAsset as exc:
        return jsonify({"error": exc.message, "status": "asset_unsupported"}), 400
    except ResearchUnavailable as exc:
        logger.warning("report rejected (unconfigured): %s", exc)
        return jsonify({"error": MSG_UNAVAILABLE, "status": "unconfigured"}), 503
    except ResearchFetchError as exc:
        logger.warning("report rejected (fetch): %s", exc)
        return jsonify({"error": MSG_NO_DATA}), 502

    data_hash = str(card.get("data_hash") or "")
    fresh = ras.find_fresh_report(user_id, symbol, data_hash)
    if fresh is not None:
        return jsonify({"ok": True, "cached": True, "report": fresh,
                        "symbol": symbol}), 200

    active = ras.active_job_for(user_id, symbol)
    if active is not None:
        return jsonify({"ok": True, "job_id": active["job_id"], "status": "queued",
                        "stage": active.get("stage"),
                        "progress": active.get("progress", 0)}), 202

    reservation, blocked = reserve_quota("research_report")
    if blocked:
        return blocked

    credits_used = reservation.credits_used
    job_id, created = ras.start_report_job(
        user_id, symbol, credits_used=credits_used)
    return jsonify({"ok": True, "job_id": job_id, "status": "queued",
                    "charged_credits": credits_used}), 202


@research_bp.route("/report/job/<job_id>", methods=["GET"])
@login_required_json
def report_job(job_id: str):
    """Poll a report job (owner-checked; reaps stale jobs on the read path)."""
    from services import research_ai_service as ras

    job = ras.get_job(job_id, int(session["user_id"]))
    if job is None:
        return jsonify({"error": "Job not found."}), 404
    return jsonify({"ok": True, "job": job}), 200


@research_bp.route("/report/<int:report_id>", methods=["GET"])
@login_required_json
def get_report(report_id: int):
    """Fetch a completed report (owner-checked)."""
    from services import research_ai_service as ras

    report = ras.find_fresh_report_by_id(int(session["user_id"]), report_id)
    if report is None:
        return jsonify({"error": "Report not found."}), 404
    return jsonify({"ok": True, "report": report}), 200


@research_bp.route("/report/state", methods=["GET"])
@login_required_json
def report_state():
    """Restore point after a page refresh: is there a running job and/or the
    latest paid report for this symbol? Owner-checked, free."""
    from services import research_ai_service as ras

    symbol = normalize_symbol(request.args.get("symbol") or "")
    if not symbol:
        return jsonify({"error": "Provide a US-listed equity symbol."}), 400
    user_id = int(session["user_id"])
    active = ras.active_job_for(user_id, symbol)
    return jsonify({
        "ok": True,
        "active_job": ({"job_id": active["job_id"], "status": active["status"],
                        "stage": active.get("stage"),
                        "progress": active.get("progress", 0)} if active else None),
        "report": ras.latest_report_for(user_id, symbol),
    }), 200


@research_bp.route("/reports", methods=["GET"])
@login_required_json
def reports():
    """The user's report history."""
    from services import research_ai_service as ras

    symbol = normalize_symbol(request.args.get("symbol") or "")
    return jsonify({"ok": True,
                    "reports": ras.list_reports(int(session["user_id"]),
                                                symbol or None)}), 200
