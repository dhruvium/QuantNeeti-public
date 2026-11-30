"""Sandboxed JSON rule-AST validator and bar-by-bar evaluator (no eval/exec)."""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Set

import numpy as np
import pandas as pd

from core.indicators import IndicatorRegistry
from core.sanitizers import validate_indicator_params


# Operand resolution

VALID_FIELDS = {"open", "high", "low", "close", "volume"}
COMPARISON_OPS = {">", "<", ">=", "<=", "==", "!="}
LOGICAL_OPS = {"AND", "OR", "NOT"}
SPECIAL_OPS = {"CROSSOVER", "CROSSUNDER", "BETWEEN"}
# Numeric temporal functions: usable wherever a value operand is accepted
# (e.g. {"op": "<", "left": {"op": "BARSSINCE", "condition": {...}},
#        "right": {"constant": 5}} — true within the last 5 bars).
TEMPORAL_OPS = {"BARSSINCE"}
ALL_OPS = COMPARISON_OPS | LOGICAL_OPS | SPECIAL_OPS | TEMPORAL_OPS

# Prior-bar reference depth for value leaves ({"field": "close",
# "offset": 1} = previous bar's close). Capped like period-like params.
MAX_OPERAND_OFFSET = 500

# Risk-guard node types accepted in a ruleset's "risk_guards" list, with
# their numeric parameter bounds: (min, max). drawdown_pct must be > 0 —
# a 0% halt would trip on the first non-peak bar.
RISK_GUARD_TYPES = {
    "max_drawdown_halt": {"drawdown_pct": (0.1, 100.0)},
    "loss_cooldown": {"consecutive_losses": (1, 100), "cooldown_bars": (1, 10_000)},
}

# Total-node ceiling for a single rule AST. The depth cap alone let a wide
# AND/OR with e.g. 100k conditions through validation, and evaluate() walks
# every condition per bar — a cheap CPU-exhaustion vector via the strategy
# create/update API.
MAX_RULE_NODES = 500

# Nesting ceiling for a single rule AST. Recursion in _validate_node is
# bounded by this cap (evaluate() recursion is bounded by it transitively:
# an AST that deep can never be stored).
MAX_RULE_DEPTH = 50

# Operand keys each operator requires — the single dispatch table for
# structural validation AND the capability registry's operator section
# (tests/test_capability_registry.py pins the two together). Comparison and
# crossover operators take two operands; BETWEEN brackets a value between
# lower/upper bounds; logical operators combine child nodes.
OPERATOR_OPERANDS: Dict[str, tuple] = {
    **{op: ("left", "right") for op in sorted(COMPARISON_OPS | {"CROSSOVER", "CROSSUNDER"})},
    "BETWEEN": ("value", "lower", "upper"),
    "AND": ("conditions",),
    "OR": ("conditions",),
    "NOT": ("condition",),
    "BARSSINCE": ("condition",),
}

# Validation-error ceiling. The node cap only counts dicts, so a wide list of
# scalars ("conditions": ["x"] * 1e6) would otherwise append one error string
# per item and blow up the 400 details payload (MBs of amplification).
MAX_VALIDATION_ERRORS = 50


class RuleEngineError(Exception):
    """Raised when a rule AST is structurally invalid."""
    pass


