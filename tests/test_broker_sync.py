"""Broker sync: normalizers, adapters, idempotent upserts, API endpoints.

Pinned behaviors:
- to_ledger_rows enforces the USD-only ledger invariant (same rule the CSV
  import applies) and canonicalizes side/qty/commission.
- parse_flex_trades reads TradeConfirm/Trade entries from IBKR Flex XML.
- run_sync_for_connection is idempotent: re-running a sync (overlapping
  windows) never duplicates ledger rows (partial unique index on
  (user_id, source, external_id)).
- API endpoints enforce login + connection ownership.
"""
from __future__ import annotations

import os
import sys
import time

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)
os.chdir(ROOT)

import pytest

import app as flask_app  # noqa: E402  (creates schema via factory)
import core.utils as _cu  # noqa: E402
from api.portfolio import init_portfolio_tables  # noqa: E402
from services import broker_sync_service as bss  # noqa: E402
from services.brokers.base import AuthExpired, BrokerError, CanonicalTrade  # noqa: E402
from services.brokers.ibkr_flex import parse_flex_trades  # noqa: E402
from services.brokers.normalize import to_iso_date, to_ledger_rows  # noqa: E402
from services.brokers.trading212 import _clean_ticker  # noqa: E402

client = flask_app.app.test_client()

USER_ID = 1


@pytest.fixture(autouse=True)
def _reset_job_reap_throttle():
    """Job polling warms the module-level 30s reap throttle in api.portfolio;
    reset it so later test files (test_job_store) aren't throttled out."""
    import api.portfolio as _pf

    yield
    _pf._last_reap_ts = 0.0
    _pf._last_purge_ts = 0.0


def _login(user_id: int = USER_ID):
    with client.session_transaction() as sess:
        sess["user_id"] = user_id


@pytest.fixture()
def _usd_only(monkeypatch):
    """Freeze currency inference: suffix-free tickers are USD, .L is GBP."""
    monkeypatch.setattr(
        "services.brokers.normalize._infer_currency",
        lambda t: ("GBP", "suffix") if t.upper().endswith(".L") else (None, ""),
    )


def _trade(**kw) -> CanonicalTrade:
    defaults = dict(external_id="x1", ticker="AAPL", action="BUY", quantity=10,
                    price=100.0, commission=1.0, currency="", timestamp="2026-09-01T10:00:00Z")
    defaults.update(kw)
    return CanonicalTrade(**defaults)


# normalize

def test_normalize_happy_path(_usd_only):
    rows, skip = to_ledger_rows([_trade(commission=-0.5)], "sync:t212")
    assert skip == {"non_usd": 0, "invalid": 0, "non_usd_tickers": []}
    assert rows == [{
        "ticker": "AAPL", "action": "BUY", "quantity": 10.0, "price": 100.0,
        "commission": 0.5, "timestamp": "2026-09-01", "currency": "USD",
        "source": "sync:t212", "external_id": "x1",
    }]


def test_normalize_filters_non_usd_and_invalid(_usd_only):
    trades = [
        _trade(external_id="1", ticker="VUSA.L"),                    # GBP listing
        _trade(external_id="2", ticker="MSFT", currency="EUR"),      # EUR fill
        _trade(external_id="3", action="", ticker="SPY"),            # no side
        _trade(external_id="4", ticker="SPY", quantity=0),           # zero qty
        _trade(external_id="5", ticker="SPY", action="s"),           # s -> SELL
    ]
    rows, skip = to_ledger_rows(trades, "sync:schwab")
    assert len(rows) == 1 and rows[0]["action"] == "SELL"
    assert skip["non_usd"] == 2 and skip["non_usd_tickers"] == ["MSFT", "VUSA.L"]
    assert skip["invalid"] == 2


def test_normalize_side_aliases_and_ibkr_dates(_usd_only):
    rows, _ = to_ledger_rows([
        _trade(external_id="a", action="BOT"),
        _trade(external_id="b", timestamp="20260831"),
    ], "sync:ibkr")
    assert [r["action"] for r in rows] == ["BUY", "BUY"]
    assert rows[1]["timestamp"] == "2026-08-31"
    assert to_iso_date("2026-09-01T14:33:00+02:00") == "2026-09-01"


