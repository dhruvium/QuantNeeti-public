"""Market-data adapters for multi-asset scorecards (CFTC COT, Fear & Greed, Binance futures, DefiLlama, Farside, futures term structure, EIA)."""

from __future__ import annotations

import datetime as dt_lib
import json
import logging
import os
import re

import requests

from config.research_config import RESEARCH_CONFIG as CFG
from core.macro_assets import percentile_below
from core.utils import db_connection

logger = logging.getLogger(__name__)

# CFTC positioning split by report: TFF (gpe5-46if) for CME currency futures
# and Disaggregated (72hh-3qpy) for commodity futures.
COT_TFF_BASE = "https://publicreporting.cftc.gov/resource/gpe5-46if.json"
COT_DISAGG_BASE = "https://publicreporting.cftc.gov/resource/72hh-3qpy.json"
COT_TFF_CODES: dict[str, str] = {      # FX (CME)
    "EURUSD": "099741",
    "GBPUSD": "096742",
    "USDJPY": "097741",
    "AUDUSD": "232741",
    "USDCAD": "090741",
    "USDCHF": "092741",
}
COT_DISAGG_CODES: dict[str, str] = {   # commodities (NYMEX / COMEX)
    "GC=F": "088691",  # gold
    "SI=F": "084691",  # silver
    "CL=F": "067651",  # WTI crude
    "NG=F": "03565B",  # Henry Hub natural gas
    "HG=F": "085692",  # copper
    "PL=F": "076651",  # platinum
}

# Per-report field spec: (spec longs, spec shorts, context long/short).
# Socrata field names are NOT uniform across reports — TFF drops the _all
# suffix on the asset-manager/leveraged-funds columns, Disaggregated keeps
# it on managed money and drops it on producer/merchant. Pinned in tests.
_COT_TFF_FIELDS = (("asset_mgr_positions_long", "lev_money_positions_long"),
                   ("asset_mgr_positions_short", "lev_money_positions_short"),
                   ())
_COT_DISAGG_FIELDS = (("m_money_positions_long_all",),
                      ("m_money_positions_short_all",),
                      ("prod_merc_positions_long", "prod_merc_positions_short"))

FNG_URL = "https://api.alternative.me/fng/"
BINANCE_FAPI = "https://fapi.binance.com"
LLAMA_STABLECOINS = "https://stablecoins.llama.fi/stablecoincharts/all"
FARSIDE_BTC = "https://farside.co.uk/btc/"
RB_BASE = "https://api.researchbitcoin.net"
_TIMEOUT = 12.0

# Policy-rate series ids (returns na when unavailable).
POLICY_RATE_SERIES = {
    "USD": "DFF", "EUR": "ECBDFR", "GBP": "BOERUKM",
    "JPY": "IRSTCI01JPM156N", "AUD": "IRSTCI01AUM156N",
    "CAD": "IRSTCI01CAM156N", "CHF": "IRSTCI01CHM156N",
    "NZD": "IRSTCI01NZM156N",
}

_ensured = False


def _ensure_tables() -> None:
    global _ensured
    if _ensured:
        return
    with db_connection() as conn:
        conn.execute(
            """CREATE TABLE IF NOT EXISTS macro_market_cache (
                key        TEXT PRIMARY KEY,
                payload    TEXT NOT NULL,
                fetched_at TEXT NOT NULL
            )"""
        )
        # Release history for the surprise tracker — actuals/forecasts stay
        # TEXT in the source's own units; parsing lives in the pure layer.
        conn.execute(
            """CREATE TABLE IF NOT EXISTS macro_releases (
                event_key    TEXT NOT NULL,
                title        TEXT NOT NULL,
                currency     TEXT NOT NULL,
                scheduled_at TEXT NOT NULL,
                actual       TEXT NOT NULL,
                forecast     TEXT NOT NULL,
                previous     TEXT NOT NULL DEFAULT '',
                impact       TEXT NOT NULL DEFAULT '',
                fetched_at   TEXT NOT NULL,
                PRIMARY KEY (event_key, scheduled_at)
            )"""
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_macro_releases_currency"
            " ON macro_releases(currency, scheduled_at)")
    _ensured = True
    logger.info("macro market cache + releases tables ready.")


