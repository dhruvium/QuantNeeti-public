"""
Parquet-based file caching layer for OHLCV data.

Stores fetched market data as Parquet files to avoid redundant API calls.
Cache entries auto-expire based on data frequency:
  - Daily/weekly/monthly data: 24 hours
  - Intraday data (1h, 30m, 15m, 5m): 1 hour
"""

import re
import time
import logging
from pathlib import Path
from typing import Optional

import pandas as pd

logger = logging.getLogger(__name__)

# Cache root lives inside the project directory
_CACHE_DIR = Path(__file__).resolve().parent.parent / "cache"

# Intervals considered intraday (shorter expiry)
_INTRADAY_INTERVALS = {"1h", "5m", "15m", "30m"}

# Expiry durations in seconds
_DAILY_EXPIRY_SECONDS = 24 * 60 * 60   # 24 hours
_INTRADAY_EXPIRY_SECONDS = 60 * 60     # 1 hour


def _sanitize(value: str) -> str:
    """Replace characters that are unsafe in filenames."""
    return re.sub(r"[^A-Za-z0-9_\-]", "_", value)


def _cache_key(ticker: str, interval: str, start: str, end: str) -> str:
    """
    Build the Parquet filename used as the cache key.

    Format: ``{ticker}_{interval}_{start}_{end}.parquet``

    Args:
        ticker: Ticker symbol (may include exchange suffix).
        interval: Data interval string (e.g. '1d', '5m').
        start: Start date string.
        end: End date string.

    Returns:
        Sanitized filename string.
    """
    parts = [_sanitize(ticker), _sanitize(interval), _sanitize(start), _sanitize(end)]
    return f"{'_'.join(parts)}.parquet"


def _expiry_seconds(interval: str) -> int:
    """Return the cache TTL in seconds for a given interval."""
    return _INTRADAY_EXPIRY_SECONDS if interval in _INTRADAY_INTERVALS else _DAILY_EXPIRY_SECONDS


def _is_expired(filepath: Path, interval: str) -> bool:
    """
    Check whether a cached file has exceeded its TTL.

    Args:
        filepath: Path to the Parquet file.
        interval: Data interval used to determine expiry window.

    Returns:
        True if the file is older than the allowed TTL.
    """
    if not filepath.exists():
        return True
    age = time.time() - filepath.stat().st_mtime
    return age > _expiry_seconds(interval)


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def get_cached(
    ticker: str,
    interval: str,
    start: str,
    end: str,
) -> Optional[pd.DataFrame]:
    """
    Retrieve cached OHLCV data if it exists and has not expired.

    Args:
        ticker: Ticker symbol.
        interval: Bar interval (e.g. '1d', '5m').
        start: Start date string.
        end: End date string.

    Returns:
        A pandas DataFrame read from Parquet, or ``None`` if the cache
        entry is missing or expired.
    """
    filepath = _CACHE_DIR / _cache_key(ticker, interval, start, end)

    if not filepath.exists():
        # set_cache falls back to a .csv when pyarrow is unavailable; without
        # this check those entries were unreadable dead files and every call
        # re-downloaded (Aug 2026).
        csv_path = filepath.with_suffix(".csv")
        if csv_path.exists() and not _is_expired(csv_path, interval):
            try:
                df = pd.read_csv(csv_path, index_col=0, parse_dates=True)
                df.index.name = "date"
                logger.info("Cache HIT (CSV fallback): %s (%d rows)", csv_path.name, len(df))
                return df
            except Exception as csv_exc:
                logger.warning("CSV fallback read failed %s: %s", csv_path.name, csv_exc)
        logger.debug("Cache MISS (not found): %s", filepath.name)
        return None

    if _is_expired(filepath, interval):
        logger.debug("Cache MISS (expired): %s", filepath.name)
        try:
            filepath.unlink()
        except OSError:
            pass
        return None

    try:
        df = pd.read_parquet(filepath)
        logger.info("Cache HIT: %s (%d rows)", filepath.name, len(df))
        return df
    except ImportError:
        # pyarrow missing — try CSV fallback
        csv_path = filepath.with_suffix(".csv")
        if csv_path.exists() and not _is_expired(csv_path, interval):
            try:
                df = pd.read_csv(csv_path, index_col=0, parse_dates=True)
                df.index.name = "date"
                logger.info("Cache HIT (CSV fallback): %s (%d rows)", csv_path.name, len(df))
                return df
            except Exception as csv_exc:
                logger.warning("CSV fallback read failed %s: %s", csv_path.name, csv_exc)
        return None
    except Exception as exc:
        logger.warning("Failed to read cache file %s: %s", filepath.name, exc)
        return None


def set_cache(
    ticker: str,
    interval: str,
    start: str,
    end: str,
    df: pd.DataFrame,
) -> None:
    """
    Write a DataFrame to the Parquet cache.

    Creates the cache directory if it does not already exist.

    Args:
        ticker: Ticker symbol.
        interval: Bar interval.
        start: Start date string.
        end: End date string.
        df: OHLCV DataFrame to persist.
    """
    _CACHE_DIR.mkdir(parents=True, exist_ok=True)
    filepath = _CACHE_DIR / _cache_key(ticker, interval, start, end)

    try:
        # Convert pandas extension dtypes (nullable Int64, ArrowDtype, etc.)
        # to plain numpy dtypes so pyarrow can serialise them safely.
        # Copy the DataFrame to avoid mutating the caller's object.
        safe = df.copy()
        for col in safe.columns:
            col_dtype = safe[col].dtype
            if hasattr(col_dtype, "numpy_dtype"):
                # e.g. ArrowDtype, nullable Int64/Float64
                safe[col] = safe[col].astype(col_dtype.numpy_dtype)
            elif str(col_dtype) in ("Int64", "Float64", "boolean", "string"):
                # Older-style pandas nullable extension types
                safe[col] = safe[col].astype(
                    {"Int64": "int64", "Float64": "float64", "boolean": "bool", "string": "object"}[str(col_dtype)]
                )

        safe.to_parquet(filepath, engine="pyarrow")
        logger.info("Cache SET: %s (%d rows)", filepath.name, len(safe))
    except ImportError:
        # pyarrow missing — fall back to CSV
        csv_path = filepath.with_suffix(".csv")
        try:
            safe.to_csv(csv_path)
            logger.info("Cache SET (CSV fallback): %s (%d rows)", csv_path.name, len(safe))
        except Exception as csv_exc:
            logger.error("CSV fallback write failed %s: %s", csv_path.name, csv_exc)
    except Exception as exc:
        logger.error("Failed to write cache file %s: %s", filepath.name, exc)


def invalidate(ticker: Optional[str] = None) -> int:
    """
    Remove cached Parquet files.

    Args:
        ticker: If provided, only files whose name starts with the
                sanitized ticker are removed.  If ``None``, **all**
                cached files are deleted.

    Returns:
        Number of files removed.
    """
    if not _CACHE_DIR.exists():
        return 0

    prefix = _sanitize(ticker) + "_" if ticker else None
    removed = 0

    for filepath in _CACHE_DIR.glob("*.parquet"):
        if prefix is None or filepath.name.startswith(prefix):
            try:
                filepath.unlink()
                removed += 1
                logger.debug("Invalidated: %s", filepath.name)
            except OSError as exc:
                logger.warning("Could not remove %s: %s", filepath.name, exc)

    logger.info(
        "Invalidated %d cache file(s)%s",
        removed,
        f" for ticker '{ticker}'" if ticker else "",
    )
    return removed
