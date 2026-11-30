"""OHLCV cache fallback tests (Aug 2026).

pyarrow was missing from the venv, so set_cache() silently wrote .csv
fallbacks while get_cached() only ever looked for .parquet — every cache
entry was a dead file and every call re-downloaded. Pins: the CSV fallback
is readable when the parquet file is absent, and the parquet round-trip
preserves the DatetimeIndex.
"""
from __future__ import annotations

import pandas as pd


def _frame(n: int = 40) -> pd.DataFrame:
    idx = pd.bdate_range("2024-01-01", periods=n, name="date")
    return pd.DataFrame({
        "open": [10.0] * n, "high": [10.0] * n, "low": [10.0] * n,
        "close": [10.0] * n, "volume": [1_000_000.0] * n,
    }, index=idx)


def test_csv_fallback_readable_when_parquet_missing(tmp_path, monkeypatch):
    from data import cache

    monkeypatch.setattr(cache, "_CACHE_DIR", tmp_path)
    df = _frame()
    # Simulate the pyarrow-missing write side: CSV only, no .parquet.
    csv_path = tmp_path / "AAPL_1d_2024-01-01_2024-02-23.csv"
    df.to_csv(csv_path)

    out = cache.get_cached("AAPL", "1d", "2024-01-01", "2024-02-23")
    assert out is not None, "CSV fallback must be readable when .parquet is absent"
    assert isinstance(out.index, pd.DatetimeIndex)
    assert list(out.columns) == ["open", "high", "low", "close", "volume"]


def test_parquet_round_trip_preserves_datetimeindex(tmp_path, monkeypatch):
    from data import cache

    monkeypatch.setattr(cache, "_CACHE_DIR", tmp_path)
    df = _frame()
    cache.set_cache("AAPL", "1d", "2024-01-01", "2024-02-23", df)
    assert (tmp_path / "AAPL_1d_2024-01-01_2024-02-23.parquet").exists()

    out = cache.get_cached("AAPL", "1d", "2024-01-01", "2024-02-23")
    assert out is not None
    assert isinstance(out.index, pd.DatetimeIndex)
    assert len(out) == len(df)