def _cache_get(key: str, ttl_hours: float) -> dict | list | None:
    _ensure_tables()
    cutoff = (dt_lib.datetime.now(dt_lib.timezone.utc)
              - dt_lib.timedelta(hours=ttl_hours)
              ).strftime("%Y-%m-%d %H:%M:%S")
    with db_connection() as conn:
        row = conn.execute(
            "SELECT payload FROM macro_market_cache WHERE key = ? AND fetched_at >= ?",
            (key, cutoff),
        ).fetchone()
    if row is None:
        return None
    try:
        return json.loads(row["payload"])
    except (TypeError, ValueError):
        return None


def _cache_put(key: str, payload) -> None:
    _ensure_tables()
    now = dt_lib.datetime.now(dt_lib.timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    with db_connection() as conn:
        conn.execute(
            """INSERT INTO macro_market_cache (key, payload, fetched_at)
               VALUES (?, ?, ?)
               ON CONFLICT(key) DO UPDATE SET payload=excluded.payload,
                 fetched_at=excluded.fetched_at""",
            (key, json.dumps(payload, ensure_ascii=False), now),
        )


def _cached(key: str, ttl_hours: float, produce):
    hit = _cache_get(key, ttl_hours)
    if hit is not None:
        return hit
    try:
        fresh = produce()
    except Exception as exc:
        logger.info("macro data %s unavailable: %s", key, exc)
        return None
    if fresh:
        _cache_put(key, fresh)
    return fresh or None


# CFTC COT positioning

def fetch_cot(symbol_key: str) -> dict | None:
    """Speculative positioning percentile from the CFTC report that covers
    the market — Traders in Financial Futures for CME currency futures,
    Disaggregated for commodity futures.

    ``symbol_key`` is the canonical display symbol (``EURUSD``, ``GC=F``…).
    Net positioning is Asset Managers + Leveraged Funds (TFF) or Managed
    Money (Disaggregated); commodities also carry Producer/Merchant net as
    unscored hedging-pressure context. Shape as before: net-%OI, its
    percentile over the lookback window, series endpoints the UI may quote.
    """
    if symbol_key in COT_TFF_CODES:
        base, code = COT_TFF_BASE, COT_TFF_CODES[symbol_key]
        report, fields = "tff", _COT_TFF_FIELDS
    elif symbol_key in COT_DISAGG_CODES:
        base, code = COT_DISAGG_BASE, COT_DISAGG_CODES[symbol_key]
        report, fields = "disaggregated", _COT_DISAGG_FIELDS
    else:
        return None

    def _produce() -> dict | None:
        resp = requests.get(base, params={
            "cftc_contract_market_code": code,
            "$limit": CFG["cot_lookback_reports"],
            "$order": "report_date_as_yyyy_mm_dd DESC",
            "$select": ",".join((
                "report_date_as_yyyy_mm_dd", "open_interest_all",
                *fields[0], *fields[1], *fields[2])),
        }, timeout=_TIMEOUT)
        resp.raise_for_status()
        rows = resp.json() or []
        if not rows:
            return None
        # ascending, deduped by report date (Socrata occasionally repeats)
        by_date: dict[str, dict] = {}
        for r in rows:
            date = str(r.get("report_date_as_yyyy_mm_dd") or "")[:10]
            if date:
                by_date[date] = r
        series = sorted(by_date.values(),
                        key=lambda r: str(r["report_date_as_yyyy_mm_dd"])[:10])

        def _net(row: dict, longs: tuple[str, ...],
                 shorts: tuple[str, ...]) -> float | None:
            try:
                oi = float(row.get("open_interest_all") or 0.0)
                lng = sum(float(row.get(f) or 0.0) for f in longs)
                sht = sum(float(row.get(f) or 0.0) for f in shorts)
            except (TypeError, ValueError):
                return None
            return (lng - sht) / oi * 100.0 if oi > 0 else None

        pairs = [(str(r["report_date_as_yyyy_mm_dd"])[:10],
                  _net(r, fields[0], fields[1]))
                 for r in series]
        pairs = [(d, v) for d, v in pairs if v is not None]
        if not pairs:
            return None
        vals = [v for _, v in pairs]
        latest_date, latest_val = pairs[-1]
        out: dict = {
            "report": report,
            "code": code,
            "as_of": latest_date,
            "net_pct_oi": round(latest_val, 2),
            "percentile": round(
                percentile_below(vals[:-1], latest_val) or 0.0, 3),
            "series_lo": round(min(vals), 2),
            "series_hi": round(max(vals), 2),
            "n_reports": len(vals),
            "lag_note": "CFTC weekly — Tuesday snapshot, released Friday",
        }
        if fields[2]:  # producer hedging context (Disaggregated only)
            producer = _net(by_date[latest_date], fields[2][:1], fields[2][1:])
            if producer is not None:
                out["producer_net_pct_oi"] = round(producer, 2)
        return out

    return _cached(f"cot:{symbol_key}", 24, _produce)


# crypto: fear & greed, funding, open interest

def fetch_fear_greed() -> dict | None:
    """Current F&G + its percentile over the trailing year (global cache)."""

    def _produce() -> dict | None:
        resp = requests.get(FNG_URL, params={"limit": "365", "format": "json"},
                            timeout=_TIMEOUT)
        resp.raise_for_status()
        data = (resp.json() or {}).get("data") or []
        if not data:
            return None
        values = [int(str(d.get("value") or 0)) for d in reversed(data)]  # ascending
        latest = values[-1]
        labels = [str(d.get("value_classification") or "") for d in reversed(data)]

        def _state(label: str) -> str:
            if "Fear" in label:
                return "FEAR"
            if "Greed" in label:
                return "GREED"
            return "NEUTRAL"

        state = _state(labels[-1]) if labels else "NEUTRAL"
        streak = 0
        for label in reversed(labels):
            if _state(label) != state:
                break
            streak += 1
        return {
            "value": latest,
            "label": str(data[0].get("value_classification") or ""),
            "percentile_1y": round(percentile_below(values[:-1], latest) or 0.0, 3),
            "state": state,
            "days_in_state": streak,
            "as_of": dt_lib.datetime.fromtimestamp(
                int(data[0].get("timestamp") or 0), dt_lib.timezone.utc
            ).date().isoformat(),
        }

    return _cached("fng", 12, _produce)


def fetch_funding(binance_symbol: str) -> dict | None:
    """Perp funding: current 8h rate + percentile over the history window."""

    def _produce() -> dict | None:
        mark = requests.get(f"{BINANCE_FAPI}/fapi/v1/premiumIndex",
                            params={"symbol": binance_symbol}, timeout=_TIMEOUT)
        mark.raise_for_status()
        current = float(mark.json().get("lastFundingRate") or 0.0)
        hist = requests.get(f"{BINANCE_FAPI}/fapi/v1/fundingRate", params={
            "symbol": binance_symbol,
            "limit": CFG["funding_lookback_limit"],
        }, timeout=_TIMEOUT)
        hist.raise_for_status()
        rows = hist.json() or []
        rates = [float(r.get("fundingRate") or 0.0) for r in rows]
        if not rates:
            return None
        return {
            "current_8h": current,
            "pct_window": round(percentile_below(rates[:-1], current) or 0.0, 3),
            "avg_8h": round(sum(rates) / len(rates), 6),
            "ann_current_pct": round(current * 3 * 365 * 100, 2),
            "n_points": len(rates),
            "as_of": dt_lib.datetime.now(dt_lib.timezone.utc).date().isoformat(),
        }

    return _cached(f"funding:{binance_symbol}", 6, _produce)


def fetch_open_interest(binance_symbol: str) -> dict | None:
    """Daily OI series tail (30d) — the 7d leverage-build divergence input."""

    def _produce() -> dict | None:
        resp = requests.get(f"{BINANCE_FAPI}/futures/data/openInterestHist",
                            params={"symbol": binance_symbol, "period": "1d",
                                    "limit": 30},
                            timeout=_TIMEOUT)
        resp.raise_for_status()
        rows = resp.json() or []
        if len(rows) < 8:  # need a week of history for a 7d change
            return None
        def _oi(row: dict) -> float:
            try:
                return float(row.get("sumOpenInterest") or 0.0)
            except (TypeError, ValueError):
                return 0.0
        first, last = _oi(rows[0]), _oi(rows[-1])
        if first <= 0:
            return None
        return {
            "oi_now": round(last, 1),
            "oi_notional_usd": round(float(rows[-1].get("sumOpenInterestValue") or 0.0), 0),
            "oi_change_7d_pct": round((last / first - 1) * 100, 2),
            "as_of": dt_lib.datetime.fromtimestamp(
                int(rows[-1].get("timestamp") or 0) / 1000,
                dt_lib.timezone.utc).date().isoformat(),
        }

    return _cached(f"oi:{binance_symbol}", 6, _produce)


# policy rates (FX carry) + real rates (commodity backdrop)

def fetch_policy_rate(currency: str) -> float | None:
    """Latest policy/immediate rate for a currency, in percent."""

    def _produce() -> float | None:
        series_id = POLICY_RATE_SERIES.get(currency)
        if not series_id:
            return None
        from core.macro_helpers import fetch_fred_series

        obs = fetch_fred_series(series_id, years=1)
        if not obs:
            return None
        return round(float(obs[-1]["value"]), 3)

    cached = _cached(f"policy:{currency}", 24, _produce)
    if isinstance(cached, (int, float)):
        return float(cached)
    return None


def fetch_gold_backdrop() -> dict | None:
    """Real-rate + dollar inputs for the gold checklist (None when macro series unavailable)."""

    def _produce() -> dict | None:
        from core.macro_helpers import fetch_fred_series

        dgs10 = fetch_fred_series("DGS10", years=2)
        if not dgs10:
            return None
        out: dict = {"ten_year_pct": round(float(dgs10[-1]["value"]), 3),
                     "as_of": str(dgs10[-1].get("date") or "")}
        year_ago = [o for o in dgs10 if str(o.get("date") or "")
                    <= (dt_lib.date.today() - dt_lib.timedelta(days=365)).isoformat()]
        if year_ago:
            out["ten_year_1y_ago_pct"] = round(float(year_ago[-1]["value"]), 3)
            out["change_1y_pp"] = round(out["ten_year_pct"] - out["ten_year_1y_ago_pct"], 3)
        return out

    return _cached("gold_backdrop", 24, _produce)


# Crypto flows, on-chain, and macro regime

def fetch_stablecoins() -> dict | None:
    """Total stablecoin supply + 30d change (daily DefiLlama history)."""

    def _produce() -> dict | None:
        resp = requests.get(LLAMA_STABLECOINS, timeout=_TIMEOUT)
        resp.raise_for_status()
        return _parse_stablecoin_history(resp.json())

    return _cached("stablecoins", 24, _produce)


def _parse_stablecoin_history(rows: list) -> dict | None:
    """``[{date: "1511913600", totalCirculatingUSD: {peggedUSD: 110105}}]``."""
    points: list[tuple[int, float]] = []
    for row in rows or []:
        try:
            supply = float(row["totalCirculatingUSD"]["peggedUSD"])
            points.append((int(row["date"]), supply))
        except (KeyError, TypeError, ValueError):
            continue
    if len(points) < 31 or points[-31][1] <= 0:
        return None
    now_usd, then_usd = points[-1][1], points[-31][1]
    return {
        "total_supply_usd": round(now_usd, 0),
        "change_30d_pct": round((now_usd / then_usd - 1) * 100.0, 2),
        "as_of": dt_lib.datetime.fromtimestamp(
            points[-1][0], dt_lib.timezone.utc).date().isoformat(),
    }


_FARSIDE_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
               "(KHTML, like Gecko) Chrome/129.0 Safari/537.36")
