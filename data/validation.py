"""
Data quality checks for OHLCV DataFrames.

``validate_ohlcv`` runs a battery of integrity checks and returns a
cleaned DataFrame alongside a list of human-readable warning strings.

Checks performed (in order):
  1. Duplicate index removal
  2. Zero / negative price removal
  3. OHLC relationship violations (high < low, etc.)
  4. Missing-date gap detection with forward-fill for small gaps (≤ 3 bars)
  5. Zero-volume day warnings
  6. Minimum data length enforcement (≥ 30 bars)
"""

import logging
from typing import List, Tuple

import pandas as pd

logger = logging.getLogger(__name__)

# Minimum number of bars required for meaningful analysis
_MIN_BARS = 30

# Maximum consecutive missing dates that will be forward-filled
_MAX_FFILL_GAP = 3


def _check_duplicates(df: pd.DataFrame, warnings: List[str]) -> pd.DataFrame:
    """Remove duplicate index entries and warn."""
    dupes = df.index.duplicated(keep="first")
    n_dupes = dupes.sum()
    if n_dupes > 0:
        warnings.append(f"Removed {n_dupes} duplicate date(s).")
        logger.warning("Removed %d duplicate date(s).", n_dupes)
        df = df[~dupes]
    return df


def _check_zero_negative_prices(df: pd.DataFrame, warnings: List[str]) -> pd.DataFrame:
    """Drop rows where any OHLC price is zero or negative."""
    price_cols = ["open", "high", "low", "close"]
    present_cols = [c for c in price_cols if c in df.columns]

    if not present_cols:
        return df

    bad_mask = (df[present_cols] <= 0).any(axis=1)
    n_bad = bad_mask.sum()
    if n_bad > 0:
        warnings.append(
            f"Removed {n_bad} row(s) with zero or negative prices."
        )
        logger.warning("Removed %d row(s) with zero/negative prices.", n_bad)
        df = df[~bad_mask]
    return df


def _check_ohlc_relationships(df: pd.DataFrame, warnings: List[str]) -> pd.DataFrame:
    """
    Remove rows that violate OHLC constraints:
      - high must be >= low
      - high must be >= open and close
      - low  must be <= open and close
    """
    required = {"open", "high", "low", "close"}
    if not required.issubset(df.columns):
        return df

    violation_mask = (
        (df["high"] < df["low"])
        | (df["high"] < df["open"])
        | (df["high"] < df["close"])
        | (df["low"] > df["open"])
        | (df["low"] > df["close"])
    )
    n_violations = violation_mask.sum()
    if n_violations > 0:
        warnings.append(
            f"Removed {n_violations} row(s) with OHLC relationship violations "
            "(e.g. high < low)."
        )
        logger.warning(
            "Removed %d row(s) with OHLC relationship violations.", n_violations
        )
        df = df[~violation_mask]
    return df


def _check_gaps(df: pd.DataFrame, warnings: List[str]) -> pd.DataFrame:
    """
    Detect missing-date gaps in a datetime-indexed DataFrame.

    * Small gaps (≤ ``_MAX_FFILL_GAP`` consecutive days) are forward-filled.
    * Larger gaps are reported as warnings but left as-is.
    """
    if not isinstance(df.index, pd.DatetimeIndex):
        return df

    if len(df) < 2:
        return df

    # Infer the expected frequency from the median time delta
    deltas = df.index.to_series().diff().dropna()
    if deltas.empty:
        return df

    median_delta = deltas.median()

    # Build a complete date range at the inferred frequency
    full_idx = pd.date_range(start=df.index.min(), end=df.index.max(), freq=median_delta)
    missing = full_idx.difference(df.index)

    # Exclude weekend days (Saturday and Sunday) from missing gaps for daily data
    if median_delta >= pd.Timedelta(days=1) and median_delta < pd.Timedelta(days=2):
        missing = missing[missing.weekday < 5]

    if len(missing) == 0:
        return df

    # Identify contiguous runs of missing dates
    missing_series = pd.Series(missing, name="date")
    gaps = missing_series.diff()
    # A new gap starts whenever the difference exceeds the median delta
    gap_groups = (gaps > median_delta * 1.5).cumsum()

    small_gap_dates = []
    large_gaps: list[str] = []

    for _, group in missing_series.groupby(gap_groups):
        gap_len = len(group)
        if gap_len <= _MAX_FFILL_GAP:
            small_gap_dates.extend(group.tolist())
        else:
            start_dt = group.iloc[0].strftime("%Y-%m-%d")
            end_dt = group.iloc[-1].strftime("%Y-%m-%d")
            large_gaps.append(f"{start_dt} to {end_dt} ({gap_len} bars)")

    # Forward-fill small gaps by reindexing
    if small_gap_dates:
        small_gap_idx = pd.DatetimeIndex(small_gap_dates)
        new_idx = df.index.union(small_gap_idx).sort_values()
        df = df.reindex(new_idx)
        df = df.ffill(limit=_MAX_FFILL_GAP)
        df.index.name = "date"
        warnings.append(
            f"Forward-filled {len(small_gap_dates)} small gap(s) (≤ {_MAX_FFILL_GAP} bars each)."
        )
        logger.info("Forward-filled %d small gap bar(s).", len(small_gap_dates))

    if large_gaps:
        gap_desc = "; ".join(large_gaps)
        warnings.append(f"Large date gaps detected (not filled): {gap_desc}.")
        logger.warning("Large date gaps: %s", gap_desc)

    return df


def _check_zero_volume(df: pd.DataFrame, warnings: List[str]) -> pd.DataFrame:
    """Warn about rows with zero volume (but do not remove them)."""
    if "volume" not in df.columns:
        return df

    n_zero = (df["volume"] == 0).sum()
    if n_zero > 0:
        warnings.append(f"{n_zero} row(s) have zero volume.")
        logger.warning("%d row(s) have zero volume.", n_zero)
    return df


def _check_min_length(df: pd.DataFrame, warnings: List[str]) -> pd.DataFrame:
    """
    Raise a ``ValueError`` if fewer than ``_MIN_BARS`` rows remain.

    This check runs last so that all cleaning steps have already been
    applied before the length is evaluated.
    """
    if len(df) < _MIN_BARS:
        msg = (
            f"Insufficient data: only {len(df)} bar(s) remaining after "
            f"cleaning (minimum required: {_MIN_BARS})."
        )
        warnings.append(msg)
        logger.error(msg)
        raise ValueError(msg)
    return df


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def validate_ohlcv(df: pd.DataFrame) -> Tuple[pd.DataFrame, List[str]]:
    """Run OHLCV data-quality checks and return `(cleaned_df, warnings)` (requires >= 30 bars)."""
    warnings: List[str] = []

    # Work on a copy to avoid mutating the caller's data
    df = df.copy()

    # Ensure the index is a DatetimeIndex for gap analysis
    if not isinstance(df.index, pd.DatetimeIndex):
        try:
            df.index = pd.to_datetime(df.index)
        except Exception:
            warnings.append("Could not convert index to DatetimeIndex; gap checks skipped.")

    df = df.sort_index()

    # Run checks in logical order
    df = _check_duplicates(df, warnings)
    df = _check_zero_negative_prices(df, warnings)
    df = _check_ohlc_relationships(df, warnings)
    df = _check_gaps(df, warnings)
    df = _check_zero_volume(df, warnings)
    df = _check_min_length(df, warnings)

    if not warnings:
        logger.info("Validation passed with no warnings (%d rows).", len(df))

    return df, warnings
