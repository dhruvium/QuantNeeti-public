"""Application factory.

`create_app()` is the ONLY place that assembles a runnable Flask app.
"""
from __future__ import annotations

import datetime as dt
import logging
import os
import secrets
from pathlib import Path

from dotenv import load_dotenv
from flask import Flask, current_app, jsonify, render_template, request, session

from core.env import is_production
from core.shared import SESSION_COOKIE_SECURE
from core.utils import db_connection
from quantlab.observability import register_request_correlation
from quantlab.web.security import (
    register_csrf_guards,
    register_security_headers,
    register_session_persistence,
)
from quantlab.web.templating import register_templating

_PROJECT_ROOT = Path(__file__).resolve().parent.parent
_log = logging.getLogger(__name__)
_DEV_FALLBACK_SECRET: str | None = None


def _require_secret_key() -> str:
    global _DEV_FALLBACK_SECRET
    secret = os.environ.get("SECRET_KEY", "").strip()
    if secret and secret != "dev-change-this-secret-key":
        return secret
    if is_production():
        raise RuntimeError(
            "SECRET_KEY environment variable is required in production. "
            'Set a random value in .env (e.g. python -c "import secrets; print(secrets.token_hex(32))").'
        )
    if _DEV_FALLBACK_SECRET is None:
        _DEV_FALLBACK_SECRET = secrets.token_hex(32)
        _log.info("SECRET_KEY unset in development mode; using ephemeral process secret.")
    return _DEV_FALLBACK_SECRET


def create_app() -> Flask:
    load_dotenv()

    app = Flask(
        __name__,
        template_folder=str(_PROJECT_ROOT / "templates"),
        static_folder=str(_PROJECT_ROOT / "static"),
    )
    app.config["SECRET_KEY"] = _require_secret_key()
    app.config["SITE_MAINTENANCE"] = False

    from werkzeug.middleware.proxy_fix import ProxyFix
    app.wsgi_app = ProxyFix(app.wsgi_app, x_proto=1)

    # Session cookie hardening
    app.config["SESSION_COOKIE_HTTPONLY"] = True
    app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
    app.config["SESSION_COOKIE_SECURE"] = SESSION_COOKIE_SECURE
    if SESSION_COOKIE_SECURE:
        app.config["SESSION_COOKIE_NAME"] = "__Host-session"
        app.config["SESSION_COOKIE_PATH"] = "/"

    try:
        session_days = max(1, int(os.environ.get("SESSION_LIFETIME_DAYS", "14")))
    except ValueError:
        session_days = 14
    app.config["PERMANENT_SESSION_LIFETIME"] = dt.timedelta(days=session_days)
    app.config["SESSION_REFRESH_EACH_REQUEST"] = False

    register_request_correlation(app)
    register_security_headers(app)
    register_templating(app)

    from quantlab.web.static_cache import register_static_cache
    register_static_cache(app)

    from quantlab.web.compression import register_compression
    register_compression(app)

    # Database schema, candle store, migrations
    from quantlab.database.schema import init_db
    from quantlab.database.migrations import run_migrations
    init_db()

    from data.ohlc_store import init_ohlc_store
    init_ohlc_store()
    run_migrations()

    # Core workbench blueprints (13 blueprints)
    from api.strategies import strategies_bp
    from api.backtests import backtests_bp
    from api.capabilities import capabilities_bp
    from api.portfolio import portfolio_bp
    from api.portfolio_ai import portfolio_ai_bp
    from api.research import research_bp
    from api.watchlist import watchlist_bp
    from api.pages import pages_bp
    from api.auth import auth_bp
    from api.account import account_bp
    from api.market_data import market_data_bp
    from api.quant import quant_bp
    from api.macro import macro_bp

    app.register_blueprint(strategies_bp)
    app.register_blueprint(backtests_bp)
    app.register_blueprint(capabilities_bp)
    app.register_blueprint(portfolio_bp)
    app.register_blueprint(portfolio_ai_bp)
    app.register_blueprint(research_bp)
    app.register_blueprint(watchlist_bp)
    app.register_blueprint(pages_bp)
    app.register_blueprint(auth_bp)
    app.register_blueprint(account_bp)
    app.register_blueprint(market_data_bp)
    app.register_blueprint(quant_bp)
    app.register_blueprint(macro_bp)

    # Feature tables
    from api.strategies import init_strategy_tables
    from api.backtests import init_backtest_tables
    from api.portfolio import init_portfolio_tables
    from api.portfolio_ai import init_portfolio_ai_tables
    from api.research import init_research_tables
    from api.watchlist import init_watchlist_tables
    from core.unsupported_input import init_unsupported_input_tables

    with db_connection() as conn:
        init_strategy_tables(conn)
        init_backtest_tables(conn)
        init_portfolio_tables(conn)
        init_portfolio_ai_tables(conn)
        init_research_tables(conn)
        init_watchlist_tables(conn)
        init_unsupported_input_tables(conn)

    # Single-user local workspace: auto-bind session to the seeded local user
    @app.before_request
    def _bind_local_workspace_user():
        if "user_id" not in session:
            session["user_id"] = 1

    register_csrf_guards(app)
    register_session_persistence(app)

    from werkzeug.exceptions import HTTPException

    @app.errorhandler(HTTPException)
    def _api_http_exception(exc):
        if request.path.startswith("/api/"):
            return jsonify({"error": exc.description}), exc.code
        return exc

    @app.errorhandler(Exception)
    def _api_unhandled_exception(exc):
        if request.path.startswith("/api/"):
            current_app.logger.exception("Unhandled API error on %s", request.path)
            return jsonify({"error": "Internal server error."}), 500
        raise exc

    @app.errorhandler(404)
    def _page_not_found(exc):
        if request.path.startswith("/api/"):
            return jsonify({"error": exc.description}), 404
        return render_template("404.html"), 404

    return app
