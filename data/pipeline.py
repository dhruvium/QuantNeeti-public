"""
Data fetching pipeline built on **yfinance**.

Provides ``fetch_ohlcv`` (the main entry-point) and ``resolve_ticker``
for international exchange suffix mapping.

Workflow:
  1. Resolve the ticker symbol (append exchange suffix if needed).
  2. Check the Parquet cache for a prior fetch.
  3. If the cache misses, download via yfinance with retry/backoff.
  4. Normalise column names and use **adjusted close** prices.
  5. Validate & clean the data.
  6. Write the result to cache for next time.
"""

import logging
import time
from typing import Optional

import pandas as pd
import yfinance as yf

from data.cache import get_cached, set_cache
from data.validation import validate_ohlcv

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Supported intervals
# ---------------------------------------------------------------------------
_VALID_INTERVALS = {"1d", "1wk", "1mo", "1h", "5m", "15m", "30m"}

# ---------------------------------------------------------------------------
# Exchange suffix map — extend as needed
# ---------------------------------------------------------------------------
_EXCHANGE_SUFFIXES: dict[str, str] = {
    "NSE": ".NS",
    "BSE": ".BO",
    "LSE": ".L",
    "LON": ".L",
    "TSE": ".T",       # Tokyo Stock Exchange
    "HKEX": ".HK",     # Hong Kong
    "ASX": ".AX",      # Australia
    "TSX": ".TO",      # Toronto
    "FRA": ".F",       # Frankfurt
    "FRANKFURT": ".F",
    "PAR": ".PA",      # Euronext Paris
    "EURONEXT_PARIS": ".PA",
    "EPA": ".PA",
    "PARIS": ".PA",
    "AMS": ".AS",      # Euronext Amsterdam
    "EURONEXT_AMSTERDAM": ".AS",
    "SIX": ".SW",      # Swiss Exchange
    "SWX": ".SW",
    "KRX": ".KS",      # Korea
    "SGX": ".SI",      # Singapore
    "JSE": ".JO",      # Johannesburg
    "MOEX": ".ME",     # Moscow
    "BVC": ".CL",      # Santiago (Chile)
    "BOVESPA": ".SA",  # São Paulo
    "NZX": ".NZ",      # New Zealand
    "EURONEXT_BRUSSELS": ".BR",
    "EBR": ".BR",
    "EURONEXT_LISBON": ".LS",
    "ELI": ".LS",
    "MIL": ".MI",
    "BORSA_ITALIANA": ".MI",
    "BME": ".MC",
    "MADRID": ".MC",
    "VIE": ".VI",
    "VIENNA": ".VI",
}

# ---------------------------------------------------------------------------
# Retry configuration
# ---------------------------------------------------------------------------
_MAX_RETRIES = 3
_BASE_BACKOFF_SECONDS = 1.0  # doubled each retry


# ---------------------------------------------------------------------------
# Public helpers
# ---------------------------------------------------------------------------

def resolve_ticker(ticker: str, exchange: Optional[str] = None) -> str:
    """
    Append the correct yfinance suffix for a given exchange.

    If *exchange* is ``None`` or not recognised, the ticker is returned
    unchanged (assumed to be a US listing or already suffixed).
    """
    if exchange:
        suffix = _EXCHANGE_SUFFIXES.get(exchange.upper())
        if suffix is None:
            logger.warning(
                "Unknown exchange '%s'; returning ticker '%s' as-is.",
                exchange,
                ticker,
            )
            return ticker

        # Avoid double-suffixing
        if ticker.upper().endswith(suffix.upper()):
            return ticker

        return f"{ticker}{suffix}"

    return ticker


def resolve_ticker_fuzzy(ticker: str) -> str:
    """
    Perform a fuzzy search lookup on Yahoo Finance to resolve correct symbol.
    """
    if "." in ticker:
        return ticker

    import requests
    try:
        resp = requests.get(
            "https://query2.finance.yahoo.com/v1/finance/search",
            params={"q": ticker, "quotesCount": 6, "newsCount": 0},
            headers={"User-Agent": "Mozilla/5.0"},
            timeout=5,
        )
        if resp.ok:
            quotes = resp.json().get("quotes", [])
            if quotes:
                # 1. Prioritize direct ticker prefix matches that are on NSE or BSE or contain .NS/.BO
                for q in quotes:
                    symbol = q.get("symbol", "")
                    exch = str(q.get("exchange", "")).upper()
                    if symbol.upper().startswith(ticker.upper()) and (exch in ("NSE", "BSE") or symbol.upper().endswith(".NS") or symbol.upper().endswith(".BO")):
                        logger.info("Fuzzy priority resolved ticker '%s' to '%s'", ticker, symbol)
                        return symbol

                # 2. Prioritize any quote matching prefix
                for q in quotes:
                    symbol = q.get("symbol", "")
                    if symbol.upper().startswith(ticker.upper()):
                        logger.info("Fuzzy prefix resolved ticker '%s' to '%s'", ticker, symbol)
                        return symbol

                # 3. Fallback to first symbol
                symbol = quotes[0].get("symbol", "")
                if symbol:
                    logger.info("Fuzzy fallback resolved ticker '%s' to '%s'", ticker, symbol)
                    return symbol
    except Exception as exc:
        logger.warning("Fuzzy search ticker resolution failed for %s: %s", ticker, exc)

    return ticker


