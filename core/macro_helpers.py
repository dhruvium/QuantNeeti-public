"""Macro Economics data pipeline with TTL caching, single-flight locking, and JSON seed fallbacks."""

from __future__ import annotations

import datetime as dt
import html.parser
import json
import logging
import os
import re
import threading
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor, as_completed

import requests

from config.macro_catalog import MACRO_GROUPS as MACRO_CATALOG_GROUPS
from core.time_utils import utc_now_iso_with_offset

log = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

WGB_BASE = "https://www.worldgovernmentbonds.com/wp-json"
WGB_HEADERS = {
    "Origin": "https://www.worldgovernmentbonds.com",
    "Referer": "https://www.worldgovernmentbonds.com/sovereign-cds/",
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
}
WGB_TIMEOUT = 15
WGB_RETRIES = 2

FINNHUB_BASE = "https://finnhub.io/api/v1/calendar/economic"

FOREXFACTORY_BASE = "https://nfs.faireconomy.media"
FOREXFACTORY_FILES = ("ff_calendar_thisweek.json", "ff_calendar_nextweek.json")
FOREXFACTORY_TIMEOUT = 10
FOREXFACTORY_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
}

SEED_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "macro_data")

# TTLs (seconds) — one upstream call per dataset per window.
TTL_INDICATORS = 24 * 3600
TTL_CALENDAR = 12 * 3600
TTL_RATES = 12 * 3600
TTL_YIELDS = 12 * 3600
TTL_CDS = 24 * 3600
TTL_RATINGS = 7 * 24 * 3600

# Headline group matches the 8-card overview grid.
US_INDICATOR_MAP = MACRO_CATALOG_GROUPS[0]["series"]

# Central banks surfaced in the rates table (exact WGB country names).
MAJOR_CENTRAL_BANKS = [
    "United States", "Euro Area", "United Kingdom", "Japan", "China",
    "Australia", "Canada", "India", "Switzerland", "Mexico", "Brazil",
    "South Korea", "Russia",
]

# ISO 3166-1 alpha-2 codes by country name (WGB uses full names).
# Validated against the live ratings/yields tables at seed-harvest time.
COUNTRY_CODES = {
    "United States": "US", "United Kingdom": "GB", "Germany": "DE",
    "France": "FR", "Italy": "IT", "Spain": "ES", "Japan": "JP",
    "China": "CN", "India": "IN", "Brazil": "BR", "Mexico": "MX",
    "Canada": "CA", "Australia": "AU", "Switzerland": "CH", "Russia": "RU",
    "South Korea": "KR", "Euro Area": "EU", "Netherlands": "NL",
    "Sweden": "SE", "Norway": "NO", "Denmark": "DK", "Poland": "PL",
    "Turkey": "TR", "Indonesia": "ID", "South Africa": "ZA", "Greece": "GR",
    "Portugal": "PT", "Ireland": "IE", "Belgium": "BE", "Austria": "AT",
    "Finland": "FI", "New Zealand": "NZ", "Singapore": "SG", "Taiwan": "TW",
    "Thailand": "TH", "Malaysia": "MY", "Philippines": "PH", "Vietnam": "VN",
    "Argentina": "AR", "Chile": "CL", "Colombia": "CO", "Peru": "PE",
    "Egypt": "EG", "Nigeria": "NG", "Kenya": "KE", "Ghana": "GH",
    "Morocco": "MA", "Saudi Arabia": "SA", "UAE": "AE", "Qatar": "QA",
    "Israel": "IL", "Hungary": "HU", "Czech Republic": "CZ", "Romania": "RO",
    "Bulgaria": "BG", "Ukraine": "UA", "Iceland": "IS", "Croatia": "HR",
    "Slovenia": "SI", "Slovakia": "SK", "Estonia": "EE", "Latvia": "LV",
    "Lithuania": "LT", "Luxembourg": "LU", "Malta": "MT", "Cyprus": "CY",
    "Hong Kong": "HK", "Pakistan": "PK", "Bangladesh": "BD", "Sri Lanka": "LK",
    "Kazakhstan": "KZ", "Jordan": "JO", "Bahrain": "BH", "Kuwait": "KW",
    "Oman": "OM", "Lebanon": "LB", "Tunisia": "TN", "Senegal": "SN",
    "Paraguay": "PY", "Uruguay": "UY", "Ecuador": "EC", "El Salvador": "SV",
    "Guatemala": "GT", "Honduras": "HN", "Jamaica": "JM",
    "Trinidad and Tobago": "TT", "Costa Rica": "CR", "Panama": "PA",
    "Mauritius": "MU", "Botswana": "BW", "Zambia": "ZM",
    "Namibia": "NA", "Serbia": "RS", "Uganda": "UG", "Venezuela": "VE",
}

# Canonical consensus tier values (mirrors _consensus_tier output; single
# source of truth used by the API blueprint's ?tier= filter).
RATING_TIERS = {"prime", "high", "upper-med", "lower-med", "spec", "high-spec", "junk", "unknown"}

# Central banks WGB does not publish a row for (kept static; seed + live supplement).
CB_STATIC_SUPPLEMENT = {
    "Euro Area": {"country": "Euro Area", "code": "EU", "rate": 1.90,
                  "chg_bp": -25, "updated": "Jun/26"},
}

# Cell values that are table headers, never countries.
_HEADER_LIKE = {"country", "country▴", "spread vs", "rating", "yield curves",
                "5 years credit default swaps", "last update", ""}

