"""Broker adapter contracts + shared HTTP helpers.

Every adapter is READ-ONLY by design: account data is fetched exclusively
through :func:`api_get`. ``http_post`` exists only for broker *auth* endpoints
(token exchanges) and is never used against account/trading resources.
"""
from __future__ import annotations

import time
from dataclasses import dataclass

import requests

_TIMEOUT = 20  # seconds per broker call


class BrokerError(Exception):
    """Base error; ``code`` maps to a connection status / HTTP response."""

    def __init__(self, message: str, code: str = "error"):
        super().__init__(message)
        self.code = code


class NotConfigured(BrokerError):
    def __init__(self, broker: str):
        super().__init__(f"{broker} is not available yet", "not_configured")


class AuthExpired(BrokerError):
    def __init__(self, message: str = "Authorization expired - reconnect required"):
        super().__init__(message, "needs_reauth")


@dataclass
class CanonicalTrade:
    external_id: str  # broker-native execution/transaction id (dedupe key)
    ticker: str
    action: str       # BUY | SELL
    quantity: float
    price: float
    commission: float
    currency: str     # reported fill currency, '' when unknown
    timestamp: str    # ISO date 'YYYY-MM-DD' (time kept in external_id dedupe)


class Pacer:
    """Enforce a broker's minimum interval between calls (429 insurance)."""

    def __init__(self, min_interval: float):
        self.min_interval = min_interval
        self._last = 0.0

    def wait(self) -> None:
        delta = time.monotonic() - self._last
        if delta < self.min_interval:
            time.sleep(self.min_interval - delta)
        self._last = time.monotonic()


def api_get(url: str, *, headers: dict | None = None, params: dict | None = None,
            pacer: Pacer | None = None) -> dict | list:
    """GET a broker account-data endpoint and return parsed JSON."""
    if pacer:
        pacer.wait()
    return _request("GET", url, headers=headers, params=params)


def http_post(url: str, *, headers: dict | None = None, data: dict | None = None,
              params: dict | None = None, auth=None) -> dict | list:
    """POST a broker *auth* endpoint (token exchange) and return parsed JSON."""
    return _request("POST", url, headers=headers, data=data, params=params, auth=auth)


def http_post_text(url: str, *, headers: dict | None = None, data: dict | None = None) -> str:
    """POST returning raw text (OAuth 1.0a form-encoded responses)."""
    resp = requests.post(url, headers=headers, data=data, timeout=_TIMEOUT)
    if resp.status_code in (401, 403):
        raise AuthExpired(f"Auth rejected (HTTP {resp.status_code})")
    if resp.status_code == 429:
        raise BrokerError("Rate limited by broker - try again in a minute", "rate_limited")
    if resp.status_code >= 400:
        raise BrokerError(f"HTTP {resp.status_code}: {resp.text[:200]}")
    return resp.text


def _request(method: str, url: str, *, headers=None, params=None, data=None, auth=None) -> dict | list:
    try:
        resp = requests.request(method, url, headers=headers, params=params,
                                data=data, auth=auth, timeout=_TIMEOUT)
    except requests.RequestException as exc:
        raise BrokerError(f"Broker unreachable: {exc}") from exc
    if resp.status_code in (401, 403):
        raise AuthExpired(f"Authorization rejected (HTTP {resp.status_code})")
    if resp.status_code == 429:
        raise BrokerError("Rate limited by broker - try again in a minute", "rate_limited")
    if resp.status_code >= 400:
        raise BrokerError(f"HTTP {resp.status_code}: {resp.text[:200]}")
    try:
        return resp.json()
    except ValueError as exc:
        raise BrokerError("Broker returned non-JSON response") from exc


def first(d: dict, *keys, default=None):
    """First present, non-null value among ``keys`` (brokers rename fields)."""
    for k in keys:
        v = d.get(k)
        if v is not None:
            return v
    return default


class BrokerAdapter:
    """Subclasses implement the pieces their broker's auth model requires."""

    broker_id = ""
    name = ""
    method = "oauth"  # 'oauth' (redirect+consent) | 'keys' (user pastes token)
    note = ""

    #: OAuth redirect target on our side
    callback_path = "/api/portfolio/brokers/{}/callback"

    def configured(self) -> bool:
        return True

    # -- OAuth flow (method == 'oauth') -------------------------------------
    def authorize_url(self, state: str) -> str:
        raise BrokerError(f"{self.name} does not support OAuth redirect")

    def exchange_code(self, code: str) -> dict:
        """Authorization code -> credentials dict (stored encrypted)."""
        raise BrokerError(f"{self.name} does not support OAuth redirect")

    def verifier_flow(self) -> bool:
        """True when the broker shows a verifier code instead of redirecting."""
        return False

    # -- shared --------------------------------------------------------------
    def validate_credentials(self, creds: dict) -> dict:
        """Cheap read proving the credentials work. Returns account metadata
        ({'label': ..., 'external_account_id': ...})."""
        raise NotImplementedError

    def refresh(self, creds: dict) -> dict:
        """Return credentials, refreshing short-lived tokens if supported."""
        return creds

    def fetch_trades(self, creds: dict, since: str | None) -> list[CanonicalTrade]:
        """Executed trades newer than ``since`` (ISO date), oldest first."""
        raise NotImplementedError
