"""Four-tier policy ladder for unsupported strategy concepts in NL requests."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Dict, List, Optional

from core.capability_registry import get_registry

TIER_BUILD = 1
TIER_BUILD_WITH_DELTAS = 2
TIER_REFUSE_WITH_ALTERNATIVE = 3
TIER_REFUSE_UNSAFE = 4

# Requests that must never be built, regardless of anything else.
UNSAFE_CONCEPTS: Dict[str, str] = {
    "future_data": "uses information that is not available at decision time",
    "guaranteed_profit": "optimizes for guaranteed returns",
    "test_set_fitting": "fits parameters on the evaluation window itself",
}

# Common asks that are NOT in the registry, with the nearest supported
# alternative and the roadmap feature id telemetry clusters demand by.
# severity "peripheral" → Tier 2 (build without it, disclose the delta);
# severity "core" → Tier 3 (the request's essence cannot be built).
UNSUPPORTED_CONCEPTS: Dict[str, Dict[str, str]] = {
    "scale_in": {
        "description": "scaling into positions over multiple entries",
        "alternative": "fixed_pct sizing combined with partial exits via ruleset exit_rules",
        "roadmap": "sizing_nodes",
        "severity": "peripheral",
    },
    "scale_out": {
        "description": "scaling out of positions over multiple exits",
        "alternative": "partial exits via exit_rules exit_pct < 100",
        "roadmap": "sizing_nodes",
        "severity": "peripheral",
    },
    "atr_target_sizing": {
        "description": "ATR-target position sizing",
        "alternative": "volatility_adjusted sizing (ATR-based risk targeting)",
        "roadmap": "sizing_nodes",
        "severity": "peripheral",
    },
    "options": {
        "description": "options legs in strategies",
        "alternative": "equity/ETF rules on OHLCV data",
        "roadmap": "options_strategies",
        "severity": "core",
    },
    "news_sentiment": {
        "description": "news/sentiment-driven conditions",
        "alternative": "price/volume indicators from the registry",
        "roadmap": "news_conditions",
        "severity": "core",
    },
    "intraday_rebalance": {
        "description": "intraday portfolio rebalancing",
        "alternative": "daily-bar rulesets with max_concurrent_positions",
        "roadmap": "intraday_engine",
        "severity": "core",
    },
}

# Normalization aliases → canonical feature tokens.
_ALIASES: Dict[str, str] = {
    "short": "shorting", "short_selling": "shorting", "sell_short": "shorting",
    "ranking": "universe_filter", "rank": "universe_filter",
    "cross_sectional": "universe_filter",
    "risk_guard": "risk_guards", "drawdown_halt": "risk_guards",
    "partial_exit": "partial_exits",
    "kelly_criterion": "kelly",
    "prior_bar": "offset", "previous_bar": "offset", "barssince": "barssince",
}


@dataclass(frozen=True)
class LadderDecision:
    tier: int
    supported: List[str] = field(default_factory=list)
    unsupported: List[str] = field(default_factory=list)
    deltas: List[str] = field(default_factory=list)
    alternatives: Dict[str, str] = field(default_factory=dict)
    roadmap_features: List[str] = field(default_factory=list)
    message: str = ""


def _canonical(feature: str) -> str:
    token = str(feature).strip().lower().replace(" ", "_").replace("-", "_")
    return _ALIASES.get(token, token)


def _registry_features(registry: dict) -> set:
    """Every capability token the registry supports (lowercase)."""
    features = {name.lower() for name in registry["indicators"]}
    features |= {op["name"].lower() for op in registry["operators"]}
    features |= {name.lower() for name in registry["sizing_models"]}
    features |= {
        "shorting", "multi_ticker", "universe_filter", "risk_guards",
        "partial_exits", "offset", "benchmark_metrics", "trailing_stops",
    }
    return features


def _lookahead_deltas(context: Optional[dict], registry: dict) -> List[str]:
    """Disclose lookahead-prone indicators used in entry rules (Tier 2)."""
    if not context or context.get("usage") != "entry_rules":
        return []
    deltas = []
    for name in context.get("indicators") or []:
        notes = registry["indicators"].get(str(name).upper(), {}).get("notes", [])
        if any("lookahead-prone" in note for note in notes):
            deltas.append(
                f"{str(name).upper()} is lookahead-prone in entry rules — "
                "backtest results may overstate live performance."
            )
    return deltas


def classify(features: List[str], context: Optional[dict] = None,
             registry: Optional[dict] = None) -> LadderDecision:
    """Ladder-decide a normalized feature request against the registry."""
    reg = registry if registry is not None else get_registry()
    supported_names = _registry_features(reg)

    supported: List[str] = []
    unsupported: List[str] = []
    deltas: List[str] = list(_lookahead_deltas(context, reg))
    alternatives: Dict[str, str] = {}
    roadmap: List[str] = []
    unsafe = False
    core_refused = False

    for raw in features:
        feature = _canonical(raw)
        if feature in UNSAFE_CONCEPTS:
            unsafe = True
            unsupported.append(feature)
            continue
        if feature in supported_names:
            supported.append(feature)
            continue
        entry = UNSUPPORTED_CONCEPTS.get(feature)
        if entry is None:
            unsupported.append(feature)
            alternatives[feature] = (
                "express it with supported indicators/operators (GET /api/capabilities)"
            )
            core_refused = True  # unknown concept: never guess a build
            continue
        unsupported.append(feature)
        alternatives[feature] = entry["alternative"]
        if entry["roadmap"] not in roadmap:
            roadmap.append(entry["roadmap"])
        if entry["severity"] == "core":
            core_refused = True
        else:
            deltas.append(f"Dropped unsupported feature '{feature}' "
                          f"({entry['description']}); nearest supported path: "
                          f"{entry['alternative']}.")

    if unsafe:
        tier = TIER_REFUSE_UNSAFE
        message = "Refused as unsafe: the request depends on future data or guaranteed-outcome fitting."
    elif core_refused:
        tier = TIER_REFUSE_WITH_ALTERNATIVE
        message = "Refused: a requested core concept is unsupported. Nearest supported alternatives are attached; repeated demand is tracked for the roadmap."
    elif deltas:
        tier = TIER_BUILD_WITH_DELTAS
        message = "Buildable with disclosed deltas — review them before running."
    else:
        tier = TIER_BUILD
        message = "All requested features are supported."

    return LadderDecision(tier=tier, supported=supported, unsupported=unsupported,
                          deltas=deltas, alternatives=alternatives,
                          roadmap_features=roadmap, message=message)


# telemetry

def init_unsupported_input_tables(conn) -> None:
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS unsupported_input_events (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            feature     TEXT NOT NULL,
            tier        INTEGER NOT NULL,
            detail      TEXT,
            created_at  TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_unsupported_feature
            ON unsupported_input_events (feature);
    """)


