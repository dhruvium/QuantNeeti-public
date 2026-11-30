"""RuleEngine structural-validation tests covering AST shapes, bounds, and error budgets."""
from __future__ import annotations

import pytest

from core.rule_engine import (
    MAX_RULE_NODES,
    OPERATOR_OPERANDS,
    RuleEngine,
)


@pytest.fixture()
def engine() -> RuleEngine:
    return RuleEngine()


# valid ASTs

def test_simple_comparison_valid(engine):
    ast = {"op": ">", "left": {"field": "close"}, "right": {"constant": 100}}
    assert engine.validate(ast) == []


def test_full_ruleset_valid(engine):
    ast = {
        "rulesets": [
            {
                "id": "rs1",
                "name": "Mean reversion",
                "action": "buy",
                "entry_rules": {
                    "op": "AND",
                    "conditions": [
                        {"op": "<", "left": {"indicator": "RSI", "params": {"period": 14}},
                         "right": {"constant": 30}},
                        {"op": "CROSSUNDER",
                         "left": {"indicator": "EMA", "params": {"period": 9}, "output": "ema"},
                         "right": {"indicator": "EMA", "params": {"period": 21}}},
                    ],
                },
                "exit_rules": [
                    {"id": "x1", "name": "Take profit", "exit_pct": 50,
                     "rules": {"op": "BETWEEN", "value": {"field": "close"},
                               "lower": {"constant": 1}, "upper": {"constant": 2}}},
                    {"id": "x2", "name": "Stop", "exit_pct": 100,
                     "rules": {"op": "NOT", "condition": {"op": ">=", "left": {"field": "low"},
                                                          "right": {"constant": 5}}}},
                ],
            }
        ]
    }
    assert engine.validate(ast) == []


def test_single_condition_group_valid(engine):
    # One-condition AND/OR groups are valid; empty groups are rejected.
    assert engine.validate({"op": "AND", "conditions": [
        {"op": ">", "left": {"field": "close"}, "right": {"constant": 1}}
    ]}) == []


def test_indicator_params_allow_identifier_strings(engine):
    # The shipped builder sends source="close" / method="standard" strings.
    ast = {"op": ">", "left": {"indicator": "SMA", "params": {"period": 20, "source": "close"}},
           "right": {"constant": 5}}
    assert engine.validate(ast) == []


# operator / field / indicator rejections

def test_unknown_operator_rejected(engine):
    errors = engine.validate({"op": "BOGUS"})
    assert len(errors) == 1 and errors[0].startswith("Unknown operator: 'BOGUS'.")


def test_every_documented_operator_with_missing_operand_rejected(engine):
    # The data-driven dispatch: every non-logical operator must demand each
    # operand key declared in OPERATOR_OPERANDS.
    for op, operands in OPERATOR_OPERANDS.items():
        if operands in (("conditions",), ("condition",)):
            continue
        node = {"op": op}
        # provide all but the last operand
        for side in operands[:-1]:
            node[side] = {"constant": 1}
        errors = engine.validate(node)
        assert any(f"requires '{operands[-1]}' operand" in e for e in errors), op


def test_empty_logical_group_rejected(engine):
    for op in ("AND", "OR"):
        errors = engine.validate({"op": op, "conditions": []})
        assert any("non-empty 'conditions' list" in e for e in errors), op


def test_not_without_condition_rejected(engine):
    errors = engine.validate({"op": "NOT"})
    assert any("'condition' key" in e for e in errors)


def test_unknown_field_rejected(engine):
    errors = engine.validate({"op": ">", "left": {"field": "midpoint"}, "right": {"constant": 1}})
    assert any("Unknown field" in e for e in errors)


def test_unknown_indicator_rejected(engine):
    errors = engine.validate({"op": ">", "left": {"indicator": "NOT_A_REAL_ONE"},
                              "right": {"constant": 1}})
    assert any("Unknown indicator" in e for e in errors)


def test_period_param_bounds_enforced(engine):
    errors = engine.validate({"op": ">", "left": {"indicator": "SMA", "params": {"period": 10_000}},
                              "right": {"constant": 1}})
    assert any("between 1 and 500" in e for e in errors)


