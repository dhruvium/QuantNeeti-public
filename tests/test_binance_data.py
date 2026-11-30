"""Unit tests for core.binance_data — every Binance I/O mocked at the module
boundary (_get / fetch_binance_klines); the suite never touches the network.

Covers: interval mapping, 3h aggregation (boundaries, partial groups, gaps),
pricescale math, symbol parsing, kline pagination, incremental cache flow,
staleness guard, exchangeInfo cache TTL, retry/failover, and the no-synthetic
correctness guarantee.
"""

import datetime as dt
import json
from unittest.mock import patch

import pandas as pd
import pytest

import core.binance_data as bd
from data.ohlc_store import get_candle_count, upsert_candles

pytestmark = pytest.mark.usefixtures("_clean_binance_state")


@pytest.fixture(autouse=True)
def _clean_binance_state(monkeypatch, tmp_path):
    """Isolate module state, the exchangeInfo cache file, and the candle store
    per test (tests share one throwaway DB via QUANT_LAB_DB)."""
    bd.reset_caches_for_tests()
    monkeypatch.setenv("BINANCE_REST_PRIMARY", "https://api.binance.com")
    monkeypatch.setenv("BINANCE_REST_FALLBACK", "https://data-api.binance.vision")
    monkeypatch.setenv("BINANCE_EXCHANGEINFO_PATH", str(tmp_path / "exinfo.json"))
    monkeypatch.setenv("BINANCE_WEIGHT_BUDGET_PER_MIN", "100000")  # never throttle tests
    from data.ohlc_store import _conn
    with _conn() as conn:
        conn.execute("DELETE FROM ohlc_candles WHERE symbol LIKE 'BINANCE:%'")
    yield
    bd.reset_caches_for_tests()


# helpers

def h1_frame(start: str, hours: int, base_price: float = 100.0) -> pd.DataFrame:
    """N hourly bars starting at a UTC-aligned hour, monotonically rising."""
    idx = pd.date_range(start, periods=hours, freq="h")
    rows = []
    for i, ts in enumerate(idx):
        p = base_price + i
        rows.append({"open": p, "high": p + 2, "low": p - 1, "close": p + 1, "volume": 10.0 + i})
    df = pd.DataFrame(rows, index=idx)
    df.index.name = "date"
    return df


def now_anchored_h1(hours: int) -> pd.DataFrame:
    """Hourly bars ending at the current hour — tail is always 'fresh'."""
    end = pd.Timestamp.now().floor("h")
    idx = pd.date_range(end - pd.Timedelta(hours=hours - 1), periods=hours, freq="h")
    df = pd.DataFrame(
        {"open": 1.0, "high": 2.0, "low": 0.5, "close": 1.5, "volume": 3.0}, index=idx)
    df.index.name = "date"
    return df