# ---------------------------------------------------------------------------
# Core fetcher
# ---------------------------------------------------------------------------

def _download_ohlcv(
    ticker: str,
    start: str,
    end: str,
    interval: str,
) -> pd.DataFrame:
    """Download split/dividend-adjusted OHLCV from yfinance with exponential backoff."""
    last_error: Optional[Exception] = None

    for attempt in range(1, _MAX_RETRIES + 1):
        try:
            logger.info(
                "yfinance download attempt %d/%d: %s [%s → %s] @ %s",
                attempt,
                _MAX_RETRIES,
                ticker,
                start,
                end,
                interval,
            )
            df: pd.DataFrame = yf.download(
                tickers=ticker,
                start=start,
                end=end,
                interval=interval,
                auto_adjust=True,
                progress=False,
            )

            if df is None or df.empty:
                raise ValueError(
                    f"yfinance returned no data for {ticker} "
                    f"({start} – {end}, interval={interval})."
                )

            # --- Normalise --------------------------------------------------
            # yfinance may return MultiIndex columns for single tickers;
            # flatten to simple column names.
            if isinstance(df.columns, pd.MultiIndex):
                df.columns = df.columns.get_level_values(0)

            df.columns = [c.lower().strip() for c in df.columns]

            # Rename 'adj close' → 'close' if auto_adjust didn't merge them
            if "adj close" in df.columns and "close" in df.columns:
                df["close"] = df["adj close"]
                df.drop(columns=["adj close"], inplace=True)
            elif "adj close" in df.columns:
                df.rename(columns={"adj close": "close"}, inplace=True)

            # Keep only the five canonical columns
            keep = ["open", "high", "low", "close", "volume"]
            df = df[[c for c in keep if c in df.columns]]

            df.index.name = "date"
            return df

        except Exception as exc:
            last_error = exc
            if attempt < _MAX_RETRIES:
                wait = _BASE_BACKOFF_SECONDS * (2 ** (attempt - 1))
                logger.warning(
                    "Attempt %d failed (%s). Retrying in %.1fs …",
                    attempt,
                    exc,
                    wait,
                )
                time.sleep(wait)
            else:
                logger.error("All %d attempts exhausted for %s.", _MAX_RETRIES, ticker)

    raise RuntimeError(
        f"Failed to fetch data for '{ticker}' after {_MAX_RETRIES} attempts: "
        f"{last_error}"
    )


# ---------------------------------------------------------------------------
# Main entry-point
# ---------------------------------------------------------------------------

def fetch_ohlcv(
    ticker: str,
    start: str,
    end: str,
    interval: str = "1d",
    exchange: Optional[str] = None,
    validate: bool = True,
) -> pd.DataFrame:
    """Resolve ticker, read or populate Parquet cache, validate, and return OHLCV DataFrame."""
    # --- Validate interval ---------------------------------------------------
    if interval not in _VALID_INTERVALS:
        raise ValueError(
            f"Unsupported interval '{interval}'. "
            f"Must be one of: {', '.join(sorted(_VALID_INTERVALS))}."
        )

    # --- Resolve ticker -------------------------------------------------------
    resolved = resolve_ticker(ticker, exchange)
    initial_resolved = resolved

    # --- Check cache ----------------------------------------------------------
    cached_df = get_cached(resolved, interval, start, end)
    if cached_df is not None:
        logger.info("Returning cached data for %s.", resolved)
        return cached_df

    # --- Download -------------------------------------------------------------
    try:
        df = _download_ohlcv(resolved, start, end, interval)
    except Exception as exc:
        df = None
        # Fallback 1: Try NSE suffix if no exchange is given and no dot is present in ticker
        if not exchange and "." not in resolved and resolved.isalpha() and resolved.isupper() and len(resolved) >= 4:
            alt_ticker = resolved + ".NS"
            try:
                logger.info("Failed to download '%s'. Retrying with '.NS' suffix: '%s'", resolved, alt_ticker)
                df = _download_ohlcv(alt_ticker, start, end, interval)
                resolved = alt_ticker
            except Exception:
                df = None

        # Fallback 2: Try Yahoo search autocomplete/fuzzy resolution
        if df is None and not exchange:
            fuzzy_resolved = resolve_ticker_fuzzy(resolved)
            if fuzzy_resolved != resolved:
                try:
                    logger.info("Failed to download '%s'. Retrying fuzzy resolved: '%s'", resolved, fuzzy_resolved)
                    df = _download_ohlcv(fuzzy_resolved, start, end, interval)
                    resolved = fuzzy_resolved
                except Exception:
                    df = None

        if df is None:
            raise exc

    # --- Validate -------------------------------------------------------------
    warnings: list[str] = []
    if validate:
        df, warnings = validate_ohlcv(df)
        for w in warnings:
            logger.warning("[validation] %s", w)

    # --- Cache ----------------------------------------------------------------
    set_cache(resolved, interval, start, end, df)
    if initial_resolved != resolved:
        set_cache(initial_resolved, interval, start, end, df)

    return df