def test_t212_ticker_composites(_usd_only):
    assert _clean_ticker("AAPL_US") == "AAPL"
    assert _clean_ticker("VUSA_GB") == "VUSA.G"
    assert _clean_ticker("MSFT") == "MSFT"


# IBKR Flex XML

FLEX_XML = """<FlexQueryResponse queryName="QuantLab" type="AF">
<FlexStatements count="1">
<FlexStatement accountId="U1234567" fromDate="20260101" toDate="20260901">
<TradeConfirm transactionId="tc1"><symbol>AAPL</symbol><buySell>BUY</buySell>
<quantity>10</quantity><tradePrice>185.50</tradePrice><ibCommission>-1.00</ibCommission>
<currency>USD</currency><tradeDate>20260815</tradeDate><tradeTime>14:30:00</tradeTime></TradeConfirm>
<TradeConfirm transactionId="tc2"><symbol>SPY</symbol><buySell>SELL</buySell>
<quantity>5</quantity><tradePrice>590.00</tradePrice><ibCommission>-0.35</ibCommission>
<currency>USD</currency><tradeDate>20260820</tradeDate></TradeConfirm>
<Trade><symbol>MSFT</symbol><quantity>-2</quantity><tradePrice>410</tradePrice>
<ibCommission>0</ibCommission><tradeDate>20260901</tradeDate></Trade>
</FlexStatement>
</FlexStatements>
</FlexQueryResponse>"""


def test_parse_flex_trades():
    trades = parse_flex_trades(FLEX_XML)
    assert [(t.external_id, t.ticker, t.action, t.quantity) for t in trades] == [
        ("tc1", "AAPL", "BUY", 10.0),
        ("tc2", "SPY", "SELL", 5.0),
        ("", "MSFT", "SELL", 2.0),  # Trade tag, negative qty -> SELL
    ]
    assert trades[0].price == 185.5 and trades[0].commission == 1.0
    assert trades[0].timestamp == "20260815"


# sync pipeline (idempotency, vault, auth-expiry)

class FakeAdapter:
    """Serves a fixed trade list; counts fetch calls. ``respect_since=False``
    simulates a backfill re-pull that ignores the incremental window."""
    broker_id, name, method = "fake", "Fake Broker", "keys"

    def __init__(self, trades, respect_since=True):
        self.trades = trades
        self.respect_since = respect_since
        self.calls = 0

    def configured(self):
        return True

    def refresh(self, creds):
        return creds

    def validate_credentials(self, creds):
        return {"label": "Fake ••1234", "external_account_id": "1234"}

    def fetch_trades(self, creds, since):
        self.calls += 1
        if not self.respect_since or not since:
            return list(self.trades)
        return [t for t in self.trades if t.timestamp[:10] > since[:10]]


@pytest.fixture()
def sync_db(monkeypatch, tmp_path):
    monkeypatch.setattr(_cu, "DATABASE_PATH", str(tmp_path / "broker_sync.sqlite3"))
    monkeypatch.setenv("BROKER_ENC_KEY", "test-encryption-key")
    from quantlab.database.schema import init_db

    init_db()  # users/profiles/subscriptions back current_user() on API routes
    conn = _cu.db_connection()
    init_portfolio_tables(conn)
    conn.executescript(
        """
        INSERT OR IGNORE INTO users (id, email, password_hash, role, status, created_at)
        VALUES (1, 'broker@test.local', 'x', 'user', 'active', '2026-01-01');
        INSERT OR IGNORE INTO user_profiles (user_id, full_name, username)
        VALUES (1, 'Broker Test', 'brokertest');
        INSERT OR IGNORE INTO subscriptions (user_id, plan, created_at, updated_at)
        VALUES (1, 'pro', '2026-01-01', '2026-01-01');
        -- second real user for ownership checks
        INSERT OR IGNORE INTO users (id, email, password_hash, role, status, created_at)
        VALUES (8, 'other@test.local', 'x', 'user', 'active', '2026-01-01');
        INSERT OR IGNORE INTO user_profiles (user_id, full_name, username)
        VALUES (8, 'Other User', 'otheruser');
        """
    )
    conn.commit()
    conn.close()
    yield
    _cu.db_connection().close()


def _make_connection(adapter_trades):
    conn = _cu.db_connection()
    try:
        cid = bss.save_connection(conn, USER_ID, "t212",
                                  {"key": "k"}, "Invest ••7742", "7742", None)
        return cid
    finally:
        conn.close()


