"""Portfolio AI layer configuration.

Plain-dict constants, following the config/pricing_config.py pattern — no
imports from core/ (core imports this module, not the other way around).

The Portfolio AI layer turns the deterministic portfolio analytics into
explanations. It NEVER computes portfolio numbers: the engine calculates,
the model narrates. Kill switch: PORTFOLIO_AI_ENABLED=0 idles every
narration endpoint while the deterministic score/rules keep rendering.
"""

PORTFOLIO_AI_CONFIG = {
    # Master kill switch (mirrored by the PORTFOLIO_AI_ENABLED env var, which
    # wins when set — config here is only the code default).
    "enabled": True,
    # Narration cache: briefing/explain results are cached per
    # (user, kind, snapshot_hash). Chat is NEVER cached.
    "cache_ttl_hours": 12,
    # Free-form question guard for the chat endpoint.
    "max_question_chars": 600,
    # Chat history turns sent to the model (verified numbers only).
    "max_history_turns": 6,
    # Per-call output budget — narrations are short JSON objects, not essays.
    "max_tokens": 1_200,
    # Temperature: numbers come from the snapshot; narration should be
    # steady, not creative.
    "temperature": 0.3,
    # Simulate intents the deterministic router recognizes in chat messages.
    "simulate_intents": ("simulate_price_shock", "simulate_weight"),
    # Default shock used for the per-position sensitivity table the model
    # quotes (never computes).
    "sensitivity_shock_pct": -10.0,
    # Staleness threshold for the data-quality rule (price dates older than
    # this many days fire a "stale prices" insight).
    "stale_price_days": 5,
    # Concentration thresholds.
    "single_position_warn_pct": 40.0,
    "single_position_crit_pct": 60.0,
    "hhi_warn": 0.45,
    "hhi_crit": 0.65,
    "min_positions_warn": 3,
    # Idle-cash threshold (% of NAV) above which a "cash doing nothing"
    # insight fires.
    "idle_cash_warn_pct": 15.0,
    # Correlation cluster threshold.
    "correlation_warn": 0.85,
    # Factor-fit thresholds (mirrors the UI's low-fit masking).
    "factor_r2_min": 0.5,
    "factor_min_obs": 60,
}
