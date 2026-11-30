"""Symbol resolution, exchange mappings, OHLC serialization, and incremental candle fetching."""

from __future__ import annotations

import hashlib
import logging
from typing import Any

import numpy as np
import pandas as pd
import requests as http_requests
import yfinance as yf

logger = logging.getLogger(__name__)


# Reverse map: suffix -> human-readable exchange name (first match)
SUFFIX_TO_EXCHANGE: dict[str, str] = {}
_preferred_names = {
    ".NS": "NSE", ".BO": "BSE", ".L": "LSE", ".DE": "XETRA", ".F": "Frankfurt",
    ".PA": "Euronext Paris", ".AS": "Euronext Amsterdam", ".MI": "Borsa Italiana",
    ".MC": "BME Madrid", ".SW": "SIX Swiss", ".ST": "Stockholm", ".HE": "Helsinki",
    ".CO": "Copenhagen", ".OL": "Oslo", ".HK": "HKEX", ".T": "TSE Tokyo",
    ".SS": "Shanghai", ".SZ": "Shenzhen", ".SI": "SGX", ".AX": "ASX",
    ".KS": "KRX", ".TW": "TWSE", ".TO": "TSX", ".SA": "B3 Brazil",
    ".JO": "JSE", "": "NYSE/NASDAQ",
}
for _sfx, _name in _preferred_names.items():
    SUFFIX_TO_EXCHANGE[_sfx] = _name

# Curated trending instruments used by both dashboard_init and /api/trending-instruments
TRENDING_INSTRUMENTS = [
    {"symbol": "AAPL", "name": "Apple Inc.", "type": "Equity", "exchange": "NASDAQ"},
    {"symbol": "TSLA", "name": "Tesla Inc.", "type": "Equity", "exchange": "NASDAQ"},
    {"symbol": "RELIANCE.NS", "name": "Reliance Industries", "type": "Equity", "exchange": "NSE"},
    {"symbol": "ASML.AS", "name": "ASML Holding N.V.", "type": "Equity", "exchange": "Amsterdam"},
    {"symbol": "0700.HK", "name": "Tencent Holdings", "type": "Equity", "exchange": "HKEX"},
    {"symbol": "SAP.DE", "name": "SAP SE", "type": "Equity", "exchange": "XETRA"},
    {"symbol": "TCS.NS", "name": "Tata Consultancy Services", "type": "Equity", "exchange": "NSE"},
    {"symbol": "HSBA.L", "name": "HSBC Holdings plc", "type": "Equity", "exchange": "LSE"},
    {"symbol": "MSFT", "name": "Microsoft Corporation", "type": "Equity", "exchange": "NASDAQ"},
    {"symbol": "7203.T", "name": "Toyota Motor Corp.", "type": "Equity", "exchange": "TSE Tokyo"},
]


def resolve_yfinance_symbol(ticker: str, exchange: str) -> str:
    """Convert a ticker + exchange pair into a yfinance-compatible symbol.
    If the ticker already contains a suffix (e.g. RELIANCE.NS), return as-is."""
    from data.pipeline import resolve_ticker
    return resolve_ticker(ticker, exchange)


def exchange_from_symbol(symbol: str) -> str:
    """Extract the human-readable exchange name from a yfinance symbol."""
    parts = symbol.rsplit(".", 1)
    if len(parts) == 2:
        suffix = "." + parts[1]
        return SUFFIX_TO_EXCHANGE.get(suffix, parts[1].upper())
    return "US"


# ── yfinance interval mapping ──
YFINANCE_INTERVAL_MAP: dict[str, str] = {
    "1m": "1m", "2m": "2m", "5m": "5m", "15m": "15m", "30m": "30m",
    "1h": "60m", "60m": "60m", "90m": "90m",
    "1d": "1d", "5d": "5d", "1wk": "1wk", "1mo": "1mo", "3mo": "3mo",
}

# Maximum lookback in calendar days per interval
INTERVAL_MAX_DAYS: dict[str, int | None] = {
    "1m": 7, "2m": 60, "5m": 60, "15m": 60, "30m": 60,
    "60m": 729, "90m": 60,
    "1d": None, "5d": None, "1wk": None, "1mo": None, "3mo": None,
}


def compute_yf_period(timeframe: str, lookback: int) -> str:
    """Choose a yfinance `period` string that provides at least `lookback` bars."""
    yf_interval = YFINANCE_INTERVAL_MAP.get(timeframe, "1d")
    max_days = INTERVAL_MAX_DAYS.get(yf_interval)

    if max_days is None:
        # Daily or longer — unlimited history
        approx_days = lookback * (7 if yf_interval == "1wk" else 30 if yf_interval in ("1mo", "3mo") else 1)
        if approx_days <= 5:
            return "5d"
        if approx_days <= 30:
            return "1mo"
        if approx_days <= 90:
            return "3mo"
        if approx_days <= 180:
            return "6mo"
        if approx_days <= 365:
            return "1y"
        if approx_days <= 730:
            return "2y"
        if approx_days <= 1825:
            return "5y"
        if approx_days <= 3650:
            return "10y"
        return "max"
    else:
        # Intraday — must use valid yfinance period strings
        if max_days <= 7:
            return "5d"
        if max_days <= 60:
            return "1mo"
        if max_days <= 730:
            return "2y"
        return "max"