class RuleEngine:
    """Safe DSL interpreter for composable trading rules.

    Precomputes all required indicator columns on the full DataFrame,
    then evaluates the boolean AST at any given bar index.
    """

    def __init__(self) -> None:
        self._indicator_cache: Dict[str, pd.Series | pd.DataFrame] = {}

    # public API

    def validate(self, rule_ast: dict) -> List[str]:
        """Return a list of validation errors (empty = valid)."""
        errors: List[str] = []
        # Total-node cap first (iterative walk — never recurse on hostile
        # payloads), so an oversized AST is rejected before any structural
        # walk and can never reach evaluate()'s per-bar walk.
        node_count = self._count_nodes(rule_ast)
        if node_count > MAX_RULE_NODES:
            errors.append(
                f"Rule set exceeds maximum of {MAX_RULE_NODES} nodes (got {node_count})."
            )
            return errors
        if "rulesets" in rule_ast:
            rulesets = rule_ast["rulesets"]
            if not isinstance(rulesets, list):
                errors.append("Rulesets must be a list.")
            else:
                for idx, rset in enumerate(rulesets):
                    if not isinstance(rset, dict):
                        errors.append(f"Ruleset at index {idx} must be a dict.")
                        continue
                    if "entry_rules" in rset:
                        self._validate_node(rset["entry_rules"], errors, depth=0)
                    else:
                        errors.append(f"Ruleset '{rset.get('name', idx)}' is missing 'entry_rules'.")
                    self._validate_universe_filter(rset, errors)
                    self._validate_risk_guards(rset, errors)
                    if "exit_rules" in rset:
                        exits = rset["exit_rules"]
                        if not isinstance(exits, list):
                            errors.append(f"Exit rules in ruleset '{rset.get('name', idx)}' must be a list.")
                        else:
                            for e_idx, erule in enumerate(exits):
                                if not isinstance(erule, dict):
                                    errors.append(f"Exit rule at index {e_idx} in ruleset '{rset.get('name', idx)}' must be a dict.")
                                    continue
                                if "rules" in erule:
                                    self._validate_node(erule["rules"], errors, depth=0)
                                else:
                                    errors.append(f"Exit rule '{erule.get('name', e_idx)}' in ruleset '{rset.get('name', idx)}' is missing 'rules'.")
        else:
            self._validate_node(rule_ast, errors, depth=0)
        if len(errors) >= MAX_VALIDATION_ERRORS:
            errors.append("(Additional validation errors suppressed.)")
        return errors

    def prepare(self, rule_ast: dict, df: pd.DataFrame) -> None:
        """Precompute every indicator referenced in *rule_ast* on *df*.

        Must be called once before calling evaluate() in a loop.
        """
        self._indicator_cache.clear()
        required = self.get_required_indicators(rule_ast)
        for spec in required:
            key = self._cache_key(spec)
            if key not in self._indicator_cache:
                ind = IndicatorRegistry.get(spec["indicator"])
                if ind is None:
                    continue
                result = ind.compute(df, **(spec.get("params") or {}))
                self._indicator_cache[key] = result

    def evaluate(self, rule_ast: dict, df: pd.DataFrame, bar_index: int) -> bool:
        """Evaluate *rule_ast* at *bar_index* using precomputed indicators."""
        if bar_index < 0 or bar_index >= len(df):
            return False
        try:
            return bool(self._eval_node(rule_ast, df, bar_index))
        except Exception:
            return False

    def get_required_indicators(self, rule_ast: dict) -> List[dict]:
        """Extract all unique indicator specs from the AST."""
        seen: Set[str] = set()
        result: List[dict] = []
        self._collect_indicators(rule_ast, seen, result)
        return result

    def resolve_value(self, node: dict, df: pd.DataFrame, idx: int) -> Optional[float]:
        """Public single-bar value resolution (backtester universe ranking)."""
        return self._resolve_value(node, df, idx)

    # validation

    @staticmethod
    def _count_nodes(root: Any) -> int:
        """Count every dict node reachable from *root* through dict values and
        list items. Iterative on purpose: a hostile deeply-nested payload must
        not blow the Python recursion limit before the depth cap in
        _validate_node gets a chance to reject it."""
        count = 0
        stack: list = [root]
        while stack:
            item = stack.pop()
            if isinstance(item, dict):
                count += 1
                stack.extend(item.values())
            elif isinstance(item, list):
                stack.extend(item)
        return count

    def _validate_node(self, node: Any, errors: List[str], depth: int) -> None:
        if len(errors) >= MAX_VALIDATION_ERRORS:
            return  # error budget exhausted — stop walking/appending
        if depth > MAX_RULE_DEPTH:
            errors.append(f"Rule nesting exceeds maximum depth of {MAX_RULE_DEPTH}.")
            return

        if not isinstance(node, dict):
            errors.append(f"Expected dict node, got {type(node).__name__}.")
            return

        op = node.get("op")
        if op is None:
            # It may be a value node (indicator, field, constant) — valid leaf
            if not any(k in node for k in ("indicator", "field", "constant")):
                errors.append(f"Node missing 'op' and is not a value node: {list(node.keys())}")
            if "indicator" in node:
                ind_name = node["indicator"]
                # Non-str names would crash IndicatorRegistry.get (upper());
                # reject them as unknown instead of raising.
                if not isinstance(ind_name, str) or IndicatorRegistry.get(ind_name) is None:
                    errors.append(f"Unknown indicator: '{ind_name}'.")
                # Indicator leaf params feed ind.compute(**params) — bound
                # them (finite numerics, period-like keys 1..500; short
                # identifier-like strings allowed because the shipped
                # strategy builder sends e.g. source="close").
                param_error = validate_indicator_params(
                    node.get("params"),
                    allow_strings=True,
                    context=f"params for indicator '{ind_name}'",
                )
                if param_error:
                    errors.append(param_error)
            if "field" in node:
                field = node["field"]
                # isinstance first: unhashable values (list/dict) must not
                # crash the set membership test below.
                if not isinstance(field, str) or field not in VALID_FIELDS:
                    errors.append(f"Unknown field: '{field}'. Must be one of {VALID_FIELDS}.")
            if "offset" in node:
                if "constant" in node:
                    errors.append("Offset applies only to field/indicator operands.")
                elif not (isinstance(node["offset"], int) and not isinstance(node["offset"], bool)
                          and 1 <= node["offset"] <= MAX_OPERAND_OFFSET):
                    errors.append(
                        f"Offset must be an integer between 1 and {MAX_OPERAND_OFFSET}.")
            return

        # isinstance first: op may be any JSON value; unhashable ones
        # (list/dict) would otherwise raise TypeError on set membership.
        if not isinstance(op, str) or op not in ALL_OPS:
            errors.append(f"Unknown operator: '{op}'. Must be one of {ALL_OPS}.")
            return

        operands = OPERATOR_OPERANDS[op]
        if operands == ("conditions",):
            conditions = node.get("conditions", [])
            # ≥1 child (not ≥2): the evaluator treats a single-child
            # group as that child itself (`all([x]) == x`), and the UI
            # legitimately builds one-condition groups. Only an EMPTY
            # group is rejected — `all([]) == True` would silently mean
            # "always enter".
            if not isinstance(conditions, list) or len(conditions) < 1:
                errors.append(
                    f"{op} operator requires a non-empty 'conditions' list."
                )
                return
            for c in conditions:
                self._validate_node(c, errors, depth + 1)

        elif operands == ("condition",):
            if "condition" not in node:
                errors.append(f"{op} operator requires a 'condition' key.")
            else:
                self._validate_node(node["condition"], errors, depth + 1)

        else:
            for side in operands:
                if side not in node:
                    errors.append(f"Operator '{op}' requires '{side}' operand.")
                else:
                    self._validate_node(node[side], errors, depth + 1)

    # ruleset-level feature validation

    def _validate_universe_filter(self, rset: dict, errors: List[str]) -> None:
        """Optional per-ruleset cross-sectional filter: {"operand": <value
        node>, "top_n": int} — the symbol may enter only when its operand
        value ranks in the top N of the universe on that bar."""
        filt = rset.get("universe_filter")
        if filt is None:
            return
        name = rset.get("name", rset.get("id", "?"))
        if not isinstance(filt, dict):
            errors.append(f"universe_filter in ruleset '{name}' must be an object.")
            return
        operand = filt.get("operand")
        if not isinstance(operand, dict):
            errors.append(f"universe_filter in ruleset '{name}' requires an 'operand' value node.")
        else:
            self._validate_node(operand, errors, depth=0)
        top_n = filt.get("top_n")
        if not (isinstance(top_n, int) and not isinstance(top_n, bool) and 1 <= top_n <= 1000):
            errors.append(f"universe_filter.top_n in ruleset '{name}' must be an integer between 1 and 1000.")

    def _validate_risk_guards(self, rset: dict, errors: List[str]) -> None:
        """Optional per-ruleset portfolio guards (evaluated by the backtester,
        not bar-data conditions): max_drawdown_halt, loss_cooldown."""
        guards = rset.get("risk_guards")
        if guards is None:
            return
        name = rset.get("name", rset.get("id", "?"))
        if not isinstance(guards, list):
            errors.append(f"risk_guards in ruleset '{name}' must be a list.")
            return
        for guard in guards:
            if not isinstance(guard, dict):
                errors.append(f"Risk guard in ruleset '{name}' must be an object.")
                continue
            gtype = guard.get("type")
            if not isinstance(gtype, str) or gtype not in RISK_GUARD_TYPES:
                errors.append(f"Unknown risk guard type: '{gtype}'. Must be one of {sorted(RISK_GUARD_TYPES)}.")
                continue
            for param, (lo, hi) in RISK_GUARD_TYPES[gtype].items():
                val = guard.get(param)
                if not (isinstance(val, (int, float)) and not isinstance(val, bool)
                        and lo <= val <= hi):
                    errors.append(
                        f"Risk guard '{gtype}' parameter '{param}' must be a number "
                        f"between {lo} and {hi} (ruleset '{name}')."
                    )

    # evaluation

    def _eval_node(self, node: dict, df: pd.DataFrame, idx: int) -> Any:
        op = node.get("op")

        # Value leaf nodes
        if op is None:
            return self._resolve_value(node, df, idx)

        # Logical operators
        if op == "AND":
            return all(self._eval_node(c, df, idx) for c in node["conditions"])
        if op == "OR":
            return any(self._eval_node(c, df, idx) for c in node["conditions"])
        if op == "NOT":
            return not self._eval_node(node["condition"], df, idx)

        # Comparison operators
        if op in COMPARISON_OPS:
            left = self._resolve_value(node["left"], df, idx)
            right = self._resolve_value(node["right"], df, idx)
            if left is None or right is None:
                return False
            if np.isnan(left) or np.isnan(right):
                return False
            return self._compare(op, float(left), float(right))

        # Crossover / Crossunder (need current AND previous bar)
        if op in ("CROSSOVER", "CROSSUNDER"):
            if idx < 1:
                return False
            left_now = self._resolve_value(node["left"], df, idx)
            left_prev = self._resolve_value(node["left"], df, idx - 1)
            right_now = self._resolve_value(node["right"], df, idx)
            right_prev = self._resolve_value(node["right"], df, idx - 1)
            if any(v is None or (isinstance(v, float) and np.isnan(v))
                   for v in (left_now, left_prev, right_now, right_prev)):
                return False
            if op == "CROSSOVER":
                return float(left_prev) <= float(right_prev) and float(left_now) > float(right_now)
            else:
                return float(left_prev) >= float(right_prev) and float(left_now) < float(right_now)

        # Between
        if op == "BETWEEN":
            val = self._resolve_value(node["value"], df, idx)
            lo = self._resolve_value(node["lower"], df, idx)
            hi = self._resolve_value(node["upper"], df, idx)
            if any(v is None or (isinstance(v, float) and np.isnan(v)) for v in (val, lo, hi)):
                return False
            return float(lo) <= float(val) <= float(hi)

        return False

    def _resolve_value(self, node: dict, df: pd.DataFrame, idx: int) -> Optional[float]:
        """Resolve a value leaf node to a float at bar *idx*."""
        # Temporal function nodes are valid value operands
        # ({"op": "BARSSINCE", "condition": ...} → bars since last true).
        if node.get("op") == "BARSSINCE":
            return self._bars_since(node["condition"], df, idx)

        if "constant" in node:
            return float(node["constant"])

        offset = node.get("offset") or 0
        src = idx - offset

        if "field" in node:
            field = node["field"]
            if field in VALID_FIELDS and 0 <= src < len(df):
                return float(df[field].iloc[src])
            return None

        if "indicator" in node:
            key = self._cache_key(node)
            cached = self._indicator_cache.get(key)
            if cached is None:
                return None
            # If the output column is specified (e.g. for MACD -> "macd", "signal")
            col = node.get("output")
            if isinstance(cached, pd.DataFrame):
                if col and col in cached.columns:
                    series = cached[col]
                else:
                    # Default: first column
                    series = cached.iloc[:, 0]
            else:
                series = cached
            if 0 <= src < len(series):
                val = series.iloc[src]
                return float(val) if not pd.isna(val) else None
            return None

        return None

    def _bars_since(self, condition: dict, df: pd.DataFrame, idx: int) -> int:
        """Bars since *condition* was last true at *idx* (0 = true now);
        len(df) when it has never been true on or before *idx*."""
        for k in range(idx, -1, -1):
            if self.evaluate(condition, df, k):
                return idx - k
        return len(df)

    @staticmethod
    def _compare(op: str, left: float, right: float) -> bool:
        if op == ">":
            return left > right
        if op == "<":
            return left < right
        if op == ">=":
            return left >= right
        if op == "<=":
            return left <= right
        if op == "==":
            return abs(left - right) < 1e-10
        if op == "!=":
            return abs(left - right) >= 1e-10
        return False

    # helpers

    @staticmethod
    def _cache_key(spec: dict) -> str:
        name = spec["indicator"].upper()
        params = spec.get("params") or {}
        param_str = "&".join(f"{k}={v}" for k, v in sorted(params.items()))
        return f"{name}|{param_str}"

    def _collect_indicators(self, node: Any, seen: Set[str], result: List[dict]) -> None:
        if not isinstance(node, dict):
            return
        if "indicator" in node:
            key = self._cache_key(node)
            if key not in seen:
                seen.add(key)
                result.append({"indicator": node["indicator"], "params": node.get("params", {})})
        for v in node.values():
            if isinstance(v, dict):
                self._collect_indicators(v, seen, result)
            elif isinstance(v, list):
                for item in v:
                    if isinstance(item, dict):
                        self._collect_indicators(item, seen, result)
