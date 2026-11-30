"""Local workbench limits and display configuration (open-access single-user mode)."""
from __future__ import annotations

import copy

SUBSCRIPTIONS_ENABLED = False

# Credit costs kept as zeroed keys for API payload compatibility
CREDIT_COSTS = {
    "dashboard_ticker_load": 0,
    "chart_refresh_basic": 0,
    "chart_refresh_advanced": 0,
    "monte_carlo_gbm": 0,
    "monte_carlo_student_t": 0,
    "options_black_scholes": 0,
    "options_black_76": 0,
    "options_binomial": 0,
    "options_trinomial": 0,
    "backtest_light": 0,
    "backtest_standard": 0,
    "backtest_heavy": 0,
    "nl_strategy_generation": 0,
    "portfolio_ai": 0,
    "research_report": 0,
    "portfolio_csv_import": 0,
    "portfolio_fama_french": 0,
    "portfolio_stress_test": 0,
    "portfolio_brinson_attribution": 0,
    "risk_refresh": 0,
    "timeseries_diagnostics": 0,
    "export_csv": 0,
    "export_json": 0,
    "export_pdf": 0,
}

PLAN_PRICES = {
    "free": {"monthly": 0, "annual": 0},
    "unlimited": {"monthly": 0, "annual": 0},
}
PLAN_PRICES_FLAT = {"free": 0, "unlimited": 0}
TOPUP_PACKS = {}

_UNLIMITED_LIMITS = {
    "dashboard_tickers": 100,
    "dashboard_refreshes": 999999,
    "forecast_fan": True,
    "pricing_models": ["black-scholes", "black", "binomial", "trinomial", "heston", "merton", "rates"],
    "risk_refreshes": 999999,
    "strategy_refreshes": 999999,
    "timeseries_refreshes": 999999,
    "pricing_refreshes": 999999,
    "nl_strategy_generation": 999999,
    "portfolio_ai": 999999,
    "research_report": 999999,
    "watchlist_symbols": 500,
    "max_indicators_per_chart": 50,
    "max_chart_layouts": 50,
    "max_backtest_lookback_years": 25,
    "chart_grid_panels": 4,
    "monte_carlo_distributions": ["gbm", "student_t"],
    "export_formats": ["csv", "json", "pdf"],
    "csv_import": True,
    "broker_sync": True,
    "fama_french": True,
    "brinson_attribution": True,
    "news_enabled": True,
    "news_delay_minutes": 0,
    "news_display_limit": 500,
    "news_ticker_display_count": 20,
}

PLAN_LIMITS = {
    "free": dict(_UNLIMITED_LIMITS),
    "pro": dict(_UNLIMITED_LIMITS),
    "elite": dict(_UNLIMITED_LIMITS),
    "unlimited": dict(_UNLIMITED_LIMITS),
}

NEWS_CONFIG = {
    "enabled": True,
    "api_default_limit": 100,
    "api_max_limit": 500,
    "client_refresh_seconds": 60,
    "sweep_interval_seconds": 60,
    "retention_hours": 2160,
}

PUBLIC_PLANS = ("free",)
_BACKEND_ONLY_LIMIT_KEYS = frozenset({
    "news_display_limit",
    "news_ticker_display_count",
})
_PUBLIC_USER_STRIP_KEYS = frozenset({"id", "role", "is_admin"})


def get_public_plan_prices() -> dict:
    return {"free": {"monthly": 0, "annual": 0}}


def get_user_facing_limits(plan: str = "unlimited") -> dict:
    raw = PLAN_LIMITS.get((plan or "unlimited").lower()) or PLAN_LIMITS["unlimited"]
    return {k: v for k, v in raw.items() if k not in _BACKEND_ONLY_LIMIT_KEYS}


def public_user_dict(user: dict | None) -> dict | None:
    if not user:
        return None
    return {k: v for k, v in user.items() if k not in _PUBLIC_USER_STRIP_KEYS}


def get_defaults() -> dict:
    return copy.deepcopy({
        "plan_limits": PLAN_LIMITS,
        "plan_prices": PLAN_PRICES,
        "credit_costs": CREDIT_COSTS,
        "topup_packs": TOPUP_PACKS,
        "news_config": NEWS_CONFIG,
    })


def apply_overrides(_data: dict) -> dict:
    return {"ok": True}


def reset_to_defaults(_section: str | None = "all", _tier: str | None = None) -> dict:
    return {"ok": True}
