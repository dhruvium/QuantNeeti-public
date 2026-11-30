"""Machine-readable capability registry introspected from the rule engine, indicators, and backtester."""
from __future__ import annotations

import hashlib
import inspect
import json
from functools import lru_cache
from typing import Any, Dict, List, Optional

import numpy as np
import pandas as pd

from core.backtester import DEFAULT_SETTINGS, MAX_BACKTEST_TICKERS
from core.indicators import IndicatorRegistry
from core.rule_engine import (
    COMPARISON_OPS,
    LOGICAL_OPS,
    MAX_OPERAND_OFFSET,
    MAX_RULE_DEPTH,
    MAX_RULE_NODES,
    MAX_VALIDATION_ERRORS,
    OPERATOR_OPERANDS,
    RISK_GUARD_TYPES,
    SPECIAL_OPS,
    TEMPORAL_OPS,
)

# Underscore-private on purpose: these ARE the enforced bounds, and the
# registry must never carry a second copy of them.
from core.sanitizers import (
    _GENERIC_NUMERIC_LIMIT,
    _MAX_PARAM_ENTRIES,
    _MAX_PARAM_KEY_LEN,
    _is_period_like,
)

REGISTRY_VERSION = "2.0.0"

# Curated annotations (facts the engine cannot express in code)

UNITS_LEGEND: Dict[str, str] = {
    "price": "Same units as the asset price.",
    "percent": "Percentage scale; typical_range bounds are soft, not enforced.",
    "ratio": "Dimensionless ratio, typically bounded to typical_range.",
    "absolute": "Unbounded raw value — compare against the indicator's own "
                "history, not fixed thresholds.",
    "volume": "Volume-denominated (often cumulative).",
    "direction": "Discrete direction flag (-1, 0, +1).",
    "unknown": "Not classified.",
}

# unit / soft typical_range / per-output unit overrides for indicators whose
# columns disagree (e.g. SUPERTREND's direction flag).
_INDICATOR_ANNOTATIONS: Dict[str, Dict[str, Any]] = {
    # Trend
    **{name: {"unit": "price"} for name in (
        "SMA", "EMA", "WMA", "SMMA_RMA", "HULLMA", "VWMA", "DEMA", "TEMA",
        "KAMA", "LINREGSLOPE", "MACD", "PARABOLICSAR", "ICHIMOKU", "ATR",
    )},
    "ADX": {"unit": "percent", "typical_range": [0, 100]},
    "SUPERTREND": {"unit": "price", "output_units": {"direction": "direction"}},
    "AROON": {"unit": "percent", "typical_range": [0, 100]},
    "TRIX": {"unit": "percent"},
    "VORTEX": {"unit": "ratio"},
    # Momentum
    "RSI": {"unit": "percent", "typical_range": [0, 100]},
    "STOCHASTIC": {"unit": "percent", "typical_range": [0, 100]},
    "STOCHRSI": {"unit": "ratio", "typical_range": [0, 1]},
    "CCI": {"unit": "absolute", "typical_range": [-200, 200]},
    "WILLIAMSR": {"unit": "percent", "typical_range": [-100, 0]},
    "ROC": {"unit": "percent"},
    "MOMENTUM": {"unit": "price"},
    "AO": {"unit": "price"},
    "TSI": {"unit": "percent", "typical_range": [-100, 100]},
    "ULTOSC": {"unit": "percent", "typical_range": [0, 100]},
    "FISHER": {"unit": "absolute"},
    "RVI": {"unit": "ratio"},
    # Volatility
    "BBANDS": {"unit": "price", "output_units": {"width": "ratio"}},
    "KELTNER": {"unit": "price"},
    "DONCHIAN": {"unit": "price"},
    "STDDEV": {"unit": "price"},
    "HISTVOL": {"unit": "percent"},
    "CHAIKINVOL": {"unit": "percent"},
    "BBWIDTH": {"unit": "ratio"},
    # Volume
    "OBV": {"unit": "volume"},
    "VWAP": {"unit": "price"},
    "AD": {"unit": "volume"},
    "CMF": {"unit": "ratio", "typical_range": [-1, 1]},
    "MFI": {"unit": "percent", "typical_range": [0, 100]},
    "VOLOSC": {"unit": "percent"},
    "EMV": {"unit": "absolute"},
    "FORCE": {"unit": "absolute"},
    "KLINGER": {"unit": "volume"},
    "VOLPROFILE": {"unit": "price"},
    # Support/Resistance
    **{name: {"unit": "price"} for name in (
        "PIVOTS", "ZIGZAG", "PRICECHANNEL", "HEIKINASHI", "FIBRETRACEMENT",
    )},
    "RENKO": {"unit": "direction"},
    # Composite
    "ELDERRAY": {"unit": "price"},
    "CHOP": {"unit": "percent", "typical_range": [0, 100]},
    "COPPOCK": {"unit": "percent"},
    "MASSINDEX": {"unit": "absolute"},
    "DPO": {"unit": "price"},
    "RAINBOWMA": {"unit": "price"},
    "ENVELOPE": {"unit": "price"},
    "KST": {"unit": "absolute"},
    "MCCLELLAN": {"unit": "absolute"},
}

