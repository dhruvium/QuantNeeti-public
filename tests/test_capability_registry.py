"""Capability registry parity and API contract tests."""
from __future__ import annotations

import hashlib
import inspect
import json
import re

import pytest

from app import app
from core.backtester import DEFAULT_SETTINGS, Backtester
from core.capability_registry import (
    REGISTRY_VERSION,
    _content_hash,
    _synthetic_ohlcv,
    get_registry,
)
from core.indicators import IndicatorRegistry
from core.rule_engine import (
    ALL_OPS,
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
    VALID_FIELDS,
)


@pytest.fixture(scope="module")
def registry():
    return get_registry()


@pytest.fixture()
def client():
    app.config["TESTING"] = True
    with app.test_client() as c:
        yield c


# operators ↔ rule_engine

def test_operators_pinned_to_rule_engine(registry):
    ops = registry["operators"]
    assert {o["name"] for o in ops} == ALL_OPS == set(OPERATOR_OPERANDS)
    assert len(ops) == len(ALL_OPS)  # no duplicates in the ordered list


def test_operator_families_and_operands(registry):
    for o in registry["operators"]:
        if o["name"] in COMPARISON_OPS:
            assert o["family"] == "comparison"
        elif o["name"] in LOGICAL_OPS:
            assert o["family"] == "logical"
        elif o["name"] in TEMPORAL_OPS:
            assert o["family"] == "temporal"
        else:
            assert o["name"] in SPECIAL_OPS and o["family"] == "event"
        assert o["operands"] == list(OPERATOR_OPERANDS[o["name"]])
        assert o["label"]


def test_fields_pinned_to_rule_engine(registry):
    fields = registry["fields"]
    assert {f["name"] for f in fields} == VALID_FIELDS
    assert fields[0]["name"] == "close"  # builder UI display order preserved
    for f in fields:
        assert f["unit"] in ("price", "volume")


def test_limits_pinned_to_rule_engine(registry):
    limits = registry["limits"]
    assert limits["max_rule_nodes"] == MAX_RULE_NODES
    assert limits["max_rule_depth"] == MAX_RULE_DEPTH
    assert limits["max_validation_errors"] == MAX_VALIDATION_ERRORS


# indicators ↔ IndicatorRegistry

def test_indicators_pinned_to_indicator_registry(registry):
    assert set(registry["indicators"]) == set(IndicatorRegistry.list_all())


def test_indicator_categories_and_params_from_engine(registry):
    for name, entry in registry["indicators"].items():
        ind = IndicatorRegistry.get(name)
        assert entry["category"] == ind.category()
        assert entry["description"]

        sig = inspect.signature(ind.compute)
        engine_params = {
            p for p in sig.parameters if p not in ("self", "df", "kw")
        }
        assert {p["name"] for p in entry["params"]} == engine_params, name


def test_multi_output_indicators_report_columns(registry):
    expected_outputs = {
        "MACD": {"macd", "signal", "histogram"},
        "BBANDS": {"upper", "middle", "lower", "width"},
        "STOCHASTIC": {"k", "d"},
        "ICHIMOKU": {"tenkan_sen", "kijun_sen", "senkou_a", "senkou_b", "chikou"},
        "HEIKINASHI": {"ha_open", "ha_high", "ha_low", "ha_close"},
        "SUPERTREND": {"supertrend", "direction"},
    }
    for name, outputs in expected_outputs.items():
        assert set(registry["indicators"][name]["outputs"]) == outputs, name
    # single-output indicators report no output selector
    assert registry["indicators"]["RSI"]["outputs"] == []
    assert registry["indicators"]["ATR"]["outputs"] == []


