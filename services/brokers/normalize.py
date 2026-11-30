"""CanonicalTrade -> portfolio_transactions row, with the ledger's invariants.

The ledger is USD-denominated (same rule the CSV import enforces): non-USD
instruments are skipped and reported, never silently converted.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Iterable

from services.brokers.base import CanonicalTrade
from services.portfolio_service import _infer_currency


def to_iso_date(value: str) -> str:
    """Coerce broker date shapes ('20260901', ISO datetimes) to YYYY-MM-DD."""
    v = (value or "").strip()
    if not v:
        return datetime.now(timezone.utc).date().isoformat()
    if len(v) == 8 and v.isdigit():  # IBKR Flex YYYYMMDD
        return f"{v[:4]}-{v[4:6]}-{v[6:8]}"
    try:
        return datetime.fromisoformat(v.replace("Z", "+00:00")).date().isoformat()
    except ValueError:
        return v[:10]


def to_ledger_rows(trades: Iterable[CanonicalTrade], source: str) -> tuple[list[dict], dict]:
    """Validate + USD-filter trades. Returns (rows, skip_stats)."""
    rows, stats = [], {"non_usd": 0, "invalid": 0, "non_usd_tickers": set()}
    for t in trades:
        action = (t.action or "").upper()
        if action in ("B", "BOT"):
            action = "BUY"
        elif action in ("S", "SLD", "SELL"):
            action = "SELL"
        ticker = (t.ticker or "").strip().upper()
        try:
            qty, price = float(t.quantity), float(t.price)
            commission = abs(float(t.commission or 0))
        except (TypeError, ValueError):
            qty = price = -1.0
        if not ticker or action not in ("BUY", "SELL") or qty <= 0 or price <= 0:
            stats["invalid"] += 1
            continue
        currency, _ = _infer_currency(ticker)
        if t.currency and t.currency.upper() not in ("USD", ""):
            currency = t.currency.upper()
        if currency and currency != "USD":
            stats["non_usd"] += 1
            stats["non_usd_tickers"].add(ticker)
            continue
        rows.append({
            "ticker": ticker,
            "action": action,
            "quantity": qty,
            "price": price,
            "commission": commission,
            "timestamp": to_iso_date(t.timestamp),
            "currency": "USD",
            "source": source,
            "external_id": str(t.external_id),
        })
    stats["non_usd_tickers"] = sorted(stats["non_usd_tickers"])
    return rows, stats