# Honest engine disclosures surfaced to every registry consumer (NL generator
# disclosures, bias audit, UI tooltips). Keep factual and engine-verified.
_INDICATOR_NOTES: Dict[str, List[str]] = {
    "MCCLELLAN": [
        "DEPRECATED: placeholder approximation using single-symbol up/down "
        "bars — not true market breadth. Do not use in new strategies; "
        "scheduled for removal.",
    ],
    "VOLPROFILE": [
        "Point-of-control is only defined at the final bar (full-sample "
        "computation) — lookahead-prone when used in entry rules.",
    ],
    "ICHIMOKU": [
        "chikou span plots the close displaced into the future "
        "(shift -displacement) — lookahead-prone in entry rules.",
    ],
    "ZIGZAG": [
        "Swing extremes are confirmed retroactively (repaints) — "
        "lookahead-prone in entry rules.",
    ],
}

# Closed enums for string-typed params. The values live inside compute()
# bodies (not introspectable); tests assert every declared value is accepted
# by the real compute call.
_PARAM_ENUMS: Dict[str, List[str]] = {
    "source": ["close", "high", "low", "open", "volume"],
    "method": ["camarilla", "fibonacci", "standard", "woodie"],
}

# Display order + labels for the operator section. Comparison/event operators
# first (rule-row dropdown order), temporal + logical group operators last.
_OPERATOR_ORDER = [
    ">", "<", ">=", "<=", "==", "!=",
    "CROSSOVER", "CROSSUNDER", "BETWEEN",
    "BARSSINCE",
    "AND", "OR", "NOT",
]
_OPERATOR_LABELS: Dict[str, Dict[str, Optional[str]]] = {
    ">":         {"label": "Greater Than",     "symbol": ">"},
    "<":         {"label": "Less Than",        "symbol": "<"},
    ">=":        {"label": "Greater Or Equal", "symbol": ">="},
    "<=":        {"label": "Less Or Equal",    "symbol": "<="},
    "==":        {"label": "Equal To",         "symbol": "=="},
    "!=":        {"label": "Not Equal To",     "symbol": "!="},
    "CROSSOVER": {"label": "Crosses Above",    "symbol": None},
    "CROSSUNDER": {"label": "Crosses Below",   "symbol": None},
    "BETWEEN":   {"label": "Is Between",       "symbol": None},
    "BARSSINCE": {"label": "Bars Since",       "symbol": None},
    "AND":       {"label": "All Of (AND)",     "symbol": None},
    "OR":        {"label": "Any Of (OR)",      "symbol": None},
    "NOT":       {"label": "Not",              "symbol": None},
}

# Display order for the field section (matches the shipped builder UI).
_FIELD_ORDER = [
    ("close", "Close", "price"),
    ("open", "Open", "price"),
    ("high", "High", "price"),
    ("low", "Low", "price"),
    ("volume", "Volume", "volume"),
]

# Keys are parity-tested against the literals in
# Backtester._calc_position_size — adding a sizing method to the engine
# without a registry entry (or vice versa) fails the suite.
_SIZING_MODELS: Dict[str, Dict[str, str]] = {
    "fixed_pct": {
        "label": "Percent of Equity",
        "value_meaning": "position_size_value = percent of current equity "
                         "allocated per new position",
        "status": "stable",
    },
    "fixed_shares": {
        "label": "Fixed Shares",
        "value_meaning": "position_size_value = share count per entry",
        "status": "stable",
    },
    "volatility_adjusted": {
        "label": "Volatility Adjusted (ATR)",
        "value_meaning": "position_size_value = percent of equity risked per "
                         "trade; share count targets ATR(14) as per-share risk",
        "status": "stable",
    },
    "kelly": {
        "label": "Kelly Criterion",
        "value_meaning": "position_size_value = percent of the full-Kelly "
                         "fraction to deploy; the fraction is estimated from "
                         "closed-trade history (win rate and win/loss ratio), "
                         "a conservative 0.25 prior applies before 10 closed "
                         "trades, and a non-positive estimated edge suspends "
                         "new entries",
        "status": "stable",
    },
}

