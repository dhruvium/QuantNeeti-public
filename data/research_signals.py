"""Cached market-signal adapters (analyst, SEC Form 4 insider, options, short interest, news tone)."""

from __future__ import annotations

import datetime as dt_lib
import json
import logging
import os
import time
import xml.etree.ElementTree as ET

import requests

from config.research_config import RESEARCH_CONFIG as CFG
from core.utils import db_connection

logger = logging.getLogger(__name__)

FINNHUB_BASE = "https://finnhub.io/api/v1"
EDGAR_SUBMISSIONS_URL = "https://data.sec.gov/submissions/CIK{cik:010d}.json"

# Form 4 transaction codes worth counting. P/S are the open-market moves;
# M (option exercise) is buying-flavored, F/4 (tax withholding) is mechanical
# selling that shouldn't read as conviction.
_BUY_CODES = frozenset({"P", "M"})
_SELL_CODES = frozenset({"S", "F", "4"})

_ensured = False


def _ensure_tables() -> None:
    global _ensured
    if _ensured:
        return
    with db_connection() as conn:
        conn.execute(
            """CREATE TABLE IF NOT EXISTS research_signals (
                symbol     TEXT NOT NULL,
                kind       TEXT NOT NULL,
                payload    TEXT NOT NULL,
                fetched_at TEXT NOT NULL,
                PRIMARY KEY (symbol, kind)
            )"""
        )
    _ensured = True
    logger.info("research signal cache table ready.")


def signals_enabled() -> bool:
    return (os.environ.get("RESEARCH_SIGNALS_ENABLED", "1").strip() or "1") not in {"0", "false", "FALSE"}


def _cache_get(symbol: str, kind: str) -> dict | None:
    _ensure_tables()
    cutoff = (dt_lib.datetime.now(dt_lib.timezone.utc)
              - dt_lib.timedelta(hours=CFG["signals_ttl_hours"])
              ).strftime("%Y-%m-%d %H:%M:%S")
    with db_connection() as conn:
        row = conn.execute(
            "SELECT payload FROM research_signals WHERE symbol = ? AND kind = ? AND fetched_at >= ?",
            (symbol, kind, cutoff),
        ).fetchone()
    if row is None:
        return None
    try:
        out = json.loads(row["payload"])
        return out if isinstance(out, dict) else None
    except (TypeError, ValueError):
        return None


