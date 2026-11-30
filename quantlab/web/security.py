"""Security middleware: response headers, CSP and request guards."""
from __future__ import annotations

import os
import secrets
import time

from flask import g, request, session

_SESSION_RENEW_INTERVAL_SECONDS = int(
    os.environ.get("SESSION_RENEW_INTERVAL_SECONDS", str(6 * 3600))
)

# Content Security Policy — tuned for KaTeX, Plotly, and optional TradingView
# Advanced Charts library (when supplied locally by the operator).
_SCRIPT_SRC = (
    "script-src 'self' blob: https://cdn.jsdelivr.net https://cdn.plot.ly 'unsafe-eval'"
)


def _configured_ws_hosts() -> str:
    """Return configured Binance WebSocket hosts for CSP connect-src (empty when unconfigured)."""
    hosts = []
    for key in ("BINANCE_WS_PRIMARY", "BINANCE_WS_FALLBACK"):
        val = (os.environ.get(key) or "").strip()
        if val.startswith(("ws://", "wss://")):
            hosts.append(val)
    return (" " + " ".join(hosts)) if hosts else ""


def register_security_headers(app) -> None:
    """Attach baseline security headers to every response."""

    @app.after_request
    def set_security_headers(response):
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Strict-Transport-Security"] = (
            "max-age=31536000; includeSubDomains; preload"
        )
        response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
        response.headers["Permissions-Policy"] = (
            "camera=(), microphone=(), geolocation=(), payment=(), usb=(), "
            "magnetometer=(), gyroscope=(), accelerometer=()"
        )
        nonce = getattr(g, "csp_nonce", None)
        script_src = _SCRIPT_SRC + (f" 'nonce-{nonce}'" if nonce else "")
        ws_hosts = _configured_ws_hosts()
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; "
            + script_src + "; "
            "worker-src 'self' blob:; "
            "style-src 'self' https://cdn.jsdelivr.net https://fonts.googleapis.com 'unsafe-inline'; "
            "img-src 'self' data: blob: https:; "
            "font-src 'self' https://fonts.gstatic.com https://cdn.jsdelivr.net; "
            f"connect-src 'self' blob:{ws_hosts}; "
            "frame-src 'self' blob: data:; "
            "frame-ancestors 'none'; "
            "base-uri 'self'; "
            "form-action 'self'; "
            "object-src 'none'"
        )
        return response


def register_session_persistence(app) -> None:
    """Rolling session lifetime for the workspace session."""

    @app.before_request
    def _keep_session_persistent():
        if not session.get("user_id"):
            return
        if not session.permanent:
            session.permanent = True
        now = int(time.time())
        try:
            last_renewed = int(session.get("_renewed_at") or 0)
        except (TypeError, ValueError):
            last_renewed = 0
        if now - last_renewed >= _SESSION_RENEW_INTERVAL_SECONDS:
            session["_renewed_at"] = now


def register_csrf_guards(app) -> None:
    """App-level before_request guards."""
    from core.shared import csrf_json_guard

    app.before_request(csrf_json_guard)

    @app.before_request
    def _assign_csp_nonce():
        g.csp_nonce = secrets.token_urlsafe(16)

    @app.context_processor
    def _csp_nonce():
        return {"csp_nonce": getattr(g, "csp_nonce", "")}
