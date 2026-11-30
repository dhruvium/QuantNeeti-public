"""
Lightweight SQLite-backed OHLC candle store.

Stores fetched candle data incrementally so that intraday data (which
Yahoo Finance limits to the last 60 days per request) can accumulate
over time.  On subsequent refreshes only *new* candles are downloaded,
and older candles are served from the local store.

All functions use the project's main ``quant_lab.sqlite3`` database.
"""

import logging
import os
import sqlite3
from pathlib import Path
from typing import Optional

import pandas as pd

logger = logging.getLogger(__name__)

# Same resolution as core.utils.DATABASE_PATH (honours QUANT_LAB_DB) so the
# candle store always lands in the same file as the rest of the app.
DATABASE_PATH = Path(os.environ.get(
    "QUANT_LAB_DB",
    Path(__file__).resolve().parent.parent / "instance" / "quant_lab.sqlite3",
))


def _conn() -> sqlite3.Connection:
    DATABASE_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(DATABASE_PATH), timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    return conn


def init_ohlc_store() -> None:
    """Create the ``ohlc_candles`` table if it does not exist."""
    with _conn() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS ohlc_candles (
                symbol   TEXT NOT NULL,
                interval TEXT NOT NULL,
                datetime TEXT NOT NULL,
                open     REAL NOT NULL,
                high     REAL NOT NULL,
                low      REAL NOT NULL,
                close    REAL NOT NULL,
                volume   REAL NOT NULL DEFAULT 0,
                PRIMARY KEY (symbol, interval, datetime)
            )
        """)
        # Speed up lookups by symbol+interval (covering index)
        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_ohlc_sym_int
            ON ohlc_candles (symbol, interval, datetime)
        """)
    logger.info("ohlc_candles table ready.")


def get_stored_candles(
    symbol: str,
    interval: str,
    limit: int = 0,
) -> pd.DataFrame:
    """
    Return stored candles as a DataFrame sorted by datetime ascending.

    Args:
        symbol: Ticker symbol (e.g. ``"TSLA"``).
        interval: Bar interval string (e.g. ``"30m"``, ``"1d"``).
        limit: If > 0, return only the most recent *limit* candles.

    Returns:
        DataFrame with columns ``[datetime, open, high, low, close, volume]``
        and a ``DatetimeIndex`` named ``"date"``, or an empty DataFrame.
    """
    query = """
        SELECT datetime, open, high, low, close, volume
        FROM ohlc_candles
        WHERE symbol = ? AND interval = ?
        ORDER BY datetime ASC
    """
    params: list = [symbol, interval]
    if limit > 0:
        # Sub-query to get only the last N rows
        query = """
            SELECT * FROM (
                SELECT datetime, open, high, low, close, volume
                FROM ohlc_candles
                WHERE symbol = ? AND interval = ?
                ORDER BY datetime DESC
                LIMIT ?
            ) sub ORDER BY datetime ASC
        """
        params.append(limit)

    with _conn() as conn:
        rows = conn.execute(query, params).fetchall()

    if not rows:
        return pd.DataFrame()

    data = [dict(r) for r in rows]
    df = pd.DataFrame(data)
    df["datetime"] = pd.to_datetime(df["datetime"])
    df = df.set_index("datetime")
    df.index.name = "date"
    return df


def get_latest_date(symbol: str, interval: str) -> Optional[str]:
    """
    Return the ISO-formatted datetime string of the most recent stored
    candle, or ``None`` if no data exists for this symbol+interval.
    """
    with _conn() as conn:
        row = conn.execute(
            "SELECT MAX(datetime) as latest FROM ohlc_candles WHERE symbol = ? AND interval = ?",
            (symbol, interval),
        ).fetchone()
    return row["latest"] if row and row["latest"] else None


def get_candle_count(symbol: str, interval: str) -> int:
    """Return the number of stored candles for a symbol+interval pair."""
    with _conn() as conn:
        row = conn.execute(
            "SELECT COUNT(*) as cnt FROM ohlc_candles WHERE symbol = ? AND interval = ?",
            (symbol, interval),
        ).fetchone()
    return row["cnt"] if row else 0


def upsert_candles(symbol: str, interval: str, df: pd.DataFrame) -> int:
    """
    Insert or update candles from a DataFrame into the store.

    The DataFrame is expected to have a ``DatetimeIndex`` (named
    ``"date"`` or similar) and columns ``open, high, low, close, volume``.

    Returns:
        Number of rows upserted.
    """
    if df is None or df.empty:
        return 0

    df = df.copy()
    # Ensure we have a datetime column from the index
    if "datetime" not in df.columns:
        df = df.reset_index()
        # Find the datetime column (could be "date", "datetime", or index name)
        dt_col = None
        for candidate in ["datetime", "date", "Date", "Datetime"]:
            if candidate in df.columns:
                dt_col = candidate
                break
        if dt_col is None:
            dt_col = df.columns[0]
        df = df.rename(columns={dt_col: "datetime"})

    df["datetime"] = pd.to_datetime(df["datetime"]).dt.strftime("%Y-%m-%d %H:%M:%S")

    required = {"datetime", "open", "high", "low", "close"}
    if not required.issubset(set(df.columns)):
        logger.warning("upsert_candles: missing required columns %s", required - set(df.columns))
        return 0

    if "volume" not in df.columns:
        df["volume"] = 0.0

    rows = [
        (
            symbol,
            interval,
            row["datetime"],
            float(row["open"]),
            float(row["high"]),
            float(row["low"]),
            float(row["close"]),
            float(row.get("volume", 0) or 0),
        )
        for _, row in df.iterrows()
    ]

    with _conn() as conn:
        conn.executemany(
            """
            INSERT INTO ohlc_candles (symbol, interval, datetime, open, high, low, close, volume)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(symbol, interval, datetime)
            DO UPDATE SET open=excluded.open, high=excluded.high,
                          low=excluded.low, close=excluded.close,
                          volume=excluded.volume
            """,
            rows,
        )

    logger.info("Upserted %d candles for %s @ %s", len(rows), symbol, interval)
    return len(rows)