def test_every_indicator_dry_runs_and_matches_registered_outputs():
    """Every registered indicator must compute on synthetic data, and its
    real output columns must equal the registry's outputs — the guarantee
    the NL generator and code view depend on."""
    import pandas as pd

    df = _synthetic_ohlcv()
    reg = get_registry()
    for name in IndicatorRegistry.list_all():
        entry = reg["indicators"][name]
        assert not any("Dry-run introspection failed" in n for n in entry.get("notes", [])), name

        defaults = {p["name"]: p["default"] for p in entry["params"]
                    if p["default"] is not None}
        result = IndicatorRegistry.get(name).compute(df, **defaults)
        if isinstance(result, pd.DataFrame):
            assert entry["outputs"] == [str(c) for c in result.columns], name
            assert entry["min_bars"] is not None, name
        else:
            assert entry["outputs"] == [], name


def test_enum_params_accepted_by_compute():
    """Every declared enum value must be a value the engine actually accepts
    (the enums live inside compute() bodies — this pins them)."""
    df = _synthetic_ohlcv()
    reg = get_registry()
    for name, entry in reg["indicators"].items():
        for param in entry["params"]:
            if "enum" not in param:
                continue
            for value in param["enum"]:
                defaults = {p["name"]: p["default"] for p in entry["params"]
                            if p["default"] is not None}
                defaults[param["name"]] = value
                IndicatorRegistry.get(name).compute(df, **defaults)  # must not raise


def test_indicator_annotations_within_legend(registry):
    legend = set(registry["units"])
    for name, entry in registry["indicators"].items():
        assert entry["unit"] in legend, name
        for unit in entry.get("output_units", {}).values():
            assert unit in legend, name
        rng = entry.get("typical_range")
        if rng is not None:
            assert len(rng) == 2 and rng[0] < rng[1], name


def test_numeric_defaults_within_validator_bounds(registry):
    """The engine's own defaults must pass the engine's own param validator —
    otherwise the registry would advertise unusable defaults."""
    limits = registry["limits"]["indicator_params"]
    from core.sanitizers import _is_period_like

    for name, entry in registry["indicators"].items():
        for p in entry["params"]:
            if p["type"] not in ("int", "float") or p["default"] is None:
                continue
            lo, hi = (1, 500) if _is_period_like(p["name"]) else limits["generic_numeric_bounds"]
            assert lo <= p["default"] <= hi, f"{name}.{p['name']}={p['default']}"


# sizing models / settings ↔ backtester

def test_sizing_models_pinned_to_backtester(registry):
    source = inspect.getsource(Backtester._calc_position_size)
    engine_methods = set(re.findall(r'method == "([a-z_]+)"', source))
    assert set(registry["sizing_models"]) == engine_methods
    assert DEFAULT_SETTINGS["position_sizing"] in engine_methods


def test_settings_schema_pinned_to_default_settings(registry):
    from core.capability_registry import _UNIVERSE_DEFAULTS, _UNIVERSE_SETTINGS_SCHEMA

    schema = registry["settings"]
    # Engine settings mirror DEFAULT_SETTINGS exactly; the NL-facing section
    # additionally carries the universe/schedule keys (tickers, dates,
    # timeframe) that the API layer — not the engine — consumes.
    assert set(schema) == set(DEFAULT_SETTINGS) | set(_UNIVERSE_SETTINGS_SCHEMA)
    for key, meta in schema.items():
        expected_default = DEFAULT_SETTINGS.get(
            key, _UNIVERSE_DEFAULTS.get(key))
        assert meta["default"] == expected_default, key
        assert meta["type"] and meta["description"]


def test_timeframes_pinned(registry):
    from core.capability_registry import _TIMEFRAMES

    assert registry["timeframes"] == _TIMEFRAMES
    assert registry["settings"]["timeframe"]["type"] == "enum"


def test_engine_truth_disclosures_present(registry):
    """The registry must describe what the engine DOES, not what settings
    imply — known placeholders/reserved features are disclosed explicitly."""
    assert registry["sizing_models"]["kelly"]["status"] == "stable"
    assert "omitted" in registry["settings"]["benchmark"]["description"]
    assert any("DEPRECATED" in n for n in registry["indicators"]["MCCLELLAN"]["notes"])


