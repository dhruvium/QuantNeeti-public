"""Event-driven backtest execution engine supporting single and multi-ticker portfolios."""

from __future__ import annotations

import bisect
import math
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd

from core.rule_engine import RuleEngine
from core.vector_executor import VectorSignalEvaluator


# Data structures

@dataclass
class Position:
    """Represents an open position."""
    ticker: str
    entry_price: float
    shares: float
    entry_bar: int
    entry_date: str
    cost_basis: float  # long: total cost incl. commission; short: reserved margin (excl. commission)
    stop_loss: Optional[float] = None
    take_profit: Optional[float] = None
    trailing_stop: Optional[float] = None
    trailing_stop_high: Optional[float] = None  # tracks peak price for trailing stop
    trailing_stop_low: Optional[float] = None   # tracks lowest price for short trailing stop
    side: str = "long"                          # "long" or "short"
    ruleset_id: str = "default"
    original_shares: float = 0.0
    fired_exit_ids: List[str] = field(default_factory=list)


@dataclass
class Trade:
    """Represents a completed (closed) trade."""
    ticker: str
    entry_date: str
    exit_date: str
    entry_price: float
    exit_price: float
    shares: float
    side: str  # "long" or "short"
    pnl: float
    pnl_pct: float
    duration_days: int
    exit_reason: str  # "stop_loss", "take_profit", "trailing_stop", "max_holding", "end_of_data", "<exit rule name>"
    entry_bar: int
    exit_bar: int


@dataclass
class BacktestResult:
    """Complete output of a backtest run."""
    equity_curve: List[Dict[str, Any]]
    trade_log: List[Dict[str, Any]]
    metrics: Dict[str, Any]
    warnings: List[str]


# Backtester

DEFAULT_SETTINGS = {
    "initial_capital": 100_000.0,
    "position_sizing": "fixed_pct",  # fixed_pct | fixed_shares | volatility_adjusted | kelly
    "position_size_value": 10.0,     # meaning depends on method
    "stop_loss_pct": None,
    "take_profit_pct": None,
    "trailing_stop_pct": None,
    "max_holding_days": None,
    "max_concurrent_positions": 5,
    "max_allocation_pct": 20.0,
    "commission_bps": 10.0,
    "slippage_bps": 5.0,
    "benchmark": "SPY",
}

# Platform-level cap on symbols per backtest, enforced at the API layer and
# exposed through the capability registry. A single source so engine, API,
# and registry can never disagree.
MAX_BACKTEST_TICKERS = 10

# Kelly estimation: minimum closed trades before the criterion is trusted,
# and the assumed full-Kelly fraction used until then (an assumed edge is
# deliberately conservative; a real one grows into the estimate).
KELLY_MIN_TRADES = 10
KELLY_PRIOR_FRACTION = 0.25

# Ticker name used when the input frame carries no "ticker" column
# (single-symbol backtests keep their historical trade-log output).
_DEFAULT_TICKER = "TICKER"

# Annualization factor for return-based metrics (daily bars).
_TRADING_DAYS_PER_YEAR = 252


def _date_sort_key(date_str: str) -> Tuple[int, Any]:
    """Sort timeline dates correctly for both 'YYYY-MM-DD' strings
    (lexicographic == chronological) and positional int-dates assigned to
    frames with a non-datetime index ('9' must sort before '10')."""
    s = str(date_str)
    if s.isdigit():
        return (0, int(s))
    return (1, s)


