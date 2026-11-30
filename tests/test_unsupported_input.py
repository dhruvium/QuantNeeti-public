"""Unsupported-input response ladder tests."""
from __future__ import annotations

import core.utils as _cu
from core.capability_registry import get_registry
from core.unsupported_input import (
    TIER_BUILD,
    TIER_BUILD_WITH_DELTAS,
    TIER_REFUSE_UNSAFE,
    TIER_REFUSE_WITH_ALTERNATIVE,
    classify,
    clustered_backlog,
    init_unsupported_input_tables,
    record_unsupported_event,
)


def test_tier1_every_supported_feature_builds():
    d = classify(["rsi", "crossover", "shorting", "universe_filter",
                  "risk_guards", "kelly", "barssince", "BBANDS"])
    assert d.tier == TIER_BUILD
    assert not d.unsupported and not d.deltas
    assert len(d.supported) == 8


def test_aliases_normalize():
    d = classify(["rank", "short_selling"])
    assert d.tier == TIER_BUILD
    assert "universe_filter" in d.supported and "shorting" in d.supported


def test_tier2_peripheral_gap_builds_with_delta():
    d = classify(["rsi", "scale_in"])
    assert d.tier == TIER_BUILD_WITH_DELTAS
    assert "rsi" in d.supported and "scale_in" in d.unsupported
    assert any("'scale_in'" in delta for delta in d.deltas)
    assert "sizing_nodes" in d.roadmap_features
    assert "scale_in" in d.alternatives


def test_tier2_lookahead_disclosure_from_registry_notes():
    d = classify(["zigzag"],
                 context={"usage": "entry_rules", "indicators": ["ZIGZAG", "RSI"]})
    assert d.tier == TIER_BUILD_WITH_DELTAS
    assert len(d.deltas) == 1  # ZIGZAG only; RSI is not lookahead-prone
    assert "lookahead-prone" in d.deltas[0]
    # the same indicator outside entry rules needs no disclosure
    d_exit = classify(["zigzag"], context={"usage": "exit_rules",
                                           "indicators": ["ZIGZAG"]})
    assert d_exit.tier == TIER_BUILD


def test_tier3_core_gap_refuses_with_alternative():
    d = classify(["options"])
    assert d.tier == TIER_REFUSE_WITH_ALTERNATIVE
    assert "options" in d.alternatives
    assert "equity/ETF rules" in d.alternatives["options"]
    assert "options_strategies" in d.roadmap_features


def test_tier3_unknown_concept_never_guesses_a_build():
    d = classify(["astrology"])
    assert d.tier == TIER_REFUSE_WITH_ALTERNATIVE
    assert "astrology" in d.alternatives


def test_tier4_unsafe_outranks_everything():
    d = classify(["rsi", "future_data", "scale_in"])
    assert d.tier == TIER_REFUSE_UNSAFE
    assert "future_data" in d.unsupported


def test_registry_feedthrough_adding_capability_flips_tier():
    """The ladder reads the registry, not a hardcoded list — a hypothetical
    registry with 'scale_in' supported classifies it Tier 1."""
    reg = dict(get_registry())
    reg["sizing_models"] = {**reg["sizing_models"], "scale_in": {}}
    assert classify(["scale_in"], registry=reg).tier == TIER_BUILD


def test_telemetry_backlog_clusters_by_demand(monkeypatch, tmp_path):
    monkeypatch.setattr(_cu, "DATABASE_PATH", str(tmp_path / "ladder.sqlite3"))
    conn = _cu.db_connection()
    init_unsupported_input_tables(conn)
    conn.close()

    for _ in range(3):
        record_unsupported_event("options", TIER_REFUSE_WITH_ALTERNATIVE)
    record_unsupported_event("scale_in", TIER_BUILD_WITH_DELTAS, detail="x")
    record_unsupported_event("future_data", TIER_REFUSE_UNSAFE)

    backlog = clustered_backlog()
    # events DESC, then most-recent first: options (3) leads; future_data's
    # single event is newer than scale_in's, so it ranks second
    assert [b["feature"] for b in backlog] == ["options", "future_data", "scale_in"]
    top = backlog[0]
    assert top["events"] == 3 and top["tier3"] == 3
    assert backlog[1]["tier4"] == 1
    assert backlog[2]["tier2"] == 1