def _cache_put(symbol: str, kind: str, payload: dict) -> None:
    _ensure_tables()
    now = dt_lib.datetime.now(dt_lib.timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    with db_connection() as conn:
        conn.execute(
            """INSERT INTO research_signals (symbol, kind, payload, fetched_at)
               VALUES (?, ?, ?, ?)
               ON CONFLICT(symbol, kind) DO UPDATE SET payload=excluded.payload,
                 fetched_at=excluded.fetched_at""",
            (symbol, kind, json.dumps(payload, ensure_ascii=False), now),
        )


def _cached(symbol: str, kind: str, produce) -> dict | None:
    """Cache-through helper: TTL hit, else ``produce()`` (None-safe)."""
    if not signals_enabled():
        return None
    hit = _cache_get(symbol, kind)
    if hit is not None:
        return hit
    try:
        fresh = produce()
    except Exception as exc:
        logger.info("signal %s unavailable for %s: %s", kind, symbol, exc)
        return None
    if fresh:
        _cache_put(symbol, kind, fresh)
    return fresh or None


# analyst (Finnhub — key shared with the news pipeline)

def _finnhub_get(path: str, params: dict, timeout: float = 8.0) -> dict | None:
    key = (os.environ.get("FINNHUB_API_KEY") or "").strip()
    if not key:
        return None
    resp = requests.get(f"{FINNHUB_BASE}{path}",
                        params={**params, "token": key}, timeout=timeout)
    resp.raise_for_status()
    return resp.json()


def fetch_analyst(symbol: str) -> dict | None:
    """Consensus rating, mean price target, and the last EPS surprise."""

    def _produce() -> dict | None:
        out: dict = {}
        recs = _finnhub_get("/stock/recommendation", {"symbol": symbol}) or []
        if recs:
            latest = recs[0]  # Finnhub returns most recent period first
            n_total = sum(int(latest.get(k) or 0) for k in
                          ("buy", "hold", "sell", "strongBuy", "strongSell"))
            out.update({
                "consensus": str(latest.get("consensus") or "").lower() or None,
                "n_analysts": n_total,
                "buy_ratio": (round((int(latest.get("strongBuy") or 0)
                                     + int(latest.get("buy") or 0)) / n_total, 3)
                              if n_total else None),
            })
        target = _finnhub_get("/stock/price-target", {"symbol": symbol}) or {}
        if target.get("targetMean"):
            out["target_mean"] = float(target["targetMean"])
            for key, src in (("target_hi", "targetHigh"), ("target_lo", "targetLow")):
                if target.get(src):
                    out[key] = float(target[src])
        today = dt_lib.date.today()
        # last 90d window finds the most recent printed quarter
        earnings = _finnhub_get("/calendar/earnings", {
            "from": (today - dt_lib.timedelta(days=90)).isoformat(),
            "to": today.isoformat(), "symbol": symbol}) or {}
        printed = [e for e in (earnings.get("earningsCalendar") or [])
                   if e.get("epsActual") is not None and e.get("epsEstimate") is not None]
        if printed:
            last = printed[-1]
            est = float(last["epsEstimate"])
            if est != 0:
                out["surprise_pct"] = round((float(last["epsActual"]) - est) / abs(est) * 100, 1)
            out["period_end"] = str(last.get("periodEnd") or "")
        if not out:
            return None  # unconfigured key / empty responses — honest absence
        out["as_of"] = dt_lib.date.today().isoformat()
        return out

    return _cached(symbol, "analyst", _produce)


# insider (SEC Form 4 via submissions + filing XML)

def _edgar_headers() -> dict:
    from data.edgar_client import user_agent

    return {"User-Agent": user_agent(), "Accept": "application/json"}


def _form4_net_flow(xml_text: str) -> tuple[float, float, int, int] | None:
    """One Form 4 XML -> (buy_usd, sell_usd, n_buy_tx, n_sell_tx).

    Sums non-derivative open-market transactions (codes P/M buy-flavored,
    S/F/4 sell-flavored) using shares × reported price per share.
    """
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return None
    buy = sell = 0.0
    n_buy = n_sell = 0
    for tx in root.iter("nonDerivativeTransaction"):
        code = (tx.findtext("transactionCode") or "").strip().upper()
        if code not in _BUY_CODES and code not in _SELL_CODES:
            continue
        try:
            shares = abs(float(tx.findtext(".//transactionShares/value") or 0.0))
            price = float(tx.findtext(".//transactionPricePerShare/value") or 0.0)
        except (TypeError, ValueError):
            continue
        if shares <= 0:
            continue
        if code in _BUY_CODES:
            buy += shares * price
            n_buy += 1
        else:
            sell += shares * price
            n_sell += 1
    return buy, sell, n_buy, n_sell


def fetch_insider(symbol: str) -> dict | None:
    """Net open-market insider flow over the configured window."""

    def _produce() -> dict | None:
        from data.edgar_client import resolve_cik  # noqa: F401  (UA check piggybacks)

        _edgar_headers()
        cik = resolve_cik(symbol)
        if not cik:
            return None
        resp = requests.get(EDGAR_SUBMISSIONS_URL.format(cik=cik),
                            headers=_edgar_headers(), timeout=12.0)
        resp.raise_for_status()
        recent = ((resp.json() or {}).get("filings") or {}).get("recent") or {}
        forms = recent.get("form") or []
        cutoff = (dt_lib.date.today()
                  - dt_lib.timedelta(days=CFG["insider_window_days"])).isoformat()
        picked: list[tuple[str, str, str]] = []  # (filed, accession, primary doc)
        for i, form in enumerate(forms):
            if str(form).strip().upper() != "4":
                continue
            filed = str((recent.get("filingDate") or [])[i] or "")[:10]
            if not filed or filed < cutoff:
                continue
            accn = str((recent.get("accessionNumber") or [])[i] or "")
            doc = str((recent.get("primaryDocument") or [])[i] or "")
            if accn and doc:
                picked.append((filed, accn, doc))
        if not picked:
            return None

        buy = sell = 0.0
        n_buy = n_sell = 0
        latest_filed = ""
        for filed, accn, doc in sorted(picked)[-CFG["insider_max_filings"]:]:
            latest_filed = max(latest_filed, filed)
            url = (f"https://www.sec.gov/Archives/edgar/data/{cik}/"
                   f"{accn.replace('-', '')}/{doc}")
            try:
                xml_resp = requests.get(url, headers=_edgar_headers(), timeout=12.0)
                xml_resp.raise_for_status()
            except requests.RequestException as exc:
                logger.info("Form 4 fetch failed for %s: %s", symbol, exc)
                continue
            parsed = _form4_net_flow(xml_resp.text)
            if parsed is None:
                continue
            buy += parsed[0]
            sell += parsed[1]
            n_buy += parsed[2]
            n_sell += parsed[3]
            time.sleep(0.12)  # stay well inside the SEC 10 req/s fair-access cap

        return {
            "net_usd": round(buy - sell, 2),
            "buy_usd": round(buy, 2),
            "sell_usd": round(sell, 2),
            "filings": len(picked),
            "buy_tx": n_buy,
            "sell_tx": n_sell,
            "window_days": CFG["insider_window_days"],
            "as_of": latest_filed or dt_lib.date.today().isoformat(),
        }

    return _cached(symbol, "insider", _produce)


# institutional ownership (profile piggyback; 13F bulk deferred)

def fetch_institutional(symbol: str) -> dict | None:
    """heldPercentInsiders / heldPercentInstitutions from the profile store
    (yfinance fields — the same data 13F aggregates publish quarterly)."""

    def _produce() -> dict | None:
        from core.market_helpers import fetch_asset_profile

        profile = fetch_asset_profile(symbol) or {}
        out = {}
        for key in ("held_percent_insiders", "held_percent_institutions"):
            val = profile.get(key)
            if val is not None:
                out[key] = float(val)
        if not out:
            return None
        out["as_of"] = dt_lib.date.today().isoformat()
        return out

    return _cached(symbol, "institutional", _produce)


# options (ATM IV + put/call OI via yfinance)

def fetch_options(symbol: str) -> dict | None:
    """Nearest-expiry chain: ATM call IV and aggregate put/call OI ratio."""

    def _produce() -> dict | None:
        import yfinance as yf

        ticker = yf.Ticker(symbol)
        expiries = list(ticker.options or [])
        if not expiries:
            return None
        chain = ticker.option_chain(expiries[0])
        spot = None
        try:
            spot = float(ticker.fast_info.get("lastPrice") or 0.0) or None
        except Exception:
            spot = None
        if spot is None:
            # fall back to the midpoint of the chain's strike range
            strikes = sorted(set(chain.calls["strike"].tolist()
                                 + chain.puts["strike"].tolist()))
            if not strikes:
                return None
            spot = strikes[len(strikes) // 2]
        atm = min(chain.calls.itertuples(),
                  key=lambda r: abs(r.strike - spot), default=None)
        iv_atm = float(getattr(atm, "impliedVolatility", 0.0) or 0.0) or None
        call_oi = float(chain.calls["openInterest"].sum() or 0.0)
        put_oi = float(chain.puts["openInterest"].sum() or 0.0)
        pc_oi = round(put_oi / call_oi, 3) if call_oi > 0 else None
        if iv_atm is None and pc_oi is None:
            return None
        return {"iv_atm": round(iv_atm, 4) if iv_atm is not None else None,
                "pc_oi": pc_oi, "expiry": expiries[0],
                "as_of": dt_lib.date.today().isoformat()}

    return _cached(symbol, "options", _produce)


# short interest (FINRA biweekly data surfaced via yfinance)

def fetch_short_interest(symbol: str) -> dict | None:
    """% of float shorted and days-to-cover (biweekly settlement cadence)."""

    def _produce() -> dict | None:
        import yfinance as yf

        info = yf.Ticker(symbol).info or {}
        out: dict = {}
        if info.get("shortPercentOfFloat") is not None:
            # yahoo reports this as a fraction (0.031 = 3.1%)
            val = float(info["shortPercentOfFloat"])
            out["pct_float"] = round(val * 100.0, 2) if val < 1.0 else round(val, 2)
        if info.get("shortRatio") is not None:
            out["days_to_cover"] = round(float(info["shortRatio"]), 2)
        if not out:
            return None
        out["as_of"] = dt_lib.date.today().isoformat()
        return out

    return _cached(symbol, "short", _produce)


# news tone (pipeline sentiment, 7d vs prior 30d)

def fetch_tone(symbol: str) -> dict | None:
    """Sentiment mix of ticker-tagged headlines: last 7d against the prior
    30d baseline. Meaningful only with the 90d retention bump."""

    def _produce() -> dict | None:
        now = dt_lib.datetime.now(dt_lib.timezone.utc)
        d7 = (now - dt_lib.timedelta(days=7)).strftime("%Y-%m-%d %H:%M:%S")
        d37 = (now - dt_lib.timedelta(days=37)).strftime("%Y-%m-%d %H:%M:%S")
        like = f'%"{symbol}"%'
        with db_connection() as conn:
            recent = dict(conn.execute(
                """SELECT sentiment, COUNT(*) FROM news
                   WHERE affected_tickers LIKE ? AND extracted_at >= ?
                   GROUP BY sentiment""",
                (like, d7)).fetchall())
            prior = dict(conn.execute(
                """SELECT sentiment, COUNT(*) FROM news
                   WHERE affected_tickers LIKE ? AND extracted_at >= ? AND extracted_at < ?
                   GROUP BY sentiment""",
                (like, d37, d7)).fetchall())

        def _score(mix: dict) -> float | None:
            pos = int(mix.get("POSITIVE") or 0)
            neg = int(mix.get("NEGATIVE") or 0)
            total = pos + neg
            return (pos - neg) / total if total else None

        cur, base = _score(recent), _score(prior)
        if cur is None:
            return None
        return {"score_7d": round(cur, 3),
                "score_prior_30d": round(base, 3) if base is not None else None,
                "n_7d": sum(int(v or 0) for v in recent.values()),
                "n_prior_30d": sum(int(v or 0) for v in prior.values()),
                "as_of": dt_lib.date.today().isoformat()}

    return _cached(symbol, "tone", _produce)


# assembly

def assemble_signals(symbol: str) -> dict:
    """All equity-side signals for one symbol. Each adapter is independent —
    a failure (or the kill switch) leaves that key absent, never errors."""
    out: dict = {}
    for kind, fn in (("analyst", fetch_analyst),
                     ("insider", fetch_insider),
                     ("institutional", fetch_institutional),
                     ("options", fetch_options),
                     ("short", fetch_short_interest),
                     ("tone", fetch_tone)):
        try:
            payload = fn(symbol)
        except Exception as exc:  # belt & braces — the card must never 500
            logger.info("signal %s hard-failed for %s: %s", kind, symbol, exc)
            payload = None
        if payload:
            out[kind] = payload
    return out
