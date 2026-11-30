"""Research (equity underwriting) layer configuration.

Plain-dict constants, following the config/portfolio_ai_config.py pattern —
no imports from core/ (core imports this module, not the other way around).

The research layer is deterministic-first: the scorecard engine computes
every number from SEC XBRL data + market prices; the AI layer (M3) only
narrates. Kill switch: RESEARCH_AI_ENABLED=0 idles the report layer while
the scorecard keeps rendering.
"""

RESEARCH_CONFIG = {
    # Scorecard cache
    # Global (not per-user) cached scorecards, invalidated by data_hash.
    "scorecard_ttl_hours": 6,
    # Symbols allowed in one batch scorecard request (compare/watchlist).
    "batch_max_symbols": 10,

    # Valuation: reverse DCF
    "erp": 0.045,                     # equity risk premium (CAPM)
    "rf_default": 0.042,              # default risk-free rate fallback
    "beta_default": 1.0,
    "wacc_floor": 0.05,
    "wacc_cap": 0.15,
    "terminal_growth": 0.025,
    "growth_years": 10,               # explicit forecast horizon
    "fade_years": 5,                  # linear fade g -> terminal after year N
    "implied_growth_lo": -0.10,       # solver bracket
    "implied_growth_hi": 0.30,
    # Scenario grid (percentage points off the solved implied growth / wacc)
    "scenario_growth_step_pp": 0.03,
    "scenario_wacc_step_pp": 0.01,

    # Market-signal enrichment
    # Kill switch: RESEARCH_SIGNALS_ENABLED=0 drops every adapter; the card
    # degrades to the pre-enrichment checklist (na items renormalize away).
    "signals_ttl_hours": 24,         # per-(symbol, kind) adapter cache
    "insider_window_days": 90,       # Form 4 lookback
    "insider_max_filings": 10,       # XML parses per refresh (SEC 10 req/s)
    "insider_min_filings": 3,        # fewer Form 4s in window -> na
    "short_interest_pct_max": 10.0,  # % of float shorted -> fail above
    # Scored signal items (merged over checklist_weights at build time;
    # absent signals emit na and drop out of the applicable-weight base).
    "signal_weights": {
        "insider_net_flow": 5,       # category: positioning
        "short_interest": 5,         # category: positioning
    },
    # Analyst ratings/targets/surprises are CONTEXT ONLY — never scored
    # (evidence is weak/lagged; narrate, don't swing the underwriting score).

    # Verdict wording: maps score to an evidence-balance label (not buy/sell).
    "verdict_bands": [
        (70, "bullish", "good"),
        (55, "likely bullish", "mid"),
        (45, "mixed", "mid"),
        (30, "likely bearish", "bad"),
        (0, "bearish", "bad"),
    ],

    # Multi-asset engines
    # Kill switches (default on): RESEARCH_CRYPTO_ENABLED /
    # RESEARCH_COMMODITIES_ENABLED / RESEARCH_FX_ENABLED = 0 -> that class
    # answers "asset_unsupported" instead of computing.
    "cot_lookback_reports": 160,      # ~3y of weekly CFTC reports
    "cot_crowded_pct": 0.90,          # net-%OI percentile -> crowded
    "funding_lookback_limit": 1000,   # Binance funding history rows (8h)
    "funding_crowded_pct": 0.90,      # trigger threshold (crowded longs)
    "oi_build_pct": 20.0,             # trigger threshold (levered build)
    "fear_greed_hi": 80,              # trigger threshold (euphoria band)
    "fx_valuation_window_days": 1260, # ~5y spot percentile
    "fx_stretch_pct": 0.90,
    # Event-risk context (NON-SCORED context block; kill switch:
    # RESEARCH_EVENT_RISK_ENABLED=0 drops it cleanly).
    "event_window_hours": 12,         # "inside the event window" horizon
    "event_lookahead_days": 7,        # events_next_7d reach
    "event_min_impact": "high",       # this impact band and above count
    # Release surprises: z-scores need a per-series history of at least this
    # many observations before they are honest (no fabricated history).
    "surprise_min_history": 8,
    "macro_weights": {
        # COT carries less weight for FX than commodities: CME currency
        # futures are a partial view of a $7T/day OTC market, while
        # commodity futures ARE the price-discovery venue.
        "fx": {"trend_200d": 30, "carry": 30, "valuation_stretch": 20,
               "cot_positioning": 20},
        # roll_yield/inventory_pressure are energy+metals fundamentals;
        # non-energy symbols drop inventories (na) and renormalise to 90.
        "commodity": {"trend_200d": 20, "cot_positioning": 25,
                      "roll_yield": 20, "inventory_pressure": 10,
                      "macro_backdrop": 15, "momentum_3m": 10},
    },
    # Roll yield: annualised ln(front/deferred)×12/months-gap — fail only in
    # deep contango; backwardation of any size passes (positive carry).
    "roll_yield_fail_pct": -5.0,
    # EIA stocks ≥ this % above the 5y seasonal average = glut → fail.
    "inventory_glut_pct": 8.0,

    # Crypto scorecard v3 (graded drivers, 6 layers)
    # Every driver scores 0-100 (higher = more supportive of a long-term
    # entry); composite = weighted mean over live drivers, withheld below
    # crypto_min_coverage and capped at crypto_cap_value when coverage is
    # below crypto_cap_coverage (an under-witnessed card must never read 100).
    "crypto_history_days": 2900,   # ~8y of dailies: 200-week MA + ATH dd
    "onchain_ttl_hours": 24,
    "crypto_min_coverage": 0.50,   # below -> score withheld
    "crypto_cap_coverage": 0.80,   # below -> composite capped
    "crypto_cap_value": 85,
    "crypto_driver_weights": {
        # cycle & valuation — 28 (on-chain, BTC-only)
        "mvrv_z": 8, "aviv": 5, "price_vs_rp": 4, "price_vs_rp_lth": 4,
        "price_vs_rp_sth": 2, "sopr_lth": 3, "cointime_vs_price": 2,
        # flows & demand — 20
        "etf_flow": 8, "stablecoin_growth": 7, "realized_cap_trend": 5,
        # positioning & fragility — 12
        "funding_regime": 7, "oi_quadrant": 5,
        # trend & cycle structure — 13
        "trend_200d": 5, "drawdown_ath": 4, "halving_phase": 2,
        "weekly_structure": 2,
        # sentiment — 12
        "fear_greed_contrarian": 12,
        # macro & liquidity regime — 15
        "dxy_trend": 5, "real_yield_trend": 5, "m2_yoy": 5,
    },
    # Band tables: ascending (edge, score) pairs — the first edge the value
    # sits at or below wins; the final pair is the catch-all. Inverse drivers
    # (e.g. mvrv_z) simply carry descending scores.
    "crypto_bands": {
        "mvrv_z": [(0, 100), (1, 85), (2, 65), (3, 40), (4, 20), (1e9, 10)],
        "aviv": [(0.8, 95), (1.0, 80), (1.2, 60), (1.4, 40), (1e9, 20)],
        "price_vs_rp": [(0.9, 90), (1.1, 70), (1.4, 45), (2.0, 30), (1e9, 20)],
        "price_vs_rp_lth": [(0.9, 90), (1.05, 70), (1.25, 45),
                            (1.6, 30), (1e9, 25)],
        "price_vs_rp_sth": [(0.97, 80), (1.1, 65), (1.3, 40), (1e9, 30)],
        "sopr_lth": [(0.8, 90), (1.0, 75), (1.15, 55), (1e9, 40)],
        "cointime_vs_price": [(0.8, 90), (1.0, 70), (1.3, 50),
                              (2.0, 35), (1e9, 25)],
        # etf_flow is scored on the average DAILY net flow (US$m) over the
        # available table window — Farside serves a rolling window only.
        "etf_flow": [(-1e9, 10), (-60, 15), (0, 35), (60, 65), (1e9, 85)],
        "stablecoin_growth": [(-1e9, 20), (-1, 20), (0, 40), (1, 60),
                              (1e9, 80)],
        "realized_cap_trend": [(-1e9, 20), (-1, 25), (0, 45), (2, 65),
                               (1e9, 80)],
        "funding_regime": [(0.4, 85), (0.6, 75), (0.75, 55), (0.9, 40),
                           (1.01, 15)],
        "drawdown_ath": [(-0.75, 85), (-0.50, 70), (-0.30, 50), (-0.15, 40),
                         (0.01, 25)],
        "halving_phase": [(183, 75), (548, 70), (730, 45), (1096, 30),
                          (1e9, 55)],
        "fear_greed_contrarian": [(25, 90), (45, 75), (55, 60), (75, 50),
                                  (101, 25)],
        # dxy_trend is the 30d change in the DTWEXBGS broad-dollar INDEX
        # (points, not percent): ±1pt ≈ a normal month's drift.
        "dxy_trend": [(-1e9, 80), (-1.0, 80), (1.0, 60), (1e9, 30)],
        "real_yield_trend": [(-1e9, 75), (-0.10, 75), (0.10, 60), (1e9, 35)],
        "m2_yoy": [(-1e9, 35), (0, 35), (3, 55), (1e9, 70)],
    },
    # trend_200d distance-above-MA200 bands (below the MA or a failing
    # 50d/200d cross can never clear 50)
    "crypto_trend_bands": [(-1e9, 20), (0.05, 60), (0.20, 70), (0.40, 55),
                           (1e9, 30)],
    # BTC halving dates (UTC) — 2028 estimated as prev + 1458 days
    "halving_dates": ["2012-11-28", "2016-07-09", "2020-05-11",
                      "2024-04-20", "2028-04-17"],
    # Risk card: BTC vol-contribution targets for the allocation rows
    "crypto_risk_targets": {"conservative": 0.005, "moderate": 0.010,
                            "aggressive": 0.020},
    "crypto_risk_alloc_cap": 0.10,

    # Checklist thresholds
    "fcf_conversion_min": 0.8,        # FCF / net income
    "dilution_max_pct": 2.0,          # YoY basic share growth (%)
    "mature_implied_growth_max": 0.15,
    "utility_implied_growth_max": 0.08,
    "net_debt_ebitda_max": 3.0,
    "utility_net_debt_ebitda_max": 5.5,
    "interest_cover_min": 5.0,        # EBIT / interest expense

    # ── Underwriting score weights (deduction per failed item; na items
    # drop out and the score renormalizes to 100)
    "checklist_weights": {
        # business quality — 35
        "roic_vs_wacc": 12,
        "fcf_conversion": 8,
        "margin_trend": 8,
        "dilution": 7,
        # fragility — 30
        "net_debt_ebitda": 10,
        "interest_cover": 6,
        "altman_z": 7,
        "beneish_m": 7,
        # price — 35
        "implied_growth_plausible": 15,
        "fcf_yield_vs_sector": 10,
        "pe_vs_sector": 10,
    },
    # Below this share of applicable weight the composite score is withheld
    # (too little evidence to score honestly).
    "min_applicable_weight_share": 0.30,

    # ── Falsifiable triggers (machine-readable, evaluated post-v1 by the
    #    watchlist digest; shown on the card as "what would change this") ──
    # Card units: fcf_yield is percent, implied_growth a fraction,
    # net_debt_ebitda a multiple, piotroski_f the 0-9 score.
    "triggers": [
        {"metric": "fcf_yield", "op": "<", "threshold": 2.0},
        {"metric": "net_debt_ebitda", "op": ">", "threshold": 3.0},
        {"metric": "implied_growth", "op": ">", "threshold": 0.20},
        {"metric": "piotroski_f", "op": "<", "threshold": 4},
        # Phase-1 signal triggers (emitted only when the live value exists)
        {"metric": "short_days_to_cover", "op": ">", "threshold": 7.0},
        {"metric": "put_call_oi", "op": ">", "threshold": 1.5},
    ],

    # Report pipeline (M3)
    "report_max_concurrent_jobs": 2,   # process-wide semaphore
    "report_section_concurrency": 3,   # S2–S7 fan-out bound
    "report_job_stale_seconds": 15 * 60,  # heartbeat timeout -> orphaned
    "report_temperature": 0.3,
    "report_section_max_tokens": 2000,
    "report_synthesis_max_tokens": 1500,
    # Digest size caps (chars) — verified-numbers context only.
    "digest_caps": {
        "facts": 10_000,
        "scorecard": 3_000,
        "news": 4_000,
    },
}