_FARSIDE_DATE_RE = re.compile(r"^\d{1,2} [A-Z][a-z]{2} \d{4}$")
_FARSIDE_NEG_RE = re.compile(r"^\(([\d.,]+)\)$")
_FARSIDE_CELL_RE = re.compile(r"<td[^>]*>(.*?)</td>", re.S)
_TAG_RE = re.compile(r"<[^>]+>")


def fetch_etf_flows() -> dict | None:
    """US spot-BTC ETF net flows from the Farside table (US$m per day).

    The page serves a rolling ~12-trading-day window with no archive, so the
    driver scores the average DAILY net flow and discloses the window size
    (a true 30d sum needs either an accumulating store or an archive source
    — deferred).
    """

    def _produce() -> dict | None:
        resp = requests.get(FARSIDE_BTC, headers={"User-Agent": _FARSIDE_UA},
                            timeout=_TIMEOUT)
        resp.raise_for_status()
        out = _parse_farside_table(resp.text)
        if out is None:
            logger.info("farside table not parseable (layout change?)")
        return out

    return _cached("etf_flows", 24, _produce)


def _parse_farside_table(html: str) -> dict | None:
    """Daily Total-column flows off ``<table class="etf">`` (US$m).

    Column layout is positional and the Total column is the LAST cell of
    each row; negatives are parenthesised ``(123.4)``; summary rows whose
    first cell is not a date (Total/Average) are skipped.
    """
    table = re.search(r'<table class="etf">(.*?)</table>', html, re.S)
    if not table:
        return None
    daily: list[float] = []
    last_date = ""
    for row in re.findall(r"<tr[^>]*>(.*?)</tr>", table.group(1), re.S):
        cells = [_TAG_RE.sub("", cell).replace("&nbsp;", " ").strip()
                 for cell in _FARSIDE_CELL_RE.findall(row)]
        if len(cells) < 2 or not _FARSIDE_DATE_RE.match(cells[0]):
            continue
        token = cells[-1].replace(",", "")
        negative = _FARSIDE_NEG_RE.match(token)
        if negative:
            token = "-" + negative.group(1)
        try:
            daily.append(float(token))
        except ValueError:
            continue
        last_date = cells[0]
    if len(daily) < 5:
        return None
    return {
        "net_usd_m": round(sum(daily), 1),
        "avg_daily_usd_m": round(sum(daily) / len(daily), 1),
        "window_days": len(daily),
        "last_date": last_date,
        "as_of": last_date,
    }