def test_sync_is_idempotent(sync_db, _usd_only):
    trades = [
        _trade(external_id="e1", ticker="AAPL", timestamp="2026-09-01"),
        _trade(external_id="e2", ticker="SPY", timestamp="2026-09-02"),
    ]
    cid = _make_connection(trades)
    fake = FakeAdapter(trades)

    r1 = bss.run_sync_for_connection(USER_ID, cid, adapter=fake)
    assert (r1["imported"], r1["duplicates"]) == (2, 0)

    # backfill-style re-pull (since ignored): every fill re-fetched, all deduped
    r2 = bss.run_sync_for_connection(USER_ID, cid, adapter=FakeAdapter(trades, respect_since=False))
    assert (r2["imported"], r2["duplicates"]) == (0, 2)

    conn = _cu.db_connection()
    try:
        n = conn.execute(
            "SELECT COUNT(*) FROM portfolio_transactions WHERE user_id = ? AND source = 'sync:t212'",
            (USER_ID,),
        ).fetchone()[0]
    finally:
        conn.close()
    assert n == 2


def test_sync_flips_needs_reauth_on_auth_expiry(sync_db, _usd_only):
    cid = _make_connection([])

    class Expired(FakeAdapter):
        def fetch_trades(self, creds, since):
            raise AuthExpired("token dead")

    with pytest.raises(AuthExpired):
        bss.run_sync_for_connection(USER_ID, cid, adapter=Expired([]))
    conn = _cu.db_connection()
    try:
        status = conn.execute(
            "SELECT status FROM broker_connections WHERE id = ?", (cid,)
        ).fetchone()["status"]
    finally:
        conn.close()
    assert status == "needs_reauth"


def test_credential_roundtrip_and_ownership(sync_db):
    conn = _cu.db_connection()
    try:
        cid = bss.save_connection(conn, USER_ID, "t212", {"key": "abc", "secret": "xyz"},
                                  "Invest", "1", None)
        blob = conn.execute(
            "SELECT credentials_enc FROM broker_connections WHERE id = ?", (cid,)
        ).fetchone()["credentials_enc"]
        assert "abc" not in blob  # encrypted at rest, not plaintext
        assert bss.decrypt_credentials(blob) == {"key": "abc", "secret": "xyz"}

        # other users may not touch the connection
        with pytest.raises(BrokerError):
            bss.load_connection(conn, USER_ID + 7, cid)
    finally:
        conn.close()


def test_incremental_window_advances(sync_db, _usd_only):
    trades = [_trade(external_id="e1", timestamp="2026-09-01")]
    cid = _make_connection(trades)
    bss.run_sync_for_connection(USER_ID, cid, adapter=FakeAdapter(trades))

    conn = _cu.db_connection()
    try:
        row = conn.execute("SELECT last_sync_at FROM broker_connections WHERE id = ?", (cid,)).fetchone()
        assert row["last_sync_at"] != ""
    finally:
        conn.close()


# API endpoints

def test_brokers_endpoints_local_mode():
    assert client.get("/api/portfolio/brokers").status_code == 200


def test_brokers_catalog_and_connections(sync_db):
    _login()
    res = client.get("/api/portfolio/brokers")
    assert res.status_code == 200
    data = res.get_json()
    ids = [b["id"] for b in data["brokers"]]
    assert set(ids) == {"t212", "ibkr", "traderepublic", "coinbase", "binance"}
    available = {b["id"]: b["available"] for b in data["brokers"]}
    assert available["t212"] is True and available["ibkr"] is True
    assert available["traderepublic"] is True and available["coinbase"] is True
    assert available["binance"] is True
    assert data["connections"] == []


def test_connect_coinbase_requires_keys(sync_db):
    _login()
    res = client.post("/api/portfolio/brokers/coinbase/connect/keys", json={})
    assert res.status_code == 400
    assert "Missing" in res.get_json()["error"]


def test_connect_binance_requires_keys(sync_db):
    _login()
    res = client.post("/api/portfolio/brokers/binance/connect/keys", json={})
    assert res.status_code == 400
    assert "Missing" in res.get_json()["error"]


