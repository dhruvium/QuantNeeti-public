"""Interactive Brokers Flex Web Service — user-pasted token + query id.

Read-only by construction: a Flex token can only download the report the
user configured. Docs: https://www.interactivebrokers.com/campus/ibkr-api-page/flex-query/
"""
from __future__ import annotations

import time

import requests
from defusedxml import ElementTree as DET

from services.brokers.base import BrokerAdapter, AuthExpired, BrokerError, CanonicalTrade

_BASE = "https://ndcdyn.interactivebrokers.com/UpgradeAndFollow/action"
_POLL_SECONDS = 3
_POLL_MAX = 40  # flex statements are generated async; ~2 min worst case


def _xml(text: str):
    return DET.fromstring(text)


def _request_reference(token: str, query_id: str) -> str:
    resp = requests.get(f"{_BASE}/sendRequest",
                        params={"t": token, "q": query_id, "v": "3"}, timeout=30)
    if resp.status_code in (401, 403):
        raise AuthExpired("IBKR rejected the Flex token")
    root = _xml(resp.text)
    code = (root.findtext("code") or "").strip()
    if code and code != "0":
        raise AuthExpired(f"IBKR rejected the Flex token/query (code {code})")
    ref = (root.findtext("ReferenceCode") or "").strip()
    if not ref:
        raise BrokerError("IBKR returned no reference code")
    return ref


def _fetch_statement_xml(token: str, query_id: str, reference: str) -> str:
    for _ in range(_POLL_MAX):
        resp = requests.get(f"{_BASE}/getStatement",
                            params={"t": token, "q": query_id, "r": reference, "v": "3"},
                            timeout=30)
        text = resp.text
        root = _xml(text)
        if root.tag == "FlexStatementResponse" or root.find("FlexStatement") is not None:
            return text
        code = (root.findtext("code") or "").strip()
        if code and code != "1620":  # 1620 = statement still generating
            raise BrokerError(f"IBKR statement error (code {code})")
        time.sleep(_POLL_SECONDS)
    raise BrokerError("IBKR statement did not finish generating in time")


def parse_flex_trades(xml_text: str) -> list[CanonicalTrade]:
    """Parse TradeConfirm / Trade entries out of a Flex statement."""
    trades: list[CanonicalTrade] = []
    for node in _xml(xml_text).iter():
        if node.tag not in ("TradeConfirm", "Trade"):
            continue

        def get(tag: str, _n=node) -> str:
            # most fields are child elements; ids are sometimes attributes
            return (_n.findtext(tag) or _n.get(tag) or "").strip()

        quantity = float(get("quantity") or 0)
        timestamp = get("tradeDate") or get("dateTime").split(";")[0]
        trades.append(CanonicalTrade(
            external_id=get("tradeId") or get("transactionId") or get("executionId"),
            ticker=get("symbol"),
            action=get("buySell") or ("SELL" if quantity < 0 else "BUY"),
            quantity=abs(quantity),
            price=float(get("tradePrice") or 0),
            commission=abs(float(get("ibCommission") or 0)),
            currency=get("currency"),
            timestamp=timestamp,
        ))
    return trades


class IbkrFlexAdapter(BrokerAdapter):
    broker_id = "ibkr"
    name = "Interactive Brokers"
    method = "keys"
    note = "Flex Query is read-only by design. Full official history, no gateway."

    def validate_credentials(self, creds: dict) -> dict:
        ref = _request_reference(creds["token"], creds["query_id"])
        _fetch_statement_xml(creds["token"], creds["query_id"], ref)  # proves the query parses
        return {"label": "Flex Query connection", "external_account_id": creds["query_id"]}

    def fetch_trades(self, creds: dict, since: str | None) -> list[CanonicalTrade]:
        ref = _request_reference(creds["token"], creds["query_id"])
        trades = parse_flex_trades(_fetch_statement_xml(creds["token"], creds["query_id"], ref))
        trades.sort(key=lambda t: t.timestamp)
        if since:
            trades = [t for t in trades if t.timestamp[:10] > since[:10]]
        return trades