# (type, unit, nullable, description) keyed by DEFAULT_SETTINGS members —
# the key set is parity-tested, and defaults are read from the engine dict,
# never duplicated here.
_SETTINGS_SCHEMA: Dict[str, tuple] = {
    "initial_capital": ("number", "absolute", False,
                        "Starting cash of the portfolio."),
    "position_sizing": ("enum", "sizing_models", False,
                        "How new position size is computed; one of the "
                        "sizing_models keys."),
    "position_size_value": ("number", "depends", False,
                            "Meaning depends on position_sizing (percent of "
                            "equity, share count, risk percent, or Kelly "
                            "fraction cap)."),
    "stop_loss_pct": ("number", "percent", True,
                      "Stop-loss distance as percent from entry price; "
                      "null disables."),
    "take_profit_pct": ("number", "percent", True,
                        "Take-profit distance as percent from entry price; "
                        "null disables."),
    "trailing_stop_pct": ("number", "percent", True,
                          "Trailing stop distance as percent behind peak "
                          "(long) / trough (short); null disables."),
    "max_holding_days": ("int", "bars", True,
                         "Maximum holding period counted in bars, not "
                         "calendar days; null disables."),
    "max_concurrent_positions": ("int", "count", True,
                                 "Cap on simultaneously open positions "
                                 "portfolio-wide; 0 blocks all new entries; "
                                 "null means unlimited."),
    "max_allocation_pct": ("number", "percent", True,
                           "Per-position cap as percent of current equity; "
                           "null means 100%."),
    "commission_bps": ("number", "bps", False,
                       "Per-trade commission in basis points."),
    "slippage_bps": ("number", "bps", False,
                     "Execution slippage applied on entry and exit, in "
                     "basis points."),
    "benchmark": ("string", "symbol", True,
                  "Benchmark symbol for benchmark-relative metrics (total "
                  "return, annualized alpha, beta, tracking error). Metrics "
                  "are omitted with a warning when benchmark data is "
                  "unavailable."),
}

# Universe/schedule parameters the NL generator may set from the prompt but
# the backtest ENGINE does not consume (the API layer reads them from the
# stored strategy settings to fetch data and pick the bar interval). Kept
# separate from _SETTINGS_SCHEMA so the engine-parity test stays exact;
# get_registry() merges both into the public "settings" section.
_TIMEFRAMES: List[str] = ["1d", "1h", "30m", "15m", "5m"]
_UNIVERSE_SETTINGS_SCHEMA: Dict[str, tuple] = {
    "tickers": ("string", "symbols", False,
                "Comma-separated uppercase symbols the strategy runs on "
                f"(1 to {MAX_BACKTEST_TICKERS} tickers)."),
    "start_date": ("string", "date", False,
                   "Backtest start date, ISO YYYY-MM-DD (inclusive)."),
    "end_date": ("string", "date", False,
                 "Backtest end date, ISO YYYY-MM-DD (inclusive)."),
    "timeframe": ("enum", "timeframes", False,
                  "Bar interval; one of the timeframes keys."),
}
# Builder-form defaults; kept here (not in engine DEFAULT_SETTINGS) because
# the engine never reads these keys — the API layer does.
_UNIVERSE_DEFAULTS: Dict[str, Any] = {
    "tickers": "AAPL",
    "start_date": "2020-01-01",
    "end_date": "2023-12-31",
    "timeframe": "1d",
}

_ORDER_ACTIONS = [
    {"name": "buy", "position_side": "long", "label": "Buy / go long"},
    {"name": "sell", "position_side": "short", "label": "Sell / go short"},
]

_EXIT_REASONS = [
    {"name": "stop_loss", "label": "Stop-loss hit"},
    {"name": "take_profit", "label": "Take-profit hit"},
    {"name": "trailing_stop", "label": "Trailing stop hit"},
    {"name": "max_holding", "label": "Maximum holding period reached"},
    {"name": "exit_rule", "label": "Custom exit rule fired",
     "description": "Ruleset exit_rules report as '<rule name> "
                    "(<exit_pct>%)' and may close a position partially."},
    {"name": "end_of_data", "label": "Still open at end of data "
                                     "(marked to last close)"},
]