# ResearchBitcoin v2.1 catalog ids — verified against the OpenAPI spec.
_RB_SERIES: dict[str, tuple[str, str]] = {
    "mvrv_z": ("market_value_to_realized_value", "mvrv_z"),
    "aviv": ("cointime_statistics", "active_value_to_investor_value"),
    "rp": ("realizedprice", "realized_price"),
    "rp_lth": ("realizedprice", "realized_price_lth"),
    "rp_sth": ("realizedprice", "realized_price_sth"),
    "cointime_price": ("cointime_statistics", "cointime_price"),
    "sopr_lth": ("spent_output_profit_ratio", "sopr_lth"),
    "realized_cap": ("realizedcap", "realized_cap"),
}


def _rb_fetch(token: str, family: str, field: str, from_time: str):
    resp = requests.get(f"{RB_BASE}/v2/{family}/{field}",
                        headers={"X-API-Token": token},
                        params={"from_time": from_time,
                                "output_format": "json"},
                        timeout=_TIMEOUT)
    resp.raise_for_status()
    return _parse_rb_series(resp.json())


def _parse_rb_series(payload: dict) -> list[tuple[str, float]]:
    """``{data: [{time: "2026-02-07T00:00:00Z", value: 101.1}]}`` → pairs."""
    out: list[tuple[str, float]] = []
    for point in (payload or {}).get("data") or []:
        try:
            out.append((str(point.get("time") or "")[:10],
                        float(point["value"])))
        except (KeyError, TypeError, ValueError):
            continue
    return out


