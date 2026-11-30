"""Unit tests for Binance broker adapter.

Tests:
- Adapter registration and catalog metadata
- Credential validation and signature generation
- HTTP error mapping (401/403, 429, 451, -1121, -2014)
- Symbol auto-discovery from account balances + liquid majors + custom symbols
- Trade pagination and CanonicalTrade normalization
- Idempotent ledger synchronization via broker_sync_service
"""
from __future__ import annotations

import hashlib
import hmac
import os
import sys
from unittest.mock import MagicMock, patch

import pytest
import requests

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)
os.chdir(ROOT)

import core.utils as _cu  # noqa: E402
from api.portfolio import init_portfolio_tables  # noqa: E402
from services import broker_sync_service as bss  # noqa: E402
from services.brokers import broker_catalog, get_adapter  # noqa: E402
from services.brokers.base import AuthExpired, BrokerError, CanonicalTrade  # noqa: E402
from services.brokers.binance import BinanceAdapter  # noqa: E402


@pytest.fixture()
def adapter():
    return BinanceAdapter()


@pytest.fixture()
def sync_db(monkeypatch, tmp_path):
    monkeypatch.setattr(_cu, "DATABASE_PATH", str(tmp_path / "binance_sync.sqlite3"))
    monkeypatch.setenv("BROKER_ENC_KEY", "test-encryption-key")
    from quantlab.database.schema import init_db

    init_db()
    conn = _cu.db_connection()
    init_portfolio_tables(conn)
    conn.executescript(
        """
        INSERT OR IGNORE INTO users (id, email, password_hash, role, status, created_at)
        VALUES (99, 'binance@test.local', 'x', 'user', 'active', '2026-01-01');
        """
    )
    conn.commit()
    conn.close()
    yield
    _cu.db_connection().close()


# Metadata & Registration

def test_binance_catalog_registration(adapter):
    assert adapter.broker_id == "binance"
    assert adapter.name == "Binance"
    assert adapter.method == "keys"
    assert adapter.verifier_flow() is False
    assert adapter.configured() is True

    catalog = broker_catalog()
    binance_entries = [b for b in catalog if b["id"] == "binance"]
    assert len(binance_entries) == 1
    assert binance_entries[0]["name"] == "Binance"
    assert binance_entries[0]["available"] is True

    fetched = get_adapter("binance")
    assert isinstance(fetched, BinanceAdapter)


# Credential Validation & Key Extraction

def test_binance_missing_credentials(adapter):
    with pytest.raises(BrokerError) as exc:
        adapter.validate_credentials({})
    assert "Both API Key and API Secret are required" in str(exc.value)

    with pytest.raises(BrokerError):
        adapter.validate_credentials({"api_key": "mykey"})

    with pytest.raises(BrokerError):
        adapter.validate_credentials({"api_secret": "mysecret"})

    with pytest.raises(BrokerError):
        adapter.validate_credentials({"key": "", "secret": ""})


def test_binance_extract_keys_aliases(adapter):
    k, s, syms = adapter._extract_keys({
        "key": "k123",
        "secret": "s456",
        "custom_symbols": "BTCUSDT, ETHUSDT",
    })
    assert k == "k123"
    assert s == "s456"
    assert syms == "BTCUSDT, ETHUSDT"


# Signature Generation