# hostile payloads

@pytest.mark.parametrize("ast", [
    {"op": []},
    {"op": {}},
    {"op": ">", "left": {"field": ["close"]}, "right": {"constant": 1}},
    {"op": ">", "left": {"indicator": ["SMA"], "params": {}}, "right": {"constant": 1}},
    {"op": ">", "left": {"indicator": {"x": 1}}, "right": {"constant": 1}},
    {"op": "AND", "conditions": "not-a-list"},
    {"op": "BETWEEN", "value": {"constant": 1}, "lower": {"constant": 0}},  # missing upper
])
def test_hostile_json_types_error_never_raise(engine, ast):
    errors = engine.validate(ast)  # must not raise
    assert errors, f"expected validation errors for {ast!r}"


# caps

def test_depth_cap_enforced(engine):
    node = {"op": ">", "left": {"field": "close"}, "right": {"constant": 1}}
    for _ in range(60):
        node = {"op": "NOT", "condition": node}
    errors = engine.validate(node)
    assert any("maximum depth" in e for e in errors)


def test_node_cap_rejected_before_structural_walk(engine):
    errors = engine.validate({"op": "AND", "conditions": [
        {"op": ">", "left": {"field": "close"}, "right": {"constant": 1}}
    ] * (MAX_RULE_NODES + 1)})
    assert len(errors) == 1
    assert f"exceeds maximum of {MAX_RULE_NODES} nodes" in errors[0]


def test_ruleset_container_errors(engine):
    assert engine.validate({"rulesets": "nope"}) == ["Rulesets must be a list."]
    errors = engine.validate({"rulesets": [{"id": "a"}]})
    assert any("missing 'entry_rules'" in e for e in errors)
    errors = engine.validate({"rulesets": [{
        "id": "a", "entry_rules": {"op": "AND", "conditions": []},
        "exit_rules": ["not-a-dict", {"bad": 1}],
    }]})
    assert any("Exit rule at index 0" in e and "must be a dict" in e for e in errors)
    assert any("is missing 'rules'" in e for e in errors)


def test_error_budget_suppresses_flood(engine):
    errors = engine.validate({"op": "AND", "conditions": [
        {"op": "BOGUS"} for _ in range(80)
    ]})
    # capped at MAX_VALIDATION_ERRORS entries plus the suppression note
    assert len(errors) == 51
    assert errors[-1] == "(Additional validation errors suppressed.)"


# evaluation math (NaN handling, cross definitions, BETWEEN exclusivity/inclusivity, warmup)

import pandas as pd  # noqa: E402


@pytest.fixture()
def frame() -> pd.DataFrame:
    return pd.DataFrame({
        "open": [1.0, 2.0, 3.0, 2.0, 3.0],
        "high": [5.0, 5.0, 5.0, 5.0, 5.0],
        "low": [0.5, 0.5, 0.5, 0.5, 0.5],
        "close": [1.0, 2.0, 3.0, 2.0, 3.0],
        "volume": [100.0, 200.0, 300.0, 400.0, 500.0],
    })


def _eval(engine, ast, df, idx):
    engine.prepare(ast, df)
    return engine.evaluate(ast, df, idx)


def test_comparisons_evaluate_per_bar(engine, frame):
    ast = {"op": ">", "left": {"field": "close"}, "right": {"constant": 2}}
    assert [_eval(engine, ast, frame, i) for i in range(5)] == [
        False, False, True, False, True]


def test_logical_operators_compose(engine, frame):
    gt2 = {"op": ">", "left": {"field": "close"}, "right": {"constant": 2}}
    lt15 = {"op": "<", "left": {"field": "close"}, "right": {"constant": 1.5}}
    both = {"op": "AND", "conditions": [gt2, lt15]}
    either = {"op": "OR", "conditions": [gt2, lt15]}
    negated = {"op": "NOT", "condition": gt2}
    # close values are [1,2,3,2,3]: gt2=[F,F,T,F,T], lt15=[T,F,F,F,F]
    assert [_eval(engine, both, frame, i) for i in range(5)] == [False] * 5
    assert [_eval(engine, either, frame, i) for i in range(5)] == [
        True, False, True, False, True]
    assert [_eval(engine, negated, frame, i) for i in range(5)] == [
        True, True, False, True, False]