def fetch_onchain(display: str) -> dict | None:
    """Deep on-chain bundle from ResearchBitcoin (BTC-only, token-gated).

    ``RESEARCHBITCOIN_TOKEN`` absent or ``RESEARCH_ONCHAIN_ENABLED=0``
    returns None — the on-chain drivers report na honestly. Per-series
    failures degrade the same way; only a bundle carrying the core cycle
    series (mvrv_z) is cached at all.
    """
    if (os.environ.get("RESEARCH_ONCHAIN_ENABLED", "1").strip() or "1") \
            in {"0", "false", "FALSE"}:
        return None

    def _produce() -> dict | None:
        if display != "BTCUSD":
            return None  # the v2 catalog covers BTC only; other coins → na
        token = (os.environ.get("RESEARCHBITCOIN_TOKEN") or "").strip()
        if not token:
            return None
        from_time = (dt_lib.date.today()
                     - dt_lib.timedelta(days=45)).isoformat()
        bundle: dict = {"source": "researchbitcoin.net"}
        for key, (family, field) in _RB_SERIES.items():
            try:
                series = _rb_fetch(token, family, field, from_time)
            except Exception as exc:
                logger.info("rb series %s unavailable: %s", key, exc)
                continue
            if not series:
                continue
            bundle[key] = series[-1][1]
            bundle[f"{key}_as_of"] = series[-1][0]
            if key == "realized_cap" and len(series) >= 31 and series[-31][1] > 0:
                bundle["realized_cap_30d_pct"] = round(
                    (series[-1][1] / series[-31][1] - 1) * 100.0, 2)
        if "mvrv_z" not in bundle:
            return None
        bundle["as_of"] = bundle.get("mvrv_z_as_of", "")
        return bundle

    return _cached(f"onchain:{display}", CFG["onchain_ttl_hours"], _produce)


