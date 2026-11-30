"""Multi-asset scorecard engines for crypto, FX, and commodities."""

from __future__ import annotations

import datetime as dt_lib
import hashlib
import logging
import math

from config.research_config import RESEARCH_CONFIG as CFG
from core.stock_scorecard import timing_from_candles, verdict_from_score

logger = logging.getLogger(__name__)

CRYPTO_BASES = frozenset({
    "BTC", "ETH", "SOL", "XRP", "BNB", "ADA", "DOGE", "AVAX", "LINK", "DOT",
    "LTC", "UNI", "ATOM", "XLM", "NEAR", "APT", "ARB", "OP", "SUI", "TON",
    "TRX", "ETC", "FIL", "HBAR", "INJ", "SEI", "PEPE", "SHIB", "AAVE",
})
CURRENCIES = frozenset({
    "USD", "EUR", "GBP", "JPY", "CHF", "AUD", "CAD", "NZD", "CNH", "MXN",
    "SEK", "NOR", "NOK", "ZAR", "TRY", "INR", "SGD", "HKD", "DKK", "PLN",
    "BRL", "KRW", "ILS", "THB",
})

ASSET_CLASS_LABELS = {
    "equity": "Equity",
    "crypto": "Crypto",
    "fx": "Forex",
    "commodity": "Commodity",
}


def classify_symbol(raw: str) -> tuple[str, str, str]:
    """(asset_class, yahoo_symbol, display_symbol) from a user query.

    Recognized shapes: ``BTC-USD`` / ``BTCUSD`` / ``BTCUSDT`` → crypto;
    ``EURUSD`` / ``EURUSD=X`` → fx; ``GC=F`` (and any ``=F``) → commodity;
    everything else → equity (the EDGAR path decides support).
    """
    sym = (raw or "").strip().upper()
    if not sym:
        return "equity", sym, sym
    if sym.endswith("=F"):
        return "commodity", sym, sym
    if sym.endswith("=X"):
        base = sym[:-2]
        if len(base) == 6 and base[:3] in CURRENCIES and base[3:] in CURRENCIES \
                and base[:3] != base[3:]:
            return "fx", sym, base
        return "equity", sym, sym
    if sym.endswith("-USD") and sym[:-4] in CRYPTO_BASES:
        return "crypto", sym, sym.replace("-USD", "USD")
    if sym.endswith(("USD", "USDT")) and sym[:-3] in CRYPTO_BASES:
        return "crypto", f"{sym[:-3]}-USD", sym[:-3] + "USD"
    if len(sym) == 6 and sym[:3] in CURRENCIES and sym[3:] in CURRENCIES \
            and sym[:3] != sym[3:]:
        return "fx", f"{sym}=X", sym
    return "equity", sym, sym


# shared helpers

def _closes(candles: list[dict]) -> list[float]:
    return [float(c["close"]) for c in (candles or []) if c.get("close")]


def _ma(closes: list[float], window: int) -> float | None:
    if len(closes) < window:
        return None
    return sum(closes[-window:]) / window


def _ret_pct(closes: list[float], days: int) -> float | None:
    if len(closes) <= days or closes[-days - 1] == 0:
        return None
    return (closes[-1] / closes[-days - 1] - 1) * 100.0


def percentile_below(series: list[float], value: float) -> float | None:
    """Fraction of ``series`` strictly below ``value`` (0..1); None if empty.

    The one shared percentile implementation — the data adapters import it
    rather than keeping a twin."""
    if not series:
        return None
    return sum(1 for v in series if v < value) / len(series)


def _score_from_checklist(items: list[dict],
                          weights: dict[str, int]) -> dict:
    """Same deduction model as the equity engine, over applicable weight."""
    applicable = sum(weights[i["item"]] for i in items
                     if i["status"] in {"pass", "fail"} and i["item"] in weights)
    total_weight = sum(weights.values())
    if applicable <= 0 or applicable < total_weight * CFG["min_applicable_weight_share"]:
        return {"value": None, "max": 100, "deductions": [],
                "note": "too little evidence to score honestly"}
    deductions = [
        {"item": i["item"],
         "lost": round(weights[i["item"]] * 100 / applicable),
         "why": i["detail"]}
        for i in items if i["status"] == "fail" and i["item"] in weights
    ]
    failed_weight = sum(weights[i["item"]] for i in items
                        if i["status"] == "fail" and i["item"] in weights)
    return {"value": round(100 - failed_weight * 100 / applicable),
            "max": 100, "deductions": deductions}


def _band_score(value: float, bands: list[tuple[float, int]]) -> int:
    """First (edge, score) pair whose edge the value sits at or below."""
    for edge, score in bands:
        if value <= edge:
            return score
    return bands[-1][1]


