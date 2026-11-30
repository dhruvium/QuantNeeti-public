"""Portfolio AI API blueprint.

Endpoints under ``/api/portfolio-ai``. Deterministic features (health
score, rules, simulator) are free; AI narrations (briefing, explain, chat)
are metered like strategy generation — daily plan quota first, purchased
credits as fallback, refunded on provider failure.

Every number these endpoints touch comes from the user's last completed
portfolio compute — the AI layer never calculates, and nothing here ever
writes to the ledger. Simulations are preview-only by construction.
"""

from __future__ import annotations

import json
import logging

from flask import Blueprint, jsonify, request, session

from core.rate_limit import enforce_rate_limit
from core.utils import db_connection, login_required_json
from data.profile_store import get_cached_profile
from services import portfolio_ai_client
from services.portfolio_ai_service import (
    PortfolioAIError,
    PortfolioAIUnavailable,
    answer_chat,
    build_briefing,
    build_explanation,
    build_recommendation_inputs,
    classify_intent,
    get_risk_profile,
    init_portfolio_ai_tables,  # noqa: F401  (re-exported for quantlab.factory)
    narrate_recommendation,
    peek_briefing_cache,
    peek_explanation_cache,
    save_risk_profile,
)
from core import portfolio_health
from core.quota import reserve_quota

logger = logging.getLogger(__name__)

portfolio_ai_bp = Blueprint("portfolio_ai_bp", __name__, url_prefix="/api/portfolio-ai")


def _load_last_snapshot(user_id: int) -> dict | None:
    """The user's last completed compute result — the AI layer's only data input."""
    conn = db_connection()
    try:
        row = conn.execute(
            """SELECT result_json FROM portfolio_jobs
               WHERE user_id = ? AND kind = 'compute' AND status = 'completed'
               ORDER BY updated_at DESC LIMIT 1""",
            (user_id,),
        ).fetchone()
    finally:
        conn.close()
    if row is None or not row["result_json"]:
        return None
    try:
        return json.loads(row["result_json"])
    except (TypeError, ValueError):
        return None


def _sector_lookup():
    """Sector resolver backed by the dashboard's cached profiles — read-only
    and fail-open: unknown/expired profiles yield None and sector rules skip."""
    def _lookup(ticker: str) -> str | None:
        try:
            profile, _fetched, stale = get_cached_profile(ticker)
        except Exception:
            return None
        if profile is None or stale:
            return None
        sector = profile.get("sector")
        return str(sector) if sector else None
    return _lookup


def _health_report(snapshot: dict) -> dict:
    return portfolio_health.evaluate_health(snapshot, sector_lookup=_sector_lookup())


def _no_compute() -> tuple:
    return jsonify({
        "error": "No portfolio analytics yet — run the compute first, then the "
                 "insights work off those verified numbers.",
        "status": "no_compute",
    }), 400


@portfolio_ai_bp.route("/health", methods=["GET"])
@login_required_json
def health():
    """Deterministic Health Score + rule insights. No AI call, no charge."""
    user_id: int = session["user_id"]
    snapshot = _load_last_snapshot(user_id)
    if snapshot is None:
        return jsonify({"status": "no_compute", "score": None, "rules": [],
                        "counts": {"critical": 0, "warn": 0, "info": 0}}), 200
    report = _health_report(snapshot)
    report["computed_at"] = snapshot.get("computed_at")
    report["prices_as_of"] = snapshot.get("prices_as_of")
    # holding list for the simulator dropdown (deterministic, no price fetch)
    report["positions"] = [
        {"ticker": str(p.get("ticker")), "weight": float(p.get("weight") or 0.0)}
        for p in ((snapshot.get("ledger") or {}).get("positions") or [])
    ]
    return jsonify(report), 200


@portfolio_ai_bp.route("/simulate", methods=["POST"])
@login_required_json
def simulate():
    """Deterministic what-if. Unmetered (no model involved) but rate-limited —
    the weight scenarios run optimizer-grade math. Never executes anything."""
    user_id: int = session["user_id"]
    blocked = enforce_rate_limit(
        f"pfsim:{user_id}", limit=10, window_seconds=60, block_duration=60,
        message="Too many simulations in a row — try again shortly.",
    )
    if blocked:
        return blocked

    snapshot = _load_last_snapshot(user_id)
    if snapshot is None:
        return _no_compute()

    data = request.get_json(silent=True) or {}
    scenario = data.get("scenario") or {}
    if not isinstance(scenario, dict) or not scenario.get("type"):
        return jsonify({"error": "Provide a scenario: {\"type\": \"price_shock\"|"
                                 "\"weight_override\"|\"rebalance\", ...}"}), 400

    from core.portfolio_simulate import simulate as run_scenario
    result = run_scenario(snapshot, scenario)
    if result.get("error"):
        return jsonify({"error": result["error"]}), 400
    return jsonify({"ok": True, "simulation": result,
                    "prices_as_of": snapshot.get("prices_as_of")}), 200