def test_crossover_requires_prev_below_and_now_above(engine, frame):
    ast = {"op": "CROSSOVER", "left": {"field": "close"}, "right": {"constant": 2}}
    # close [1,2,3,2,3]: bar2 crosses (2<=2, 3>2); bar4 crosses (2<=2, 3>2)
    assert [_eval(engine, ast, frame, i) for i in range(5)] == [
        False, False, True, False, True]
    ast_dn = {"op": "CROSSUNDER", "left": {"field": "close"},
              "right": {"constant": 2.5}}
    # close [1,2,3,2,3]: bar3 crosses under 2.5 (3>=2.5, 2<2.5)
    assert [_eval(engine, ast_dn, frame, i) for i in range(5)] == [
        False, False, False, True, False]


def test_crossover_on_first_bar_is_false(engine, frame):
    ast = {"op": "CROSSOVER", "left": {"field": "close"}, "right": {"constant": 0}}
    assert _eval(engine, ast, frame, 0) is False   # no previous bar exists


def test_between_is_inclusive_on_both_bounds(engine, frame):
    ast = {"op": "BETWEEN", "value": {"field": "close"},
           "lower": {"constant": 2}, "upper": {"constant": 3}}
    assert [_eval(engine, ast, frame, i) for i in range(5)] == [
        False, True, True, True, True]


def test_indicator_warmup_returns_false_then_resolves(engine, frame):
    ast = {"op": "<", "left": {"indicator": "SMA", "params": {"period": 3}},
           "right": {"constant": 10_000}}
    out = [_eval(engine, ast, frame, i) for i in range(5)]
    assert out[0] is False and out[1] is False    # NaN during warm-up
    assert out[2] is True and out[4] is True      # defined afterwards


def test_multi_output_indicator_column_selection(engine, frame):
    macd_signal = {"indicator": "MACD", "params": {}, "output": "signal"}
    macd_line = {"indicator": "MACD", "params": {}}
    lo = {"op": "<", "left": macd_signal, "right": {"constant": 10_000}}
    ln = {"op": "<", "left": macd_line, "right": {"constant": 10_000}}
    engine.prepare({"op": "AND", "conditions": [lo, ln]}, frame)
    # both resolve (finite values) rather than NaN-False at a converged bar
    assert engine.evaluate(lo, frame, 4) is True
    assert engine.evaluate(ln, frame, 4) is True


def test_evaluate_out_of_range_bar_is_false(engine, frame):
    ast = {"op": ">", "left": {"field": "close"}, "right": {"constant": 0}}
    engine.prepare(ast, frame)
    assert engine.evaluate(ast, frame, -1) is False
    assert engine.evaluate(ast, frame, 999) is False


def test_get_required_indicators_dedups_by_params(engine, frame):
    ast = {"op": "AND", "conditions": [
        {"op": "<", "left": {"indicator": "RSI", "params": {"period": 14}},
         "right": {"constant": 30}},
        {"op": "<", "left": {"indicator": "RSI", "params": {"period": 14}},
         "right": {"constant": 20}},
        {"op": "<", "left": {"indicator": "RSI", "params": {"period": 7}},
         "right": {"constant": 30}},
    ]}
    required = engine.get_required_indicators(ast)
    assert len(required) == 2   # same name+params deduped, different params kept


# prior-bar offsets + BARSSINCE

def test_offset_evaluation_resolves_prior_bar(engine, frame):
    # close [1,2,3,2,3]: close[1] values are [_,1,2,3,2]
    ast = {"op": ">", "left": {"field": "close"},
           "right": {"field": "close", "offset": 1}}
    out = [_eval(engine, ast, frame, i) for i in range(5)]
    assert out == [False, True, True, False, True]
    # offset reaching before bar 0 is unresolved → False
    ast_pre = {"op": ">", "left": {"field": "close", "offset": 10},
               "right": {"constant": -1e9}}
    assert _eval(engine, ast_pre, frame, 3) is False