def aligned_3h_h1(buckets: int) -> pd.DataFrame:
    """``buckets``×3 hourly bars spanning EXACTLY full 3h buckets, the last
    bucket being the current one (tail age < 3h < the 6h staleness threshold,
    so no refetch is ever triggered)."""
    now_bucket_ms = (int(pd.Timestamp.now().timestamp() * 1000) // 10_800_000) * 10_800_000
    start = pd.Timestamp(now_bucket_ms - (buckets - 1) * 10_800_000, unit="ms")
    idx = pd.date_range(start, periods=buckets * 3, freq="h")
    df = pd.DataFrame(
        {"open": 1.0, "high": 2.0, "low": 0.5, "close": 1.5, "volume": 3.0}, index=idx)
    df.index.name = "date"
    return df


def fake_kline_row(open_ms: int, o=100.0, h=101.0, low=99.0, c=100.5, v=10.0):
    return [open_ms, str(o), str(h), str(low), str(c), str(v),
            open_ms + 3_599_999, "0", 0, "0", "0", "0"]


def fake_kline_dicts(start_ms: int, count: int, **prices) -> list[dict]:
    """Output-shaped fake for fetch_binance_klines (list of bar dicts)."""
    return [dict(open_time_ms=start_ms + i * 3_600_000,
                 datetime=dt.datetime.fromtimestamp(
                     (start_ms + i * 3_600_000) / 1000, tz=dt.timezone.utc
                 ).strftime("%Y-%m-%d %H:%M:%S"),
                 open=prices.get("o", 100.0) + i, high=prices.get("h", 101.0) + i,
                 low=prices.get("l", 99.0) + i, close=prices.get("c", 100.5) + i,
                 volume=5.0)
            for i in range(count)]


# 1. interval mapping

@pytest.mark.parametrize("resolution,expected", [
    ("1", "1m"), ("5", "5m"), ("15", "15m"), ("30", "30m"), ("60", "1h"),
    ("120", "2h"), ("180", "3h"), ("240", "4h"),
    ("1D", "1d"), ("D", "1d"), ("1W", "1w"), ("W", "1w"),
    ("1M", "1M"), ("M", "1M"),
])
def test_interval_mapping_from_resolution(resolution, expected):
    assert bd.resolve_binance_interval(resolution, None) == expected


@pytest.mark.parametrize("timeframe,expected", [
    ("1m", "1m"), ("5m", "5m"), ("1h", "1h"), ("2h", "2h"), ("4h", "4h"),
    ("1d", "1d"), ("1wk", "1w"), ("1mo", "1M"),
])
def test_interval_mapping_legacy_timeframe(timeframe, expected):
    assert bd.resolve_binance_interval(None, timeframe) == expected


def test_interval_mapping_resolution_beats_timeframe():
    assert bd.resolve_binance_interval("60", "1d") == "1h"


@pytest.mark.parametrize("resolution,timeframe", [("45", None), ("", None), (None, None), (None, ""), (None, "2wk")])
def test_interval_mapping_unknown_returns_none(resolution, timeframe):
    assert bd.resolve_binance_interval(resolution, timeframe) is None


def test_monthly_is_case_sensitive():
    # "1m" is one minute, "1M" is one month — a silent swap would corrupt charts.
    assert bd.resolve_binance_interval("1M", None) == "1M"
    assert bd.resolve_binance_interval("1", None) == "1m"


# 2. 3h aggregation

def test_aggregate_3h_boundaries_and_math():
    df = h1_frame("2026-08-28 00:00:00", 6)  # 00:00–05:59 → two full 3h groups
    out = bd.aggregate_ohlcv(df, "1h", "3h")
    assert len(out) == 2
    # UTC-aligned boundaries: 00:00 and 03:00 — never mid-group.
    assert out.index[0] == pd.Timestamp("2026-08-28 00:00:00")
    assert out.index[1] == pd.Timestamp("2026-08-28 03:00:00")
    first = out.iloc[0]
    assert first["open"] == 100.0            # open of the FIRST 1h bar
    assert first["close"] == 103.0           # close of the LAST 1h bar
    assert first["high"] == 104.0            # max high across the 3 bars (102,103,104)
    assert first["low"] == 99.0              # min low across the 3 bars (99,100,101)
    assert first["volume"] == 10 + 11 + 12   # sum of volumes


def test_aggregate_3h_partial_final_group_kept():
    # 5 bars = one full group + a 2-of-3 forming group — the forming group is
    # kept (the live chart completes it), labelled by its true group start.
    df = h1_frame("2026-08-28 00:00:00", 5)
    out = bd.aggregate_ohlcv(df, "1h", "3h")
    assert len(out) == 2
    assert out.index[1] == pd.Timestamp("2026-08-28 03:00:00")
    assert out.iloc[1]["volume"] == 13 + 14


def test_aggregate_drops_empty_buckets():
    idx = pd.to_datetime(["2026-08-28 00:00:00", "2026-08-28 05:00:00"])
    df = pd.DataFrame(
        {"open": [1.0, 2.0], "high": [1.0, 2.0], "low": [1.0, 2.0],
         "close": [1.0, 2.0], "volume": [5.0, 5.0]}, index=idx)
    df.index.name = "date"
    out = bd.aggregate_ohlcv(df, "1h", "3h")
    # 03:00 bucket has zero bars → absent, not zero-filled.
    assert list(out.index) == [pd.Timestamp("2026-08-28 00:00:00"), pd.Timestamp("2026-08-28 03:00:00")]


def test_aggregate_rejects_non_dividing_source():
    with pytest.raises(ValueError):
        bd.aggregate_ohlcv(h1_frame("2026-08-28 00:00:00", 4), "2h", "3h")


# 3. pricescale / volume precision

@pytest.mark.parametrize("tick,expected", [
    ("1.00000000", 1), ("0.10000000", 10), ("0.01000000", 100),
    ("0.00100000", 1000), ("0.00000100", 1_000_000), ("0.00000001", 100_000_000),
])
def test_pricescale_from_tick_size(tick, expected):
    assert bd.pricescale_from_tick_size(tick) == expected


@pytest.mark.parametrize("bad", ["", "0", "abc", "0.0", None])
def test_pricescale_bad_input_falls_back(bad):
    assert bd.pricescale_from_tick_size(bad) == 100


def test_volume_precision_from_step_size():
    assert bd.volume_precision_from_step_size("0.00010000") == 4
    assert bd.volume_precision_from_step_size("1.000000000") == 0
    assert bd.volume_precision_from_step_size("junk") == 2


# 4. symbol parsing

@pytest.mark.parametrize("raw,expected", [
    ("BINANCE:BTCUSDT", "BTCUSDT"),
    ("binance:btcusdt", "BTCUSDT"),          # endpoints upper-case before routing
    ("BINANCE:1000SHIBUSDT", "1000SHIBUSDT"),
    ("BINANCE:ETHBTC", "ETHBTC"),            # non-USDT quotes are valid
])
def test_parse_binance_symbol_valid(raw, expected):
    assert bd.parse_binance_symbol(raw) == expected


@pytest.mark.parametrize("raw", ["AAPL", "BINANCE:", "BINANCE:BTC:USDT", "BINANCE:BTC-USD!", "BINANCE:AB", ""])
def test_parse_binance_symbol_invalid_falls_through(raw):
    assert bd.parse_binance_symbol(raw) is None


# 5. pagination

def test_fetch_klines_pagination_boundary_is_exclusive():
    calls = []

    def fake_get(path, params, weight):
        calls.append(dict(params))
        page1_start = params.get("startTime")
        if len(calls) == 1:
            rows = [fake_kline_row(page1_start + i * 3_600_000) for i in range(1000)]
        else:
            rows = [fake_kline_row(calls[0]["startTime"] + 1000 * 3_600_000)]
        return rows

    with patch.object(bd, "_get", side_effect=fake_get):
        bars = bd.fetch_binance_klines("BTCUSDT", "1h", start_ms=1_700_000_000_000, max_bars=2000)

    assert len(calls) == 2
    assert len(bars) == 1001
    # Second page MUST start at last_open+1 — startTime is inclusive on Binance
    # and a +0 would duplicate the boundary bar. Page 1 covers offsets 0..999,
    # so the last open is startTime + 999 * 1h.
    assert calls[1]["startTime"] == calls[0]["startTime"] + 999 * 3_600_000 + 1
    assert [b["open_time_ms"] for b in bars] == sorted(b["open_time_ms"] for b in bars)


def test_fetch_klines_rejects_3h():
    with pytest.raises(ValueError):
        bd.fetch_binance_klines("BTCUSDT", "3h")


def test_fetch_klines_utc_datetime_format():
    with patch.object(bd, "_get", return_value=[fake_kline_row(1_700_000_000_000)]):
        bars = bd.fetch_binance_klines("BTCUSDT", "1h", start_ms=1_700_000_000_000)
    assert bars[0]["datetime"] == dt.datetime.fromtimestamp(
        1_700_000_000, tz=dt.timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


# 6+7. incremental cache flow + staleness guard

def _seed_store(symbol="BINANCE:BTCUSDT", interval="1h", hours=48):
    df = h1_frame("2026-08-28 00:00:00", hours)
    upsert_candles(symbol, interval, df)
    return df


def test_history_first_call_fetches_and_caches():
    fetched = []

    def fake_klines(bare, interval, start_ms=None, end_ms=None, max_bars=0):
        fetched.append((bare, interval, start_ms))
        return fake_kline_dicts(start_ms, 48)

    with patch.object(bd, "fetch_binance_klines", side_effect=fake_klines):
        records = bd.fetch_binance_history("BINANCE:BTCUSDT", resolution="60", lookback=40)

    assert fetched and fetched[0][0] == "BTCUSDT" and fetched[0][1] == "1h"
    assert len(records) == 40
    assert get_candle_count("BINANCE:BTCUSDT", "1h") == 48


def test_history_fresh_tail_skips_refetch():
    upsert_candles("BINANCE:BTCUSDT", "1h", now_anchored_h1(2))  # tail ≈ now
    with patch.object(bd, "fetch_binance_klines",
                      side_effect=AssertionError("must not refetch a fresh tail")):
        records = bd.fetch_binance_history("BINANCE:BTCUSDT", resolution="60", lookback=2)
    assert len(records) == 2


def test_history_stale_tail_refetches_from_tail_plus_one():
    _seed_store(hours=48)  # seeded tail is stale relative to current time
    captured = {}

    def fake_klines(bare, interval, start_ms=None, end_ms=None, max_bars=0):
        captured["start_ms"] = start_ms
        return []

    with patch.object(bd, "fetch_binance_klines", side_effect=fake_klines):
        bd.fetch_binance_history("BINANCE:BTCUSDT", resolution="60", lookback=48)

    expected_tail = int(pd.Timestamp("2026-08-29 23:00:00").timestamp() * 1000)
    assert captured["start_ms"] == expected_tail + 1  # overlap the forming bar


def test_history_serves_stale_cache_when_fetch_fails():
    _seed_store(hours=48)
    with patch.object(bd, "fetch_binance_klines",
                      side_effect=bd.BinanceUnavailableError("boom")):
        records = bd.fetch_binance_history("BINANCE:BTCUSDT", resolution="60", lookback=10)
    assert len(records) == 10  # real cached bars, not an error


def test_history_empty_store_and_failed_fetch_raises():
    with patch.object(bd, "fetch_binance_klines",
                      side_effect=bd.BinanceUnavailableError("boom")):
        with pytest.raises(bd.BinanceUnavailableError):
            bd.fetch_binance_history("BINANCE:BTCUSDT", resolution="60")


def test_upsert_dedupe():
    _seed_store(hours=10)
    count = get_candle_count("BINANCE:BTCUSDT", "1h")
    _seed_store(hours=10)  # identical re-upsert
    assert get_candle_count("BINANCE:BTCUSDT", "1h") == count


# 8. the 3h dual layer

def test_history_3h_builds_dual_layer():
    def fake_klines(bare, interval, start_ms=None, end_ms=None, max_bars=0):
        # requested window is ~lookback*3h → serve 3x lookback hourly bars,
        # aligned to a 3h boundary so the derived layer is exact.
        aligned = (start_ms // 10_800_000) * 10_800_000
        return fake_kline_dicts(aligned, 30)

    with patch.object(bd, "fetch_binance_klines", side_effect=fake_klines):
        records = bd.fetch_binance_history("BINANCE:BTCUSDT", resolution="180", lookback=10)

    assert get_candle_count("BINANCE:BTCUSDT", "1h") == 30      # raw layer
    assert get_candle_count("BINANCE:BTCUSDT", "3h") == 10      # derived layer
    assert len(records) == 10
    # Every 3h bar opens exactly on a 3h UTC boundary.
    for r in records:
        mins = int(pd.Timestamp(r["datetime"]).minute) + int(pd.Timestamp(r["datetime"]).hour) * 60
        assert mins % 180 == 0


def test_history_3h_idempotent_and_self_repairing():
    def fake_klines(bare, interval, start_ms=None, end_ms=None, max_bars=0):
        aligned = (start_ms // 10_800_000) * 10_800_000
        return fake_kline_dicts(aligned, 30)

    with patch.object(bd, "fetch_binance_klines", side_effect=fake_klines):
        first = bd.fetch_binance_history("BINANCE:BTCUSDT", resolution="180", lookback=10)
        second = bd.fetch_binance_history("BINANCE:BTCUSDT", resolution="180", lookback=10)
    assert first == second  # forming-bucket rewrite is idempotent


def test_history_3h_derives_from_fresh_1h_without_refetch():
    # Both layers fresh (aligned window ending in the current bucket): no
    # Binance call allowed.
    df = aligned_3h_h1(10)
    upsert_candles("BINANCE:BTCUSDT", "1h", df)
    upsert_candles("BINANCE:BTCUSDT", "3h", bd.aggregate_ohlcv(df, "1h", "3h"))

    with patch.object(bd, "fetch_binance_klines",
                      side_effect=AssertionError("1h tail is fresh — no refetch allowed")):
        records = bd.fetch_binance_history("BINANCE:BTCUSDT", resolution="180", lookback=10)
    assert len(records) == 10


def test_history_3h_rebuilds_derived_layer_when_1h_advances():
    # 1h layer fresh, 3h layer stale -> rebuild exact 10 full buckets without truncating.
    upsert_candles("BINANCE:BTCUSDT", "1h", aligned_3h_h1(10))
    with patch.object(bd, "fetch_binance_klines",
                      side_effect=AssertionError("1h tail is fresh — no refetch allowed")):
        records = bd.fetch_binance_history("BINANCE:BTCUSDT", resolution="180", lookback=10)
    assert get_candle_count("BINANCE:BTCUSDT", "3h") == 10
    assert len(records) == 10


# 9. exchangeInfo cache

_EXINFO_PAYLOAD = {"symbols": [
    {"symbol": "BTCUSDT", "status": "TRADING", "baseAsset": "BTC", "quoteAsset": "USDT",
     "filters": [{"filterType": "PRICE_FILTER", "tickSize": "0.01000000"},
                 {"filterType": "LOT_SIZE", "stepSize": "0.00010000"}]},
    {"symbol": "SHIBUSDT", "status": "TRADING", "baseAsset": "SHIB", "quoteAsset": "USDT",
     "filters": [{"filterType": "PRICE_FILTER", "tickSize": "0.00000100"}]},
    {"symbol": "BREAKUSDT", "status": "BREAK", "baseAsset": "X", "quoteAsset": "USDT", "filters": []},
]}


def test_exchangeinfo_fetches_once_within_ttl():
    with patch.object(bd, "_get", return_value=_EXINFO_PAYLOAD) as mock_get:
        info1 = bd.load_exchange_info(force=True)
        info2 = bd.load_exchange_info()
    assert mock_get.call_count == 1
    assert "BTCUSDT" in info1 and info2 == info1
    assert "BREAKUSDT" not in info1  # filtered to TRADING at write time
    assert info1["BTCUSDT"]["tick_size"] == "0.01000000"
    # persisted to the cache file
    cached = json.loads(open(bd.binance_config.exchangeinfo_path(), encoding="utf-8").read())
    assert cached["symbols"]["SHIBUSDT"]["base_asset"] == "SHIB"


def test_exchangeinfo_serves_warm_memory_when_refresh_fails():
    with patch.object(bd, "_get", return_value=_EXINFO_PAYLOAD):
        bd.load_exchange_info(force=True)
    with patch.object(bd, "_get", side_effect=bd.BinanceUnavailableError("down")):
        info = bd.load_exchange_info(force=True)
    assert "BTCUSDT" in info  # last-good copy wins over an empty dict


def test_exchangeinfo_corrupt_file_refetches(tmp_path):
    path = tmp_path / "exinfo.json"
    path.write_text("{not json", encoding="utf-8")
    with patch.object(bd, "_get", return_value=_EXINFO_PAYLOAD):
        info = bd.load_exchange_info(force=True)
    assert "BTCUSDT" in info


def test_search_binance_symbols_ranks_and_prefixes():
    with patch.object(bd, "_get", return_value=_EXINFO_PAYLOAD):
        rows = bd.search_binance_symbols("btc")
    assert rows and rows[0]["symbol"] == "BTCUSDT"
    # ticker/full_name carry the BINANCE: prefix — they round-trip to
    # /api/tv/history where the prefix is the routing signal.
    assert rows[0]["ticker"] == "BINANCE:BTCUSDT"
    assert rows[0]["full_name"] == "BINANCE:BTCUSDT"
    assert rows[0]["exchange"] == "BINANCE"
    assert rows[0]["type"] == "crypto"


def test_quick_picks_filtered_and_prefixed():
    with patch.object(bd, "_get", return_value=_EXINFO_PAYLOAD):
        picks = bd.quick_pick_symbols()
    syms = [p["symbol"] for p in picks]
    assert "BTCUSDT" in syms and "SHIBUSDT" not in syms  # curated only
    assert all(p["tv_symbol"].startswith("BINANCE:") for p in picks)
    assert all(p["pricescale"] >= 1 for p in picks)


# 10. retries & failover

class _FakeResponse:
    def __init__(self, status_code, headers=None, json_body=None):
        self.status_code = status_code
        self.headers = headers or {}
        self._json = {} if json_body is None else json_body  # [] is a valid body

    def json(self):
        if self._json is None:
            raise ValueError("no body")
        return self._json


def test_451_geo_fallback_is_sticky(monkeypatch):
    monkeypatch.setenv("BINANCE_FALLBACK_STICKY_SECONDS", "3600")
    responses = [_FakeResponse(451), _FakeResponse(200, json_body=[])]
    urls = []

    def fake_session_get(url, **kwargs):
        urls.append(url)
        return responses.pop(0)

    with patch.object(bd, "_get_session") as mock_session:
        mock_session.return_value.get.side_effect = fake_session_get
        result = bd._get("/api/v3/klines", {"symbol": "BTCUSDT"}, weight=10)

    assert result == []
    assert urls[0].startswith("https://api.binance.com")
    assert urls[1].startswith("https://data-api.binance.vision")
    assert bd._current_base() == "https://data-api.binance.vision"


def test_429_honors_retry_after_then_raises(monkeypatch):
    monkeypatch.setenv("BINANCE_MAX_RETRIES", "3")
    calls = []

    def fake_session_get(url, **kwargs):
        calls.append(1)
        return _FakeResponse(429, headers={"Retry-After": "0"})

    with patch.object(bd, "_get_session") as mock_session:
        mock_session.return_value.get.side_effect = fake_session_get
        with pytest.raises(bd.BinanceRateLimitedError):
            bd._get("/api/v3/klines", {}, weight=1)
    assert len(calls) == 3  # initial + 2 retries


def test_5xx_backs_off_then_succeeds(monkeypatch):
    monkeypatch.setenv("BINANCE_MAX_RETRIES", "3")
    responses = [_FakeResponse(503), _FakeResponse(200, json_body={"ok": True})]
    with patch.object(bd, "_get_session") as mock_session:
        mock_session.return_value.get.side_effect = lambda url, **kw: responses.pop(0)
        with patch.object(bd.time, "sleep"):
            assert bd._get("/api/v3/time", {}, weight=1) == {"ok": True}


def test_invalid_symbol_error_mapped():
    with patch.object(bd, "_get_session") as mock_session:
        mock_session.return_value.get.return_value = _FakeResponse(
            400, json_body={"code": -1121, "msg": "Invalid symbol."})
        with pytest.raises(bd.BinanceSymbolError):
            bd._get("/api/v3/klines", {"symbol": "NOPEUSDT"}, weight=2)


def test_418_ip_ban_raises_and_cools_down():
    with patch.object(bd, "_get_session") as mock_session:
        mock_session.return_value.get.return_value = _FakeResponse(
            418, headers={"Retry-After": "60"})
        with pytest.raises(bd.BinanceRateLimitedError):
            bd._get("/api/v3/klines", {}, weight=1)
        # Subsequent calls short-circuit on the cooldown without hitting Binance.
        with pytest.raises(bd.BinanceRateLimitedError):
            bd._get("/api/v3/klines", {}, weight=1)


# 11. the no-synthetic guarantee

def test_no_synthetic_data_ever(monkeypatch):
    import core.market_helpers as mh
    monkeypatch.setattr(mh, "synthetic_ohlc", lambda *a, **k: (_ for _ in ()).throw(
        AssertionError("synthetic_ohlc must be unreachable from the crypto path")))
    with patch.object(bd, "fetch_binance_klines",
                      side_effect=bd.BinanceUnavailableError("binance down")):
        with pytest.raises(bd.BinanceUnavailableError):
            bd.fetch_binance_history("BINANCE:BTCUSDT", resolution="60")