@portfolio_ai_bp.route("/briefing", methods=["POST"])
@login_required_json
def briefing():
    """AI-narrated attention briefing. On-demand only — the client fires this
    from the user's Generate-briefing click. Cache hits are free."""
    user_id: int = session["user_id"]
    if not portfolio_ai_client.is_configured():
        return jsonify({"error": "Portfolio AI explanations are unavailable right now."}), 503

    snapshot = _load_last_snapshot(user_id)
    if snapshot is None:
        return _no_compute()
    health = _health_report(snapshot)

    data = request.get_json(silent=True) or {}
    force = bool(data.get("force"))

    if not force:
        cached = peek_briefing_cache(user_id, snapshot, health)
        if cached is not None:
            return jsonify({"ok": True, "cached": True, "briefing": cached,
                            "snapshot_hash": health["snapshot_hash"],
                            "prices_as_of": snapshot.get("prices_as_of")}), 200

    reservation, blocked = reserve_quota("portfolio_ai")
    if blocked:
        return blocked

    try:
        result = build_briefing(user_id, snapshot, health, force=force)
    except PortfolioAIUnavailable as exc:
        reservation.refund(f"briefing failed ({str(exc)[:100]})")
        return jsonify({"error": "The explanation service didn't respond — try again."}), 502
    except PortfolioAIError as exc:
        return jsonify({"error": f"The briefing couldn't be completed: {exc}"}), 422

    return jsonify({"ok": True, "cached": result["cached"], "briefing": result["briefing"],
                    "snapshot_hash": result["snapshot_hash"],
                    "prices_as_of": snapshot.get("prices_as_of")}), 200


@portfolio_ai_bp.route("/explain", methods=["POST"])
@login_required_json
def explain():
    """Explain one metric/KPI from the verified snapshot. Cache hits are free."""
    user_id: int = session["user_id"]
    if not portfolio_ai_client.is_configured():
        return jsonify({"error": "Portfolio AI explanations are unavailable right now."}), 503

    data = request.get_json(silent=True) or {}
    target = str(data.get("target") or "").strip()
    if not target:
        return jsonify({"error": "Provide the metric to explain, e.g. \"sharpe\"."}), 400
    if len(target) > 60:
        return jsonify({"error": "Unknown metric."}), 400

    snapshot = _load_last_snapshot(user_id)
    if snapshot is None:
        return _no_compute()
    health = _health_report(snapshot)

    cached = peek_explanation_cache(user_id, snapshot, health, target)
    if cached is not None:
        return jsonify({"ok": True, "cached": True, "explanation": cached,
                        "target": target}), 200

    reservation, blocked = reserve_quota("portfolio_ai")
    if blocked:
        return blocked

    try:
        result = build_explanation(user_id, snapshot, health, target)
    except PortfolioAIUnavailable as exc:
        reservation.refund(f"explain failed ({str(exc)[:100]})")
        return jsonify({"error": "The explanation service didn't respond — try again."}), 502
    except PortfolioAIError as exc:
        return jsonify({"error": f"The explanation couldn't be completed: {exc}"}), 422

    return jsonify({"ok": True, "cached": result["cached"], "explanation": result["explanation"],
                    "target": target}), 200


@portfolio_ai_bp.route("/chat", methods=["POST"])
@login_required_json
def chat():
    """Portfolio chat. Deterministic router first — out-of-scope questions are
    refused without any charge; simulation intents run the real simulator."""
    user_id: int = session["user_id"]
    if not portfolio_ai_client.is_configured():
        return jsonify({"error": "Portfolio AI explanations are unavailable right now."}), 503

    data = request.get_json(silent=True) or {}
    question = str(data.get("question") or "").strip()
    if len(question) < 5:
        return jsonify({"error": "Ask a question with at least 5 characters."}), 400
    if len(question) > 600:
        return jsonify({"error": "Please keep questions under 600 characters."}), 400
    history = data.get("history") or []
    if not isinstance(history, list):
        history = []
    history = [{"role": str(h.get("role", "user"))[:12], "text": str(h.get("text", ""))[:500]}
               for h in history if isinstance(h, dict)][-12:]

    # deterministic, free pre-check: refuse out-of-scope before any metering
    if classify_intent(question)["intent"] == "out_of_scope":
        return jsonify({"ok": True, "intent": "out_of_scope", "no_charge": True,
                        "answer": {"answer":
                                   "That question is outside what I can help with here: I "
                                   "don't predict prices and I don't give buy/sell advice. "
                                   "What I can do is explain the numbers your portfolio "
                                   "analytics already computed — risks, concentration, "
                                   "performance, drift — and you can test what-if scenarios "
                                   "in the simulator.",
                                   "caveat": "Educational explanations only — not investment advice."}}), 200

    snapshot = _load_last_snapshot(user_id)
    if snapshot is None:
        return _no_compute()
    health = _health_report(snapshot)

    reservation, blocked = reserve_quota("portfolio_ai")
    if blocked:
        return blocked

    try:
        result = answer_chat(user_id, snapshot, health, question, history=history)
    except PortfolioAIUnavailable as exc:
        reservation.refund(f"chat failed ({str(exc)[:100]})")
        return jsonify({"error": "The explanation service didn't respond — try again."}), 502
    except PortfolioAIError as exc:
        return jsonify({"error": f"The answer couldn't be completed: {exc}"}), 422

    return jsonify({"ok": True, **result}), 200


