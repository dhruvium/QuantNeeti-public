"""Binance Spot API — read-only API Key and Secret.

Users generate a read-only API key on Binance (Enable Reading permissions only).
QuantLab only reads accounts and executed order fills; trade execution and
withdrawals are strictly disabled.
Docs: https://developers.binance.com/docs/binance-spot-api-docs
"""
from __future__ import annotations

import hashlib
import hmac
import time
import urllib.parse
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

_BASE = "https://api.binance.com"
_TIMEOUT = 20

# Standard high-liquidity spot pairs monitored by default
_DEFAULT_MAJORS = [
    "BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT", "XRPUSDT",
    "DOGEUSDT", "ADAUSDT", "AVAXUSDT", "LINKUSDT", "DOTUSDT",
    "NEARUSDT", "BTCUSDC", "ETHUSDC", "SOLUSDC",
]

_STABLECOIN_ASSETS = {"USDT", "USDC", "USD", "BUSD", "FDUSD", "TUSD", "EUR", "DAI"}


class BinanceAdapter(BrokerAdapter):
    broker_id = "binance"
    name = "Binance"
    method = "keys"
    note = "Binance Spot API. Connect using read-only API Key & Secret."

    def _extract_keys(self, creds: dict) -> tuple[str, str, str]:
        key = str(creds.get("api_key") or creds.get("key") or "").strip()
        secret = str(creds.get("api_secret") or creds.get("secret") or "").strip()
        custom_symbols = str(creds.get("symbols") or creds.get("custom_symbols") or "").strip()
        if not key or not secret:
            raise BrokerError("Both API Key and API Secret are required", "invalid_creds")
        return key, secret, custom_symbols

    def _headers(self, key: str) -> dict[str, str]:
        return {
            "X-MBX-APIKEY": key,
            "Content-Type": "application/json",
            "Accept": "application/json",
        }

    def _sign_params(self, params: dict[str, Any], secret: str) -> dict[str, Any]:
        signed = dict(params)
        signed["timestamp"] = int(time.time() * 1000)
        signed["recvWindow"] = 60000
        query_string = urllib.parse.urlencode(signed)
        signature = hmac.new(
            secret.encode("utf-8"),
            query_string.encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()
        signed["signature"] = signature
        return signed

    def _request(self, method: str, path: str, key: str, secret: str,
                 params: dict[str, Any] | None = None) -> Any:
        signed_params = self._sign_params(params or {}, secret)
        headers = self._headers(key)
        url = f"{_BASE}{path}"
        try:
            resp = requests.request(method, url, headers=headers, params=signed_params, timeout=_TIMEOUT)
        except requests.RequestException as exc:
            raise BrokerError(f"Binance unreachable: {exc}") from exc

        if resp.status_code in (401, 403):
            raise AuthExpired("Binance API key or secret rejected")
        if resp.status_code in (418, 429):
            raise BrokerError("Rate limited by Binance - please retry in 1 minute", "rate_limited")
        if resp.status_code == 451:
            raise BrokerError("Binance is unavailable from this location (HTTP 451)", "geo_blocked")
        if resp.status_code >= 400:
            err_json = {}
            try:
                err_json = resp.json() or {}
            except Exception:
                pass
            code = err_json.get("code")
            msg = err_json.get("msg") or resp.text[:200]
            if code in (-2014, -2015):
                raise AuthExpired("Binance API authorization rejected")
            if code == -1121:
                # Invalid symbol - caller can catch
                raise BrokerError(f"Invalid symbol: {msg}", "invalid_symbol")
            raise BrokerError(f"Binance HTTP {resp.status_code}: {msg}")

        try:
            return resp.json()
        except ValueError as exc:
            raise BrokerError("Binance returned non-JSON response") from exc

    def validate_credentials(self, creds: dict) -> dict:
        key, secret, _ = self._extract_keys(creds)
        data = self._request("GET", "/api/v3/account", key, secret)
        uid = str(data.get("uid") or key[:8])
        label = f"Binance ••{key[-4:]}" if len(key) >= 4 else "Binance Account"
        return {"label": label, "external_account_id": f"binance_{uid}"}

    def _discover_symbols(self, key: str, secret: str, custom_symbols_str: str) -> list[str]:
        candidate_symbols: set[str] = set(_DEFAULT_MAJORS)

        # 1. Inspect account balances for active holdings
        try:
            account_data = self._request("GET", "/api/v3/account", key, secret)
            balances = account_data.get("balances") or []
            for b in balances:
                asset = str(b.get("asset") or "").strip().upper()
                free = float(b.get("free") or 0)
                locked = float(b.get("locked") or 0)
                if (free + locked) > 0 and asset not in _STABLECOIN_ASSETS:
                    candidate_symbols.add(f"{asset}USDT")
                    candidate_symbols.add(f"{asset}USDC")
        except Exception:
            pass  # Fall back gracefully to standard majors

        # 2. Add user-provided custom symbols if any
        if custom_symbols_str:
            for s in custom_symbols_str.replace(";", ",").split(","):
                clean_s = s.strip().upper()
                if clean_s:
                    candidate_symbols.add(clean_s)

        return sorted(candidate_symbols)

    def fetch_trades(self, creds: dict, since: str | None) -> list[CanonicalTrade]:
        key, secret, custom_symbols = self._extract_keys(creds)
        pacer = Pacer(0.08)  # ~12 requests/second pacing (well within 6,000 weight/min)
        symbols = self._discover_symbols(key, secret, custom_symbols)
        all_trades: list[CanonicalTrade] = []

        start_time_ms: int | None = None
        if since:
            try:
                dt = datetime.fromisoformat(since).replace(tzinfo=timezone.utc)
                start_time_ms = int(dt.timestamp() * 1000)
            except Exception:
                pass

        for sym in symbols:
            pacer.wait()
            from_id: int | None = None

            for _ in range(5):  # Max 5 pages (up to 5,000 trades per symbol)
                params: dict[str, Any] = {"symbol": sym, "limit": 1000}
                if start_time_ms is not None:
                    params["startTime"] = start_time_ms
                if from_id is not None:
                    params["fromId"] = from_id

                try:
                    data = self._request("GET", "/api/v3/myTrades", key, secret, params=params)
                except BrokerError as err:
                    if err.code == "invalid_symbol":
                        break  # pair does not exist on spot, skip to next symbol
                    raise

                if not data or not isinstance(data, list):
                    break

                for t in data:
                    trade_id = str(t.get("id") or "")
                    if not trade_id:
                        continue
                    try:
                        qty = float(t.get("qty") or 0)
                        price = float(t.get("price") or 0)
                        commission = float(t.get("commission") or 0)
                        time_ms = int(t.get("time") or 0)
                    except (ValueError, TypeError):
                        continue

                    if qty <= 0 or price <= 0:
                        continue

                    is_buyer = bool(t.get("isBuyer"))
                    action = "BUY" if is_buyer else "SELL"
                    iso_date = (
                        datetime.fromtimestamp(time_ms / 1000, tz=timezone.utc).date().isoformat()
                        if time_ms > 0
                        else datetime.now(timezone.utc).date().isoformat()
                    )

                    all_trades.append(
                        CanonicalTrade(
                            external_id=f"binance_{trade_id}",
                            ticker=sym,
                            action=action,
                            quantity=qty,
                            price=price,
                            commission=commission,
                            currency="USD",  # USDT/USDC treated as 1:1 USD cash
                            timestamp=iso_date,
                        )
                    )

                if len(data) < 1000:
                    break
                from_id = int(data[-1]["id"]) + 1

        # Sort trades chronologically (oldest first)
        all_trades.sort(key=lambda x: (x.timestamp, x.external_id))
        return all_trades
