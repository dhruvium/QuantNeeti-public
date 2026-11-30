"""Coinbase Advanced Trade API — read-only API Key and Secret.

Users generate a read-only API key on Coinbase (View/Read permissions only).
QuantLab only reads accounts and executed order fills; trade execution is
strictly disabled.
Docs: https://docs.cdp.coinbase.com/advanced-trade/reference/
"""
from __future__ import annotations

import hashlib
import hmac
import time
from datetime import datetime, timezone
from typing import Any

import requests

from services.brokers.base import (
    AuthExpired,
    BrokerAdapter,
    BrokerError,
    CanonicalTrade,
    Pacer,
)

_BASE = "https://api.coinbase.com"
_TIMEOUT = 20


class CoinbaseAdapter(BrokerAdapter):
    broker_id = "coinbase"
    name = "Coinbase"
    method = "keys"
    note = "Coinbase Advanced Trade API. Connect using read-only API Key & Secret."

    def _auth_headers(self, key: str, secret: str, method: str, path: str, body: str = "") -> dict[str, str]:
        timestamp = str(int(time.time()))
        message = f"{timestamp}{method.upper()}{path}{body}"
        signature = hmac.new(
            secret.encode("utf-8"),
            message.encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()
        return {
            "CB-ACCESS-KEY": key,
            "CB-ACCESS-SIGN": signature,
            "CB-ACCESS-TIMESTAMP": timestamp,
            "Content-Type": "application/json",
            "Accept": "application/json",
        }

    def _extract_keys(self, creds: dict) -> tuple[str, str]:
        key = str(creds.get("api_key") or creds.get("key") or "").strip()
        secret = str(creds.get("api_secret") or creds.get("secret") or "").strip()
        if not key or not secret:
            raise BrokerError("Both API Key and API Secret are required", "invalid_creds")
        return key, secret

    def validate_credentials(self, creds: dict) -> dict:
        key, secret = self._extract_keys(creds)
        path = "/api/v3/brokerage/accounts"
        headers = self._auth_headers(key, secret, "GET", path)
        try:
            resp = requests.get(f"{_BASE}{path}", headers=headers, params={"limit": 5}, timeout=_TIMEOUT)
        except requests.RequestException as exc:
            raise BrokerError(f"Coinbase unreachable: {exc}") from exc

        if resp.status_code in (401, 403):
            raise AuthExpired("Coinbase API key or secret rejected")
        if resp.status_code >= 400:
            raise BrokerError(f"Coinbase HTTP {resp.status_code}: {resp.text[:200]}")

        label = f"Coinbase ••{key[-4:]}" if len(key) >= 4 else "Coinbase Account"
        return {"label": label, "external_account_id": f"cb_{key[:8]}"}

    def fetch_trades(self, creds: dict, since: str | None) -> list[CanonicalTrade]:
        key, secret = self._extract_keys(creds)
        pacer = Pacer(0.2)  # 5 requests/sec pacing
        path = "/api/v3/brokerage/orders/historical/fills"
        trades: list[CanonicalTrade] = []
        cursor: str | None = None

        params: dict[str, Any] = {"limit": 100}
        if since:
            try:
                dt = datetime.fromisoformat(since).replace(tzinfo=timezone.utc)
                params["start_sequence_timestamp"] = dt.isoformat()
            except Exception:
                pass

        for _ in range(50):  # Cap pagination at 5,000 fills
            if cursor:
                params["cursor"] = cursor
            pacer.wait()

            # Sign path without query string per Coinbase specification
            headers = self._auth_headers(key, secret, "GET", path)
            try:
                resp = requests.get(f"{_BASE}{path}", headers=headers, params=params, timeout=_TIMEOUT)
            except requests.RequestException as exc:
                raise BrokerError(f"Coinbase unreachable: {exc}") from exc

            if resp.status_code in (401, 403):
                raise AuthExpired("Coinbase API authorization expired")
            if resp.status_code == 429:
                raise BrokerError("Rate limited by Coinbase - please retry in 1 minute", "rate_limited")
            if resp.status_code >= 400:
                raise BrokerError(f"Coinbase HTTP {resp.status_code}: {resp.text[:200]}")

            data = resp.json() or {}
            fills = data.get("fills") or []
            if not fills:
                break

            for f in fills:
                trade_id = str(f.get("trade_id") or f.get("entry_id") or f.get("order_id") or "")
                product_id = str(f.get("product_id") or "").strip().upper()
                side = str(f.get("side") or "").upper()
                try:
                    size = float(f.get("size") or 0)
                    price = float(f.get("price") or 0)
                    commission = float(f.get("commission") or f.get("total_fees") or 0)
                except (ValueError, TypeError):
                    continue

                if not trade_id or not product_id or size <= 0 or price <= 0:
                    continue

                raw_ts = str(f.get("trade_time") or f.get("sequence_timestamp") or "")
                iso_ts = raw_ts[:10] if len(raw_ts) >= 10 else datetime.now(timezone.utc).date().isoformat()

                # Infer currency: products like BTC-USD have quote currency USD
                currency = "USD"
                if "-" in product_id:
                    base_curr, quote_curr = product_id.split("-", 1)
                    currency = quote_curr
                    ticker = product_id
                else:
                    ticker = product_id

                trades.append(
                    CanonicalTrade(
                        external_id=trade_id,
                        ticker=ticker,
                        action="BUY" if side in ("BUY", "BID") else "SELL",
                        quantity=size,
                        price=price,
                        commission=commission,
                        currency=currency,
                        timestamp=iso_ts,
                    )
                )

            cursor = data.get("cursor")
            if not cursor or not data.get("has_next", False):
                break

        # Return oldest first per CanonicalTrade specification
        trades.reverse()
        return trades