def fetch_macro_regime() -> dict | None:
    """Dollar, real-yield, M2 slopes, Treasury front-end spread, and VIX snapshot."""

    def _slope_30d(series_id: str):
        from core.macro_helpers import fetch_fred_series

        obs = fetch_fred_series(series_id, years=1)
        if not obs or len(obs) < 21:
            return None
        try:
            last = float(obs[-1]["value"])
            past = float(obs[-21]["value"])
        except (KeyError, TypeError, ValueError):
            return None
        return round(last - past, 3), str(obs[-1].get("date") or "")[:10]

    def _produce() -> dict | None:
        from core.macro_helpers import fetch_fred_series

        out: dict = {}
        for key, series_id in (("dxy_slope_30d", "DTWEXBGS"),
                               ("real10_slope_30d", "DFII10")):
            slope = _slope_30d(series_id)
            if slope is not None:
                out[key] = slope[0]
                out["as_of"] = slope[1]
        m2 = fetch_fred_series("M2SL", years=2)
        if m2 and len(m2) >= 13:
            try:
                year_ago = float(m2[-13]["value"])
                if year_ago > 0:
                    out["m2_yoy_pct"] = round(
                        (float(m2[-1]["value"]) / year_ago - 1) * 100.0, 2)
            except (KeyError, TypeError, ValueError, IndexError):
                pass

        # front-end policy-path proxy + risk regime (index alignment across
        # the two slope series is approximate — they are both daily)
        def _obs(series: list, idx: int) -> float | None:
            try:
                return float(series[idx]["value"])
            except (IndexError, KeyError, TypeError, ValueError):
                return None

        dgs1 = fetch_fred_series("DGS1", years=1)
        dgs1mo = fetch_fred_series("DGS1MO", years=1)
        if len(dgs1 or []) >= 21 and len(dgs1mo or []) >= 21:
            now = _obs(dgs1, -1), _obs(dgs1mo, -1)
            past = _obs(dgs1, -21), _obs(dgs1mo, -21)
            if None not in now and None not in past:
                out["fed_front_end_pp"] = round(now[0] - now[1], 3)
                out["fed_front_end_chg_30d_pp"] = round(
                    (now[0] - now[1]) - (past[0] - past[1]), 3)
        vix = fetch_fred_series("VIXCLS", years=1)
        if len(vix or []) >= 21:
            last, past = _obs(vix, -1), _obs(vix, -21)
            if last is not None and past is not None:
                out["vix"] = round(last, 2)
                out["vix_chg_30d"] = round(last - past, 2)
        return out or None

    return _cached("macro_regime", 24, _produce)


# futures term structure + EIA inventories (commodity fundamentals)

# Yahoo contract symbols follow {ROOT}{MONTH_CODE}{YY}.{EXCHANGE}
# (e.g. CLZ26.NYM, GCU27.CMX); .F covers the continuous front-month strip.
_FUTURES_ROOTS: dict[str, tuple[str, tuple[int, ...]]] = {
    "CL=F": ("CL.NYM", tuple(range(1, 13))),
    "NG=F": ("NG.NYM", tuple(range(1, 13))),
    "PL=F": ("PL.NYM", tuple(range(1, 13))),
    "GC=F": ("GC.CMX", (3, 6, 9, 12)),
    "SI=F": ("SI.CMX", (3, 6, 9, 12)),
    "HG=F": ("HG.CMX", (3, 6, 9, 12)),
}
_MONTH_CODES = "FGHJKMNQUVXZ"