# Utility: convert a pandas DataFrame of OHLC into JSON-serializable records
def dataframe_to_records(frame: pd.DataFrame) -> list[dict[str, Any]]:
    df = frame.reset_index().copy()
    date_column = "datetime" if "datetime" in df.columns else df.columns[0]
    df[date_column] = pd.to_datetime(df[date_column]).dt.strftime("%Y-%m-%d %H:%M:%S")
    df = df.rename(columns={date_column: "datetime"})
    records = []
    for row in df.to_dict(orient="records"):
        records.append(
            {
                "datetime": row.get("datetime"),
                "symbol": row.get("symbol"),
                "open": float(row.get("open", 0) or 0),
                "high": float(row.get("high", 0) or 0),
                "low": float(row.get("low", 0) or 0),
                "close": float(row.get("close", 0) or 0),
                "volume": float(row.get("volume", 0) or 0),
            }
        )
    return records


# Helper: choose pandas frequency string for synthetic OHLC fallback
def fallback_frequency(timeframe: str) -> str:
    if "d" in timeframe:
        return "D"
    if "h" in timeframe or "m" in timeframe:
        return "h"
    return "min"


# Synthetic OHLC generator: used when yfinance fails or is unavailable
def synthetic_ohlc(symbol: str, lookback: int, timeframe: str) -> pd.DataFrame:
    n = max(10, min(5000, lookback))
    idx = pd.date_range(end=pd.Timestamp.now(), periods=n, freq=fallback_frequency(timeframe))
    seed = int.from_bytes(hashlib.sha256(f"{symbol}|{timeframe}|{lookback}".encode()).digest()[:8], "big")
    rng = np.random.default_rng(seed)
    base = 100.0
    returns = rng.normal(0, 0.001, size=n)
    closes = base * np.exp(np.cumsum(returns))
    opens = np.concatenate(([base], closes[:-1]))
    highs = np.maximum(opens, closes) * (1 + np.abs(rng.random(n) * 0.01))
    lows = np.minimum(opens, closes) * (1 - np.abs(rng.random(n) * 0.01))
    volumes = rng.integers(100, 2000, size=n).astype(float)
    return pd.DataFrame(
        {
            "symbol": symbol,
            "open": opens,
            "high": highs,
            "low": lows,
            "close": closes,
            "volume": volumes,
        },
        index=pd.Index(idx, name="datetime"),
    )


# Helper to resolve full asset name from Yahoo Finance
def resolve_asset_name(symbol: str) -> str:
    try:
        resp = http_requests.get(
            "https://query2.finance.yahoo.com/v1/finance/search",
            params={"q": symbol, "quotesCount": 1, "newsCount": 0},
            headers={"User-Agent": "Mozilla/5.0"},
            timeout=3,
        )
        data = resp.json()
        for q in data.get("quotes", []):
            if q.get("symbol", "").upper() == symbol.upper():
                return q.get("shortname") or q.get("longname") or symbol
    except Exception:
        pass
    return symbol


# ── Instrument profile (Yahoo .info) with SQLite caching ──
# Profiles change slowly: cached for a day. On a failed refresh the stale
# snapshot is served so dashboard panels degrade instead of breaking.


def _fetch_yahoo_profile(symbol: str) -> dict[str, Any] | None:
    """Normalized snapshot of the fields we display, or None on any failure."""
    try:
        info = yf.Ticker(symbol).info or {}
    except Exception as exc:
        logger.warning("Yahoo profile fetch failed for %s: %s", symbol, exc)
        return None
    if not isinstance(info, dict) or not info:
        return None
    # Unknown/junk symbols still return a sparse dict — require at least one
    # meaningful field, otherwise report the profile as unavailable.
    if not (info.get("longName") or info.get("shortName") or info.get("sector") or info.get("marketCap")):
        return None

    def _num(key: str) -> float | None:
        value = info.get(key)
        try:
            return None if value is None else float(value)
        except (TypeError, ValueError):
            return None

    # dividendYield arrives in percent in current yfinance versions (T → 4.24);
    # stored as percent directly.
    return {
        "symbol": symbol,
        "name": info.get("longName") or info.get("shortName") or symbol,
        "exchange": info.get("fullExchangeName") or exchange_from_symbol(symbol),
        "currency": info.get("currency") or None,
        "quote_type": info.get("quoteType") or None,
        "sector": info.get("sector") or None,
        "industry": info.get("industry") or None,
        "market_cap": _num("marketCap"),
        "trailing_pe": _num("trailingPE"),
        "beta": _num("beta"),
        "dividend_yield": _num("dividendYield"),
        "fifty_two_week_high": _num("fiftyTwoWeekHigh"),
        "fifty_two_week_low": _num("fiftyTwoWeekLow"),
        "average_volume": _num("averageVolume"),
        "shares_outstanding": _num("sharesOutstanding"),
        "held_percent_insiders": _num("heldPercentInsiders"),
        "held_percent_institutions": _num("heldPercentInstitutions"),
    }