def test_offset_on_indicator_warmup_window(engine, frame):
    # SMA(3) on [1,2,3,2,3] = [NaN,NaN,2,...]; offset 2 shifts resolution
    # two more bars back, so only the last bar resolves.
    ast = {"op": ">", "left": {"indicator": "SMA", "params": {"period": 3}, "offset": 2},
           "right": {"constant": -1e9}}
    out = [_eval(engine, ast, frame, i) for i in range(5)]
    assert out == [False, False, False, False, True]


def test_offset_validation_bounds(engine):
    assert engine.validate({"op": ">", "left": {"field": "close", "offset": 0},
                            "right": {"constant": 1}})
    assert engine.validate({"op": ">", "left": {"field": "close", "offset": 501},
                            "right": {"constant": 1}})
    errors = engine.validate({"op": ">", "left": {"constant": 5, "offset": 1},
                              "right": {"constant": 1}})
    assert any("Offset applies only" in e for e in errors)


def test_barssince_evaluation(engine, frame):
    # condition true when close > 2 → true at bars 2 and 4 of [1,2,3,2,3]
    cond = {"op": ">", "left": {"field": "close"}, "right": {"constant": 2}}
    ast = {"op": "<=", "left": {"op": "BARSSINCE", "condition": cond},
           "right": {"constant": 1}}
    out = [_eval(engine, ast, frame, i) for i in range(5)]
    # bars-since: [5(never),5,0,1,0] → <=1: [F,F,T,T,T]
    assert out == [False, False, True, True, True]


def test_barssince_never_true_returns_len_sentinel(engine, frame):
    never = {"op": ">", "left": {"field": "high"}, "right": {"constant": 1e9}}
    value = engine.resolve_value({"op": "BARSSINCE", "condition": never}, frame, 2)
    assert value == len(frame)


def test_barssince_validation(engine):
    errors = engine.validate({"op": "BARSSINCE"})
    assert any("requires a 'condition' key" in e for e in errors)
    ok = {"op": "<", "left": {"op": "BARSSINCE", "condition":
                              {"op": ">", "left": {"field": "close"}, "right": {"constant": 2}}},
          "right": {"constant": 5}}
    assert engine.validate(ok) == []


# ruleset-level universe_filter + risk_guards

def _ruleset(**extra):
    base = {"id": "r1", "name": "R", "action": "buy",
            "entry_rules": {"op": ">", "left": {"field": "close"}, "right": {"constant": 0}}}
    base.update(extra)
    return {"rulesets": [base]}


def test_universe_filter_validation(engine):
    good = _ruleset(universe_filter={"operand": {"indicator": "ROC", "params": {"period": 12}},
                                     "top_n": 3})
    assert engine.validate(good) == []
    for bad_filter, expect in (
        ("nope", "must be an object"),
        ({"top_n": 3}, "requires an 'operand'"),
        ({"operand": {"field": "close"}, "top_n": 0}, "top_n"),
        ({"operand": {"field": "close"}, "top_n": "three"}, "top_n"),
        ({"operand": {"field": "nonsense"}, "top_n": 3}, "Unknown field"),
    ):
        errors = engine.validate(_ruleset(universe_filter=bad_filter))
        assert any(expect in e for e in errors), (bad_filter, errors)


def test_risk_guards_validation(engine):
    good = _ruleset(risk_guards=[
        {"type": "max_drawdown_halt", "drawdown_pct": 20},
        {"type": "loss_cooldown", "consecutive_losses": 3, "cooldown_bars": 10},
    ])
    assert engine.validate(good) == []
    for bad_guards, expect in (
        ([{"type": "nope"}], "Unknown risk guard type"),
        ([{"type": "max_drawdown_halt", "drawdown_pct": 0}], "drawdown_pct"),
        ([{"type": "loss_cooldown", "consecutive_losses": 3}], "cooldown_bars"),
        ("nope", "must be a list"),
    ):
        errors = engine.validate(_ruleset(risk_guards=bad_guards))
        assert any(expect in e for e in errors), (bad_guards, errors)
