"""Broker adapter registry.

``ADAPTERS`` is a plain dict so tests (and future brokers) can inject fakes
without monkeypatching module internals.
"""
from __future__ import annotations

from services.brokers.base import (
    AuthExpired, BrokerAdapter, BrokerError, CanonicalTrade, NotConfigured,
)
from services.brokers.binance import BinanceAdapter
from services.brokers.coinbase import CoinbaseAdapter
from services.brokers.ibkr_flex import IbkrFlexAdapter
from services.brokers.traderepublic import TradeRepublicAdapter
from services.brokers.trading212 import Trading212Adapter

ADAPTERS: dict[str, BrokerAdapter] = {
    a.broker_id: a for a in (
        Trading212Adapter(),
        IbkrFlexAdapter(),
        TradeRepublicAdapter(),
        CoinbaseAdapter(),
        BinanceAdapter(),
    )
}

# UI display order: T212, IBKR, Trade Republic, Coinbase, Binance
BROKER_ORDER = ["t212", "ibkr", "traderepublic", "coinbase", "binance"]


def get_adapter(broker_id: str) -> BrokerAdapter:
    adapter = ADAPTERS.get(broker_id)
    if adapter is None:
        raise BrokerError(f"Unknown broker '{broker_id}'", "unknown_broker")
    return adapter


def broker_catalog() -> list[dict]:
    """UI-facing broker metadata (no secrets)."""
    return [
        {
            "id": a.broker_id,
            "name": a.name,
            "method": a.method,
            "note": a.note,
            "verifier_flow": a.verifier_flow(),
            "available": a.configured(),
        }
        for a in (ADAPTERS[b] for b in BROKER_ORDER if b in ADAPTERS)
    ]


__all__ = [
    "ADAPTERS", "BROKER_ORDER", "AuthExpired", "BrokerAdapter", "BrokerError",
    "CanonicalTrade", "NotConfigured", "broker_catalog", "get_adapter",
]