def test_connect_traderepublic_validation_and_flow(sync_db):
    _login()
    res = client.post("/api/portfolio/brokers/traderepublic/connect/start", json={})
    assert res.status_code == 400
    assert "required" in res.get_json()["error"].lower()

    # Invalid phone/pin
    res = client.post("/api/portfolio/brokers/traderepublic/connect/start",
                      json={"phone": "123", "pin": "99"})
    assert res.status_code == 400


def test_sync_endpoint_ownership_job_and_reauth(sync_db, _usd_only, monkeypatch):
    _login()
    cid = _make_connection([_trade(external_id="e1")])
    # deterministic failure without network: the t212 adapter rejects the fake key
    from services.brokers.trading212 import Trading212Adapter

    def _reject(self, creds, since):
        raise AuthExpired("key rejected")

    monkeypatch.setattr(Trading212Adapter, "fetch_trades", _reject)

    # foreign user cannot sync someone else's connection
    _login(8)
    assert client.post(f"/api/portfolio/brokers/connection/{cid}/sync").status_code == 404

    _login()
    res = client.post(f"/api/portfolio/brokers/connection/{cid}/sync")
    assert res.status_code == 202
    job_id = res.get_json()["job_id"]
    for _ in range(50):
        job = client.get(f"/api/portfolio/job/{job_id}").get_json()
        if job["status"] in ("completed", "failed", "orphaned"):
            break
        time.sleep(0.1)
    assert job["status"] == "failed" and "key rejected" in job["error"].lower()

    conn = _cu.db_connection()
    try:
        status = conn.execute(
            "SELECT status FROM broker_connections WHERE id = ?", (cid,)
        ).fetchone()["status"]
    finally:
        conn.close()
    assert status == "needs_reauth"


def test_disconnect_and_backfill(sync_db):
    _login()
    cid = _make_connection([])
    assert client.post(f"/api/portfolio/brokers/connection/{cid}/disconnect").status_code == 200
    assert client.post(f"/api/portfolio/brokers/connection/{cid}/disconnect").status_code == 404

    cid2 = _make_connection([])
    assert client.post(f"/api/portfolio/brokers/connection/{cid2}/backfill",
                       json={"backfill_days": 730}).status_code == 200
    assert client.post(f"/api/portfolio/brokers/connection/{cid2}/backfill",
                       json={"backfill_days": -1}).status_code == 400


def test_portfolio_page_renders_broker_sync_ui(sync_db):
    _login()
    res = client.get("/lab")
    assert res.status_code == 200
    html = res.get_data(as_text=True)
    assert 'id="pf-broker-card"' in html          # sync card in Ledger tab
    assert 'id="pf-broker-modal"' in html         # connect modal
    assert 'id="pf-bs-t212"' in html and 'id="pf-bs-ibkr"' in html
    assert 'id="pf-bs-traderepublic"' in html and 'id="pf-bs-coinbase"' in html
    assert 'id="pf-bs-binance"' in html
    assert "<th>Source</th>" in html              # ledger provenance column


def test_coinbase_adapter_normalize_trades():
    from services.brokers.coinbase import CoinbaseAdapter

    adapter = CoinbaseAdapter()
    assert adapter.broker_id == "coinbase"
    assert adapter.method == "keys"

    # Missing creds error
    with pytest.raises(BrokerError):
        adapter.validate_credentials({})


def test_traderepublic_adapter_security_and_validation():
    from services.brokers.traderepublic import TradeRepublicAdapter

    adapter = TradeRepublicAdapter()
    assert adapter.broker_id == "traderepublic"
    assert adapter.method == "keys"

    # Missing creds error
    with pytest.raises(BrokerError):
        adapter.start_challenge("", "")

    with pytest.raises(BrokerError):
        adapter.start_challenge("+491512345678", "12")  # invalid PIN length


def test_binance_adapter_validation():
    from services.brokers.binance import BinanceAdapter

    adapter = BinanceAdapter()
    assert adapter.broker_id == "binance"
    assert adapter.method == "keys"

    # Missing creds error
    with pytest.raises(BrokerError):
        adapter.validate_credentials({})
    with pytest.raises(BrokerError):
        adapter.validate_credentials({"api_key": "abc"})
    with pytest.raises(BrokerError):
        adapter.validate_credentials({"api_secret": "xyz"})
