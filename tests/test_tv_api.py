import pytest
from app import app
from unittest.mock import patch


@pytest.fixture
def client():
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


def test_tv_symbols_endpoint(client):
    res = client.get("/api/tv/symbols?symbol=AAPL")
    assert res.status_code == 200
    data = res.get_json()
    assert data["name"] == "AAPL"
    assert data["ticker"] == "AAPL"
    assert "pricescale" in data
    assert "supported_resolutions" in data
    # Timestamps served by /api/tv/history are UTC epochs — symbol info must align.
    assert data["session"] == "24x7"
    assert data["timezone"] == "Etc/UTC"


def test_tv_symbols_missing_symbol(client):
    res = client.get("/api/tv/symbols")
    assert res.status_code == 400


@patch("api.market_data.fetch_ohlc")
def test_tv_history_endpoint_space_datetime(mock_fetch, client):
    # CRITICAL: dataframe_to_records emits "YYYY-MM-DD HH:MM:SS" (space separator,
    # no 'T'). This is the REAL format produced by fetch_ohlc and must NOT be
    # dropped — a previous parser bug here caused "No data here" in the chart.
    mock_fetch.return_value = [
        {"datetime": "2024-01-02 00:00:00", "open": 180.0, "high": 185.0, "low": 179.0, "close": 184.0, "volume": 1000000},
        {"datetime": "2024-01-03 00:00:00", "open": 184.0, "high": 186.0, "low": 183.0, "close": 185.5, "volume": 1200000},
    ]
    res = client.post("/api/tv/history", json={"symbol": "AAPL", "timeframe": "1d"})
    assert res.status_code == 200
    data = res.get_json()
    assert data["s"] == "ok"
    assert len(data["t"]) == 2
    assert len(data["o"]) == 2
    assert len(data["h"]) == 2
    assert len(data["l"]) == 2
    assert len(data["c"]) == 2
    assert len(data["v"]) == 2
    assert data["c"][0] == 184.0
    assert data["c"][1] == 185.5
    # Bars are UTC epochs (midnight UTC for daily bars)
    assert data["t"][0] == 1704153600


@patch("api.market_data.fetch_ohlc")
def test_tv_history_endpoint_iso_datetime(mock_fetch, client):
    # ISO "T" format must also be accepted.
    mock_fetch.return_value = [
        {"datetime": "2024-01-02T00:00:00", "open": 180.0, "high": 185.0, "low": 179.0, "close": 184.0, "volume": 1000000},
        {"datetime": "2024-01-03T00:00:00", "open": 184.0, "high": 186.0, "low": 183.0, "close": 185.5, "volume": 1200000},
    ]
    res = client.post("/api/tv/history", json={"symbol": "AAPL", "timeframe": "1d"})
    assert res.status_code == 200
    data = res.get_json()
    assert data["s"] == "ok"
    assert len(data["t"]) == 2


@patch("api.market_data.fetch_ohlc")
def test_tv_history_window_filter(mock_fetch, client):
    mock_fetch.return_value = [
        {"datetime": "2024-01-02 00:00:00", "open": 1, "high": 2, "low": 1, "close": 1, "volume": 1},
        {"datetime": "2024-01-03 00:00:00", "open": 1, "high": 2, "low": 1, "close": 2, "volume": 1},
        {"datetime": "2024-01-04 00:00:00", "open": 1, "high": 2, "low": 1, "close": 3, "volume": 1},
    ]
    # Only include Jan 3 (1704240000) — exclude Jan 4 by using to = 1704326399
    res = client.post("/api/tv/history", json={
        "symbol": "AAPL", "timeframe": "1d", "from": 1704240000, "to": 1704326399,
    })
    assert res.status_code == 200
    data = res.get_json()
    assert data["s"] == "ok"
    assert len(data["t"]) == 1
    assert data["c"][0] == 2


def test_tv_history_local_mode(authless_client):
    res = authless_client.post("/api/tv/history", json={"symbol": "", "timeframe": "1d"})
    assert res.status_code == 400


def test_tv_symbols_local_mode(authless_client):
    res = authless_client.get("/api/tv/symbols?symbol=AAPL")
    assert res.status_code == 200


def test_tv_history_empty_symbol(client):
    res = client.post("/api/tv/history", json={})
    assert res.status_code == 400


@patch("api.market_data.fetch_ohlc")
def test_tv_history_requested_lookback(mock_fetch, client):
    mock_fetch.return_value = [
        {"datetime": "2024-01-01 00:00:00", "open": 1, "high": 2, "low": 1, "close": 1, "volume": 1},
        {"datetime": "2024-01-02 00:00:00", "open": 1, "high": 2, "low": 1, "close": 2, "volume": 1},
        {"datetime": "2024-01-03 00:00:00", "open": 1, "high": 2, "low": 1, "close": 3, "volume": 1},
    ]
    # Request lookback=2500 with from=1704240000 (Jan 3). Because lookback is requested,
    # older bars are NOT dropped by from_ts.
    res = client.post("/api/tv/history", json={
        "symbol": "AAPL", "timeframe": "1h", "lookback": 2500, "from": 1704240000, "to": 1704326399,
    })
    assert res.status_code == 200
    mock_fetch.assert_called_once_with("AAPL", "1h", 2500)
    data = res.get_json()
    assert data["s"] == "ok"
    assert len(data["t"]) == 3


@patch("api.market_data.fetch_ohlc")
def test_tv_history_intraday_resolution_estimation(mock_fetch, client):
    mock_fetch.return_value = []
    # 10 days on 1h (3600s) -> 10 * 86400 / 3600 = 240 bars + 20 buffer = 260
    from_ts = 1704067200
    to_ts = from_ts + (10 * 86400)
    res = client.post("/api/tv/history", json={
        "symbol": "AAPL", "resolution": "60", "timeframe": "1h", "from": from_ts, "to": to_ts,
    })
    assert res.status_code == 200
    mock_fetch.assert_called_once_with("AAPL", "1h", 260)

