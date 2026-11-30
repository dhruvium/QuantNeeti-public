"""Route + persistence tests for the crypto chart-grid feature.

Extends the /api/tv/* coverage from test_tv_api.py: BINANCE: routing (and the
equities regression pin), crypto symbol resolution, merged search, curated
quick picks, grid persistence with tier truncation, and auth/admin guards.
All Binance I/O is mocked at the module boundary.
"""

import json
import pytest
from app import app
from unittest.mock import patch

import core.binance_data as binance_data
from data.ohlc_store import _conn, init_ohlc_store

pytestmark = pytest.mark.usefixtures("_clean_crypto_state")


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("BINANCE_CRYPTO_ENABLED", "1")
    monkeypatch.setenv("BINANCE_REST_PRIMARY", "https://api.binance.com")
    monkeypatch.setenv("BINANCE_REST_FALLBACK", "https://data-api.binance.vision")
    monkeypatch.setenv("BINANCE_WS_PRIMARY", "wss://stream.binance.com:9443")
    monkeypatch.setenv("BINANCE_WS_FALLBACK", "wss://data-stream.binance.vision")
    app.config["TESTING"] = True
    app.config["SECRET_KEY"] = "test-secret-key"
    with app.test_client() as client:
        with client.session_transaction() as sess:
            sess["user_id"] = 1
            sess["email"] = "local@localhost"
            sess["role"] = "user"
            sess["authenticated"] = True
        yield client


@pytest.fixture
def authless_client():
    app.config["TESTING"] = True
    app.config["SECRET_KEY"] = "test-secret-key"
    with app.test_client() as c:
        yield c


@pytest.fixture(autouse=True)
def _clean_crypto_state():
    """Crypto candle rows and grid docs leak across tests via the shared DB."""
    init_ohlc_store()
    with _conn() as conn:
        conn.execute("DELETE FROM ohlc_candles WHERE symbol LIKE 'BINANCE:%'")
    from core.utils import db_connection
    with db_connection() as conn:
        conn.execute("DELETE FROM user_settings WHERE section = 'chart_grid'")
    binance_data.reset_caches_for_tests()
    yield
    binance_data.reset_caches_for_tests()


def _crypto_records(n=3):
    return [{"datetime": f"2026-08-{29 - i} 12:00:00", "open": 100.0, "high": 101.0,
             "low": 99.0, "close": 100.5, "volume": 5.0} for i in range(n)]


# /api/tv/history routing

@patch("api.market_data.fetch_ohlc")
@patch("api.market_data.binance_data.fetch_binance_history")
def test_history_routes_binance_prefix(mock_crypto, mock_yf, client):
    mock_crypto.return_value = _crypto_records()
    res = client.post("/api/tv/history", json={"symbol": "BINANCE:BTCUSDT", "resolution": "60"})
    assert res.status_code == 200
    data = res.get_json()
    assert data["s"] == "ok" and len(data["t"]) == 3
    mock_crypto.assert_called_once()
    mock_yf.assert_not_called()  # the crypto route never touches yfinance


@patch("api.market_data.fetch_ohlc")
def test_history_equities_unchanged(mock_yf, client):
    # Regression pin: the equity path keeps its exact old behavior.
    mock_yf.return_value = _crypto_records(2)
    res = client.post("/api/tv/history", json={"symbol": "AAPL", "timeframe": "1d"})
    assert res.status_code == 200
    assert res.get_json()["s"] == "ok"
    assert len(res.get_json()["t"]) == 2


@patch("api.market_data.fetch_ohlc")
@patch("api.market_data.binance_data.fetch_binance_history")
def test_history_malformed_prefix_falls_to_yahoo(mock_crypto, mock_yf, client):
    mock_yf.return_value = []
    res = client.post("/api/tv/history", json={"symbol": "BINANCE:"})
    assert res.status_code == 200
    assert res.get_json()["s"] == "no_data"
    mock_yf.assert_called_once()


@patch("api.market_data.binance_data.fetch_binance_history")
def test_history_binance_error_shape(mock_crypto, client):
    mock_crypto.side_effect = binance_data.BinanceUnavailableError("Binance down")
    res = client.post("/api/tv/history", json={"symbol": "BINANCE:BTCUSDT", "resolution": "60"})
    # UDF errors ride HTTP 200 — the only error shape the TV datafeed understands.
    assert res.status_code == 200
    data = res.get_json()
    assert data["s"] == "error" and "Binance down" in data["errmsg"]


@patch("api.market_data.binance_data.fetch_binance_history")
def test_history_crypto_rate_limited(mock_crypto, client, monkeypatch):
    monkeypatch.setattr("api.market_data._crypto_hist_limit", lambda: 1)
    client.post("/api/tv/history", json={"symbol": "BINANCE:ETHUSDT", "resolution": "60"})
    res = client.post("/api/tv/history", json={"symbol": "BINANCE:BTCUSDT", "resolution": "60"})
    assert res.status_code == 429
    mock_crypto.assert_not_called()