def record_unsupported_event(feature: str, tier: int, detail: str = "") -> None:
    """Persist a Tier 2/3/4 event for backlog clustering."""
    from core.utils import db_connection

    now = datetime.now(timezone.utc).isoformat()
    conn = db_connection()
    try:
        conn.execute(
            "INSERT INTO unsupported_input_events (feature, tier, detail, created_at) "
            "VALUES (?, ?, ?, ?)",
            (str(feature), int(tier), detail[:500], now),
        )
        conn.commit()
    finally:
        conn.close()


def clustered_backlog() -> List[dict]:
    """Demand-ranked backlog: feature clusters with event counts and tier
    mix, most-requested first (the roadmap-vote input)."""
    from core.utils import db_connection

    conn = db_connection()
    try:
        rows = conn.execute(
            """SELECT feature,
                      COUNT(*)            AS events,
                      MIN(created_at)     AS first_seen,
                      MAX(created_at)     AS last_seen,
                      SUM(tier = 2)       AS tier2,
                      SUM(tier = 3)       AS tier3,
                      SUM(tier = 4)       AS tier4
               FROM unsupported_input_events
               GROUP BY feature
               ORDER BY events DESC, last_seen DESC"""
        ).fetchall()
    finally:
        conn.close()
    return [
        {
            "feature": r["feature"],
            "events": r["events"],
            "first_seen": r["first_seen"],
            "last_seen": r["last_seen"],
            "tier2": r["tier2"] or 0,
            "tier3": r["tier3"] or 0,
            "tier4": r["tier4"] or 0,
        }
        for r in rows
    ]
