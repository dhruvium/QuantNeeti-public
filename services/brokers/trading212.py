"""Trading 212 Public API (Beta) — user-pasted key.

The key is trading-capable (T212 exposes no read-only scope), so this adapter
touches only GET endpoints; it never imports a POST helper.
Docs: https://docs.trading212.com/
"""
from __future__ import annotations

from services.brokers.base import (
    BrokerAdapter, CanonicalTrade, Pacer, api_get, first,
)

_BASE = "https://api.trading212.com/v0.0"


def _clean_ticker(raw: str) -> str:
    """T212 composites ('AAPL_US') -> ledger tickers. Non-US listings keep a
    dot suffix so the currency filter can catch them."""
    t = (raw or "").strip().upper()
    if t.endswith("_US"):
        return t[:-3]
    for cc in ("_GB", "_DE", "_FR", "_NL", "_IT", "_ES", "_SE", "_DK", "_PL", "_AT", "_BE", "_FI", "_GR", "_IE", "_PT", "_CH"):
        if t.endswith(cc):
            return t[:-3] + "." + cc[1]
    return t


class Trading212Adapter(BrokerAdapter):
    broker_id = "t212"
    name = "Trading 212"
    method = "keys"
    note = "Invest/ISA accounts only (no CFD). Key also permits trading — QuantLab only reads."

    def _headers(self, creds: dict) -> dict:
        h = {"X-API-KEY": creds["key"], "Accept": "application/json"}
        if creds.get("secret"):
            h["Authorization"] = f"Bearer {creds['secret']}"
        return h

    def validate_credentials(self, creds: dict) -> dict:
        info = api_get(f"{_BASE}/equity/account/info", headers=self._headers(creds))
        number = str(first(info, "id", "account", default="") or "")
        label = f"Invest account ••{number[-4:]}" if number else "Invest account"
        return {"label": label, "external_account_id": number}

    def fetch_trades(self, creds: dict, since: str | None) -> list[CanonicalTrade]:
        pacer = Pacer(10.5)  # orders history is capped at 6 req/min
        headers = self._headers(creds)
        trades: list[CanonicalTrade] = []
        cursor: str | None = None
        for _ in range(200):  # hard stop: 200 pages * 50 fills
            params = {"limit": 50}
            if cursor:
                params["cursor"] = cursor
            page = api_get(f"{_BASE}/equity/history/orders",
                           headers=headers, params=params, pacer=pacer)
            items = page.get("items") if isinstance(page, dict) else page
            if not items:
                break
            for o in items:
                trades.append(self._to_trade(o))
            cursor = (page.get("nextPageToken") or page.get("cursor")
                      if isinstance(page, dict) else None) or None
            if not cursor:
                break
        # newest-first from the API -> oldest-first for the ledger; stop at `since`
        trades.sort(key=lambda t: t.timestamp)
        if since:
            trades = [t for t in trades if t.timestamp[:10] > since[:10]]
        return trades

    def _to_trade(self, o: dict) -> CanonicalTrade:
        side = str(first(o, "orderSide", "side", "direction", default="") or "").upper()
        return CanonicalTrade(
            external_id=str(first(o, "id", "orderId", default="") or ""),
            ticker=_clean_ticker(str(first(o, "ticker", "symbol", default="") or "")),
            action=side,
            quantity=float(first(o, "filledQuantity", "orderedQuantity", "quantity", default=0) or 0),
            price=float(first(o, "executedAvgPrice", "avgPrice", "filledPrice", "price", default=0) or 0),
            commission=float(first(o, "fee", "feeAmount", "fees", "commission", default=0) or 0),
            currency=str(first(o, "fillCurrency", "currency", default="") or ""),
            timestamp=str(first(o, "createdAt", "filledAt", "updatedAt", default="") or ""),
        )