class Backtester:
    """Event-driven multi-ticker backtest engine.

    Usage:
        bt = Backtester(strategy_config, data_df)          # single symbol
        bt = Backtester(cfg, long_df, benchmark_data=bdf)  # portfolio + benchmark

    ``data`` is either a plain OHLCV frame (single symbol) or a long frame
    with a ``ticker`` column. ``benchmark_data`` is an optional OHLCV frame
    used for benchmark-relative metrics.
    """

    def __init__(self, strategy_config: dict, data: pd.DataFrame,
                 *, benchmark_data: Optional[pd.DataFrame] = None) -> None:
        self.settings = {**DEFAULT_SETTINGS, **(strategy_config.get("settings") or {})}

        # Load rulesets (with legacy fallback)
        self.rulesets = []
        if "rulesets" in strategy_config and strategy_config["rulesets"]:
            self.rulesets = strategy_config["rulesets"]
        else:
            legacy_entry = strategy_config.get("entry_rules", {})
            legacy_exit = strategy_config.get("exit_rules", {})
            if legacy_entry or legacy_exit:
                exit_rule_list = []
                if legacy_exit and isinstance(legacy_exit, dict) and legacy_exit.get("op"):
                    exit_rule_list = [{
                        "id": "legacy_exit",
                        "name": "Exit Signal",
                        "exit_pct": 100,
                        "rules": legacy_exit
                    }]
                self.rulesets = [{
                    "id": "legacy_default",
                    "name": "Default Ruleset",
                    "action": "buy",
                    "entry_rules": legacy_entry,
                    "exit_rules": exit_rule_list
                }]

        self.warnings: List[str] = []

        # multi-symbol frame split + shared date timeline
        self._frames: Dict[str, pd.DataFrame] = {}
        self._row_by_date: Dict[str, Dict[str, int]] = {}
        self._last_close: Dict[str, float] = {}   # forward-filled close per symbol
        self._last_date: Dict[str, str] = {}      # date of that close (for end-of-data exits)

        if "ticker" in data.columns:
            for symbol, group in data.groupby("ticker", sort=True):
                self._add_symbol(str(symbol), group)
        else:
            self._add_symbol(_DEFAULT_TICKER, data)

        self._symbols: List[str] = sorted(self._frames)
        self._timeline: List[str] = sorted(
            {d for rows in self._row_by_date.values() for d in rows},
            key=_date_sort_key,
        )
        self._rank_filters = any(r.get("universe_filter") for r in self.rulesets)

        # One rule engine (and indicator cache) per symbol — indicators are
        # computed on each symbol's own frame.
        self.engines: Dict[str, RuleEngine] = {s: RuleEngine() for s in self._symbols}

        self._benchmark_closes = self._benchmark_close_map(benchmark_data)
        if self.settings.get("benchmark") and not self._benchmark_closes:
            self.warnings.append(
                f"Benchmark '{self.settings['benchmark']}' data unavailable — "
                "benchmark-relative metrics omitted."
            )

    # frame preparation

    def _add_symbol(self, symbol: str, raw: pd.DataFrame) -> None:
        df = raw.copy()
        if "ticker" in df.columns:
            df = df.drop(columns=["ticker"])
        if "date" not in df.columns:
            if isinstance(df.index, pd.DatetimeIndex):
                df["date"] = df.index.strftime("%Y-%m-%d")
            else:
                # Visible degradation, never silent corruption: bar indices
                # as dates break the monthly heatmap, trade dates, CAGR and
                # benchmark alignment (Aug 2026 incident — the worker concat
                # dropped the DatetimeIndex and this fallback hid it).
                df["date"] = range(len(df))
                self.warnings.append(
                    f"Symbol {symbol}: market data had no dates — bar indices "
                    "used instead; date-based results (monthly heatmap, "
                    "holding periods, benchmark alignment) are unreliable."
                )
        df = df.reset_index(drop=True)
        self._frames[symbol] = df
        self._row_by_date[symbol] = {
            str(d): i for i, d in enumerate(df["date"].tolist())
        }

    @staticmethod
    def _benchmark_close_map(benchmark_data: Optional[pd.DataFrame]) -> Dict[str, float]:
        """Map 'YYYY-MM-DD' → close for the configured benchmark, or {}.

        Any malformed input (missing close column, unparseable dates)
        yields {} — benchmark metrics are a reporting nicety and must never
        fail a backtest run.
        """
        if benchmark_data is None or len(benchmark_data) < 2 or "close" not in benchmark_data.columns:
            return {}
        dates = (
            benchmark_data["date"]
            if "date" in benchmark_data.columns
            else benchmark_data.index
        )
        try:
            close = benchmark_data["close"].tolist()
            return {
                str(pd.Timestamp(d).date()): float(close[i])
                for i, d in enumerate(dates.tolist())
            }
        except (ValueError, TypeError):
            return {}

    # public API

    def run(self, progress_callback=None, *, executor: str = "event_driven") -> BacktestResult:
        """Execute the backtest (event-driven or vectorized signals, next-bar-open fills)."""
        if executor not in ("event_driven", "vectorized"):
            raise ValueError(f"Unknown executor: {executor!r}")
        fast = executor == "vectorized"
        t0 = time.time()

        n_bars = len(self._timeline)
        if n_bars < 2 or not self._symbols:
            return BacktestResult([], [], {}, ["Insufficient data (< 2 bars)."])

        # Precompute indicators for all rulesets, per symbol, in one pass
        # (the recursive collector also reaches universe_filter operands
        # and BARSSINCE conditions nested anywhere in the rulesets).
        for symbol in self._symbols:
            self.engines[symbol].prepare({"rulesets": self.rulesets}, self._frames[symbol])

        # Vectorized fast path: one boolean series per (symbol, ruleset,
        # rule) plus one value series per (ruleset, symbol) ranking operand.
        signals: Dict[Tuple[str, str, str], np.ndarray] = {}
        rank_arrays: Dict[Tuple[str, str], np.ndarray] = {}
        if fast:
            for sym in self._symbols:
                frame = self._frames[sym]
                evaluator = VectorSignalEvaluator()
                for rset in self.rulesets:
                    if rset.get("entry_rules"):
                        signals[(sym, rset["id"], "entry")] = evaluator.evaluate(
                            rset["entry_rules"], frame)
                    for erule in rset.get("exit_rules") or []:
                        signals[(sym, rset["id"], erule["id"])] = evaluator.evaluate(
                            erule["rules"], frame)
                    filt = rset.get("universe_filter")
                    if filt:
                        rank_arrays[(rset["id"], sym)] = evaluator.value_series(
                            filt["operand"], frame)

        # Portfolio state
        s = self.settings
        cash = float(s["initial_capital"])
        positions: List[Position] = []
        closed_trades: List[Trade] = []
        equity_curve: List[Dict[str, Any]] = []
        commission_rate = float(s["commission_bps"]) / 10_000
        slippage_rate = float(s["slippage_bps"]) / 10_000
        # 0 means "no new positions"; only None (absent) means unlimited —
        # the old `int(x or 999)` turned a configured 0 into 999.
        max_positions = 999 if s.get("max_concurrent_positions") is None else max(0, int(s["max_concurrent_positions"]))
        max_alloc_pct = (
            1.0 if s.get("max_allocation_pct") is None
            else float(s["max_allocation_pct"]) / 100
        )
        bars_in_market = 0

        # Risk-guard state (portfolio-level, ruleset-scoped). Guards gate
        # ENTRIES only — open positions keep their exit logic untouched.
        guard_specs: Dict[str, list] = {r["id"]: r.get("risk_guards") or [] for r in self.rulesets}
        halted: Dict[str, bool] = {}
        consec_losses: Dict[str, int] = {r["id"]: 0 for r in self.rulesets}
        cooldown_until: Dict[str, int] = {}
        peak_equity = cash

        # Next-bar-open order flow: signals evaluated on bar i queue an
        # order; fills happen at bar i+1's open (± slippage).
        pending_entries: List[Tuple[str, str]] = []       # (symbol, ruleset_id) FIFO
        pending_exits: Dict[Tuple[str, str], dict] = {}   # (symbol, ruleset_id) -> order
        ruleset_by_id = {r["id"]: r for r in self.rulesets}

        def _realize_exit(pos: Position, exit_price: float, shares_to_close: float,
                          exit_reason: str, rule_id: Optional[str], date: str,
                          idx: int, step: int) -> Optional[Position]:
            """Close *shares_to_close* of *pos* at *exit_price* (slippage and
            commissions applied); returns the position if still open."""
            nonlocal cash
            is_long = pos.side == "long"
            if is_long:
                exit_price_adj = exit_price * (1 - slippage_rate)
            else:
                exit_price_adj = exit_price * (1 + slippage_rate)
            commission = exit_price_adj * shares_to_close * commission_rate
            if is_long:
                proceeds = exit_price_adj * shares_to_close - commission
                cost_of_closed = (pos.cost_basis / pos.shares) * shares_to_close
                pnl = proceeds - cost_of_closed
                pnl_pct = (exit_price_adj / pos.entry_price - 1) * 100
            else:
                # Short: cost_basis is reserved margin. PnL carries BOTH
                # commissions; the entry commission was expensed at entry.
                margin_of_closed = (pos.cost_basis / pos.shares) * shares_to_close
                exit_cost = exit_price_adj * shares_to_close + commission
                pnl = margin_of_closed - exit_cost
                pnl_pct = (pos.entry_price / exit_price_adj - 1) * 100
                proceeds = margin_of_closed + pnl

            cash += proceeds
            closed_trades.append(Trade(
                ticker=pos.ticker, entry_date=pos.entry_date,
                exit_date=date, entry_price=pos.entry_price,
                exit_price=exit_price_adj, shares=shares_to_close,
                side=pos.side, pnl=round(pnl, 2), pnl_pct=round(pnl_pct, 2),
                duration_days=idx - pos.entry_bar, exit_reason=exit_reason,
                entry_bar=pos.entry_bar, exit_bar=idx,
            ))

            # Loss-cooldown guard bookkeeping (ruleset-scoped streaks)
            if pnl <= 0:
                consec_losses[pos.ruleset_id] = consec_losses.get(pos.ruleset_id, 0) + 1
            else:
                consec_losses[pos.ruleset_id] = 0
            for guard in guard_specs.get(pos.ruleset_id, []):
                if (guard["type"] == "loss_cooldown"
                        and consec_losses[pos.ruleset_id] >= int(guard["consecutive_losses"])):
                    cooldown_bars = int(guard["cooldown_bars"])
                    cooldown_until[pos.ruleset_id] = step + cooldown_bars
                    consec_losses[pos.ruleset_id] = 0
                    self.warnings.append(
                        f"Ruleset '{pos.ruleset_id}': loss cooldown engaged "
                        f"for {cooldown_bars} bars."
                    )

            pos.shares -= shares_to_close
            if pos.shares > 0:
                pos.cost_basis -= (pos.cost_basis / (pos.shares + shares_to_close)) * shares_to_close
                if rule_id:
                    pos.fired_exit_ids.append(rule_id)
                return pos
            return None

        def _open_position(rset: dict, sym: str, idx: int, date: str,
                           fill_price: float) -> bool:
            """Open a position at *fill_price* (this bar's open ± slippage).
            Sizing uses the last known close — no same-bar lookahead."""
            nonlocal cash
            if fill_price <= 0:
                return False
            pos_value = sum(self._position_value(p, self._last_close[p.ticker])
                            for p in positions)
            equity = cash + pos_value
            alloc = self._calc_position_size(equity, fill_price, self._frames[sym],
                                             idx, closed_trades)
            alloc = min(alloc, equity * max_alloc_pct, cash * 0.99)  # keep 1% cash buffer
            if alloc <= 0:
                return False
            action = rset.get("action", "buy")  # "buy" or "sell"
            is_long = (action == "buy")
            buy_price = fill_price * (1 + slippage_rate) if is_long else fill_price * (1 - slippage_rate)
            shares = math.floor(alloc / buy_price)
            if shares <= 0:
                return False
            commission = buy_price * shares * commission_rate
            cost = buy_price * shares + commission
            if cost > cash:
                return False
            cash -= cost
            # Long: cost_basis is the asset cost (commission embedded,
            # recovered on sale). Short: margin ONLY — the entry commission
            # above is expensed and must not be refunded at exit.
            cost_basis = cost if is_long else buy_price * shares
            sl = None
            tp = None
            if s.get("stop_loss_pct") is not None:
                sl = buy_price * (1 - float(s["stop_loss_pct"]) / 100) if is_long else buy_price * (1 + float(s["stop_loss_pct"]) / 100)
            if s.get("take_profit_pct") is not None:
                tp = buy_price * (1 + float(s["take_profit_pct"]) / 100) if is_long else buy_price * (1 - float(s["take_profit_pct"]) / 100)
            # Position.side is "long"/"short" — NOT the ruleset action (the
            # engine formerly stored "buy"/"sell" while every stop/exit/
            # valuation branch compared against "long").
            positions.append(Position(
                ticker=sym,
                entry_price=buy_price, shares=shares,
                entry_bar=idx, entry_date=date,
                cost_basis=cost_basis, stop_loss=sl, take_profit=tp,
                trailing_stop=float(s["trailing_stop_pct"]) if s.get("trailing_stop_pct") else None,
                side="long" if is_long else "short",
                ruleset_id=rset["id"], original_shares=shares,
                fired_exit_ids=[]
            ))
            return True

        for step, date in enumerate(self._timeline):
            # Bars present this timeline step, per symbol.
            bars: Dict[str, int] = {
                sym: self._row_by_date[sym][date]
                for sym in self._symbols if date in self._row_by_date[sym]
            }

            # ── 1. Fill pending ENTRIES at this bar's open (one per bar) ──
            if pending_entries and len(positions) < max_positions:
                still_pending: List[Tuple[str, str]] = []
                filled = False
                for sym, rid in pending_entries:
                    rset = ruleset_by_id.get(rid)
                    if rset is None or any(p.ruleset_id == rid and p.ticker == sym
                                           for p in positions):
                        continue  # stale order — duplicate position exists
                    if filled or sym not in bars:
                        still_pending.append((sym, rid))
                        continue
                    if halted.get(rid) or step < cooldown_until.get(rid, -1):
                        still_pending.append((sym, rid))
                        continue
                    idx = bars[sym]
                    open_price = float(self._frames[sym]["open"].iloc[idx])
                    if _open_position(rset, sym, idx, date, open_price):
                        filled = True  # only one new position per bar
                    # orders that cannot fund are dropped, not retried
                pending_entries = still_pending

            # 2. Fill pending signal-EXITS at this bar's open
            for key in list(pending_exits):
                sym, rid = key
                pos = next((p for p in positions
                            if p.ticker == sym and p.ruleset_id == rid), None)
                if pos is None:
                    pending_exits.pop(key, None)
                    continue
                if sym not in bars:
                    continue  # order survives until the symbol's next bar
                idx = bars[sym]
                order = pending_exits.pop(key)
                exit_pct = float(order.get("exit_pct", 100))
                shares_to_close = min(math.floor(pos.original_shares * exit_pct / 100),
                                      pos.shares)
                if shares_to_close > 0:
                    remaining = _realize_exit(
                        pos, float(self._frames[sym]["open"].iloc[idx]), shares_to_close,
                        f"{order.get('name') or 'Exit'} ({int(exit_pct)}%)",
                        order.get("id"), date, idx, step)
                    if remaining is None:
                        positions.remove(pos)

            # Forward-fill each symbol's latest close (valuation from here on).
            for sym, idx in bars.items():
                self._last_close[sym] = float(self._frames[sym]["close"].iloc[idx])
                self._last_date[sym] = date


            # 3. Intrabar stops + max holding on open positions
            # (price-triggered exits fill at their level, this bar)
            for pos in list(positions):
                sym = pos.ticker
                frame = self._frames[sym]
                idx = bars.get(sym)
                if idx is None:
                    continue
                bar_high = float(frame["high"].iloc[idx])
                bar_low = float(frame["low"].iloc[idx])
                bar_close = float(frame["close"].iloc[idx])
                is_long = (pos.side == "long")

                exit_price = None
                exit_reason = ""
                if is_long:
                    # Stop-loss (long)
                    if pos.stop_loss is not None and bar_low <= pos.stop_loss:
                        exit_price = pos.stop_loss
                        exit_reason = "stop_loss"
                    # Take-profit (long)
                    elif pos.take_profit is not None and bar_high >= pos.take_profit:
                        exit_price = pos.take_profit
                        exit_reason = "take_profit"
                    # Trailing stop (long)
                    elif pos.trailing_stop is not None:
                        if pos.trailing_stop_high is None or bar_high > pos.trailing_stop_high:
                            pos.trailing_stop_high = bar_high
                        trail_level = pos.trailing_stop_high * (1 - pos.trailing_stop / 100)
                        if bar_low <= trail_level:
                            exit_price = trail_level
                            exit_reason = "trailing_stop"
                else:
                    # Stop-loss (short)
                    if pos.stop_loss is not None and bar_high >= pos.stop_loss:
                        exit_price = pos.stop_loss
                        exit_reason = "stop_loss"
                    # Take-profit (short)
                    elif pos.take_profit is not None and bar_low <= pos.take_profit:
                        exit_price = pos.take_profit
                        exit_reason = "take_profit"
                    # Trailing stop (short)
                    elif pos.trailing_stop is not None:
                        if pos.trailing_stop_low is None or bar_low < pos.trailing_stop_low:
                            pos.trailing_stop_low = bar_low
                        trail_level = pos.trailing_stop_low * (1 + pos.trailing_stop / 100)
                        if bar_high >= trail_level:
                            exit_price = trail_level
                            exit_reason = "trailing_stop"

                # Max holding period (counted in the symbol's own bars)
                if exit_price is None and s["max_holding_days"] is not None:
                    holding_bars = idx - pos.entry_bar
                    if holding_bars >= int(s["max_holding_days"]):
                        exit_price = bar_close
                        exit_reason = "max_holding"

                if exit_price is not None:
                    if _realize_exit(pos, exit_price, pos.shares, exit_reason,
                                     None, date, idx, step) is None:
                        positions.remove(pos)

            # 4. Evaluate signals on this bar's CLOSE → queue orders
            # Cross-sectional ranking membership for this timeline step
            # (top-N symbols by their universe_filter operand value).
            allowed_top: Dict[str, frozenset] = {}
            if self._rank_filters:
                for rset in self.rulesets:
                    filt = rset.get("universe_filter")
                    if not filt:
                        continue
                    ranked: List[Tuple[str, float]] = []
                    for sym2 in self._symbols:
                        idx2 = bars.get(sym2)
                        if idx2 is None:
                            continue
                        if fast:
                            arr = rank_arrays.get((rset["id"], sym2))
                            value = float(arr[idx2]) if arr is not None else None
                        else:
                            value = self.engines[sym2].resolve_value(
                                filt["operand"], self._frames[sym2], idx2)
                        if value is not None and np.isfinite(value):
                            ranked.append((sym2, value))
                    ranked.sort(key=lambda item: -item[1])
                    allowed_top[rset["id"]] = frozenset(
                        s for s, _ in ranked[:int(filt["top_n"])])

            # exit-rule signals queue a next-open exit (one per position)
            for pos in list(positions):
                sym = pos.ticker
                idx = bars.get(sym)
                if idx is None or (sym, pos.ruleset_id) in pending_exits:
                    continue
                rset = ruleset_by_id.get(pos.ruleset_id)
                if not rset:
                    rset = self.rulesets[0] if self.rulesets else None
                if not rset:
                    continue
                for erule in rset.get("exit_rules") or []:
                    e_id = erule["id"]
                    if e_id in pos.fired_exit_ids:
                        continue
                    if fast:
                        sig = signals.get((sym, pos.ruleset_id, e_id))
                        rule_fired = bool(sig[idx]) if sig is not None else False
                    else:
                        rule_fired = self.engines[sym].evaluate(
                            erule["rules"], self._frames[sym], idx)
                    if rule_fired:
                        pending_exits[(sym, pos.ruleset_id)] = {
                            "id": e_id,
                            "name": erule.get("name") or "Exit",
                            "exit_pct": float(erule.get("exit_pct", 100)),
                        }
                        break

            # entry signals queue a next-open entry (one per timeline bar)
            if len(positions) < max_positions:
                queued = False
                for sym in self._symbols:  # deterministic (alphabetical) priority
                    if queued or sym not in bars:
                        continue
                    idx = bars[sym]
                    frame = self._frames[sym]

                    for rset in self.rulesets:
                        rid = rset["id"]
                        # Risk guards gate entries, never exits
                        if halted.get(rid) or step < cooldown_until.get(rid, -1):
                            continue
                        # One position per (ruleset, symbol) — open or queued
                        if any(p.ruleset_id == rid and p.ticker == sym for p in positions):
                            continue
                        if (sym, rid) in pending_entries:
                            continue
                        filt = rset.get("universe_filter")
                        if filt and sym not in allowed_top.get(rid, frozenset()):
                            continue

                        if fast:
                            sig = signals.get((sym, rid, "entry"))
                            entry_hit = bool(sig[idx]) if sig is not None else False
                        else:
                            entry_hit = self.engines[sym].evaluate(rset["entry_rules"], frame, idx)
                        if entry_hit:
                            pending_entries.append((sym, rid))
                            queued = True  # one new order per bar
                            break

            # 3. Record equity
            position_value = sum(self._position_value(p, self._last_close[p.ticker])
                                 for p in positions)
            total_equity = cash + position_value
            equity_curve.append({
                "bar": step, "date": date, "equity": round(total_equity, 2),
                "cash": round(cash, 2), "positions_value": round(position_value, 2),
                "n_positions": len(positions),
            })

            if positions:
                bars_in_market += 1

            # Max-drawdown halt guard: measured on portfolio equity from the
            # running peak; once tripped the ruleset never re-enters.
            if total_equity > peak_equity:
                peak_equity = total_equity
            elif peak_equity > 0:
                dd_pct = (total_equity - peak_equity) / peak_equity * 100
                for rid, guards in guard_specs.items():
                    if halted.get(rid):
                        continue
                    for guard in guards:
                        if (guard["type"] == "max_drawdown_halt"
                                and dd_pct <= -float(guard["drawdown_pct"])):
                            halted[rid] = True
                            self.warnings.append(
                                f"Ruleset '{rid}': entries halted — portfolio "
                                f"drawdown {round(dd_pct, 1)}% crossed "
                                f"{guard['drawdown_pct']}%."
                            )

            # Progress callback
            if progress_callback and step % max(1, n_bars // 20) == 0:
                progress_callback(int(30 + 50 * step / n_bars))

        # Close remaining positions at each symbol's last bar
        for pos in positions:
            sym = pos.ticker
            frame = self._frames[sym]
            last_close = self._last_close.get(sym, float(frame["close"].iloc[-1]))
            last_date = self._last_date.get(sym, str(frame["date"].iloc[-1]))
            _realize_exit(pos, last_close, pos.shares, "end_of_data",
                          None, last_date, len(frame) - 1, n_bars)
        positions = []

        # Compute metrics
        metrics = self._compute_metrics(
            equity_curve, closed_trades, n_bars, bars_in_market
        )
        metrics["executor"] = executor
        metrics["execution_time_ms"] = int((time.time() - t0) * 1000)

        trade_log = [self._trade_to_dict(t) for t in closed_trades]

        return BacktestResult(
            equity_curve=equity_curve,
            trade_log=trade_log,
            metrics=metrics,
            warnings=self.warnings,
        )

    # Position value helper

    @staticmethod
    def _position_value(pos, current_price: float) -> float:
        """Market value of a position at *current_price*.

        Long:  shares × current_price
        Short: reserved margin + (entry_price − current_price) × shares
               (margin + accrued short P&L)
        """
        if pos.side == "long":
            return pos.shares * current_price
        return pos.cost_basis + (pos.entry_price - current_price) * pos.shares

    # Position sizing

    def _calc_position_size(self, equity: float, price: float,
                            df: pd.DataFrame, idx: int,
                            closed_trades: Optional[List[Trade]] = None) -> float:
        s = self.settings
        method = s.get("position_sizing", "fixed_pct")
        val = float(s.get("position_size_value", 10))

        if method == "fixed_pct":
            return equity * val / 100

        if method == "fixed_shares":
            return val * price

        if method == "volatility_adjusted":
            # Risk-parity: allocate inversely proportional to ATR
            if idx < 14:
                return equity * 0.05
            from core.indicators import IndicatorRegistry
            atr_ind = IndicatorRegistry.get("ATR")
            if atr_ind:
                atr_df = atr_ind.compute(df, period=14)
                atr_val = float(atr_df.iloc[idx])
                if atr_val > 0 and price > 0:
                    # Target risk = val% of equity, risk per share = ATR
                    risk_amount = equity * val / 100
                    shares = risk_amount / atr_val
                    return shares * price
            return equity * 0.05

        if method == "kelly":
            # val = percent of the full-Kelly fraction to deploy. The
            # fraction is estimated from closed-trade history; before
            # KELLY_MIN_TRADES a conservative prior is assumed (a full
            # zero would deadlock: no history could ever accumulate).
            kelly = self._kelly_fraction(closed_trades or [])
            if kelly is not None and kelly <= 0:
                if not any("Kelly" in w for w in self.warnings):
                    self.warnings.append(
                        "Kelly: estimated edge is non-positive — new entries suspended."
                    )
                return 0.0
            fraction = kelly if kelly is not None else KELLY_PRIOR_FRACTION
            return equity * fraction * min(val, 100) / 100

        return equity * 0.10  # fallback

    def _kelly_fraction(self, trades: List[Trade]) -> Optional[float]:
        """Full-Kelly fraction f* = W − (1−W)/R from *trades*.

        Returns None when history is insufficient (fewer than
        KELLY_MIN_TRADES closed trades, or no wins/losses to estimate R
        from) — callers then use the conservative prior.
        """
        if len(trades) < KELLY_MIN_TRADES:
            return None
        wins = [t.pnl for t in trades if t.pnl > 0]
        losses = [abs(t.pnl) for t in trades if t.pnl < 0]
        if not wins or not losses:
            return None
        w = len(wins) / len(trades)
        r = (sum(wins) / len(wins)) / (sum(losses) / len(losses))
        if r <= 0:
            return None
        return w - (1 - w) / r

    # Metrics

    def _compute_metrics(self, equity_curve: List[dict],
                         trades: List[Trade], n_bars: int,
                         bars_in_market: int) -> Dict[str, Any]:
        if not equity_curve:
            return {}

        initial = float(self.settings["initial_capital"])
        final = equity_curve[-1]["equity"]

        # Daily returns
        equities = np.array([e["equity"] for e in equity_curve], dtype=float)
        returns = np.diff(equities) / equities[:-1]
        returns = returns[np.isfinite(returns)]

        # CAGR
        n_years = n_bars / 252 if n_bars > 0 else 1
        if initial > 0 and final > 0:
            cagr = ((final / initial) ** (1 / max(n_years, 0.01)) - 1) * 100
        else:
            cagr = -100.0 if initial > 0 else 0.0

        # Drawdown series
        peak = np.maximum.accumulate(equities)
        drawdown = (equities - peak) / np.where(peak > 0, peak, 1)
        max_dd = float(np.min(drawdown)) * 100  # negative pct

        # Sharpe
        if len(returns) > 1 and np.std(returns) > 0:
            sharpe = float(np.mean(returns) / np.std(returns) * np.sqrt(252))
        else:
            sharpe = 0.0

        # Sortino
        neg_returns = returns[returns < 0]
        if len(neg_returns) > 1:
            downside_std = float(np.std(neg_returns))
            sortino = float(np.mean(returns) / downside_std * np.sqrt(252)) if downside_std > 0 else 0
        else:
            sortino = 0.0

        # Calmar
        calmar = cagr / abs(max_dd) if abs(max_dd) > 0.01 else 0.0

        # Trade-level stats
        n_trades = len(trades)
        wins = [t for t in trades if t.pnl > 0]
        losses = [t for t in trades if t.pnl <= 0]
        win_rate = len(wins) / n_trades * 100 if n_trades > 0 else 0
        avg_win = np.mean([t.pnl for t in wins]) if wins else 0
        avg_loss = np.mean([t.pnl for t in losses]) if losses else 0
        gross_profit = sum(t.pnl for t in wins)
        gross_loss = abs(sum(t.pnl for t in losses))
        profit_factor = gross_profit / gross_loss if gross_loss > 0 else 999.0 if gross_profit > 0 else 0.0
        avg_duration = np.mean([t.duration_days for t in trades]) if trades else 0

        exposure = bars_in_market / n_bars * 100 if n_bars > 0 else 0

        # Monthly returns for heatmap (first month measured against initial
        # capital; each later month against the previous month's close)
        monthly_returns = self._monthly_returns(equity_curve, initial)

        metrics = {
            "initial_capital": initial,
            "final_equity": round(final, 2),
            "total_return_pct": round((final / initial - 1) * 100, 2),
            "cagr": round(cagr, 2),
            "sharpe_ratio": round(sharpe, 2),
            "sortino_ratio": round(sortino, 2),
            "calmar_ratio": round(calmar, 2),
            "max_drawdown_pct": round(max_dd, 2),
            "total_trades": n_trades,
            "win_rate_pct": round(win_rate, 2),
            "profit_factor": round(profit_factor, 2),
            "avg_win": round(float(avg_win), 2),
            "avg_loss": round(float(avg_loss), 2),
            "avg_duration_days": round(float(avg_duration), 1),
            "exposure_pct": round(exposure, 1),
            "total_pnl": round(sum(t.pnl for t in trades), 2),
            "monthly_returns": monthly_returns,
        }
        metrics.update(self._benchmark_metrics(equity_curve))
        return metrics

    def _benchmark_metrics(self, equity_curve: List[dict]) -> Dict[str, Any]:
        """Benchmark-relative metrics on dates shared with the benchmark.

        Benchmark closes are forward-filled onto equity dates (a benchmark
        bar missing on a given date holds the previous close). Beta/alpha/
        tracking error require benchmark return variance; total return is
        reported whenever any aligned pair exists.
        """
        if not self._benchmark_closes or not equity_curve:
            return {}

        bench_dates = sorted(self._benchmark_closes)
        aligned_equity: List[float] = []
        aligned_bench: List[float] = []
        for point in equity_curve:
            d = str(point["date"])[:10]
            i = bisect.bisect_right(bench_dates, d) - 1
            if i < 0:
                continue  # equity date before benchmark starts
            aligned_equity.append(float(point["equity"]))
            aligned_bench.append(float(self._benchmark_closes[bench_dates[i]]))

        if len(aligned_equity) < 2:
            return {}

        rs = np.diff(aligned_equity) / np.array(aligned_equity[:-1])
        rb = np.diff(aligned_bench) / np.array(aligned_bench[:-1])

        metrics: Dict[str, Any] = {
            "benchmark": self.settings.get("benchmark"),
            "benchmark_total_return_pct": round(
                (aligned_bench[-1] / aligned_bench[0] - 1) * 100, 2),
        }
        bench_var = float(np.var(rb, ddof=1)) if len(rb) > 1 else 0.0
        if bench_var > 0:
            beta = float(np.cov(rs, rb, ddof=1)[0][1] / bench_var)
            alpha_daily = float(np.mean(rs) - beta * np.mean(rb))
            metrics.update({
                "alpha_annual_pct": round(alpha_daily * _TRADING_DAYS_PER_YEAR * 100, 2),
                "beta": round(beta, 3),
                "tracking_error_annual_pct": round(
                    float(np.std(rs - rb, ddof=1)) * math.sqrt(_TRADING_DAYS_PER_YEAR) * 100, 2),
            })
        return metrics

    @staticmethod
    def _monthly_returns(equity_curve: List[dict], initial_capital: float) -> List[dict]:
        """Compute monthly return heatmap data.

        Each month's return is measured close-over-close: the last equity
        of the month against the last equity of the previous month, with
        the FIRST month measured against initial capital (the old version
        seeded the baseline with the first bar's equity, distorting the
        first month whenever a trade opened on bar 0).
        """
        if not equity_curve:
            return []
        monthly: Dict[str, float] = {}
        current_month = str(equity_curve[0]["date"])[:7]
        baseline = float(initial_capital)
        last_equity = baseline
        for point in equity_curve:
            month_key = str(point["date"])[:7]
            if month_key != current_month:
                monthly[current_month] = (last_equity / baseline - 1) * 100
                baseline = last_equity
                current_month = month_key
            last_equity = float(point["equity"])
        monthly[current_month] = (last_equity / baseline - 1) * 100
        return [{"month": k, "return_pct": round(v, 2)} for k, v in monthly.items()]

    @staticmethod
    def _trade_to_dict(t: Trade) -> dict:
        return {
            "ticker": t.ticker,
            "entry_date": t.entry_date,
            "exit_date": t.exit_date,
            "entry_price": round(t.entry_price, 4),
            "exit_price": round(t.exit_price, 4),
            "shares": t.shares,
            "side": t.side,
            "pnl": round(t.pnl, 2),
            "pnl_pct": round(t.pnl_pct, 2),
            "duration_days": t.duration_days,
            "exit_reason": t.exit_reason,
        }