def _emit_scored(items: list[dict], item_id: str, layer: str,
                 score: int | None, detail: str) -> None:
    """Build a graded checklist row (0-100 score or na)."""
    status = "na" if score is None else (
        "pass" if score >= 55 else ("fail" if score < 45 else "mixed"))
    items.append({"item": item_id, "category": "drivers", "layer": layer,
                  "status": status, "score": score, "detail": detail[:200]})


def _graded_score(items: list[dict], weights: dict[str, int]) -> dict:
    """Weighted mean of live driver scores + per-layer rollups.

    Coverage = live weight / total weight. Below ``crypto_min_coverage``
    the composite is withheld; below ``crypto_cap_coverage`` it is capped —
    an under-witnessed card must never read as a confident 100.
    """
    total_w = sum(weights.values())
    live = [(item, weights[item["item"]]) for item in items
            if item.get("score") is not None and item["item"] in weights]
    live_w = sum(w for _, w in live)

    layers: dict[str, dict] = {}
    for item in items:
        if item["item"] not in weights:
            continue
        slot = layers.setdefault(item.get("layer") or "other",
                                 {"score": None, "live": 0, "total": 0,
                                  "_w": 0.0, "_s": 0.0})
        slot["total"] += 1
        if item.get("score") is not None:
            slot["live"] += 1
            slot["_w"] += weights[item["item"]]
            slot["_s"] += item["score"] * weights[item["item"]]
    for slot in layers.values():
        if slot["_w"] > 0:
            slot["score"] = round(slot["_s"] / slot["_w"])
        del slot["_w"], slot["_s"]

    out: dict = {"max": 100, "coverage": round(live_w / total_w, 3) if total_w else 0.0,
                 "capped": False, "deductions": [], "layers": layers}
    if live_w < total_w * CFG["crypto_min_coverage"]:
        out["value"] = None
        out["note"] = "too little evidence to score honestly"
        return out
    value = sum(item["score"] * w for item, w in live) / live_w
    if live_w < total_w * CFG["crypto_cap_coverage"]:
        out["capped"] = True
        value = min(value, CFG["crypto_cap_value"])
    out["value"] = round(value)
    return out


def _emit(items: list[dict], item_id: str, status: str, detail: str) -> None:
    items.append({"item": item_id, "category": "drivers",
                  "status": status, "detail": detail[:200]})


def _trend_item(items: list[dict], closes: list[float]) -> None:
    ma50, ma200 = _ma(closes, 50), _ma(closes, 200)
    price = closes[-1] if closes else None
    if ma50 is not None and ma200 is not None and price is not None:
        up = price > ma200 and ma50 > ma200
        _emit(items, "trend_200d", "pass" if up else "fail",
              f"price {'above' if price > ma200 else 'below'} 200d avg; "
              f"50d {'above' if ma50 > ma200 else 'below'} 200d")
    else:
        _emit(items, "trend_200d", "na", "price history shorter than 200 sessions")


_COT_WHO = {"tff": "asset mgr + lev funds net",
            "disaggregated": "managed-money net"}


def _cot_item(items: list[dict], cot: dict | None, crowd_pct: float) -> None:
    if cot and cot.get("percentile") is not None:
        pct = float(cot["percentile"])
        crowded = pct >= crowd_pct
        who = _COT_WHO.get(cot.get("report") or "", "speculative net")
        _emit(items, "cot_positioning", "fail" if crowded else "pass",
              f"{who} {cot.get('net_pct_oi', '—')}% of OI — "
              f"percentile {pct * 100:.0f}% of {cot.get('n_reports', '—')}-report window"
              + (" (crowded)" if crowded else ""))
    else:
        _emit(items, "cot_positioning", "na", "no CFTC positioning for this market")


# event-risk context (NON-SCORED; macro-context layer)

# Calendar currency codes are not uniform upstream — ForexFactory sends
# "USD"/"EUR", Finnhub "US"/"EU". Normalise both to the 3-letter form.
_CURRENCY_ALIASES = {
    "US": "USD", "EU": "EUR", "UK": "GBP", "JP": "JPY", "AU": "AUD",
    "CA": "CAD", "CH": "CHF", "NZ": "NZD", "CN": "CNY", "IN": "INR",
}
_IMPACT_RANK = {"low": 0, "medium": 1, "high": 2}


def impact_rank(raw: str) -> int:
    return _IMPACT_RANK.get(str(raw or "").lower(), -1)


def normalize_currency(raw: str) -> str:
    code = (raw or "").strip().upper()
    return _CURRENCY_ALIASES.get(code, code)


