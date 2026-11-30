"""Read-only JSON rule-AST to Python code projection for strategy preview."""
from __future__ import annotations

import re
from typing import Any, Dict, List, Optional, Set

from core.capability_registry import get_registry

_HEADER = '''"""Strategy code view — generated read-only projection (QuantNeeti).

The JSON rule AST in the builder is the single source of truth; this code
mirrors it 1:1 and is never executed or parsed back.
Execution model (registry {version}): conditions evaluate on a bar's
close and fill at the NEXT bar's open ± slippage; stops, take-profit and
trailing stops fill intrabar at their level.
"""'''


def _num(value: Any) -> str:
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return repr(value)


def _params_literal(params: Optional[dict]) -> str:
    items = [f"{k}={_num(v)}" for k, v in sorted((params or {}).items())
             if v is not None and v != ""]
    return (", " + ", ".join(items)) if items else ""


def _sanitize_id(raw: str, used: Set[str]) -> str:
    """Deterministic identifier; collisions get _2, _3, …"""
    ident = re.sub(r"[^0-9a-zA-Z_]", "_", str(raw).lower().strip()) or "rs"
    if ident[0].isdigit():
        ident = "_" + ident
    candidate, n = ident, 1
    while candidate in used:
        n += 1
        candidate = f"{ident}_{n}"
    used.add(candidate)
    return candidate


def _index_expr(var: str, offset: Optional[int]) -> str:
    return f"{var} - {offset}" if offset else var


def _value(node: Any, var: str, depth: int = 0) -> str:
    if not isinstance(node, dict):
        return _num(node)
    if node.get("op") == "BARSSINCE":
        inner = f"j{depth}" if depth else "j"
        return f"bars_since(lambda {inner}: {_condition(node['condition'], inner, depth + 1)})"
    if "constant" in node:
        return _num(node["constant"])
    if "field" in node:
        return f"{node['field']}({_index_expr(var, node.get('offset'))})"
    if "indicator" in node:
        output = f", output={node['output']!r}" if node.get("output") else ""
        return (f"{str(node['indicator']).lower()}"
                f"({_index_expr(var, node.get('offset'))}{output}"
                f"{_params_literal(node.get('params'))})")
    return "?"


def _condition(node: dict, var: str, depth: int = 0) -> str:
    if not isinstance(node, dict) or "op" not in node:
        return _value(node, var, depth)
    op = node["op"]
    if op == "AND":
        return " and ".join(f"({(_condition(c, var, depth))})"
                            for c in node["conditions"])
    if op == "OR":
        return " or ".join(f"({(_condition(c, var, depth))})"
                           for c in node["conditions"])
    if op == "NOT":
        return f"not ({_condition(node['condition'], var, depth)})"
    if op == "BETWEEN":
        return (f"{_value(node['lower'], var, depth)} <= "
                f"{_value(node['value'], var, depth)} <= "
                f"{_value(node['upper'], var, depth)}")
    if op == "CROSSOVER":
        return f"cross_over({_value(node['left'], var, depth)}, {_value(node['right'], var, depth)})"
    if op == "CROSSUNDER":
        return f"cross_under({_value(node['left'], var, depth)}, {_value(node['right'], var, depth)})"
    return f"{_value(node['left'], var, depth)} {op} {_value(node['right'], var, depth)}"


def _settings_block(settings: Optional[dict], registry: dict) -> List[str]:
    # Engine settings only — universe/schedule keys (tickers, dates,
    # timeframe) are API-layer inputs, not engine SETTINGS, and must not
    # leak into the generated code's SETTINGS literal.
    from core.backtester import DEFAULT_SETTINGS

    engine_keys = [k for k in (settings or {}) if k in DEFAULT_SETTINGS]
    if not engine_keys:
        return []
    lines = ["SETTINGS = {"]
    for key in sorted(engine_keys):
        lines.append(f"    {key!r}: {_num((settings or {})[key])},")
    lines.append("}")
    return lines


def generate_strategy_code(rule_ast: Optional[dict],
                           settings: Optional[dict] = None,
                           *, registry: Optional[dict] = None) -> str:
    """Project a validated rule AST (+ engine settings) into Python code."""
    reg = registry if registry is not None else get_registry()
    used: Set[str] = set()
    blocks: List[str] = [_HEADER.format(version=reg["version"]), ""]

    universe: Dict[str, str] = {}
    guards: Dict[str, list] = {}

    for rset in (rule_ast or {}).get("rulesets") or []:
        rid = str(rset.get("id", "rs"))
        fn = _sanitize_id(rid, used)
        name = rset.get("name") or rid
        action = "buy" if rset.get("action", "buy") == "buy" else "sell"
        blocks.append(f"# ── Ruleset \"{name}\" ({rid}) — {action} "
                      + "─" * max(0, 40 - len(name) - len(rid)))

        entry = rset.get("entry_rules") or {}
        body = _condition(entry, "i") if entry else "False  # no entry conditions"
        blocks.append(f"def entry_{fn}(i):")
        blocks.append(f'    """{name} — entry ({action})."""')
        blocks.append(f"    return {body}")
        blocks.append("")

        for erule in rset.get("exit_rules") or []:
            efn = _sanitize_id(f"{rid}_{erule.get('id', 'x')}", used)
            pct = int(erule.get("exit_pct", 100))
            blocks.append(f"def exit_{efn}(i):")
            blocks.append(f'    """{erule.get("name") or "Exit"} — closes {pct}% of the position."""')
            blocks.append(f"    return {_condition(erule.get('rules') or {}, 'i')}")
            blocks.append("")

        filt = rset.get("universe_filter")
        if filt:
            universe[rid] = (f'{{"top_n": {int(filt.get("top_n", 1))}, '
                             f'"rank_by": "{_value(filt.get("operand", {}), "i")}"}}')
        if rset.get("risk_guards"):
            guards[rid] = rset["risk_guards"]

    if universe:
        blocks.append("# Cross-sectional entry gate: the symbol may enter only when it")
        blocks.append("# ranks in the top_n by rank_by among symbols with a bar that day.")
        blocks.append("UNIVERSE_FILTER = {")
        for rid, literal in universe.items():
            blocks.append(f"    {rid!r}: {literal},")
        blocks.append("}")
        blocks.append("")

    if guards:
        blocks.append("# Portfolio-level guards — gate ENTRIES only (exits always run).")
        blocks.append("RISK_GUARDS = {")
        for rid, guard_list in guards.items():
            items = ", ".join(
                f'{{"type": {g.get("type")!r}'
                + "".join(f", {k!r}: {_num(v)}" for k, v in sorted(g.items()) if k != "type")
                + "}"
                for g in guard_list)
            blocks.append(f"    {rid!r}: [{items}],")
        blocks.append("}")
        blocks.append("")

    blocks.extend(_settings_block(settings, reg))
    return "\n".join(blocks).rstrip() + "\n"