# Introspection

def _synthetic_ohlcv(bars: int = 300, seed: int = 7) -> pd.DataFrame:
    """Deterministic OHLCV frame for dry-run introspection.

    A seeded random walk keeps every derived fact (output columns, first
    valid bar) — and therefore the registry content hash — stable across
    processes and machines.
    """
    rng = np.random.default_rng(seed)
    steps = rng.normal(0.0, 0.01, size=bars)
    close = 100.0 * np.cumprod(1.0 + steps)
    open_ = np.roll(close, 1)
    open_[0] = 100.0
    spread = np.abs(rng.normal(0.0, 0.008, size=bars))
    high = np.maximum(open_, close) * (1.0 + spread)
    low = np.minimum(open_, close) * (1.0 - spread)
    volume = rng.integers(50_000, 500_000, size=bars).astype(float)
    return pd.DataFrame(
        {"open": open_, "high": high, "low": low, "close": close, "volume": volume}
    )


_DRY_RUN_DF = _synthetic_ohlcv()


def _param_type(default: Any) -> str:
    if isinstance(default, bool):
        return "bool"
    if isinstance(default, int):
        return "int"
    if isinstance(default, float):
        return "float"
    if isinstance(default, str):
        return "string"
    # None default: optional numeric-or-null (VWAP period, RENKO brick_size)
    return "number"


def _introspect_params(indicator: Any) -> List[Dict[str, Any]]:
    params: List[Dict[str, Any]] = []
    sig = inspect.signature(indicator.compute)
    for pname, param in sig.parameters.items():
        if pname in ("self", "df", "kw"):
            continue
        default = param.default if param.default is not inspect.Parameter.empty else None
        entry: Dict[str, Any] = {
            "name": pname,
            "type": _param_type(default),
            "default": default,
            "optional": default is None,
        }
        if pname in _PARAM_ENUMS:
            entry["enum"] = list(_PARAM_ENUMS[pname])
        elif entry["type"] in ("int", "float", "number"):
            lo, hi = (1.0, 500.0) if _is_period_like(pname) else (-_GENERIC_NUMERIC_LIMIT, _GENERIC_NUMERIC_LIMIT)
            entry["bounds"] = [lo, hi]
        params.append(entry)
    return params


def _first_valid_bar(result: pd.Series | pd.DataFrame) -> Optional[int]:
    """Earliest bar from which every output column has begun producing values
    (0 = defined from bar 0).

    A lower-bound warm-up hint only: EMA-family outputs are defined from the
    first bar but converge asymptotically, and some outputs (ICHIMOKU chikou)
    go NaN again at the series tail.
    """
    if isinstance(result, pd.DataFrame):
        firsts = [s.first_valid_index() for _, s in result.items()]
    else:
        firsts = [result.first_valid_index()]
    idxs = [i for i in firsts if i is not None]
    return int(max(idxs)) if idxs else None


def _introspect_indicator(name: str, indicator: Any, df: pd.DataFrame) -> Dict[str, Any]:
    annotation = _INDICATOR_ANNOTATIONS.get(name, {"unit": "unknown"})
    entry: Dict[str, Any] = {
        "category": indicator.category(),
        "description": (inspect.getdoc(indicator) or name).split("\n")[0],
        "params": _introspect_params(indicator),
        "outputs": [],
        "min_bars": None,
        "unit": annotation["unit"],
    }
    if "typical_range" in annotation:
        entry["typical_range"] = annotation["typical_range"]
    if "output_units" in annotation:
        entry["output_units"] = annotation["output_units"]
    if name in _INDICATOR_NOTES:
        entry["notes"] = list(_INDICATOR_NOTES[name])

    defaults = {p["name"]: p["default"] for p in entry["params"] if p["default"] is not None}
    try:
        result = indicator.compute(df, **defaults)
    except Exception:
        entry["notes"] = entry.get("notes", []) + [
            "Dry-run introspection failed on synthetic data; outputs/min_bars "
            "are unknown."
        ]
        return entry

    if isinstance(result, pd.DataFrame):
        entry["outputs"] = [str(c) for c in result.columns]
    entry["min_bars"] = _first_valid_bar(result)
    return entry


def _operator_family(op: str) -> str:
    if op in COMPARISON_OPS:
        return "comparison"
    if op in LOGICAL_OPS:
        return "logical"
    if op in TEMPORAL_OPS:
        return "temporal"
    assert op in SPECIAL_OPS
    return "event"