def _event_when(row: dict) -> dt_lib.datetime | None:
    """Timezone-aware datetime for a calendar row, or None.

    Prefers the full ISO stamp (``when`` — the calendar keeps ForexFactory's
    UTC offset); falls back to date+time read as UTC (rows without a stamp).
    """
    for raw in (str(row.get("when") or ""),
                f"{row.get('date') or ''}T{(row.get('time') or '00:00')}:00+00:00"):
        try:
            when = dt_lib.datetime.fromisoformat(raw)
        except ValueError:
            continue
        return when if when.tzinfo else when.replace(tzinfo=dt_lib.timezone.utc)
    return None


def build_event_context(rows: list[dict] | None, asset_class: str,
                        symbol: str, now: dt_lib.datetime) -> dict | None:
    """Scheduled-release awareness for a scorecard — context, never scored.

    An FX pair watches the calendars of both of its legs; commodities watch
    USD releases (they are dollar-priced). Only rows at or above the
    configured impact band count. Returns None when nothing relevant is
    upcoming — the card then carries no block at all rather than an empty
    stub.
    """
    if not rows:
        return None
    watch = ({symbol[:3], symbol[3:6]} if asset_class == "fx" and len(symbol) >= 6
             else {"USD"})
    floor = impact_rank(str(CFG["event_min_impact"]))

    upcoming: list[tuple[dt_lib.datetime, dict]] = []
    for row in rows:
        if impact_rank(str(row.get("impact") or "")) < floor:
            continue
        raw_cur = str(row.get("currency") or "").strip().upper()
        if normalize_currency(raw_cur) not in watch:
            continue
        when = _event_when(row)
        if when is None or when <= now:
            continue
        upcoming.append((when, row))
    if not upcoming:
        return None
    upcoming.sort(key=lambda pair: pair[0])

    def _entry(when: dt_lib.datetime, row: dict) -> dict:
        hours = (when - now).total_seconds() / 3600.0
        raw_cur = str(row.get("currency") or "").strip().upper()
        return {"name": str(row.get("name") or "?")[:80],
                "currency": normalize_currency(raw_cur),
                "impact": str(row.get("impact") or ""),
                "when": when.isoformat(),
                "hours_until": round(hours, 1)}

    window_h = float(CFG["event_window_hours"])
    horizon_h = float(CFG["event_lookahead_days"]) * 24.0
    entries = [_entry(w, r) for w, r in upcoming
               if (w - now).total_seconds() / 3600.0 <= horizon_h]
    next_event = entries[0] if entries else _entry(*upcoming[0])
    return {
        "next_event": next_event,
        "in_event_window": next_event["hours_until"] <= window_h,
        "window_hours": window_h,
        "events_next_7d": entries[:5],
    }


# release surprises (macro-context layer)

_VALUE_SUFFIX = {"K": 1e3, "M": 1e6, "B": 1e9, "T": 1e12}


def parse_release_value(raw) -> float | None:
    """Parse a calendar figure — "0.2%", "(1.2K)", "1,234", "−0.5%" — to a
    float, or None when unparseable.

    Units stay in whatever the source quotes (0.2% reads 0.2, 312K reads
    312000); surprise z-scores are unit-invariant within an event series as
    long as parsing is consistent. Parentheses count as negative.
    """
    if raw is None:
        return None
    text = (str(raw).strip().replace(",", "").replace("−", "-")
            .replace("(", "-").replace(")", ""))
    if not text or text in {"--", "-", "N/A", "<"}:
        return None
    if text.endswith("%"):
        text = text[:-1]
    mult = 1.0
    if text and text[-1].upper() in _VALUE_SUFFIX:
        mult = _VALUE_SUFFIX[text[-1].upper()]
        text = text[:-1]
    try:
        return float(text) * mult
    except ValueError:
        return None


def surprise_zscores(releases: list[dict], event_key: str,
                     *, min_history: int | None = None) -> dict | None:
    """Normalized surprise for one event series (rows in any order).

    Surprise_i = actual_i − forecast_i; the newest observation is scored
    against the mean/std of the PRIOR surprises (up to a trailing year of
    weekly data). None when either side of the newest row is missing, the
    history is shorter than ``surprise_min_history`` or the std is zero —
    a thin series is reported as absent, never as a fabricated z.
    """
    if min_history is None:
        min_history = int(CFG["surprise_min_history"])
    parsed: list[tuple[str, float]] = []
    for r in releases:
        actual = parse_release_value(r.get("actual"))
        forecast = parse_release_value(r.get("forecast"))
        if actual is None or forecast is None:
            continue
        parsed.append((str(r.get("scheduled_at") or ""), actual - forecast))
    parsed.sort(key=lambda pair: pair[0])
    if len(parsed) < min_history + 1:
        return None
    latest_date, latest = parsed[-1]
    history = [d for _, d in parsed[:-1]][-52:]
    mean = sum(history) / len(history)
    std = (sum((d - mean) ** 2 for d in history) / len(history)) ** 0.5
    if std <= 0:
        return None
    return {"event_key": event_key,
            "as_of": latest_date,
            "latest_surprise": round(latest, 4),
            "z": round((latest - mean) / std, 2),
            "n_history": len(history)}


