"""AST → plain-English renderer tests (stage 5 / eval round-trips)."""
from __future__ import annotations

from core.ast_render import (
    render_condition,
    render_strategy,
    render_value,
)


def test_value_rendering():
    assert render_value({"constant": 30}) == "30"
    assert render_value({"constant": 2.0}) == "2"
    assert render_value({"field": "close"}) == "close"
    assert render_value({"field": "close", "offset": 1}) == "close 1 bars ago"
    assert render_value({"indicator": "RSI", "params": {"period": 14}}) == "RSI(14)"
    # bare indicators render their effective (default) configuration
    assert render_value({"indicator": "RSI"}) == "RSI(14)"
    assert render_value({"indicator": "MACD"}) == "MACD"
    assert render_value({"indicator": "MACD", "output": "signal"}) == "MACD (signal line)"
    assert render_value({"indicator": "SMA",
                         "params": {"period": 20, "source": "volume"}}) == \
        "SMA(period=20, source=volume)"
    assert render_value({"op": "BARSSINCE", "condition": {
        "op": ">", "left": {"field": "close"}, "right": {"constant": 5}}}) == \
        "bars since close greater than 5"


def test_condition_rendering_uses_registry_labels():
    rsi = {"indicator": "RSI", "params": {"period": 14}}
    assert render_condition({"op": "<", "left": rsi, "right": {"constant": 30}}) == \
        "RSI(14) less than 30"
    assert render_condition({"op": "CROSSOVER",
                             "left": {"indicator": "SMA", "params": {"period": 20}},
                             "right": {"indicator": "SMA", "params": {"period": 50}}}) == \
        "SMA(20) crosses above SMA(50)"
    assert render_condition({"op": "BETWEEN", "value": rsi,
                             "lower": {"constant": 25}, "upper": {"constant": 40}}) == \
        "RSI(14) is between 25 and 40"
    assert render_condition({"op": "NOT", "condition": {
        "op": ">", "left": rsi, "right": {"constant": 80}}}) == "not (RSI(14) greater than 80)"
    assert render_condition({"op": "AND", "conditions": [
        {"op": ">", "left": {"field": "close"}, "right": {"constant": 1}},
        {"op": "<", "left": {"field": "close"}, "right": {"constant": 2}}]}) == \
        "all of: close greater than 1; close less than 2"


def test_ruleset_rendering_covers_exits_filters_guards():
    ast = {"rulesets": [{
        "id": "rs1", "name": "Demo", "action": "sell",
        "entry_rules": {"op": ">", "left": {"indicator": "RSI"}, "right": {"constant": 70}},
        "exit_rules": [{"id": "x1", "name": "Cover", "exit_pct": 50,
                        "rules": {"op": "<", "left": {"indicator": "RSI"},
                                  "right": {"constant": 50}}}],
        "universe_filter": {"operand": {"indicator": "ROC", "params": {"period": 12}},
                            "top_n": 1},
        "risk_guards": [
            {"type": "max_drawdown_halt", "drawdown_pct": 20},
            {"type": "loss_cooldown", "consecutive_losses": 3, "cooldown_bars": 10}],
    }]}
    text = render_strategy(ast, {"stop_loss_pct": 5, "max_holding_days": 30})
    assert "Go short when RSI(14) greater than 70." in text
    assert "close 50% of the position (Cover)" in text
    assert "ranked in the top 1 by ROC(12)" in text
    assert "drawdown exceeds 20%" in text
    assert "Pause entries for 10 bars after 3 consecutive losses" in text
    assert "Stop-loss 5% from entry." in text
    assert "Exit after holding 30 bars." in text
