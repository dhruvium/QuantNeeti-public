"""Tests for read-only AST-to-Python strategy code projection."""
from __future__ import annotations

import pytest

from core.capability_registry import get_registry
from core.codegen import generate_strategy_code
from core.rule_engine import RuleEngine

FULL_AST = {"rulesets": [
    {"id": "rs1", "name": "Fresh breakout", "action": "buy",
     "entry_rules": {"op": "AND", "conditions": [
         {"op": "<", "left": {"op": "BARSSINCE", "condition": {
             "op": "CROSSOVER", "left": {"field": "close"},
             "right": {"indicator": "SMA", "params": {"period": 50}}}},
          "right": {"constant": 5}},
         {"op": "BETWEEN", "value": {"indicator": "RSI", "params": {"period": 14}},
          "lower": {"constant": 40}, "upper": {"constant": 60}}]},
     "exit_rules": [
         {"id": "x1", "name": "Half", "exit_pct": 50,
          "rules": {"op": "CROSSUNDER", "left": {"indicator": "MACD", "output": "macd"},
                    "right": {"indicator": "MACD", "output": "signal"}}},
         {"id": "x2", "name": "Volume panic", "exit_pct": 100,
          "rules": {"op": "NOT", "condition": {
              "op": ">", "left": {"field": "volume"},
              "right": {"indicator": "SMA", "params": {"period": 20, "source": "volume"},
                        "offset": 1}}}}],
     "universe_filter": {"operand": {"indicator": "ROC", "params": {"period": 12}},
                         "top_n": 1},
     "risk_guards": [{"type": "max_drawdown_halt", "drawdown_pct": 20},
                     {"type": "loss_cooldown", "consecutive_losses": 3,
                      "cooldown_bars": 10}]},
    {"id": "rs 2", "name": "Fade", "action": "sell",
     "entry_rules": {"op": ">", "left": {"field": "close", "offset": 1},
                     "right": {"field": "close"}},
     "exit_rules": []},
]}

SETTINGS = {"initial_capital": 10000, "stop_loss_pct": 5, "position_sizing": "fixed_pct",
            "tickers": "AAPL", "timeframe": "1d"}


@pytest.fixture(scope="module")
def code() -> str:
    assert RuleEngine().validate(FULL_AST) == []   # projection is for valid ASTs
    return generate_strategy_code(FULL_AST, SETTINGS)


def test_projection_is_valid_python(code):
    compile(code, "<strategy>", "exec")


def test_projection_is_deterministic(code):
    assert generate_strategy_code(FULL_AST, SETTINGS) == code


def test_header_discloses_execution_model_and_registry_version(code):
    assert "NEXT bar's open" in code
    assert f"registry {get_registry()['version']}" in code
    assert "never executed or parsed back" in code


def test_every_node_family_projects(code):
    assert "bars_since(lambda j: cross_over(close(j), sma(j, period=50))) < 5" in code
    assert "40 <= rsi(i, period=14) <= 60" in code
    assert "cross_under(macd(i, output='macd'), macd(i, output='signal'))" in code
    assert "not (volume(i) > sma(i - 1, period=20, source='volume'))" in code
    assert "close(i - 1) > close(i)" in code


def test_ruleset_sections_exits_and_identifiers(code):
    assert 'Ruleset "Fresh breakout" (rs1) — buy' in code
    assert 'Ruleset "Fade" (rs 2) — sell' in code          # id sanitized
    assert "def entry_rs1(i):" in code and "def entry_rs_2(i):" in code
    assert "closes 50% of the position" in code
    assert "closes 100% of the position" in code


def test_universe_and_guards_blocks(code):
    assert '"rank_by": "roc(i, period=12)"' in code
    assert "'drawdown_pct': 20" in code
    assert "'consecutive_losses': 3" in code


def test_settings_filtered_to_engine_keys(code):
    assert "'initial_capital': 10000" in code
    assert "'stop_loss_pct': 5" in code
    assert "'tickers'" not in code and "'timeframe'" not in code


def test_identifier_collisions_get_suffixes():
    ast = {"rulesets": [
        {"id": "a b", "name": "One", "action": "buy",
         "entry_rules": {"op": ">", "left": {"field": "close"}, "right": {"constant": 1}},
         "exit_rules": []},
        {"id": "a-b", "name": "Two", "action": "buy",
         "entry_rules": {"op": ">", "left": {"field": "close"}, "right": {"constant": 1}},
         "exit_rules": []}]}
    code = generate_strategy_code(ast)
    assert "def entry_a_b(i):" in code
    assert "def entry_a_b_2(i):" in code


def test_empty_rulesets_project_to_header_only():
    code = generate_strategy_code({"rulesets": []}, None)
    compile(code, "<strategy>", "exec")
    assert "def " not in code


# endpoint contract

from app import app  # noqa: E402


@pytest.fixture()
def client():
    app.config["TESTING"] = True
    with app.test_client() as c:
        yield c


def _login(client):
    with client.session_transaction() as sess:
        sess["user_id"] = 1


def test_code_preview_local_mode(client):
    r = client.post("/api/strategies/code-preview", json={"rule_ast": FULL_AST})
    assert r.status_code == 200


def test_code_preview_rejects_invalid_ast(client):
    _login(client)
    bad = {"rulesets": [{"id": "r", "name": "R", "action": "buy",
                         "entry_rules": {"op": "BOGUS"}, "exit_rules": []}]}
    r = client.post("/api/strategies/code-preview", json={"rule_ast": bad})
    assert r.status_code == 400
    assert "details" in r.get_json()


def test_code_preview_serves_projection(client):
    _login(client)
    r = client.post("/api/strategies/code-preview",
                    json={"rule_ast": FULL_AST, "settings": SETTINGS})
    assert r.status_code == 200
    body = r.get_json()
    compile(body["code"], "<strategy>", "exec")
    assert "def entry_rs1(i):" in body["code"]


def test_code_preview_rate_limited(client, monkeypatch):
    _login(client)
    # The route's guard resolves core.utils.check_rate_limit when the request is
    # served, so that is the name to patch (tests/test_quota_and_rate_limit_guards.py
    # pins the late binding).
    monkeypatch.setattr("core.utils.check_rate_limit", lambda *a, **k: (False, 60))
    r = client.post("/api/strategies/code-preview", json={"rule_ast": FULL_AST})
    assert r.status_code == 429