def _triggers(rows: list[dict]) -> list[dict]:
    """Falsifiable trigger rows in the shared card shape."""
    out = []
    for trig in rows:
        cur = trig["current"]
        threshold = float(trig["threshold"])
        tripped = cur < threshold if trig["op"] == "<" else cur > threshold
        near = not tripped and abs(cur - threshold) <= 0.15 * abs(threshold)
        out.append({"metric": trig["metric"], "op": trig["op"],
                    "threshold": threshold, "current": round(cur, 4),
                    "state": "tripped" if tripped else ("near" if near else "clear")})
    return out


def _finish(card: dict, items: list[dict], weights: dict[str, int],
            triggers: list[dict], candles: list[dict],
            vintages: list[str], *, score_version: int = 2) -> dict:
    as_of = str((candles[-1].get("date") or "")) if candles else ""
    score = (_graded_score(items, weights)
             if score_version >= 3
             else _score_from_checklist(items, weights))
    card.update({
        "score_version": score_version,
        "underwriting_score": score,
        "verdict": verdict_from_score(score),
        "checklist": items,
        "timing": timing_from_candles(candles),
        "triggers": _triggers(triggers),
        "as_of": as_of,
        "data_hash": hashlib.sha256(
            f"{as_of}|{'|'.join(sorted(v for v in vintages if v))}".encode()
        ).hexdigest(),
        "computed_at": None,  # service layer stamps wall-clock
    })
    return card


# crypto (v3: graded drivers, six layers, coverage-honest)

_CRYPTO_LAYER_LABELS = {
    "cycle": "Cycle & valuation",
    "flows": "Flows & demand",
    "positioning": "Positioning & fragility",
    "trend": "Trend & structure",
    "sentiment": "Sentiment",
    "macro": "Macro & liquidity",
}


def _ratio(price: float | None, base: float | None) -> float | None:
    if price and base and base > 0:
        return price / base
    return None


def _weekly_closes(candles: list[dict]) -> list[float]:
    """Last close per ISO week (BTC trades daily; missing days only thin a
    week, never misplace it)."""
    weeks: dict[tuple, float] = {}
    for candle in candles:
        try:
            key = dt_lib.date.fromisoformat(
                str(candle.get("date") or "")[:10]).isocalendar()[:2]
        except ValueError:
            continue
        close = candle.get("close")
        if close:
            weeks[key] = float(close)
    return [weeks[key] for key in sorted(weeks)]


def _drawdown_from_ath(closes: list[float]) -> float | None:
    if not closes:
        return None
    high = max(closes)
    if high <= 0:
        return None
    return closes[-1] / high - 1.0


def _halving_phase_days(as_of: str) -> int | None:
    dates = [dt_lib.date.fromisoformat(d) for d in CFG["halving_dates"]]
    try:
        today = dt_lib.date.fromisoformat((as_of or "")[:10])
    except ValueError:
        return None
    past = [d for d in dates if d <= today]
    return (today - past[-1]).days if past else None


def _risk_card(vol_1y: float | None, drawdown: float | None) -> dict | None:
    """'How much, not whether': vol-contribution sizing rows (display-only)."""
    if not vol_1y or vol_1y <= 0:
        return None
    targets = CFG["crypto_risk_targets"]
    return {
        "vol_1y": vol_1y,
        "drawdown_ath": drawdown,
        "allocations_pct": {
            profile: round(min(target / vol_1y,
                               CFG["crypto_risk_alloc_cap"]) * 100.0, 1)
            for profile, target in targets.items()
        },
        "note": "vol-contribution sizing — each allocation adds roughly that "
                "share × BTC volatility to portfolio risk; BlackRock's "
                "published anchor is 1-2%.",
    }