# Region display names for calendar ISO codes.
_REGION_NAMES = {
    "US": "United States", "EU": "Euro Area", "GB": "United Kingdom",
    "JP": "Japan", "DE": "Germany", "FR": "France", "IT": "Italy",
    "ES": "Spain", "CN": "China", "IN": "India", "BR": "Brazil",
    "MX": "Mexico", "CA": "Canada", "AU": "Australia", "CH": "Switzerland",
    "RU": "Russia", "TR": "Turkey", "KR": "South Korea", "ZA": "South Africa",
    "AR": "Argentina", "ID": "Indonesia", "NL": "Netherlands", "SE": "Sweden",
    "NO": "Norway", "DK": "Denmark", "PL": "Poland", "GR": "Greece",
    "PT": "Portugal", "IE": "Ireland", "BE": "Belgium", "AT": "Austria",
    "FI": "Finland", "SG": "Singapore", "TW": "Taiwan", "TH": "Thailand",
    "MY": "Malaysia", "PH": "Philippines", "VN": "Vietnam", "CL": "Chile",
    "CO": "Colombia", "EG": "Egypt", "NG": "Nigeria", "KE": "Kenya",
    "SA": "Saudi Arabia", "QA": "Qatar", "IL": "Israel", "HU": "Hungary",
    "CZ": "Czechia", "RO": "Romania", "BG": "Bulgaria", "UA": "Ukraine",
    "HK": "Hong Kong", "PK": "Pakistan", "BD": "Bangladesh", "NZ": "New Zealand",
}

# Notational grade → numeric ladder (lower = better). Consensus = median of
# available agencies mapped back to the S&P-style ladder.
_GRADE_TO_NUM = {
    "AAA": 1, "AA+": 2, "AA": 3, "AA-": 4,
    "A+": 5, "A": 6, "A-": 7,
    "BBB+": 8, "BBB": 9, "BBB-": 10,
    "BB+": 11, "BB": 12, "BB-": 13,
    "B+": 14, "B": 15, "B-": 16,
    "CCC+": 17, "CCC": 18, "CCC-": 19,
    "CC": 20, "C": 21, "D": 22,
}
_NUM_TO_GRADE = {v: k for k, v in _GRADE_TO_NUM.items()}
# Moody's ladder maps onto the same numbers.
_MOODYS_TO_NUM = {
    "Aaa": 1, "Aa1": 2, "Aa2": 3, "Aa3": 4,
    "A1": 5, "A2": 6, "A3": 7,
    "Baa1": 8, "Baa2": 9, "Baa3": 10,
    "Ba1": 11, "Ba2": 12, "Ba3": 13,
    "B1": 14, "B2": 15, "B3": 16,
    "Caa1": 17, "Caa2": 18, "Caa3": 19,
    "Ca": 20, "C": 21,
}
# DBRS ladder (high/low sub-ranks collapse onto the same numbers).
_DBRS_TO_NUM = {
    "AAA": 1, "AA (high)": 2, "AA": 3, "AA (low)": 4,
    "A (high)": 5, "A": 6, "A (low)": 7,
    "BBB (high)": 8, "BBB": 9, "BBB (low)": 10,
    "BB (high)": 11, "BB": 12, "BB (low)": 13,
    "B (high)": 14, "B": 15, "B (low)": 16,
    "CCC": 17, "CC": 20, "C": 21, "D": 22,
}


# ---------------------------------------------------------------------------
# Small utilities
# ---------------------------------------------------------------------------

def _load_seed(name: str) -> dict:
    """Load a committed seed JSON from core/macro_data/."""
    path = os.path.join(SEED_DIR, name)
    with open(path, "r", encoding="utf-8") as fh:
        return json.load(fh)


def _round(value, ndigits: int = 2):
    if value is None:
        return None
    return round(float(value), ndigits)


def _redact_exc(exc: Exception) -> str:
    """Exception text with API keys stripped (requests errors embed the full
    request URL, including ``api_key``/``token`` query params)."""
    text = str(exc)
    text = re.sub(r"(?i)(api_key|token|apikey|access_token)=[^&\s\"']+", r"\1=REDACTED", text)
    return "%s: %s" % (type(exc).__name__, text)


# ---------------------------------------------------------------------------
# MacroCache — TTL + single-flight + stale-while-revalidate + failure cooldown
# ---------------------------------------------------------------------------

class MacroCache:
    """In-process TTL cache.

    * Single-flight: while one thread is running ``loader`` for a key, all
      other threads block on the key's lock and share the result — N
      concurrent requests cause exactly 1 upstream call per TTL window.
    * Stale-while-revalidate: if ``loader`` raises and a previous value
      exists, the stale value is served (with ``last_error`` recorded)
      instead of propagating the failure.
    * Failure cooldown: after a loader failure the key enters a 60s backoff
      during which requests serve the stale value (or raise fast) without
      re-hitting the dead upstream.
    """

    FAIL_COOLDOWN_SECONDS = 60

    def __init__(self):
        self._store: dict = {}
        self._locks: dict = {}
        self._fail_until: dict = {}
        self._guard = threading.Lock()

    def _lock_for(self, key: str) -> threading.Lock:
        with self._guard:
            return self._locks.setdefault(key, threading.Lock())

    def drop(self, key: str) -> None:
        with self._guard:
            self._store.pop(key, None)
            self._fail_until.pop(key, None)

    def get(self, key: str, ttl: float, loader) -> dict:
        """Return the cached value for ``key``, refreshing when expired.

        ``loader`` is a zero-arg callable returning the fresh payload.
        Raises only when the value is missing AND the loader fails.
        """
        now = time.time()
        entry = self._store.get(key)
        if entry and now - entry["ts"] < ttl:
            return entry["value"]
        if now < self._fail_until.get(key, 0):
            # Upstream is in failure cooldown — serve stale or fail fast.
            if entry:
                return entry["value"]
            raise RuntimeError("macro upstream %s in failure cooldown" % key)
        lock = self._lock_for(key)
        with lock:
            now = time.time()
            entry = self._store.get(key)
            if entry and now - entry["ts"] < ttl:
                return entry["value"]
            # Re-check cooldown under the lock: a thread that queued before a
            # loader failure must not run the loader again mid-cooldown.
            if now < self._fail_until.get(key, 0):
                if entry:
                    return entry["value"]
                raise RuntimeError("macro upstream %s in failure cooldown" % key)
            try:
                value = loader()
            except Exception as exc:
                log.warning("macro cache loader %s failed: %s", key, _redact_exc(exc))
                self._fail_until[key] = time.time() + self.FAIL_COOLDOWN_SECONDS
                if entry:
                    entry["last_error"] = _redact_exc(exc)
                    return entry["value"]
                raise
            self._fail_until.pop(key, None)
            self._store[key] = {"ts": time.time(), "value": value}
            return value

    def refresh(self, key: str, ttl: float, loader) -> dict:
        """Force a reload, bypassing the TTL.

        On loader failure the previous value is kept and served (the TTL
        entry is never dropped up-front), so a failed forced refresh serves
        the last-good payload — not the seed. Single-flight is preserved.
        """
        lock = self._lock_for(key)
        with lock:
            old = self._store.get(key)
            try:
                value = loader()
            except Exception as exc:
                log.warning("macro cache refresh %s failed: %s", key, _redact_exc(exc))
                self._fail_until[key] = time.time() + self.FAIL_COOLDOWN_SECONDS
                if old:
                    old["last_error"] = _redact_exc(exc)
                    return old["value"]
                raise
            self._fail_until.pop(key, None)
            self._store[key] = {"ts": time.time(), "value": value}
            return value


