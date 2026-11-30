"""GDELT DOC 2.0 tone adapter (keyless) — web-wide news tone per query.

``mode=timelinetone`` returns one average-tone value per day over the
requested window; we distill it to "last 30d average vs prior 60d average"
so the scorecard context and the AI digest get a stable, falsifiable
signal instead of a headline count. Cached 12h; a process-wide 6s
throttle honors GDELT's "one request per 5 seconds" politeness rule when
several symbols score back-to-back.
"""

from __future__ import annotations

import logging
import threading
import time

import requests

from data.macro_market_data import _cache_get, _cache_put

logger = logging.getLogger(__name__)

GDELT_DOC_URL = "https://api.gdeltproject.org/api/v2/doc/doc"
_MIN_INTERVAL = 6.0
_last_call = 0.0
_throttle = threading.Lock()


def _norm_date(raw: str) -> str:
    """GDELT stamps points ``20260815T000000Z``; ISO ``2026-08-15`` also
    appears depending on endpoint vintage — normalize both to ISO."""
    raw = str(raw or "")
    if len(raw) >= 16 and raw[8] == "T":
        return f"{raw[0:4]}-{raw[4:6]}-{raw[6:8]}"
    return raw[:10]


def fetch_tone(query: str, *, timespan: str = "90d") -> dict | None:
    """Web tone for ``query`` (e.g. ``"AAPL"`` or ``"bitcoin"``).

    Returns {avg_30d, avg_prior_60d, n_days} or None on any failure /
    empty window. Tone is GDELT's −100..+100 average document tone.
    """
    key = f"gdelt:{query.lower()}:{timespan}"
    _cache = _cache_get(key, 12)
    if _cache is not None:
        return _cache

    global _last_call
    with _throttle:
        wait = _MIN_INTERVAL - (time.monotonic() - _last_call)
        if wait > 0:
            time.sleep(wait)
        _last_call = time.monotonic()
        try:
            resp = requests.get(GDELT_DOC_URL, params={
                "query": query, "mode": "timelinetone",
                "timespan": timespan, "format": "json",
            }, timeout=15.0, headers={"User-Agent": "quantneeti-research/1.0"})
            resp.raise_for_status()
            payload = resp.json() or {}
        except Exception as exc:
            logger.info("gdelt tone unavailable for %s: %s", query, exc)
            return None

    points: list[tuple[str, float]] = []
    for series in payload.get("timeline") or []:
        for p in series.get("data") or []:
            try:
                points.append((_norm_date(p.get("date")), float(p.get("value"))))
            except (TypeError, ValueError):
                continue
    if not points:
        return None
    points.sort(key=lambda x: x[0])
    cutoff30 = points[-1][0]
    # split: the last 30 calendar days vs everything before (strict >, so a
    # run of consecutive daily points yields exactly 30 in the recent bucket)
    try:
        from datetime import date, timedelta

        split = (date.fromisoformat(cutoff30) - timedelta(days=30)).isoformat()
    except ValueError:
        split = points[max(0, len(points) - 30)][0]
    recent = [v for d, v in points if d > split]
    prior = [v for d, v in points if d <= split]
    if not recent:
        return None
    out = {
        "avg_30d": round(sum(recent) / len(recent), 2),
        "avg_prior_60d": round(sum(prior) / len(prior), 2) if prior else None,
        "n_days": len(points),
        "as_of": cutoff30,
    }
    _cache_put(key, out)
    return out


def tone_for_symbol(symbol: str) -> dict | None:
    """Equity-scorecard hook: quoted-ticker query, sourcelang-agnostic."""
    return fetch_tone(f'"{(symbol or "").strip().upper()}"')