def test_binance_signature_generation(adapter):
    secret = "test_secret_abc123"
    params = {"symbol": "BTCUSDT", "limit": 500}

    signed = adapter._sign_params(params, secret)
    assert signed["symbol"] == "BTCUSDT"
    assert signed["limit"] == 500
    assert "timestamp" in signed
    assert signed["recvWindow"] == 60000
    assert "signature" in signed

    # Verify signature manually
    query_base = f"symbol=BTCUSDT&limit=500&timestamp={signed['timestamp']}&recvWindow=60000"
    expected_sig = hmac.new(
        secret.encode("utf-8"),
        query_base.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    assert signed["signature"] == expected_sig


# HTTP Error Handling

@patch("requests.request")
def test_binance_http_auth_expired_401(mock_req, adapter):
    mock_resp = MagicMock()
    mock_resp.status_code = 401
    mock_req.return_value = mock_resp

    with pytest.raises(AuthExpired) as exc:
        adapter._request("GET", "/api/v3/account", "key", "secret")
    assert "rejected" in str(exc.value).lower()


@patch("requests.request")
def test_binance_http_rate_limited_429(mock_req, adapter):
    mock_resp = MagicMock()
    mock_resp.status_code = 429
    mock_req.return_value = mock_resp

    with pytest.raises(BrokerError) as exc:
        adapter._request("GET", "/api/v3/account", "key", "secret")
    assert exc.value.code == "rate_limited"


@patch("requests.request")
def test_binance_http_geo_blocked_451(mock_req, adapter):
    mock_resp = MagicMock()
    mock_resp.status_code = 451
    mock_req.return_value = mock_resp

    with pytest.raises(BrokerError) as exc:
        adapter._request("GET", "/api/v3/account", "key", "secret")
    assert exc.value.code == "geo_blocked"


@patch("requests.request")
def test_binance_error_codes(mock_req, adapter):
    # Binance code -2014: API-key format invalid / unauthorized
    mock_resp = MagicMock()
    mock_resp.status_code = 400
    mock_resp.json.return_value = {"code": -2014, "msg": "API-key format invalid."}
    mock_req.return_value = mock_resp

    with pytest.raises(AuthExpired):
        adapter._request("GET", "/api/v3/account", "key", "secret")

    # Binance code -1121: Invalid symbol
    mock_resp.json.return_value = {"code": -1121, "msg": "Invalid symbol."}
    with pytest.raises(BrokerError) as exc:
        adapter._request("GET", "/api/v3/myTrades", "key", "secret")
    assert exc.value.code == "invalid_symbol"


@patch("requests.request")
def test_binance_network_unreachable(mock_req, adapter):
    mock_req.side_effect = requests.ConnectionError("Connection refused")
    with pytest.raises(BrokerError) as exc:
        adapter._request("GET", "/api/v3/account", "key", "secret")
    assert "unreachable" in str(exc.value).lower()


# Credential Validation

@patch("requests.request")
def test_binance_validate_credentials_success(mock_req, adapter):
    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.json.return_value = {
        "uid": 98765432,
        "accountType": "SPOT",
        "canTrade": True,
        "balances": [{"asset": "BTC", "free": "0.1", "locked": "0.0"}],
    }
    mock_req.return_value = mock_resp

    meta = adapter.validate_credentials({
        "api_key": "vmPUabcdef1234567890",
        "api_secret": "secret789",
    })
    assert meta["label"] == "Binance ••7890"
    assert meta["external_account_id"] == "binance_98765432"


# Symbol Auto-Discovery

@patch("requests.request")
def test_binance_discover_symbols(mock_req, adapter):
    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.json.return_value = {
        "balances": [
            {"asset": "SOL", "free": "10.0", "locked": "0.0"},
            {"asset": "ETH", "free": "0.0", "locked": "2.5"},
            {"asset": "USDT", "free": "5000.0", "locked": "0.0"},  # Stablecoin ignored
            {"asset": "ZERO", "free": "0.0", "locked": "0.0"},     # Zero balance ignored
        ]
    }
    mock_req.return_value = mock_resp

    symbols = adapter._discover_symbols("key", "secret", "RENDERUSDT, XRPUSDC")
    assert "SOLUSDT" in symbols
    assert "SOLUSDC" in symbols
    assert "ETHUSDT" in symbols
    assert "ETHUSDC" in symbols
    assert "RENDERUSDT" in symbols
    assert "XRPUSDC" in symbols
    assert "BTCUSDT" in symbols  # Default major


# Trade Fetching & CanonicalTrade Normalization

@patch("requests.request")
def test_binance_fetch_trades(mock_req, adapter):
    account_resp = MagicMock()
    account_resp.status_code = 200
    account_resp.json.return_value = {
        "balances": [{"asset": "BTC", "free": "0.5", "locked": "0.0"}]
    }

    trades_resp_btc = MagicMock()
    trades_resp_btc.status_code = 200
    trades_resp_btc.json.return_value = [
        {
            "id": 1001,
            "symbol": "BTCUSDT",
            "price": "58000.50",
            "qty": "0.05",
            "commission": "0.029",
            "commissionAsset": "USDT",
            "time": 1725148800000,  # 2024-09-01
            "isBuyer": True,
        },
        {
            "id": 1002,
            "symbol": "BTCUSDT",
            "price": "62000.00",
            "qty": "0.02",
            "commission": "0.015",
            "commissionAsset": "USDT",
            "time": 1725235200000,  # 2024-09-02
            "isBuyer": False,
        },
    ]

    empty_resp = MagicMock()
    empty_resp.status_code = 200
    empty_resp.json.return_value = []

    def fake_request(method, url, headers=None, params=None, timeout=None):
        if "/api/v3/account" in url:
            return account_resp
        if "/api/v3/myTrades" in url and params and params.get("symbol") == "BTCUSDT":
            return trades_resp_btc
        return empty_resp

    mock_req.side_effect = fake_request

    trades = adapter.fetch_trades(
        {"api_key": "mykey", "api_secret": "mysec"},
        since="2024-09-01T00:00:00Z",
    )

    assert len(trades) == 2
    t1, t2 = trades[0], trades[1]

    assert t1.external_id == "binance_1001"
    assert t1.ticker == "BTCUSDT"
    assert t1.action == "BUY"
    assert t1.quantity == 0.05
    assert t1.price == 58000.50
    assert t1.commission == 0.029
    assert t1.currency == "USD"
    assert t1.timestamp == "2024-09-01"

    assert t2.external_id == "binance_1002"
    assert t2.ticker == "BTCUSDT"
    assert t2.action == "SELL"
    assert t2.quantity == 0.02
    assert t2.price == 62000.00
    assert t2.commission == 0.015
    assert t2.currency == "USD"
    assert t2.timestamp == "2024-09-02"


# Idempotent Ledger Synchronization

def test_binance_idempotent_sync_service(sync_db, monkeypatch):
    """Verify that sync preserves the USD ledger and skips duplicate fills."""
    # Monkeypatch currency inference so crypto symbols are accepted
    monkeypatch.setattr(
        "services.brokers.normalize._infer_currency",
        lambda t: (None, ""),
    )

    class FakeBinanceAdapter(BinanceAdapter):
        def fetch_trades(self, creds: dict, since: str | None) -> list[CanonicalTrade]:
            return [
                CanonicalTrade(
                    external_id="binance_8801",
                    ticker="BTCUSDT",
                    action="BUY",
                    quantity=0.1,
                    price=60000.0,
                    commission=1.0,
                    currency="USD",
                    timestamp="2024-09-01",
                ),
                CanonicalTrade(
                    external_id="binance_8802",
                    ticker="ETHUSDT",
                    action="BUY",
                    quantity=1.0,
                    price=2500.0,
                    commission=0.5,
                    currency="USD",
                    timestamp="2024-09-02",
                ),
            ]

    user_id = 99
    conn = _cu.db_connection()
    try:
        cid = bss.save_connection(
            conn,
            user_id,
            "binance",
            {"api_key": "k", "api_secret": "s"},
            "Binance ••TEST",
            "binance_99",
            None,
        )
    finally:
        conn.close()

    fake_adapter = FakeBinanceAdapter()

    # Pass 1: Initial sync (imports 2 trades)
    res1 = bss.run_sync_for_connection(user_id, cid, adapter=fake_adapter)
    assert res1["imported"] == 2
    assert res1["duplicates"] == 0

    conn = _cu.db_connection()
    try:
        rows = conn.execute(
            "SELECT ticker, action, quantity, price, source, external_id FROM portfolio_transactions WHERE user_id = ? ORDER BY id ASC",
            (user_id,),
        ).fetchall()
        assert len(rows) == 2
        assert rows[0]["source"] == "sync:binance"
        assert rows[0]["external_id"] == "binance_8801"
        assert rows[1]["external_id"] == "binance_8802"
    finally:
        conn.close()

    # Pass 2: Re-syncing same trades must be duplicate-free (idempotent)
    res2 = bss.run_sync_for_connection(user_id, cid, adapter=fake_adapter)
    assert res2["imported"] == 0
    assert res2["duplicates"] == 2

    conn = _cu.db_connection()
    try:
        count = conn.execute(
            "SELECT COUNT(*) as cnt FROM portfolio_transactions WHERE user_id = ?",
            (user_id,),
        ).fetchone()["cnt"]
        assert count == 2
    finally:
        conn.close()
