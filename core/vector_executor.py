"""Vectorized (NumPy) fast path for rule-AST signal evaluation.

Semantics mirror core.rule_engine.RuleEngine bar-by-bar evaluation
one-for-one: NaN operands are False, CROSSOVER uses prev<=/now>,
BETWEEN is inclusive, BARSSINCE returns len(df) when never true,
offset leaves resolve to prior bars (out-of-range = unresolved). The
cross-check suite (tests/test_vector_executor.py) fails if the two
evaluators ever diverge on valid ASTs; the event-driven engine remains
the verified truth and this module is the instant-preview fast path.

Known divergence (unreachable through validated ASTs): a malformed AST
raises per-bar in the event engine (→ False for that bar) but aborts the
whole vectorized pass (→ all-False array).
"""
from __future__ import annotations

from typing import Any, Dict, Optional, Tuple, Union

import numpy as np
import pandas as pd

from core.indicators import IndicatorRegistry
from core.rule_engine import COMPARISON_OPS, VALID_FIELDS, RuleEngine


class VectorSignalEvaluator:
    """Evaluates rule ASTs into boolean arrays over a whole frame.

    Indicators are computed lazily and cached with the same key scheme as
    RuleEngine, so identical nodes compute exactly once per frame.
    """

    def __init__(self) -> None:
        self._indicator_cache: Dict[str, pd.Series | pd.DataFrame] = {}

    # public API

    def evaluate(self, rule_ast: dict, df: pd.DataFrame) -> np.ndarray:
        """Boolean signal array for *rule_ast* (len(df))."""
        try:
            result = self._eval_node(rule_ast, df)
        except Exception:
            return np.zeros(len(df), dtype=bool)
        if isinstance(result, np.ndarray) and result.dtype == bool:
            return result
        # bare value leaf: mirror the event engine's bool(value) coercion
        arr = np.broadcast_to(np.asarray(result, dtype=float), (len(df),))
        return np.array(arr != 0, dtype=bool)

    def value_series(self, node: dict, df: pd.DataFrame) -> np.ndarray:
        """Float array for a value node (universe-ranking operands)."""
        values, _ = self._value_array(node, df)
        return values

    # node evaluation

    def _eval_node(self, node: Any, df: pd.DataFrame) -> Union[np.ndarray, float]:
        if not isinstance(node, dict):
            raise TypeError(f"expected dict node, got {type(node).__name__}")
        op = node.get("op")

        if op is None:
            # bare value leaf — truthiness mirrors bool(resolved value):
            # unresolvable (event None) is False, everything else != 0
            values, resolvable = self._value_array(node, df)
            return (values != 0) & resolvable

        if op == "AND":
            return np.logical_and.reduce(
                [self._truthy(self._eval_node(c, df)) for c in node["conditions"]])
        if op == "OR":
            return np.logical_or.reduce(
                [self._truthy(self._eval_node(c, df)) for c in node["conditions"]])
        if op == "NOT":
            return ~self._truthy(self._eval_node(node["condition"], df))

        if op in COMPARISON_OPS:
            left, l_ok = self._value_array(node["left"], df)
            right, r_ok = self._value_array(node["right"], df)
            mask = l_ok & r_ok & ~np.isnan(left) & ~np.isnan(right)
            if op == ">":
                cmp = left > right
            elif op == "<":
                cmp = left < right
            elif op == ">=":
                cmp = left >= right
            elif op == "<=":
                cmp = left <= right
            elif op == "==":
                cmp = np.abs(left - right) < 1e-10
            else:  # "!="
                cmp = np.abs(left - right) >= 1e-10
            return cmp & mask

        if op in ("CROSSOVER", "CROSSUNDER"):
            left, l_ok = self._value_array(node["left"], df)
            right, r_ok = self._value_array(node["right"], df)
            left_prev = self._shift1(left)
            right_prev = self._shift1(right)
            mask = (l_ok & r_ok & ~np.isnan(left) & ~np.isnan(right)
                    & ~np.isnan(left_prev) & ~np.isnan(right_prev))
            if op == "CROSSOVER":
                result = (left_prev <= right_prev) & (left > right) & mask
            else:
                result = (left_prev >= right_prev) & (left < right) & mask
            result[0] = False  # no previous bar exists
            return result

        if op == "BETWEEN":
            val, v_ok = self._value_array(node["value"], df)
            lo, lo_ok = self._value_array(node["lower"], df)
            hi, hi_ok = self._value_array(node["upper"], df)
            mask = (v_ok & lo_ok & hi_ok
                    & ~np.isnan(val) & ~np.isnan(lo) & ~np.isnan(hi))
            return (lo <= val) & (val <= hi) & mask

        return np.zeros(len(df), dtype=bool)  # unknown op — mirror evaluate()'s False

    @staticmethod
    def _truthy(child: Union[np.ndarray, float]) -> np.ndarray:
        """Coerce a child result to bool the way Python truthiness does."""
        if isinstance(child, np.ndarray) and child.dtype == bool:
            return child
        arr = np.asarray(child, dtype=float)
        return arr != 0  # NaN != 0 → True, mirroring bool(nan)

    # value resolution

    def _value_array(self, node: dict, df: pd.DataFrame) -> Tuple[np.ndarray, np.ndarray]:
        """Resolve a value node to (values, resolvable).

        *values* holds floats (NaN where unresolved); *resolvable* marks the
        bars where the event engine would return a number rather than None.
        """
        n = len(df)
        if node.get("op") == "BARSSINCE":
            return self._bars_since_array(node["condition"], df), np.ones(n, dtype=bool)

        offset = int(node.get("offset") or 0)
        src_valid = np.arange(n) >= offset  # offset reaching before bar 0 is unresolved

        if "constant" in node:
            return np.full(n, float(node["constant"])), np.ones(n, dtype=bool)

        if "field" in node:
            if node["field"] not in VALID_FIELDS:
                return np.full(n, np.nan), np.zeros(n, dtype=bool)
            values = df[node["field"]].to_numpy(dtype=float)
            # Event engine returns the raw cell (even NaN) when in bounds;
            # NaN masking for comparisons happens at the operator level.
            if offset:
                shifted = np.full(n, np.nan)
                shifted[offset:] = values[:-offset]
                return shifted, src_valid
            return values, np.ones(n, dtype=bool)

        if "indicator" in node:
            values = self._indicator_array(node, df)
            if values is None:
                return np.full(n, np.nan), np.zeros(n, dtype=bool)
            # Event engine resolves indicator NaN (warm-up) to None.
            if offset:
                shifted = np.full(n, np.nan)
                shifted[offset:] = values[:-offset]
                return shifted, src_valid & ~np.isnan(shifted)
            return values, ~np.isnan(values)

        return np.full(n, np.nan), np.zeros(n, dtype=bool)

    def _indicator_array(self, node: dict, df: pd.DataFrame) -> Optional[np.ndarray]:
        key = RuleEngine._cache_key(node)
        cached = self._indicator_cache.get(key)
        if cached is None:
            indicator = IndicatorRegistry.get(node["indicator"])
            if indicator is None:
                return None  # event engine: cache miss → unresolved
            cached = indicator.compute(df, **(node.get("params") or {}))
            self._indicator_cache[key] = cached
        col = node.get("output")
        if isinstance(cached, pd.DataFrame):
            series = cached[col] if col and col in cached.columns else cached.iloc[:, 0]
        else:
            series = cached
        return series.to_numpy(dtype=float)

    def _bars_since_array(self, condition: dict, df: pd.DataFrame) -> np.ndarray:
        cond = self.evaluate(condition, df)
        n = len(df)
        out = np.empty(n, dtype=float)
        last_true = -1
        for i in range(n):
            if cond[i]:
                last_true = i
            out[i] = (i - last_true) if last_true >= 0 else n
        return out

    @staticmethod
    def _shift1(arr: np.ndarray) -> np.ndarray:
        out = np.full_like(arr, np.nan)
        if len(arr) > 1:
            out[1:] = arr[:-1]
        return out