def fetch_asset_profile(symbol: str) -> dict[str, Any] | None:
    """Normalized instrument profile for ``symbol``, cached in SQLite."""
    from data.profile_store import get_cached_profile, save_profile

    cached, _fetched_at, is_stale = get_cached_profile(symbol)
    if cached is not None and not is_stale:
        return cached

    fresh = _fetch_yahoo_profile(symbol)
    if fresh is not None:
        try:
            save_profile(symbol, fresh)
        except Exception as exc:
            logger.warning("Profile cache write failed for %s: %s", symbol, exc)
        return fresh

    # Refresh failed — serve the stale snapshot (fail-open) if one exists.
    return cached


# Data fetch: load OHLC via yfinance with incremental SQLite caching.
# Intraday data is accumulated in the local database so that over time
# more history is available than a single Yahoo request would allow.
def fetch_ohlc(symbol: str, timeframe: str, lookback: int) -> list[dict[str, Any]]:
    from data.pipeline import fetch_ohlcv
    from data.ohlc_store import get_stored_candles, get_latest_date, upsert_candles
    import datetime as dt_lib

    yf_interval = YFINANCE_INTERVAL_MAP.get(timeframe, "1d")
    max_days = INTERVAL_MAX_DAYS.get(yf_interval)
    is_intraday = max_days is not None

    latest_stored = get_latest_date(symbol, yf_interval)

    if is_intraday:
        # Clamp to Yahoo's max allowed range minus a 2-day safety margin
        safe_days = max(5, (max_days or 60) - 2)
        if latest_stored:
            # Incremental: fetch only from the last stored date onwards
            last_dt = dt_lib.datetime.strptime(latest_stored, "%Y-%m-%d %H:%M:%S")
            days_since = (dt_lib.datetime.now() - last_dt).days
            days = max(1, min(days_since + 1, safe_days))
        else:
            # First fetch: get as much as Yahoo allows
            days = safe_days
    else:
        # Daily / weekly / monthly — no strict limit
        days = lookback
        if "wk" in timeframe:
            days *= 7
        elif "mo" in timeframe:
            days *= 30

    start_dt = (dt_lib.datetime.now() - dt_lib.timedelta(days=days)).strftime("%Y-%m-%d")
    end_dt = (dt_lib.datetime.now() + dt_lib.timedelta(days=1)).strftime("%Y-%m-%d")

    new_df = None
    try:
        new_df = fetch_ohlcv(
            ticker=symbol,
            start=start_dt,
            end=end_dt,
            interval=yf_interval,
            validate=True
        )
    except Exception as exc:
        logger.warning("fetch_ohlcv pipeline failed for %s @ %s: %s", symbol, yf_interval, exc)

    # Fallback: direct yfinance download
    if new_df is None or new_df.empty:
        yf_period = compute_yf_period(timeframe, lookback)
        try:
            frame = yf.download(
                symbol,
                period=yf_period,
                interval=yf_interval,
                auto_adjust=True,
                progress=False,
            )
            if frame is not None and not frame.empty:
                if isinstance(frame.columns, pd.MultiIndex):
                    frame.columns = [c[0] for c in frame.columns]
                frame.columns = [c.lower().strip() for c in frame.columns]
                frame.index.name = "date"
                new_df = frame
        except Exception as exc:
            logger.warning("yfinance direct download also failed for %s: %s", symbol, exc)

    if new_df is not None and not new_df.empty:
        try:
            upsert_candles(symbol, yf_interval, new_df)
        except Exception as exc:
            logger.warning("Failed to upsert candles for %s: %s", symbol, exc)

    combined = get_stored_candles(symbol, yf_interval, limit=lookback)

    if combined is not None and not combined.empty:
        combined = combined.copy()
        combined["symbol"] = symbol
        return dataframe_to_records(combined.tail(lookback))

    if new_df is not None and not new_df.empty:
        new_df = new_df.copy()
        new_df["symbol"] = symbol
        if new_df.index.name != "datetime":
            new_df.index.name = "datetime"
        return dataframe_to_records(new_df.tail(lookback))

    logger.warning("No OHLC data available for %s @ %s, using synthetic fallback.", symbol, yf_interval)
    frame = synthetic_ohlc(symbol, lookback, timeframe)
    return dataframe_to_records(frame.tail(lookback))