def compute_crypto_scorecard(display: str, name: str, candles: list[dict],
                             *, funding: dict | None = None,
                             oi: dict | None = None,
                             fear_greed: dict | None = None,
                             onchain: dict | None = None,
                             etf: dict | None = None,
                             stablecoins: dict | None = None,
                             regime: dict | None = None) -> dict:
    """Graded six-layer card. Every driver scores 0-100 (higher = more
    supportive of a long-term entry) or reports na; the composite is a
    weighted mean over live drivers, withheld/capped when coverage is thin.
    On-chain layers are BTC-only until the sources cover more assets."""
    items: list[dict] = []
    closes = _closes(candles)
    price = closes[-1] if closes else None
    triggers: list[dict] = []
    weights = CFG["crypto_driver_weights"]
    bands = CFG["crypto_bands"]
    oc = onchain or {}
    fg = fear_greed or {}
    fund = funding or {}
    vintages = [fund.get("as_of") or "", (oi or {}).get("as_of") or "",
                fg.get("as_of") or "", oc.get("as_of") or "",
                (etf or {}).get("as_of") or "",
                (stablecoins or {}).get("as_of") or "",
                (regime or {}).get("as_of") or ""]

    # layer: cycle & valuation (on-chain)
    if oc.get("mvrv_z") is not None:
        z = float(oc["mvrv_z"])
        _emit_scored(items, "mvrv_z", "cycle", _band_score(z, bands["mvrv_z"]),
                     f"MVRV-Z {z:.2f} — price vs average holder cost basis "
                     "(bottom-reliable, top-signals degraded post-ETF)")
        triggers.append({"metric": "mvrv_z", "op": ">", "threshold": 4.0,
                         "current": round(z, 2)})
    else:
        _emit_scored(items, "mvrv_z", "cycle", None,
                     "on-chain series unavailable (no token or BTC-only source)")
    if oc.get("aviv") is not None:
        v = float(oc["aviv"])
        _emit_scored(items, "aviv", "cycle", _band_score(v, bands["aviv"]),
                     f"AVIV {v:.2f} — active vs investor value (cointime cycle anchor)")
    else:
        _emit_scored(items, "aviv", "cycle", None, "on-chain series unavailable")
    for item_id, series_key, note in (
            ("price_vs_rp", "rp", "average holder cost"),
            ("price_vs_rp_lth", "rp_lth", "long-term holder cost — overhead supply above 1.0x"),
            ("price_vs_rp_sth", "rp_sth", "short-term holder cost — local support test"),
            ("cointime_vs_price", "cointime_price", "cointime fair-value anchor")):
        ratio = _ratio(price, oc.get(series_key))
        if ratio is not None:
            _emit_scored(items, item_id, "cycle",
                         _band_score(ratio, bands[item_id]),
                         f"price {ratio:.2f}x {note}")
        else:
            _emit_scored(items, item_id, "cycle", None,
                         "on-chain series unavailable")
    if oc.get("sopr_lth") is not None:
        v = float(oc["sopr_lth"])
        _emit_scored(items, "sopr_lth", "cycle",
                     _band_score(v, bands["sopr_lth"]),
                     f"LTH SOPR {v:.2f} — long holders realise "
                     f"{'profits' if v >= 1.0 else 'losses'} on spent coins")
    else:
        _emit_scored(items, "sopr_lth", "cycle", None,
                     "on-chain series unavailable")

    # layer: flows & demand
    if etf and etf.get("avg_daily_usd_m") is not None:
        avg = float(etf["avg_daily_usd_m"])
        window = etf.get("window_days") or 0
        _emit_scored(items, "etf_flow", "flows",
                     _band_score(avg, bands["etf_flow"]),
                     f"spot-ETF net flow {avg:+.0f} US$m/day over the last "
                     f"{window} trading days")
        triggers.append({"metric": "etf_avg_daily_usd_m", "op": "<",
                         "threshold": -60.0, "current": round(avg, 1)})
    else:
        _emit_scored(items, "etf_flow", "flows", None, "ETF flow table unavailable")
    if stablecoins and stablecoins.get("change_30d_pct") is not None:
        chg = float(stablecoins["change_30d_pct"])
        _emit_scored(items, "stablecoin_growth", "flows",
                     _band_score(chg, bands["stablecoin_growth"]),
                     f"stablecoin supply {chg:+.1f}% (30d) — sideline buying power")
    else:
        _emit_scored(items, "stablecoin_growth", "flows", None,
                     "stablecoin series unavailable")
    if oc.get("realized_cap_30d_pct") is not None:
        chg = float(oc["realized_cap_30d_pct"])
        _emit_scored(items, "realized_cap_trend", "flows",
                     _band_score(chg, bands["realized_cap_trend"]),
                     f"realized cap {chg:+.1f}% (30d) — capital settling "
                     "on-chain (apparent-demand proxy)")
    else:
        _emit_scored(items, "realized_cap_trend", "flows", None,
                     "on-chain series unavailable")

    # layer: positioning & fragility
    if fund.get("pct_window") is not None:
        pct = float(fund["pct_window"])
        ann = fund.get("ann_current_pct")
        _emit_scored(items, "funding_regime", "positioning",
                     _band_score(pct, bands["funding_regime"]),
                     f"funding {pct * 100:.0f}th pct of window"
                     + (f" (~{ann}% ann. cost to longs)" if ann is not None else ""))
        triggers.append({"metric": "funding_pct_window", "op": ">",
                         "threshold": CFG["funding_crowded_pct"],
                         "current": pct})
    else:
        _emit_scored(items, "funding_regime", "positioning", None,
                     "no perpetual funding data")
    if oi and oi.get("oi_change_7d_pct") is not None:
        oi_chg = float(oi["oi_change_7d_pct"])
        px_chg = _ret_pct(closes, 7)
        if px_chg is None:
            _emit_scored(items, "oi_quadrant", "positioning", None,
                         "price history too short for a 7d change")
        else:
            if oi_chg > 0 and px_chg > 0:
                score, label = 70, "new money entering long"
            elif oi_chg <= 0 and px_chg > 0:
                score, label = 55, "short covering — less sustainable"
            elif oi_chg > 0 and px_chg <= 0:
                score, label = 30, "shorts building into weakness"
            else:
                score, label = 35, "leverage flushing out"
            hot_funding = (fund.get("pct_window") is not None
                           and float(fund["pct_window"]) >= 0.75)
            if hot_funding and oi_chg < 0 and px_chg <= 0:
                score, label = 25, "DELEVERAGING — longs unwinding while still paying up"
            _emit_scored(items, "oi_quadrant", "positioning", score,
                         f"OI {oi_chg:+.1f}% / price {px_chg:+.1f}% (7d) — {label}")
            triggers.append({"metric": "oi_change_7d_pct", "op": ">",
                             "threshold": CFG["oi_build_pct"],
                             "current": oi_chg})
    else:
        _emit_scored(items, "oi_quadrant", "positioning", None,
                     "no open-interest history")

    # layer: trend & cycle structure
    ma50, ma200 = _ma(closes, 50), _ma(closes, 200)
    if ma200 and price:
        dist = price / ma200 - 1.0
        score = _band_score(dist, CFG["crypto_trend_bands"])
        golden = ma50 is not None and ma50 > ma200
        if not golden:
            score = min(score, 50)
        _emit_scored(items, "trend_200d", "trend", score,
                     f"price {dist:+.0%} vs 200d avg; 50d "
                     f"{'above' if golden else 'below'} 200d")
    else:
        _emit_scored(items, "trend_200d", "trend", None,
                     "price history shorter than 200 sessions")
    drawdown = _drawdown_from_ath(closes)
    if drawdown is not None and len(closes) >= 365:
        years = len(closes) / 365.0
        _emit_scored(items, "drawdown_ath", "trend",
                     _band_score(drawdown, bands["drawdown_ath"]),
                     f"{drawdown:.0%} from the {years:.0f}y-window high")
    else:
        _emit_scored(items, "drawdown_ath", "trend", None,
                     "insufficient price history for a drawdown read")
    as_of = str((candles[-1].get("date") or "")) if candles else ""
    halving_days = _halving_phase_days(as_of)
    if halving_days is not None:
        _emit_scored(items, "halving_phase", "trend",
                     _band_score(halving_days, bands["halving_phase"]),
                     f"day {halving_days} of the ~4y halving cycle "
                     "(n=3 historical cycles — weak evidence, disclosed)")
    else:
        _emit_scored(items, "halving_phase", "trend", None,
                     "no candle dates for cycle math")
    weekly = _weekly_closes(candles)
    if len(weekly) >= 200:
        ma50w = sum(weekly[-50:]) / 50.0
        ma200w = sum(weekly[-200:]) / 200.0
        spot = weekly[-1]
        if spot > ma200w and ma50w > ma200w:
            score, label = 75, "above both"
        elif spot > ma200w:
            score, label = 55, "above the 200w, 50w below"
        else:
            score, label = 25, "below the 200w line"
        _emit_scored(items, "weekly_structure", "trend", score,
                     f"weekly structure: {label} (200w = historic bull/bear line)")
    else:
        _emit_scored(items, "weekly_structure", "trend", None,
                     "price history shorter than 200 weeks")

    # layer: sentiment (contrarian at extremes)
    if fg.get("value") is not None:
        v = int(fg["value"])
        detail = (f"F&G {v} ({fg.get('label') or '?'})"
                  + (f" — {fg['state'].lower()} for {fg['days_in_state']}d"
                     if fg.get("state") and fg.get("days_in_state") else "")
                  + (f" · {fg['percentile_1y'] * 100:.0f}th pct of 1y"
                     if fg.get("percentile_1y") is not None else ""))
        _emit_scored(items, "fear_greed_contrarian", "sentiment",
                     _band_score(v, bands["fear_greed_contrarian"]), detail)
        triggers.append({"metric": "fear_greed", "op": ">",
                         "threshold": CFG["fear_greed_hi"],
                         "current": float(v)})
    else:
        _emit_scored(items, "fear_greed_contrarian", "sentiment", None,
                     "no fear & greed data")

    # layer: macro & liquidity regime
    if regime and regime.get("dxy_slope_30d") is not None:
        slope = float(regime["dxy_slope_30d"])
        _emit_scored(items, "dxy_trend", "macro",
                     _band_score(slope, bands["dxy_trend"]),
                     f"dollar index {slope:+.1f}pts (30d) — "
                     f"{'supportive' if slope < 0 else 'headwind'} for risk assets")
    else:
        _emit_scored(items, "dxy_trend", "macro", None,
                     "dollar series unavailable (FRED key absent?)")
    if regime and regime.get("real10_slope_30d") is not None:
        slope = float(regime["real10_slope_30d"])
        _emit_scored(items, "real_yield_trend", "macro",
                     _band_score(slope, bands["real_yield_trend"]),
                     f"real 10y yield {slope:+.2f}pp (30d) — "
                     f"{'easing' if slope < 0 else 'rising'} competition for non-yielding assets")
    else:
        _emit_scored(items, "real_yield_trend", "macro", None,
                     "real-yield series unavailable")
    if regime and regime.get("m2_yoy_pct") is not None:
        yoy = float(regime["m2_yoy_pct"])
        _emit_scored(items, "m2_yoy", "macro",
                     _band_score(yoy, bands["m2_yoy"]),
                     f"US M2 {yoy:+.1f}% YoY — liquidity tide")
    else:
        _emit_scored(items, "m2_yoy", "macro", None,
                     "M2 series unavailable")

    card = {
        "asset_class": "crypto",
        "asset_class_label": ASSET_CLASS_LABELS["crypto"],
        "symbol": display,
        "name": name or display,
        "filing_vintage": "",  # no filings; cache validity rides as_of
        "compat_note": "",
        "layer_labels": _CRYPTO_LAYER_LABELS,
        "signals": {"funding": funding, "open_interest": oi,
                    "fear_greed": fear_greed, "onchain": onchain,
                    "etf_flows": etf, "stablecoins": stablecoins,
                    "macro_regime": regime},
    }
    card = _finish(card, items, weights, triggers, candles, vintages,
                   score_version=3)
    card["risk"] = _risk_card(
        (card.get("timing", {}).get("vol_1y") or {}).get("value"),
        drawdown)
    return card