def _content_hash(payload: Dict[str, Any]) -> str:
    canonical = json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True, default=str
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


# Public API

@lru_cache(maxsize=1)
def get_registry() -> Dict[str, Any]:
    """Build (once per process) and return the full capability registry.

    The returned dict is shared across callers — treat it as read-only.
    """
    payload: Dict[str, Any] = {
        "version": REGISTRY_VERSION,
        "engine": {
            "multi_ticker": True,
            "max_tickers": MAX_BACKTEST_TICKERS,
            "shorts": True,
            "execution": "Signals are evaluated on a bar's close and "
                         "filled at the NEXT bar's open adjusted by "
                         "slippage; stops/take-profit/trailing stops fill "
                         "intrabar at their level.",
        },
        "fields": [
            {"name": n, "label": label, "unit": unit}
            for n, label, unit in _FIELD_ORDER
        ],
        "operators": [
            {
                "name": op,
                "family": _operator_family(op),
                "label": _OPERATOR_LABELS[op]["label"],
                "symbol": _OPERATOR_LABELS[op]["symbol"],
                "operands": list(OPERATOR_OPERANDS[op]),
            }
            for op in _OPERATOR_ORDER
        ],
        "indicators": {
            name: _introspect_indicator(name, IndicatorRegistry.get(name), _DRY_RUN_DF)
            for name in IndicatorRegistry.list_all()
        },
        "units": dict(UNITS_LEGEND),
        "limits": {
            "max_rule_nodes": MAX_RULE_NODES,
            "max_rule_depth": MAX_RULE_DEPTH,
            "max_validation_errors": MAX_VALIDATION_ERRORS,
            "max_operand_offset": MAX_OPERAND_OFFSET,
            "indicator_params": {
                "period_like_bounds": [1, 500],
                "generic_numeric_bounds": [-_GENERIC_NUMERIC_LIMIT, _GENERIC_NUMERIC_LIMIT],
                "max_entries": _MAX_PARAM_ENTRIES,
                "max_name_length": _MAX_PARAM_KEY_LEN,
            },
        },
        "ruleset_schema": {
            "keys": {
                "id": "Unique ruleset identifier (referenced by positions).",
                "name": "Display name.",
                "action": {"enum": ["buy", "sell"],
                           "description": "buy = long, sell = short."},
                "entry_rules": "Rule AST evaluated per symbol bar; entry "
                               "fills at that bar's close ± slippage.",
                "exit_rules": {
                    "type": "list",
                    "item": {
                        "id": "Unique within the ruleset (partial-exit tracking).",
                        "name": "Display name (reported in exit_reason).",
                        "exit_pct": "Percent of the original position closed "
                                    "when it fires (1-100; <100 = partial exit).",
                        "rules": "Rule AST; fires at most once per position "
                                 "(recorded in fired_exit_ids).",
                    },
                },
                "universe_filter": {
                    "description": "Cross-sectional gate: the symbol may enter "
                                   "only when its operand value ranks in the "
                                   "top_n of all symbols having a bar that day "
                                   "(NaN values are excluded from ranking).",
                    "keys": {
                        "operand": "Value node (field/indicator/constant, "
                                   "optionally with offset).",
                        "top_n": {"type": "int", "bounds": [1, 1000]},
                    },
                },
                "risk_guards": {
                    "type": "list",
                    "description": "Portfolio-level guards that gate ENTRIES "
                                   "for this ruleset (open positions still exit "
                                   "normally).",
                    "types": {
                        gtype: {
                            "params": {
                                param: {"bounds": [lo, hi]}
                                for param, (lo, hi) in params.items()
                            }
                        }
                        for gtype, params in RISK_GUARD_TYPES.items()
                    },
                },
            },
        },
        "sizing_models": {k: dict(v) for k, v in _SIZING_MODELS.items()},
        "timeframes": list(_TIMEFRAMES),
        "settings": {
            key: {
                "type": t,
                "unit": unit,
                "nullable": nullable,
                "default": DEFAULT_SETTINGS.get(
                    key, _UNIVERSE_DEFAULTS.get(key)),
                "description": desc,
            }
            for key, (t, unit, nullable, desc) in
            {**_SETTINGS_SCHEMA, **_UNIVERSE_SETTINGS_SCHEMA}.items()
        },
        "order_actions": [dict(a) for a in _ORDER_ACTIONS],
        "exit_reasons": [dict(r) for r in _EXIT_REASONS],
    }
    payload["content_hash"] = _content_hash(payload)
    return payload