@portfolio_ai_bp.route("/insight", methods=["POST"])
@login_required_json
def insight():
    """Plain-language narration of one fired rule (used by Explain on cards)."""
    user_id: int = session["user_id"]
    if not portfolio_ai_client.is_configured():
        return jsonify({"error": "Portfolio AI explanations are unavailable right now."}), 503

    data = request.get_json(silent=True) or {}
    rule_id = str(data.get("rule_id") or "").strip()
    if not rule_id:
        return jsonify({"error": "Provide the insight rule_id to explain."}), 400

    snapshot = _load_last_snapshot(user_id)
    if snapshot is None:
        return _no_compute()
    health = _health_report(snapshot)
    rule = next((r for r in health.get("rules", []) if r["id"] == rule_id), None)
    if rule is None:
        return jsonify({"error": "That insight is not active for your current snapshot."}), 404

    reservation, blocked = reserve_quota("portfolio_ai")
    if blocked:
        return blocked

    from services.portfolio_ai_service import narrate_insight
    try:
        result = narrate_insight(user_id, snapshot, health, rule)
    except PortfolioAIUnavailable as exc:
        reservation.refund(f"insight failed ({str(exc)[:100]})")
        return jsonify({"error": "The explanation service didn't respond — try again."}), 502
    except PortfolioAIError as exc:
        return jsonify({"error": f"The explanation couldn't be completed: {exc}"}), 422

    return jsonify({"ok": True, "cached": result["cached"], "insight": result["insight"],
                    "rule_id": rule_id}), 200


# v1.1: risk profile + educational recommendations

@portfolio_ai_bp.route("/profile", methods=["GET", "POST"])
@login_required_json
def risk_profile():
    """Get or save the user's risk-profile questionnaire answers."""
    user_id: int = session["user_id"]
    if request.method == "GET":
        return jsonify({"ok": True, "profile": get_risk_profile(user_id)}), 200
    data = request.get_json(silent=True) or {}
    result = save_risk_profile(user_id, data)
    if result.get("error"):
        return jsonify(result), 400
    return jsonify({"ok": True, "profile": result}), 200


@portfolio_ai_bp.route("/recommendations", methods=["POST"])
@login_required_json
def recommendations():
    """Educational recommendation preview.

    Deterministic pipeline (profile + health + optimizer targets) picks the
    weights; the AI only narrates. The user must still open the Rebalancing
    Bridge and book paper orders themselves — nothing is executed.
    """
    user_id: int = session["user_id"]
    if not portfolio_ai_client.is_configured():
        return jsonify({"error": "Portfolio AI explanations are unavailable right now."}), 503

    profile = get_risk_profile(user_id)
    if profile is None:
        return jsonify({"error": "Complete the risk-profile questionnaire first."}), 400

    snapshot = _load_last_snapshot(user_id)
    if snapshot is None:
        return _no_compute()
    health = _health_report(snapshot)

    inputs = build_recommendation_inputs(snapshot, health, profile)
    if not inputs.get("proposed_weights"):
        return jsonify({"error": "No optimizer targets available — run a compute first."}), 400

    reservation, blocked = reserve_quota("portfolio_ai")
    if blocked:
        return blocked

    try:
        narration = narrate_recommendation(user_id, snapshot, health, profile, inputs)
    except PortfolioAIUnavailable as exc:
        reservation.refund(f"recommendation failed ({str(exc)[:100]})")
        return jsonify({"error": "The explanation service didn't respond — try again."}), 502
    except PortfolioAIError as exc:
        return jsonify({"error": f"The recommendation couldn't be completed: {exc}"}), 422

    return jsonify({"ok": True, **inputs, "narration": narration,
                    "prices_as_of": snapshot.get("prices_as_of")}), 200