# fx

def compute_fx_scorecard(display: str, name: str, candles: list[dict],
                         *, base_rate: float | None = None,
                         quote_rate: float | None = None,
                         cot: dict | None = None,
                         regime: dict | None = None) -> dict:
    items: list[dict] = []
    closes = _closes(candles)
    triggers: list[dict] = []
    vintages = [(cot or {}).get("as_of") or "",
                (regime or {}).get("as_of") or ""]

    _trend_item(items, closes)

    if base_rate is not None and quote_rate is not None:
        diff = base_rate - quote_rate
        _emit(items, "carry", "pass" if diff > 0 else "fail",
              f"policy differential {diff:+.2f}pp ann. "
              f"(long {display[:3]} @ {base_rate:.2f}% vs {display[3:]} @ {quote_rate:.2f}%)")
        triggers.append({"metric": "carry_pp", "op": "<",
                         "threshold": -2.0, "current": diff})
    else:
        _emit(items, "carry", "na", "policy rates unavailable (FRED key absent?)")

    # carry quality — NON-SCORED context: |carry| per unit of realised vol
    # (thin compensation for the risk taken; the crash-risk disclosure for
    # the carry item above)
    carry_quality: dict | None = None
    if base_rate is not None and quote_rate is not None and len(closes) > 90:
        rets = [closes[i] / closes[i - 1] - 1.0
                for i in range(len(closes) - 90, len(closes))]
        mean = sum(rets) / len(rets)
        vol_ann = (sum((r - mean) ** 2 for r in rets) / len(rets)) ** 0.5 \
            * (252 ** 0.5) * 100.0
        carry = abs(base_rate - quote_rate)
        if vol_ann > 0:
            carry_quality = {"carry_pp": round(carry, 2),
                             "vol_ann_pct": round(vol_ann, 1),
                             "ratio": round(carry / vol_ann, 2)}

    window = closes[-CFG["fx_valuation_window_days"]:] \
        if len(closes) > CFG["fx_valuation_window_days"] else closes
    pct = percentile_below(window[:-1], closes[-1]) if len(window) > 60 and closes else None
    if pct is not None:
        stretched = pct >= CFG["fx_stretch_pct"]
        _emit(items, "valuation_stretch", "fail" if stretched else "pass",
              f"spot at percentile {pct * 100:.0f}% of {len(window)}-session window"
              + (" — stretched" if stretched else ""))
    else:
        _emit(items, "valuation_stretch", "na", "insufficient spot history")

    _cot_item(items, cot, CFG["cot_crowded_pct"])

    card = {
        "asset_class": "fx",
        "asset_class_label": ASSET_CLASS_LABELS["fx"],
        "symbol": display,
        "name": name or display,
        "filing_vintage": "",
        "compat_note": "",
        # macro_regime reuses the crypto bundle (dollar/yield/M2 slopes +
        # the Fed-path proxy) — one cached fetch, each engine reads its keys
        "signals": {"base_rate": base_rate, "quote_rate": quote_rate,
                    "cot": cot, "macro_regime": regime,
                    "carry_quality": carry_quality},
    }
    return _finish(card, items, CFG["macro_weights"]["fx"], triggers,
                   candles, vintages)


