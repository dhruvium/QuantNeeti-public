"""Deterministic AST → plain-English rendering.

Stage 5 of the NL pipeline (render the generated strategy back for human
confirmation), the AST→NL side of eval round-trips, and later the code
view's prose layer. Labels come from the capability registry so wording
follows the same source of truth as the UI dropdowns.
"""
from __future__ import annotations

from typing import Any, List, Optional

from core.capability_registry import get_registry

# Curated setting sentences: shown only when the setting is present.
_SETTING_TEMPLATES = [
    ("stop_loss_pct", "Stop-loss {v}% from entry."),
    ("take_profit_pct", "Take-profit {v}% from entry."),
    ("trailing_stop_pct", "Trailing stop {v}% behind the peak."),
    ("max_holding_days", "Exit after holding {v} bars."),
    ("max_concurrent_positions", "At most {v} concurrent positions."),
    ("max_allocation_pct", "At most {v}% of equity per position."),
    ("commission_bps", "Commission {v} bps per trade."),
    ("slippage_bps", "Slippage {v} bps on fills."),
]

_TIMEFRAME_LABELS = {
    "1d": "Daily",
    "1h": "1-hour",
    "30m": "30-minute",
    "15m": "15-minute",
    "5m": "5-minute",
}


def _fmt_number(value: Any) -> str:
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


def _fmt_params(params: Optional[dict]) -> str:
    params = {k: v for k, v in (params or {}).items() if v is not None and v != ""}
    if not params:
        return ""
    if set(params) == {"period"}:
        return f"({_fmt_number(params['period'])})"
    return "(" + ", ".join(f"{k}={_fmt_number(v)}" for k, v in sorted(params.items())) + ")"


def _display_params(indicator: str, params: Optional[dict]) -> str:
    """Effective params for display: registry defaults merged with the
    node's own, filtered to the primary period plus anything non-default —
    bare indicators render their effective configuration."""
    meta = get_registry()["indicators"].get(indicator, {})
    defaults = {p["name"]: p["default"] for p in meta.get("params", [])}
    effective = {**defaults, **(params or {})}
    display = {k: v for k, v in effective.items()
               if k == "period" or k not in defaults or v != defaults[k]}
    return _fmt_params(display)


def render_value(node: dict) -> str:
    """A value operand: indicator, field, constant, or temporal function."""
    if not isinstance(node, dict):
        return str(node)
    if node.get("op") == "BARSSINCE":
        return f"bars since {render_condition(node['condition'])}"
    if "constant" in node:
        return _fmt_number(node["constant"])
    if "field" in node:
        suffix = f" {node['offset']} bars ago" if node.get("offset") else ""
        return f"{node['field']}{suffix}"
    if "indicator" in node:
        output = f" ({node['output']} line)" if node.get("output") else ""
        offset = f" {node['offset']} bars ago" if node.get("offset") else ""
        return f"{node['indicator']}{_display_params(node['indicator'], node.get('params'))}{output}{offset}"
    return "?"


def render_condition(node: dict) -> str:
    """A boolean node in prose (also accepts bare value leaves)."""
    if not isinstance(node, dict) or "op" not in node:
        return render_value(node)
    op = node["op"]

    registry = get_registry()
    labels = {o["name"]: o["label"] for o in registry["operators"]}

    if op in ("AND", "OR"):
        joiner = "; " if op == "AND" else " or "
        prefix = "all of: " if op == "AND" else "any of: "
        return prefix + joiner.join(render_condition(c) for c in node["conditions"])
    if op == "NOT":
        return f"not ({render_condition(node['condition'])})"
    if op == "BETWEEN":
        return (f"{render_value(node['value'])} is between "
                f"{render_value(node['lower'])} and {render_value(node['upper'])}")
    if op == "BARSSINCE":
        return render_value(node)

    label = labels.get(op, op).lower()
    return f"{render_value(node['left'])} {label} {render_value(node['right'])}"


def render_ruleset(rset: dict) -> str:
    lines: List[str] = []
    action = "Go long" if rset.get("action", "buy") == "buy" else "Go short"
    entry = rset.get("entry_rules") or {}
    lines.append(f"{action} when {render_condition(entry)}." if entry
                 else f"{action} (no entry conditions).")

    for erule in rset.get("exit_rules") or []:
        pct = int(erule.get("exit_pct", 100))
        name = erule.get("name") or "Exit"
        amount = "the whole position" if pct >= 100 else f"{pct}% of the position"
        lines.append(f"When {render_condition(erule.get('rules') or {})}, close {amount} ({name}).")

    filt = rset.get("universe_filter")
    if filt:
        lines.append(f"Only enter symbols ranked in the top {filt.get('top_n')} by "
                     f"{render_value(filt.get('operand', {}))} that day.")

    for guard in rset.get("risk_guards") or []:
        if guard.get("type") == "max_drawdown_halt":
            lines.append(f"Halt new entries if portfolio drawdown exceeds "
                         f"{_fmt_number(guard.get('drawdown_pct'))}%.")
        elif guard.get("type") == "loss_cooldown":
            lines.append(f"Pause entries for {guard.get('cooldown_bars')} bars after "
                         f"{guard.get('consecutive_losses')} consecutive losses.")

    return "\n".join(lines)


def render_settings(settings: Optional[dict]) -> str:
    s = settings or {}
    parts: List[str] = []
    if s.get("tickers"):
        parts.append(f"Universe: {s['tickers']}.")
    start, end = s.get("start_date"), s.get("end_date")
    if start or end:
        parts.append(f"Backtest period {start or '?'} to {end or '?'}.")
    if s.get("timeframe"):
        parts.append(f"{_TIMEFRAME_LABELS.get(s['timeframe'], s['timeframe'])} bars.")
    sizing = s.get("position_sizing")
    if sizing:
        value = f" = {_fmt_number(s.get('position_size_value'))}" if s.get("position_size_value") is not None else ""
        parts.append(f"Sizing: {sizing}{value}.")
    if s.get("initial_capital") is not None:
        parts.append(f"Starting capital {_fmt_number(s['initial_capital'])}.")
    for key, template in _SETTING_TEMPLATES:
        if s.get(key) is not None:
            parts.append(template.format(v=_fmt_number(s[key])))
    return " ".join(parts)


def render_strategy(rule_ast: Optional[dict], settings: Optional[dict] = None) -> str:
    """Full human-confirmation prose for a generated strategy."""
    rulesets: List[dict] = (rule_ast or {}).get("rulesets") or []
    chunks = [render_ruleset(r) for r in rulesets]
    settings_text = render_settings(settings)
    if settings_text:
        chunks.append(settings_text)
    return "\n\n".join(c for c in chunks if c)