def fetch_futures_curve(display: str) -> dict | None:
    """Front + ~12m-deferred dated-contract closes for the roll-yield read.

    Both legs are DATED contracts, not the continuous ``=F`` strip (whose
    roll point is opaque): front = the first active delivery month after
    the current one; deferred = the first active month at least ~11 months
    out, walked forward when the exchange hasn't listed that far yet.
    None when the root is unknown or a leg has no quote — a missing curve
    is reported as na, never priced from the wrong pair of legs.
    """

    def _produce() -> dict | None:
        from data.pipeline import fetch_ohlcv

        spec = _FUTURES_ROOTS.get(display)
        if not spec:
            return None
        root, months = spec
        stem, _, exchange = root.partition(".")

        def _next_active(y: int, m: int) -> tuple[int, int]:
            while True:
                m += 1
                if m > 12:
                    y, m = y + 1, 1
                if m in months:
                    return y, m

        today = dt_lib.date.today()
        fy, fm = _next_active(today.year, today.month)
        dy, dm = (fy, fm)
        for _ in range(14):  # ≥11 monthly steps (quarterly roots need ≤4)
            dy, dm = _next_active(dy, dm)
            if (dy * 12 + dm) - (fy * 12 + fm) >= 11:
                break

        start = (today - dt_lib.timedelta(days=30)).isoformat()
        legs: dict[str, dict] = {}
        for tag, (y, m) in (("front", (fy, fm)), ("deferred", (dy, dm))):
            contract = (f"{stem}{_MONTH_CODES[m - 1]}{y % 100:02d}"
                        f".{exchange}")
            try:
                # validate=False: a just-listed deferred contract carries only
                # a handful of bars and the validator's 30-bar floor would
                # reject exactly the leg we need the last close of
                frame = fetch_ohlcv(contract, start, today.isoformat(),
                                    interval="1d", validate=False)
            except Exception as exc:
                logger.info("curve leg %s unavailable: %s", contract, exc)
                frame = None
            if frame is None or frame.empty:
                return None
            legs[tag] = {"contract": contract,
                         "close": float(frame["close"].iloc[-1]),
                         "as_of": str(frame.index[-1])[:10]}
        return {
            "front_contract": legs["front"]["contract"],
            "front_close": legs["front"]["close"],
            "front_as_of": legs["front"]["as_of"],
            "deferred_contract": legs["deferred"]["contract"],
            "deferred_close": legs["deferred"]["close"],
            "deferred_as_of": legs["deferred"]["as_of"],
            "months_gap": (dy * 12 + dm) - (fy * 12 + fm),
        }

    return _cached(f"curve:{display}", 24, _produce)


EIA_BASE = "https://api.eia.gov/v2"
# display -> (route, facets) — US-total weekly series, EIA v2 browser paths.
_EIA_SERIES: dict[str, tuple[str, dict[str, str]]] = {
    "CL=F": ("petroleum/stk/wklly", {"product": "EPC0", "duoarea": "NUS"}),
    "NG=F": ("naturalgas/stor/wkly", {"duoarea": "NUS", "process": "GAS"}),
}


def fetch_eia_inventories(display: str) -> dict | None:
    """Weekly US inventories vs 5-year seasonal average (EIA v2; None if `EIA_API_KEY` unset)."""
    spec = _EIA_SERIES.get(display)
    if spec is None:
        return None

    def _produce() -> dict | None:
        key = (os.environ.get("EIA_API_KEY") or "").strip()
        if not key:
            return None
        route, facets = spec
        params: dict[str, str] = {
            "api_key": key,
            "frequency": "weekly",
            "data[0]": "value",
            "sort[0][column]": "period",
            "sort[0][direction]": "desc",
            "length": "313",  # 6y of weeks: latest + 5 seasonal years
        }
        for facet, value in facets.items():
            params[f"facets[{facet}][]"] = value
        resp = requests.get(f"{EIA_BASE}/{route}/data/",
                            params=params, timeout=_TIMEOUT)
        resp.raise_for_status()
        rows = ((resp.json() or {}).get("response") or {}).get("data") or []
        points: list[tuple[str, float]] = []
        for r in rows:
            try:
                points.append((str(r["period"])[:10], float(r["value"])))
            except (KeyError, TypeError, ValueError):
                continue
        if len(points) < 60:
            return None
        points.sort()

        def _iso(token: str) -> dt_lib.date | None:
            try:
                return dt_lib.date.fromisoformat(token)
            except ValueError:
                return None

        latest_date, latest = points[-1]
        latest_d = _iso(latest_date)
        seasonal: list[float] = []
        if latest_d is not None:
            for token, value in points[:-1]:
                d = _iso(token)
                if (d is not None
                        and d.isocalendar()[1] == latest_d.isocalendar()[1]
                        and 1 <= latest_d.year - d.year <= 5):
                    seasonal.append(value)
        avg = (sum(seasonal) / len(seasonal)
               if len(seasonal) >= 3 else None)
        if avg is None:  # non-ISO periods or thin history — plain 5y mean
            tail = [v for _, v in points][-261:-1]
            avg = sum(tail) / len(tail) if len(tail) >= 52 else None
        if avg is None or avg <= 0:
            return None
        return {
            "latest": round(latest, 1),
            "avg_5y": round(avg, 1),
            "pct_vs_5y": round((latest / avg - 1) * 100.0, 1),
            "as_of": latest_date,
            "seasonal": bool(seasonal and len(seasonal) >= 3),
        }

    return _cached(f"eia:{display}", 24, _produce)