def test_history_kill_switch(client, monkeypatch):
    monkeypatch.setenv("BINANCE_CRYPTO_ENABLED", "0")
    res = client.post("/api/tv/history", json={"symbol": "BINANCE:BTCUSDT", "resolution": "60"})
    assert res.status_code == 200
    assert "disabled" in res.get_json()["errmsg"]


# /api/tv/symbols crypto branch

@patch("api.market_data.binance_data.get_symbol_meta")
def test_symbols_crypto(mock_meta, client):
    mock_meta.return_value = {
        "status": "TRADING", "base_asset": "BTC", "quote_asset": "USDT",
        "tick_size": "0.01000000", "step_size": "0.00010000",
    }
    res = client.get("/api/tv/symbols?symbol=BINANCE:BTCUSDT")
    assert res.status_code == 200
    data = res.get_json()
    # Legend shows the BARE ticker ("BTCUSDT · 15 · BINANCE") — name and
    # description must be unprefixed.
    assert data["name"] == "BTCUSDT"
    assert data["description"] == "BTCUSDT"
    assert data["type"] == "crypto"
    assert data["exchange"] == "BINANCE"
    assert data["session"] == "24x7"
    assert data["timezone"] == "Etc/UTC"
    assert data["pricescale"] == 100
    assert data["volume_precision"] == 4
    assert "180" in data["supported_resolutions"]   # 3h exists for crypto
    # `ticker` is the round-trip field: the datafeed posts it back to
    # /api/tv/history, where the prefix routes to the crypto path.
    assert data["ticker"] == "BINANCE:BTCUSDT"
    assert data["data_status"] == "streaming"


@patch("api.market_data.binance_data.get_symbol_meta")
def test_symbols_crypto_unknown_symbol(mock_meta, client):
    mock_meta.return_value = None
    res = client.get("/api/tv/symbols?symbol=BINANCE:NOPEUSDT")
    assert res.status_code == 400


# /api/tv/search merge

@patch("api.market_data.http_requests.get")
@patch("api.market_data.binance_data.search_binance_symbols")
def test_search_merges_crypto_first(mock_crypto_search, mock_yahoo, client):
    mock_crypto_search.return_value = [{
        "symbol": "BTCUSDT", "ticker": "BINANCE:BTCUSDT", "full_name": "BINANCE:BTCUSDT",
        "description": "BTC / USDT", "exchange": "BINANCE", "type": "crypto",
    }]
    mock_yahoo.return_value.json.return_value = {"quotes": [{"symbol": "BTC-USD"}]}

    merged = client.get("/api/tv/search?q=btc").get_json()
    assert merged[0]["ticker"] == "BINANCE:BTCUSDT"
    assert any(r["symbol"] == "BTC-USD" for r in merged)

    crypto_only = client.get("/api/tv/search?q=btc&type=crypto").get_json()
    assert len(crypto_only) == 1 and crypto_only[0]["type"] == "crypto"


@patch("api.market_data.http_requests.get")
@patch("api.market_data.binance_data.search_binance_symbols")
def test_search_yahoo_failure_still_returns_crypto(mock_crypto_search, mock_yahoo, client):
    mock_crypto_search.return_value = [{"symbol": "BTCUSDT", "ticker": "BINANCE:BTCUSDT"}]
    mock_yahoo.side_effect = RuntimeError("yahoo down")
    res = client.get("/api/tv/search?q=btc")
    assert res.status_code == 200
    assert res.get_json()[0]["ticker"] == "BINANCE:BTCUSDT"


# /api/chart/crypto-symbols

@patch("api.market_data.binance_data.load_exchange_info")
def test_crypto_symbols_endpoint(mock_load, client):
    mock_load.return_value = {
        "BTCUSDT": {"status": "TRADING", "base_asset": "BTC", "quote_asset": "USDT",
                    "tick_size": "0.01000000", "step_size": "0.0001"},
        "ETHUSDT": {"status": "TRADING", "base_asset": "ETH", "quote_asset": "USDT",
                    "tick_size": "0.01000000", "step_size": "0.001"},
    }
    res = client.get("/api/chart/crypto-symbols")
    assert res.status_code == 200
    data = res.get_json()
    assert "BTCUSDT" in [s["symbol"] for s in data["symbols"]]
    assert all(s["tv_symbol"].startswith("BINANCE:") for s in data["symbols"])
    assert data["ws"]["primary"] == "wss://stream.binance.com:9443"
    assert "180" in data["resolutions"]


def test_crypto_symbols_local_mode(authless_client):
    assert authless_client.get("/api/chart/crypto-symbols").status_code == 200


