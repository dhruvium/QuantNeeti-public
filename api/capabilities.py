"""Capability Registry API Blueprint.

Exposes the engine's machine-readable capability registry (operators,
fields, indicators, sizing models, settings schema, AST limits) as
read-only JSON at GET /api/capabilities. The registry is the single
source of truth consumed by the strategy builder UI and, in later
phases, the NL→AST generator, bias disclosures, and code view.

The payload is immutable per registry version, so responses carry the
content hash as an ETag and a short private cache window.
"""
from __future__ import annotations

from flask import Blueprint, jsonify, make_response, request

from core.capability_registry import get_registry
from core.utils import login_required_json

capabilities_bp = Blueprint("capabilities_bp", __name__, url_prefix="/api")


@capabilities_bp.get("/capabilities")
@login_required_json
def capabilities():
    """Serve the capability registry (read-only, ETag-cached)."""
    payload = get_registry()
    resp = make_response(jsonify(payload), 200)
    resp.set_etag(payload["content_hash"])
    resp.headers["Cache-Control"] = "private, max-age=300"
    return resp.make_conditional(request)