# ── release surprises (history accrued by the macro worker's weekly harvest) ──

def capture_releases(rows: list[dict]) -> int:
    """Upsert normalized release rows (``ff_release_rows`` shape) that carry
    both an actual and a forecast. Idempotent on (event_key, scheduled_at)
    — re-harvesting a week never duplicates. Returns rows stored."""
    if not rows:
        return 0
    _ensure_tables()
    now = dt_lib.datetime.now(dt_lib.timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    with db_connection() as conn:
        conn.executemany(
            """INSERT INTO macro_releases (event_key, title, currency,
                   scheduled_at, actual, forecast, previous, impact, fetched_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(event_key, scheduled_at) DO UPDATE SET
                 actual=excluded.actual, forecast=excluded.forecast,
                 previous=excluded.previous, impact=excluded.impact,
                 fetched_at=excluded.fetched_at""",
            [(r["event_key"], r["title"], r["currency"], r["scheduled_at"],
              r["actual"], r["forecast"], r.get("previous") or "",
              r.get("impact") or "", now) for r in rows])
    return len(rows)


def release_surprises(*, currency: str | None = None,
                      currencies: list[str] | None = None,
                      limit: int = 12, min_impact: str = "high",
                      order: str = "abs_z") -> dict:
    """Latest surprise z-score per event series, from stored releases.

    Free calendar sources publish no archive, so the table holds only what
    the weekly harvest has seen — a series surfaces here once it has
    accumulated ``surprise_min_history`` observations. Nothing is fabricated
    to shortcut that. ``order`` picks "abs_z" (biggest surprise first) or
    "recent" (latest release first).
    """
    from core.macro_assets import impact_rank, normalize_currency, surprise_zscores

    _ensure_tables()
    wanted: list[str] | None = None
    if currency:
        wanted = [normalize_currency(currency)]
    elif currencies:
        wanted = sorted({normalize_currency(c) for c in currencies})
    where, args = "", []
    if wanted:
        marks = ",".join("?" * len(wanted))
        where = f"WHERE currency IN ({marks})"
        args = list(wanted)
    floor = impact_rank(min_impact)
    with db_connection() as conn:
        rows = [dict(r) for r in conn.execute(
            f"""SELECT event_key, title, currency, scheduled_at, actual,
                       forecast, impact
                FROM macro_releases {where}
                ORDER BY scheduled_at DESC LIMIT 5000""", args).fetchall()]
    by_key: dict[str, list[dict]] = {}
    meta: dict[str, dict] = {}
    for row in rows:  # newest first — meta keeps each series' freshest row
        if impact_rank(str(row.get("impact") or "")) < floor:
            continue
        by_key.setdefault(row["event_key"], []).append(row)
        meta.setdefault(row["event_key"], row)
    out: list[dict] = []
    for key, releases in by_key.items():
        scored = surprise_zscores(releases, key)
        if scored is None:
            continue
        out.append({**scored, "title": meta[key]["title"],
                    "currency": meta[key]["currency"],
                    "impact": meta[key]["impact"]})
    if order == "recent":
        out.sort(key=lambda e: str(e["as_of"]), reverse=True)
    else:
        out.sort(key=lambda e: abs(e["z"]), reverse=True)
    return {
        "updated_at": dt_lib.datetime.now(dt_lib.timezone.utc).isoformat(),
        "source": "macro_releases",
        "surprises": out[:max(1, limit)],
        "note": "" if out else
            "history still accruing — free sources publish no release archive",
    }