# /api/chart/grid persistence

_VALID_GRID = {
    "version": 1,
    "gridSize": 4,
    "cells": [
        {"symbol": "BINANCE:BTCUSDT", "resolution": "60"},
        {"symbol": "BINANCE:ETHUSDT", "resolution": "1D"},
    ],
}


def test_grid_roundtrip(client):
    res = client.put("/api/chart/grid", json={"grid": _VALID_GRID})
    assert res.status_code == 200
    assert res.get_json()["saved"] is True

    got = client.get("/api/chart/grid").get_json()
    assert got["grid"]["gridSize"] == 4
    assert got["grid"]["cells"][0]["symbol"] == "BINANCE:BTCUSDT"
    assert got["updated_at"]


def test_grid_keeps_cells_regardless_of_tier(client):
    # Config-preserving by design: the SAVED doc is never truncated by the
    # viewer's tier (gating is display-side on the client) — a downgrade or
    # a slow /api/pricing response must not destroy a user's layout.
    doc = {
        "version": 1, "gridSize": 6,
        "cells": [{"symbol": f"BINANCE:X{i}USDT", "resolution": "60"} for i in range(5)],
    }
    res = client.put("/api/chart/grid", json={"grid": doc})
    assert res.status_code == 200
    stored = res.get_json()["grid"]
    # test user 1 is on the free plan — all 5 cells are still kept.
    assert len(stored["cells"]) == 5
    assert stored["gridSize"] == 6


def test_grid_caps_cells_at_max(client):
    doc = {
        "version": 1, "gridSize": 6,
        "cells": [{"symbol": f"BINANCE:X{i}USDT", "resolution": "60"} for i in range(8)],
    }
    res = client.put("/api/chart/grid", json={"grid": doc})
    assert res.status_code == 200
    assert len(res.get_json()["grid"]["cells"]) == 6


def test_grid_layout_roundtrip_and_compression(client):
    # A TV widget.save() state rides along per cell and is stored compressed.
    layout = {"charts": [{"panes": 2, "studies": [f"study-{i}" for i in range(50)]}]}
    doc = {
        "version": 1, "gridSize": 4,
        "cells": [
            {"symbol": "BINANCE:BTCUSDT", "resolution": "60", "layout": layout},
            {"symbol": "BINANCE:ETHUSDT", "resolution": "15"},  # no layout — fine
        ],
    }
    res = client.put("/api/chart/grid", json={"grid": doc})
    assert res.status_code == 200
    got = client.get("/api/chart/grid").get_json()["grid"]
    assert got["cells"][0]["layout"] == layout
    assert "layout" not in got["cells"][1]

    # The stored row is the zlib+base64 wrapper, far smaller than the raw doc.
    from core.utils import db_connection
    with db_connection() as conn:
        row = conn.execute(
            "SELECT settings_json FROM user_settings WHERE user_id = 1 AND section = 'chart_grid'"
        ).fetchone()
    stored = row["settings_json"]
    assert '"z"' in stored  # compressed wrapper shape
    raw_len = len(json.dumps(doc))
    assert len(stored) < raw_len  # compression actually shrinks it


def test_grid_rejects_bad_payload(client):
    # 7 was never valid; 9 was retired with the move to the 2×3 grid.
    assert client.put("/api/chart/grid", json={"grid": {"gridSize": 7, "cells": []}}).status_code == 400
    assert client.put("/api/chart/grid", json={"grid": {"gridSize": 9, "cells": []}}).status_code == 400
    assert client.put("/api/chart/grid", json={"nope": True}).status_code == 400


def test_grid_drops_invalid_cells(client):
    doc = {
        "version": 1, "gridSize": 4,
        "cells": [
            {"symbol": "AAPL", "resolution": "60"},               # not a BINANCE: symbol
            {"symbol": "BINANCE:BTCUSDT", "resolution": "77"},    # bad resolution
            {"symbol": "BINANCE:ETHUSDT", "resolution": "15"},    # valid
        ],
    }
    res = client.put("/api/chart/grid", json={"grid": doc})
    assert res.status_code == 200
    cells = res.get_json()["grid"]["cells"]
    assert len(cells) == 1 and cells[0]["symbol"] == "BINANCE:ETHUSDT"


def test_grid_get_empty_returns_null(client):
    got = client.get("/api/chart/grid").get_json()
    assert got["grid"] is None and got["updated_at"] is None


def test_grid_local_mode(authless_client):
    assert authless_client.get("/api/chart/grid").status_code == 200
    assert authless_client.put("/api/chart/grid", json={"grid": _VALID_GRID}).status_code == 200


# /api/chart/health

@patch("api.market_data.binance_data.health_snapshot")
def test_health_local_mode(mock_health, client):
    mock_health.return_value = {"enabled": True}
    assert client.get("/api/chart/health").status_code == 200