_CACHE = MacroCache()


def cached(key: str, ttl: float, loader, refresh: bool = False) -> dict:
    """Convenience wrapper: ``refresh=True`` bypasses the TTL while keeping
    the last-good value on loader failure (see ``MacroCache.refresh``)."""
    if refresh:
        return _CACHE.refresh(key, ttl, loader)
    return _CACHE.get(key, ttl, loader)


# ---------------------------------------------------------------------------
# Transforms
# ---------------------------------------------------------------------------

def yoy_pct(obs: list, months: int = 12):
    """Year-over-year % change of an index/level observation series.

    ``obs`` = list of {"date": "YYYY-MM-DD", "value": float} ascending.
    Returns (latest_yoy, change_pp) where change_pp is the pp difference vs
    the previous observation's YoY (None when not computable).
    """
    if not obs:
        return None, None
    latest = obs[-1]
    prior = _obs_n_months_earlier(obs, latest["date"], months)
    if prior is None or prior["value"] == 0:
        return None, None
    yoy_now = (latest["value"] / prior["value"] - 1.0) * 100.0
    change = None
    if len(obs) >= 2:
        prev_obs = obs[-2]
        prev_prior = _obs_n_months_earlier(obs, prev_obs["date"], months)
        if prev_prior is not None and prev_prior["value"] != 0:
            yoy_prev = (prev_obs["value"] / prev_prior["value"] - 1.0) * 100.0
            change = yoy_now - yoy_prev
    return _round(yoy_now, 2), _round(change, 2)


def _obs_n_months_earlier(obs: list, date_str: str, months: int):
    """Closest observation on or before ``date_str`` minus ``months``."""
    try:
        target = dt.date.fromisoformat(date_str)
    except (ValueError, TypeError):
        return None
    if months == 12:
        # Shift back a year. A Feb-29 release cannot map to Feb 29 of a
        # non-leap year (year-1 of a leap year is never leap), so clamp to
        # Feb 28 — the last valid day of that month.
        day = min(target.day, 28) if target.month == 2 else target.day
        target = target.replace(year=target.year - 1, day=day)
    else:
        target = target - dt.timedelta(days=30 * months)
    best = None
    for o in obs:
        try:
            d = dt.date.fromisoformat(o["date"])
        except (ValueError, TypeError):
            continue
        if d <= target:
            best = o
        else:
            break
    return best


def risk_tier(cds_bp):
    """CDS risk tier: HIGH ≥ 350, ELEVATED ≥ 200, MED ≥ 100, LOW < 100."""
    if cds_bp is None:
        return "LOW"
    if cds_bp >= 350:
        return "HIGH"
    if cds_bp >= 200:
        return "ELEVATED"
    if cds_bp >= 100:
        return "MED"
    return "LOW"


def _agency_num(agency: str, grade: str):
    if not grade or grade in ("-", "—", "NR", "n.a.", "n/a", "WR", "WD"):
        return None
    grade = grade.strip()
    if agency == "moodys":
        return _MOODYS_TO_NUM.get(grade)
    if agency == "dbrs":
        return _DBRS_TO_NUM.get(grade)
    return _GRADE_TO_NUM.get(grade)