def test_engine_section_pinned_to_backtester(registry):
    from core.backtester import MAX_BACKTEST_TICKERS

    engine = registry["engine"]
    assert engine["multi_ticker"] is True
    assert engine["shorts"] is True
    assert engine["max_tickers"] == MAX_BACKTEST_TICKERS
    # execution-timing honesty: next-bar-open fills must be stated so the
    # NL generator and bias audit never claim same-bar-close execution
    assert "NEXT bar's open" in engine["execution"]


def test_ruleset_schema_pinned_to_rule_engine(registry):
    """The ruleset_schema section must mirror the validator's accepted ruleset keys, guard types, and bounds."""
    schema = registry["ruleset_schema"]["keys"]
    assert {"id", "name", "action", "entry_rules", "exit_rules",
            "universe_filter", "risk_guards"} <= set(schema)
    assert schema["action"]["enum"] == ["buy", "sell"]

    guards = schema["risk_guards"]["types"]
    assert set(guards) == set(RISK_GUARD_TYPES)
    for gtype, params in RISK_GUARD_TYPES.items():
        reg_params = guards[gtype]["params"]
        assert set(reg_params) == set(params), gtype
        for param, (lo, hi) in params.items():
            assert reg_params[param]["bounds"] == [lo, hi], (gtype, param)

    assert registry["limits"]["max_operand_offset"] == MAX_OPERAND_OFFSET


def test_exit_reasons_and_actions_match_backtester_literals(registry):
    source = inspect.getsource(Backtester)
    fixed_reasons = {"stop_loss", "take_profit", "trailing_stop",
                     "max_holding", "end_of_data"}
    listed = {r["name"] for r in registry["exit_reasons"]}
    assert fixed_reasons <= listed
    assert "exit_rule" in listed  # custom exit_rules descriptor
    for reason in fixed_reasons:
        assert f'"{reason}"' in source, reason
    for action in registry["order_actions"]:
        assert f'"{action["name"]}"' in source, action["name"]


# versioning

def test_version_format(registry):
    assert registry["version"] == REGISTRY_VERSION
    assert re.fullmatch(r"\d+\.\d+\.\d+", REGISTRY_VERSION)


def test_content_hash_stable_and_canonical(registry):
    again = get_registry()
    assert again is registry  # process-wide cache, treated as read-only
    payload = {k: v for k, v in registry.items() if k != "content_hash"}
    expected = hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":"),
                   ensure_ascii=True, default=str).encode("utf-8")
    ).hexdigest()
    assert registry["content_hash"] == expected == _content_hash(payload)


# API contract

def test_capabilities_local_mode(client):
    r = client.get("/api/capabilities")
    assert r.status_code == 200


def test_capabilities_serves_registry_with_etag(client):
    with client.session_transaction() as sess:
        sess["user_id"] = 1
    r = client.get("/api/capabilities")
    assert r.status_code == 200
    payload = r.get_json()
    assert set(payload) >= {"version", "content_hash", "fields", "operators",
                            "indicators", "limits", "sizing_models", "settings"}
    assert payload["content_hash"] == get_registry()["content_hash"]
    assert "MACD" in payload["indicators"]
    # builder-UI shape contract: params carry defaults, MACD has 3 outputs
    macd_params = {p["name"]: p["default"] for p in payload["indicators"]["MACD"]["params"]}
    assert macd_params == {"fast": 12, "slow": 26, "signal": 9, "source": "close"}
    assert len(payload["indicators"]["MACD"]["outputs"]) == 3
    # dropdown order: comparison/event first, logical filtered out by the UI
    assert [o["name"] for o in payload["operators"][:9]] == [
        ">", "<", ">=", "<=", "==", "!=", "CROSSOVER", "CROSSUNDER", "BETWEEN"]

    etag = r.headers["ETag"]
    assert client.get("/api/capabilities").headers["ETag"] == etag
    fresh = client.get("/api/capabilities", headers=[("If-None-Match", etag)])
    assert fresh.status_code == 304