# commodities

def compute_commodity_scorecard(display: str, name: str, candles: list[dict],
                                *, cot: dict | None = None,
                                macro_backdrop: dict | None = None,
                                curve: dict | None = None,
                                inventories: dict | None = None) -> dict:
    items: list[dict] = []
    closes = _closes(candles)
    triggers: list[dict] = []
    vintages = [(cot or {}).get("as_of") or "",
                (macro_backdrop or {}).get("as_of") or "",
                (curve or {}).get("front_as_of") or "",
                (inventories or {}).get("as_of") or ""]

    _trend_item(items, closes)
    _cot_item(items, cot, CFG["cot_crowded_pct"])

    # roll yield — the term-structure signal unique to commodities
    if curve and curve.get("front_close") and curve.get("deferred_close") \
            and curve.get("months_gap"):
        roll = (math.log(float(curve["front_close"]) / float(curve["deferred_close"]))
                * 12.0 / int(curve["months_gap"]) * 100.0)
        structure = "backwardated" if roll > 0 else "contango"
        drag = roll <= CFG["roll_yield_fail_pct"]
        _emit(items, "roll_yield", "fail" if drag else "pass",
              f"{structure} — annualised roll {roll:+.1f}% over "
              f"{curve['months_gap']}m "
              f"({curve['front_contract']} vs {curve['deferred_contract']})"
              + (" — deep-contango drag" if drag else ""))
        triggers.append({"metric": "roll_yield_ann_pct", "op": "<",
                         "threshold": CFG["roll_yield_fail_pct"],
                         "current": round(roll, 2)})
    else:
        _emit(items, "roll_yield", "na",
              "no dated-contract curve for this market (far legs unlisted?)")

    # inventories — physical glut/tightness (energy only, EIA-keyed)
    if inventories and inventories.get("pct_vs_5y") is not None:
        vs5y = float(inventories["pct_vs_5y"])
        glut = vs5y >= CFG["inventory_glut_pct"]
        kind = "seasonal" if inventories.get("seasonal") else "plain"
        _emit(items, "inventory_pressure", "fail" if glut else "pass",
              f"stocks {vs5y:+.1f}% vs the 5-year {kind} average"
              + (" — glut" if glut else " — balanced-to-tight"))
        triggers.append({"metric": "inventory_vs_5y_pct", "op": ">",
                         "threshold": CFG["inventory_glut_pct"],
                         "current": vs5y})
    else:
        _emit(items, "inventory_pressure", "na",
              "no EIA inventory series (key absent or non-energy market)")

    if macro_backdrop and macro_backdrop.get("change_1y_pp") is not None:
        chg = float(macro_backdrop["change_1y_pp"])
        # gold-specific for now: sharply rising real/nominal yields are the
        # classic headwind; other commodities get the DXY-style note via na
        headwind = chg >= 0.75
        _emit(items, "macro_backdrop", "fail" if headwind else "pass",
              f"10y yield {chg:+.2f}pp vs a year ago"
              + (" — rising-yield headwind" if headwind else ""))
    else:
        _emit(items, "macro_backdrop", "na", "macro series unavailable (FRED key absent?)")

    r3 = _ret_pct(closes, 63)
    if r3 is not None:
        _emit(items, "momentum_3m", "pass" if r3 > 0 else "fail",
              f"3-month spot change {r3:+.1f}%")
        triggers.append({"metric": "ret_3m_pct", "op": "<",
                         "threshold": -15.0, "current": r3})
    else:
        _emit(items, "momentum_3m", "na", "price history too short")

    card = {
        "asset_class": "commodity",
        "asset_class_label": ASSET_CLASS_LABELS["commodity"],
        "symbol": display,
        "name": name or display,
        "filing_vintage": "",
        "compat_note": "",
        "signals": {"cot": cot, "macro_backdrop": macro_backdrop,
                    "curve": curve, "inventories": inventories},
    }
    return _finish(card, items, CFG["macro_weights"]["commodity"], triggers,
                   candles, vintages)