def consensus_rating(sp=None, moodys=None, fitch=None, dbrs=None):
    """Median notational grade of the available agencies (S&P ladder)."""
    nums = []
    for agency, grade in (("sp", sp), ("moodys", moodys), ("fitch", fitch), ("dbrs", dbrs)):
        n = _agency_num(agency, grade)
        if n is not None:
            nums.append(n)
    if not nums:
        return None
    nums.sort()
    median = nums[len(nums) // 2] if len(nums) % 2 else (nums[len(nums) // 2 - 1] + nums[len(nums) // 2]) / 2.0
    return _NUM_TO_GRADE.get(int(round(median)))


def country_code(country: str):
    """ISO alpha-2 code for a WGB country name (None when unknown)."""
    if not country:
        return None
    return COUNTRY_CODES.get(country.strip())


def region_name(code: str) -> str:
    return _REGION_NAMES.get(code, code or "")


# ---------------------------------------------------------------------------
# FRED client
# ---------------------------------------------------------------------------

def fetch_fred_series(series_id: str, years: int | None = None,
                      units: str | None = None, frequency: str | None = None):
    """Live FRED client omitted in the public edition; callers use committed seed data."""
    return None


def build_us_indicators(refresh: bool = False) -> dict:
    """The 8-card US overview grid. source: "seed"."""
    return cached("us_indicators", TTL_INDICATORS, _load_us_indicators_live, refresh)


def _load_us_indicators_live() -> dict:
    raise RuntimeError("Live FRED indicator feed omitted in public edition")
    # Fetch the 8 series in parallel (worst case ~one timeout, not 8×) and
    # tolerate per-series failures by filling those slots from the seed.
    indicators_by_key = {}
    failures = []
    with ThreadPoolExecutor(max_workers=len(US_INDICATOR_MAP)) as pool:
        futures = {pool.submit(fetch_fred_series, spec["series"]): spec for spec in US_INDICATOR_MAP}
        for fut in as_completed(futures):
            spec = futures[fut]
            try:
                obs = fut.result()
            except Exception as exc:
                failures.append((spec["key"], type(exc).__name__))
                continue
            if not obs:
                failures.append((spec["key"], "no-data"))
                continue
            indicators_by_key[spec["key"]] = _indicator_from_obs(spec, obs)
    if failures:
        log.warning("macro FRED series failed, filling from seed: %s", failures)
    if not indicators_by_key:
        raise RuntimeError("all FRED series failed")
    seed_map = {row["key"]: row for row in _seed_us_indicators().get("indicators", [])}
    indicators = []
    for spec in US_INDICATOR_MAP:
        indicators.append(indicators_by_key.get(spec["key"]) or seed_map.get(spec["key"]))
    return {
        "updated_at": utc_now_iso_with_offset(),
        # Honest provenance: partial seed-fill is reported as "mixed".
        "source": "fred" if not failures else "mixed",
        "indicators": indicators,
    }


def _indicator_from_obs(spec: dict, obs: list) -> dict:
    kind = spec["kind"]
    latest = obs[-1]["value"]
    period = obs[-1]["date"]
    if kind == "yoy":
        value, change = yoy_pct(obs)
    elif kind == "m2":
        value = _round(latest / 1000.0, 2)  # billions → trillions
        change = yoy_pct(obs)[0]
    else:  # rate
        value = _round(latest, 2)
        change = _round(latest - obs[-2]["value"], 2) if len(obs) >= 2 else None
    return {
        "key": spec["key"],
        "name": spec["name"],
        "value": value,
        "change_pct": change,
        "unit": spec["unit"],
        "period": period,
    }


# ---------------------------------------------------------------------------
# Grouped series panels (config/macro_catalog.py)
# ---------------------------------------------------------------------------

_CATALOG_BY_ID = {g["id"]: g for g in MACRO_CATALOG_GROUPS}


def has_series_group(group_id: str) -> bool:
    """True when ``group_id`` exists in the macro catalog."""
    return group_id in _CATALOG_BY_ID


def series_groups_payload() -> dict:
    """Static group/series metadata for the frontend (no upstream calls)."""
    return {
        "updated_at": utc_now_iso_with_offset(),
        "source": "catalog",
        "groups": [
            {
                "id": g["id"],
                "label": g["label"],
                "series": [
                    {"key": s["key"], "name": s["name"], "unit": s["unit"], "kind": s["kind"]}
                    for s in g["series"]
                ],
            }
            for g in MACRO_CATALOG_GROUPS
        ],
    }


def build_series_group(group_id: str, refresh: bool = False) -> dict:
    """Live grouped panel: {"updated_at", "source", "group", "series"}.

    The headline group delegates to the legacy ``build_us_indicators`` fetch
    (one shared cache entry → the 8 headline series are only fetched once no
    matter which endpoint serves them); other groups fetch their own series.
    Raises KeyError for unknown groups (the API layer validates first) and
    RuntimeError when every series in the group fails (→ seed fallback).
    """
    group = _CATALOG_BY_ID.get(group_id)
    if group is None:
        raise KeyError(group_id)
    if group_id == "headline":
        payload = cached("us_indicators", TTL_INDICATORS, _load_us_indicators_live, refresh)
        kind_by_key = {s["key"]: s["kind"] for s in group["series"]}
        rows = [dict(row, kind=kind_by_key.get(row["key"])) for row in payload["indicators"]]
        return {
            "updated_at": payload["updated_at"],
            "source": payload["source"],
            "group": group_id,
            "series": rows,
        }
    return cached(
        "series_group_" + group_id,
        TTL_INDICATORS,
        lambda: _load_series_group_live(group),
        refresh,
    )


def seed_series_group(group_id: str) -> dict:
    """Seed fallback for a group. The headline 8 have a committed snapshot;
    the other groups carry NO fabricated data — they degrade to an empty
    list and the UI renders the section with a retry button."""
    group = _CATALOG_BY_ID.get(group_id)
    if group is None:
        raise KeyError(group_id)
    if group_id == "headline":
        payload = seed_us_indicators()
        kind_by_key = {s["key"]: s["kind"] for s in group["series"]}
        rows = [dict(row, kind=kind_by_key.get(row["key"])) for row in payload["indicators"]]
        return {
            "updated_at": payload["updated_at"],
            "source": "seed",
            "group": group_id,
            "series": rows,
        }
    return {"updated_at": utc_now_iso_with_offset(), "source": "seed", "group": group_id, "series": []}


def _load_series_group_live(group: dict) -> dict:
    specs = group["series"]
    rows_by_key = {}
    failures = []
    with ThreadPoolExecutor(max_workers=min(len(specs), 16)) as pool:
        futures = {pool.submit(fetch_fred_series, s["series"], s.get("years")): s for s in specs}
        for fut in as_completed(futures):
            spec = futures[fut]
            try:
                obs = fut.result()
            except Exception as exc:
                failures.append((spec["key"], type(exc).__name__))
                continue
            if not obs:
                failures.append((spec["key"], "no-data"))
                continue
            rows_by_key[spec["key"]] = _series_from_obs(spec, obs)
    if failures:
        log.warning("macro group %s: FRED series failed: %s", group["id"], failures)
    if not rows_by_key:
        raise RuntimeError("all series in group %s failed" % group["id"])
    # Failed slots stay in place as null rows (honest gaps, no fabricated data)
    series = [rows_by_key.get(s["key"]) or _null_series_row(s) for s in specs]
    return {
        "updated_at": utc_now_iso_with_offset(),
        # Honest provenance: partial failure is reported as "mixed".
        "source": "fred" if not failures else "mixed",
        "group": group["id"],
        "series": series,
    }


def _series_from_obs(spec: dict, obs: list) -> dict:
    kind = spec["kind"]
    scale = spec.get("scale", 1.0)
    latest = obs[-1]["value"]
    period = obs[-1]["date"]
    if kind == "yoy":
        value, change = yoy_pct(obs)
    elif kind == "m2":
        value = _round(latest * scale, 2)
        change = yoy_pct(obs)[0]
    else:  # rate
        value = _round(latest * scale, 2)
        change = _round((latest - obs[-2]["value"]) * scale, 2) if len(obs) >= 2 else None
    return {
        "key": spec["key"],
        "name": spec["name"],
        "value": value,
        "change_pct": change,
        "unit": spec["unit"],
        "period": period,
        "kind": kind,
    }


def _null_series_row(spec: dict) -> dict:
    return {
        "key": spec["key"],
        "name": spec["name"],
        "value": None,
        "change_pct": None,
        "unit": spec["unit"],
        "period": None,
        "kind": spec["kind"],
    }


# ---------------------------------------------------------------------------
# WorldGovernmentBonds client + parsers
# ---------------------------------------------------------------------------

def wgb_post_json(route: str, referer: str | None = None):
    """POST a WGB REST route (origin-checked) and return the JSON dict.

    Retries WGB_RETRIES times with backoff; raises on failure.
    """
    headers = dict(WGB_HEADERS)
    if referer:
        headers["Referer"] = referer
    url = f"{WGB_BASE}/{route}"
    last_exc = None
    for attempt in range(WGB_RETRIES + 1):
        try:
            resp = requests.post(url, data={}, headers=headers, timeout=WGB_TIMEOUT)
            if resp.status_code != 200:
                raise RuntimeError(f"WGB {route} HTTP {resp.status_code}")
            data = resp.json()
            if not data.get("success"):
                raise RuntimeError(f"WGB {route} success=false")
            return data
        except Exception as exc:
            last_exc = exc
            if attempt < WGB_RETRIES:
                time.sleep(0.5 * (attempt + 1))
    raise last_exc


class _WGBTableParser(html.parser.HTMLParser):
    """Collect <tr> rows of <td>/<th> text cells from an HTML table."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.rows: list = []
        self._row = None
        self._cell = None

    def handle_starttag(self, tag, attrs):
        if tag == "tr":
            self._row = []
        elif tag in ("td", "th") and self._row is not None:
            self._cell = []

    def handle_endtag(self, tag):
        if tag in ("td", "th") and self._cell is not None:
            self._row.append("".join(self._cell).strip())
            self._cell = None
        elif tag == "tr" and self._row is not None:
            self.rows.append(self._row)
            self._row = None

    def handle_data(self, data):
        if self._cell is not None:
            self._cell.append(data)


def parse_wgb_table(html_text: str) -> list:
    """Parse an HTML table into rows of stripped cell strings."""
    parser = _WGBTableParser()
    try:
        parser.feed(html_text or "")
    except Exception:
        return []
    return parser.rows


def _parse_pct(raw: str):
    """'0.378%' → 0.378 ; '4.35 %' → 4.35 ; anything else → None."""
    if not raw or "%" not in raw:
        return None
    m = re.search(r"[-+]?\d+(?:\.\d+)?", raw.replace(",", ""))
    return float(m.group(0)) if m else None


def _parse_bp(raw: str):
    """'-282.1 bp' → -282.1 ; '0 bp' → 0.0 ; 'n.a.' → None."""
    if not raw:
        return None
    m = re.search(r"[-+]?\d+(?:\.\d+)?", raw.replace(",", ""))
    return float(m.group(0)) if m else None


def _clean_country(name: str) -> str:
    """Normalize a raw WGB country cell: strip the (*) marker and drop
    diacritics so accented variants (e.g. "Perù") map to canonical codes."""
    cleaned = re.sub(r"\s*\(\*\)\s*$", "", (name or "").strip())
    return unicodedata.normalize("NFKD", cleaned).encode("ascii", "ignore").decode("ascii")


def _is_country_name(name: str) -> bool:
    """True when a table cell looks like a real country name, not a header."""
    cleaned = _clean_country(name).strip().lower()
    if cleaned in _HEADER_LIKE:
        return False
    return bool(re.match(r"^[a-zà-ÿ][a-zà-ÿ .'()\-]*$", cleaned))


# ---------------------------------------------------------------------------
# Yields (spread/v1/table-home + inverse/v1/main)
# ---------------------------------------------------------------------------

def build_sovereign_yields(refresh: bool = False) -> dict:
    """74-country 10Y/2Y/5Y yields + curve spreads. source: "wgb" | "seed"."""
    return cached("sovereign_yields", TTL_YIELDS, _load_yields_live, refresh)


def _load_yields_live() -> dict:
    home = wgb_post_json("spread/v1/table-home",
                         referer="https://www.worldgovernmentbonds.com/spread-historical-data/")
    inv = wgb_post_json("inverse/v1/main",
                        referer="https://www.worldgovernmentbonds.com/inverted-yield-curves/")
    home_rows = parse_wgb_table(home.get("html", ""))
    inv_rows = parse_wgb_table(inv.get("tableDetail", ""))

    # inverse: country → {spread_10_2_bp, spread_5_2_bp, spread_2_1_bp}
    curve_by_country = {}
    for row in inv_rows:
        if len(row) < 4 or not row[1]:
            continue
        country = _clean_country(row[1])
        curve_by_country[country] = {
            "spread_10_2_bp": _parse_bp(row[2]),
            "spread_5_2_bp": _parse_bp(row[3]),
            "spread_2_1_bp": _parse_bp(row[4]) if len(row) > 4 else None,
        }

    yields = []
    for row in home_rows:
        if len(row) < 6 or not _is_country_name(row[1]):
            continue
        country = _clean_country(row[1])
        yield_10y = _parse_pct(row[2])
        if yield_10y is None:
            continue
        curve = curve_by_country.get(country, {})
        spread_10_2 = curve.get("spread_10_2_bp")
        spread_5_2 = curve.get("spread_5_2_bp")
        # 2Y = 10Y − (10Y−2Y); 5Y = 2Y + (5Y−2Y) — both in percentage points.
        yield_2y = _round(yield_10y - spread_10_2 / 100.0, 3) if spread_10_2 is not None else None
        yield_5y = _round(yield_2y + spread_5_2 / 100.0, 3) if yield_2y is not None and spread_5_2 is not None else None
        yields.append({
            "country": country,
            "code": country_code(country),
            "yield_10y": _round(yield_10y, 3),
            "vs_us_bp": _parse_bp(row[4]) if len(row) > 4 else None,
            "vs_ger_bp": _parse_bp(row[3]) if len(row) > 3 else None,
            "yield_2y": yield_2y,
            "yield_5y": yield_5y,
            "curve": {
                "spread_10_2_bp": spread_10_2,
                "spread_5_2_bp": spread_5_2,
                "spread_2_1_bp": curve.get("spread_2_1_bp"),
            },
        })
    yields.sort(key=lambda r: r["yield_10y"] or 0.0, reverse=True)
    return {"updated_at": utc_now_iso_with_offset(), "source": "wgb", "yields": yields}


# ---------------------------------------------------------------------------
# Central bank rates (cbrates/v1/main)
# ---------------------------------------------------------------------------

def build_central_bank_rates(refresh: bool = False) -> dict:
    """Central bank policy rates for the majors. source: "wgb" | "seed"."""
    return cached("central_bank_rates", TTL_RATES, _load_cbrates_live, refresh)


def _load_cbrates_live() -> dict:
    data = wgb_post_json("cbrates/v1/main",
                         referer="https://www.worldgovernmentbonds.com/central-bank-rates/")
    rows = parse_wgb_table(data.get("rates", ""))
    by_country = {}
    for row in rows:
        if len(row) < 5 or not _is_country_name(row[1]):
            continue
        by_country[_clean_country(row[1])] = row
    rates = []
    for name in MAJOR_CENTRAL_BANKS:
        row = by_country.get(name)
        if not row:
            supplement = CB_STATIC_SUPPLEMENT.get(name)
            if supplement:
                rates.append(dict(supplement))
            continue
        rate = _parse_pct(row[2])
        chg = _parse_bp(row[3])
        rates.append({
            "country": name,
            "code": country_code(name),
            "rate": rate,
            "chg_bp": chg,
            "updated": row[4].strip(),
        })
    if len(rates) < 5:
        raise RuntimeError(f"cbrates parse produced only {len(rates)} majors")
    return {"updated_at": utc_now_iso_with_offset(), "source": "wgb", "rates": rates}


# ---------------------------------------------------------------------------
# CDS (cds/v1/main)
# ---------------------------------------------------------------------------

def build_cds_risk(refresh: bool = False) -> dict:
    """Sovereign 5Y CDS spreads + risk tiers. source: "wgb" | "seed"."""
    return cached("cds_risk", TTL_CDS, _load_cds_live, refresh)


def _load_cds_live() -> dict:
    data = wgb_post_json("cds/v1/main",
                         referer="https://www.worldgovernmentbonds.com/sovereign-cds/")
    rows = parse_wgb_table(data.get("table", ""))
    cds = []
    for row in rows:
        if len(row) < 4 or not _is_country_name(row[1]):
            continue
        cds_bp = _parse_bp(row[3])
        if cds_bp is None:
            continue
        country = _clean_country(row[1])
        cds.append({
            "country": country,
            "code": country_code(country),
            "cds_bp": _round(cds_bp, 1),
            "tier": risk_tier(cds_bp),
        })
    if not cds:
        raise RuntimeError("cds parse produced no rows")
    cds.sort(key=lambda r: r["cds_bp"] or 0.0, reverse=True)
    return {"updated_at": utc_now_iso_with_offset(), "source": "wgb", "cds": cds}


# ---------------------------------------------------------------------------
# Credit ratings (ratings/v1/main)
# ---------------------------------------------------------------------------

def build_ratings(refresh: bool = False) -> dict:
    """74-country S&P / Moody's / Fitch / DBRS + consensus. source: "wgb" | "seed"."""
    return cached("ratings", TTL_RATINGS, _load_ratings_live, refresh)


def _load_ratings_live() -> dict:
    data = wgb_post_json("ratings/v1/main",
                         referer="https://www.worldgovernmentbonds.com/world-credit-ratings/")
    rows = parse_wgb_table(data.get("table", ""))
    ratings = []
    for row in rows:
        if len(row) < 5 or not _is_country_name(row[1]):
            continue
        country = _clean_country(row[1])
        sp, moodys, fitch, dbrs = row[2], row[3], row[4], (row[5] if len(row) > 5 else None)
        agencies = {
            "sp": None if sp in ("-", "—") else sp,
            "moodys": None if moodys in ("-", "—") else moodys,
            "fitch": None if fitch in ("-", "—") else fitch,
            "dbrs": None if dbrs in ("-", "—", None) else dbrs,
        }
        ratings.append({
            "country": country,
            "agencies": agencies,
            "consensus": consensus_rating(sp, moodys, fitch, dbrs),
            # additive convenience for the ?tier= filter (client ignores it)
            "tier": _consensus_tier(consensus_rating(sp, moodys, fitch, dbrs)),
        })
    if len(ratings) < 50:
        raise RuntimeError(f"ratings parse produced only {len(ratings)} countries")
    ratings.sort(key=lambda r: r["country"].lower())
    return {"updated_at": utc_now_iso_with_offset(), "source": "wgb", "ratings": ratings}


def _consensus_tier(consensus):
    """Pill class for a consensus grade (mirrors the ratings legend)."""
    if not consensus:
        return "unknown"
    num = _GRADE_TO_NUM.get(consensus)
    if num is None:
        return "unknown"
    if num <= 1:
        return "prime"
    if num <= 4:
        return "high"
    if num <= 7:
        return "upper-med"
    if num <= 10:
        return "lower-med"
    if num <= 13:
        return "spec"
    if num <= 16:
        return "high-spec"
    return "junk"


# ---------------------------------------------------------------------------
# Economic calendar (ForexFactory primary → Finnhub fallback → seed)
# ---------------------------------------------------------------------------

def build_calendar(days: int = 14, refresh: bool = False) -> dict:
    """Upcoming economic calendar. source: "forexfactory" | "finnhub" | "seed"."""
    days = max(1, min(int(days), 30))

    def _loader():
        return _load_calendar_live(days)

    return cached(f"calendar_{days}", TTL_CALENDAR, _loader, refresh)


def _load_calendar_live(days: int) -> dict:
    """ForexFactory first (keyless, impact-rated); Finnhub when FF fails."""
    errors = []
    try:
        return _load_calendar_forexfactory(days)
    except Exception as exc:
        errors.append(_redact_exc(exc))
    try:
        return _load_calendar_finnhub(days)
    except Exception as exc:
        errors.append(_redact_exc(exc))
    raise RuntimeError("calendar sources failed: " + " | ".join(errors))


def _load_calendar_forexfactory(days: int) -> dict:
    """ForexFactory weekly JSON files — keyless, with impact ratings.

    Covers this week + next week; events are filtered to [today, today+days].
    Holiday rows and undated events are skipped (they carry no time, matching
    the Finnhub path). ``actual`` is null until ForexFactory populates it —
    the client renders upcoming/unknown actuals as '---'.
    """
    today = dt.date.today()
    end = today + dt.timedelta(days=days)
    events = []
    for name in FOREXFACTORY_FILES:
        raw = fetch_ff_calendar_file(name)
        if raw is None:
            continue  # nextweek not published yet — thisweek still covers now
        for e in raw:
            impact = str(e.get("impact") or "").strip().lower()
            if impact not in ("high", "medium", "low"):
                continue  # holidays / non-standard rows
            iso = e.get("date") or ""
            if "T" not in iso or len(iso) < 16:
                continue  # date-only rows (all-day events) carry no time
            try:
                when = dt.date.fromisoformat(iso[:10])
            except ValueError:
                continue
            if when < today or when > end:
                continue
            currency = str(e.get("country") or "").strip().upper()
            events.append({
                "date": iso[:10],
                "time": iso[11:16],
                "when": iso,  # full stamp incl. UTC offset — event windows need it
                "currency": currency,
                "region": region_name(currency[:2]),
                "name": e.get("title") or "",
                "actual": e.get("actual"),
                "forecast": e.get("forecast"),
                "previous": e.get("previous"),
                "impact": impact,
            })
    if not events:
        raise RuntimeError("forexfactory calendar returned no dated events")
    events.sort(key=lambda ev: (ev["date"], ev["time"]))
    return {"updated_at": utc_now_iso_with_offset(), "source": "forexfactory", "events": events[:200]}


def _load_calendar_finnhub(days: int) -> dict:
    key = os.environ.get("FINNHUB_API_KEY")
    if not key:
        raise RuntimeError("FINNHUB_API_KEY not set")
    today = dt.date.today()
    end = today + dt.timedelta(days=days)
    resp = requests.get(
        FINNHUB_BASE,
        params={"from": today.isoformat(), "to": end.isoformat(), "token": key},
        timeout=10,
    )
    resp.raise_for_status()
    raw_events = resp.json().get("economicCalendar", []) or []
    events = []
    for e in raw_events:
        t = e.get("time")
        if not t:  # holidays & undated rows carry no time
            continue
        date_part, _, time_part = t.partition(" ")
        events.append({
            "date": date_part,
            "time": (time_part or "")[:5],
            "when": f"{date_part}T{(time_part or '00:00')[:5]}:00+00:00",
            "currency": e.get("country") or "",
            "region": region_name(e.get("country") or ""),
            "name": e.get("event") or "",
            "actual": e.get("actual"),
            "forecast": e.get("estimate"),
            "previous": e.get("prev"),
            "impact": e.get("impact") or "low",
        })
    if not events:
        raise RuntimeError("finnhub calendar returned no dated events")
    events.sort(key=lambda ev: (ev["date"], ev["time"]))
    return {"updated_at": utc_now_iso_with_offset(), "source": "finnhub", "events": events[:200]}


def fetch_ff_calendar_file(name: str) -> list[dict] | None:
    """Raw rows of one ForexFactory calendar file, unfiltered — or None
    when the file is not published (404s are schedule-dependent:
    ``ff_calendar_nextweek.json`` only appears late in the week).

    ``build_calendar`` drops past events (the terminal shows what's ahead);
    the surprise tracker needs the week's PAST rows — those carry the
    ``actual`` values. Raises on other HTTP/shape errors like the loaders.
    """
    resp = requests.get(
        f"{FOREXFACTORY_BASE}/{name}",
        headers=FOREXFACTORY_HEADERS,
        timeout=FOREXFACTORY_TIMEOUT,
    )
    try:
        resp.raise_for_status()
    except requests.HTTPError as exc:
        if getattr(getattr(exc, "response", None), "status_code", None) == 404:
            return None
        raise
    raw = resp.json()
    if not isinstance(raw, list):
        raise RuntimeError(f"forexfactory {name} returned unexpected shape")
    return raw


def ff_release_rows(raw: list[dict]) -> list[dict]:
    """Raw FF rows → ``macro_releases`` storage rows (needs BOTH an actual
    and a forecast — surprise math is undefined with one side missing)."""
    out: list[dict] = []
    for e in raw:
        actual, forecast = e.get("actual"), e.get("forecast")
        iso = str(e.get("date") or "")
        title = str(e.get("title") or "").strip()
        currency = str(e.get("country") or "").strip().upper()
        if not actual or not forecast or "T" not in iso:
            continue
        if not title or not currency:
            continue
        out.append({
            "event_key": f"{currency}|{title}".lower(),
            "title": title,
            "currency": currency,
            "scheduled_at": iso,
            "actual": str(actual),
            "forecast": str(forecast),
            "previous": str(e.get("previous") or ""),
            "impact": str(e.get("impact") or "").strip().lower(),
        })
    return out


# ---------------------------------------------------------------------------
# Seed fallbacks
# ---------------------------------------------------------------------------

def _seed_payload(seed_name: str, data_key: str, default_updated: str | None = None) -> dict:
    seed = _load_seed(seed_name)
    return {
        "updated_at": seed.get("seed_updated_at", default_updated or utc_now_iso_with_offset()),
        "source": "seed",
        data_key: seed.get(data_key, []),
    }


def _seed_us_indicators() -> dict:
    """Committed snapshot of the 8 US indicators (seed fallback)."""
    return {
        "updated_at": "2026-08-15T20:00:00+00:00",
        "source": "seed",
        "indicators": [
            {"key": "real_gdp", "name": "Real GDP Growth", "value": 0.9,
             "change_pct": 0.2, "unit": "% q/q", "period": "2026-07-30"},
            {"key": "unemployment", "name": "Unemployment Rate", "value": 4.2,
             "change_pct": 0.0, "unit": "%", "period": "2026-07-01"},
            {"key": "core_cpi", "name": "Core CPI (YoY)", "value": 2.9,
             "change_pct": -0.1, "unit": "%", "period": "2026-07-01"},
            {"key": "ppi", "name": "PPI (YoY)", "value": 2.6,
             "change_pct": 0.1, "unit": "%", "period": "2026-07-01"},
            {"key": "retail_sales", "name": "Retail Sales (YoY)", "value": 2.8,
             "change_pct": 0.3, "unit": "%", "period": "2026-07-01"},
            {"key": "nominal_gdp", "name": "Nominal GDP Growth", "value": 1.2,
             "change_pct": 0.1, "unit": "% q/q", "period": "2026-07-30"},
            {"key": "m2", "name": "M2 Money Supply", "value": 22.1,
             "change_pct": 3.4, "unit": "T USD", "period": "2026-07-01"},
            {"key": "productivity", "name": "Nonfarm Productivity", "value": 1.4,
             "change_pct": 0.2, "unit": "% ann.", "period": "2026-06-01"},
        ],
    }


def _seed_yields() -> dict:
    return _seed_payload("yields_fallback.json", "yields")


def _seed_rates() -> dict:
    return _seed_payload("cbrates_fallback.json", "rates")


def _seed_cds() -> dict:
    return _seed_payload("cds_fallback.json", "cds")


def _seed_ratings() -> dict:
    return _seed_payload("ratings.json", "ratings")


def _seed_calendar(days: int) -> dict:
    payload = _seed_payload("calendar_fallback.json", "events")
    today = dt.date.today().isoformat()
    cutoff = (dt.date.today() + dt.timedelta(days=days)).isoformat()
    payload["events"] = [
        e for e in payload["events"]
        if today <= e.get("date", "9999") <= cutoff
    ]
    return payload


# Public fallback entry points (used by the API blueprint / smoke tests).
def seed_us_indicators():
    try:
        return _seed_us_indicators()
    except Exception:
        return _emergency_indicators()


def seed_sovereign_yields():
    try:
        return _seed_yields()
    except Exception:
        return {"updated_at": utc_now_iso_with_offset(), "source": "seed", "yields": []}


def seed_central_bank_rates():
    try:
        return _seed_rates()
    except Exception:
        return {"updated_at": utc_now_iso_with_offset(), "source": "seed", "rates": []}


def seed_cds_risk():
    try:
        return _seed_cds()
    except Exception:
        return {"updated_at": utc_now_iso_with_offset(), "source": "seed", "cds": []}


def seed_ratings():
    try:
        return _seed_ratings()
    except Exception:
        return {"updated_at": utc_now_iso_with_offset(), "source": "seed", "ratings": []}


def seed_calendar(days: int = 14):
    try:
        return _seed_calendar(days)
    except Exception:
        return {"updated_at": utc_now_iso_with_offset(), "source": "seed", "events": []}


def _emergency_indicators():
    """Last-resort inline indicators if even the seed file is missing."""
    return {
        "updated_at": utc_now_iso_with_offset(),
        "source": "seed",
        "indicators": [
            {"key": spec["key"], "name": spec["name"], "value": None,
             "change_pct": None, "unit": spec["unit"], "period": None}
            for spec in US_INDICATOR_MAP
        ],
    }


# Safe wrappers: never raise — serve live, stale, or seed.
def safe_build(build_fn, seed_fn, refresh=False):
    try:
        return build_fn(refresh=refresh)
    except Exception as exc:
        log.warning("macro %s live fetch failed, serving seed: %s", build_fn.__name__, _redact_exc(exc))
        return seed_fn()
