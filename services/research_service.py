"""Research orchestration service.

Glue between the pure scorecard engines and the data adapters. The equity
path (``core.stock_scorecard``) consumes EDGAR facts, the instrument
profile, daily candles, ticker-tagged news and the Phase-1 market-signal
bundle; non-equity symbols (crypto / fx / commodities) route through the
``core.macro_assets`` engines instead. Owns the research tables, the
GLOBAL scorecard cache (in-process fast path + SQLite row, single-flight
per symbol) and symbol validation + asset-class routing.

The report pipeline (M3) lives in ``services.research_ai_service`` and
consumes the scorecards produced here.
"""

from __future__ import annotations

import datetime as dt_lib
import json
import logging
import os
import re
import threading
import time
from typing import Any

from config.research_config import RESEARCH_CONFIG as CFG
from core.utils import db_connection
from core.time_utils import utc_now_iso_with_offset

logger = logging.getLogger(__name__)

_SYMBOL_RE = re.compile(r"^[A-Z][A-Z0-9.\-]{0,11}(?:=[A-Z])?$")

MACRO_CLASSES = frozenset({"crypto", "fx", "commodity"})
_MACRO_ENV_SWITCH = {
    "crypto": "RESEARCH_CRYPTO_ENABLED",
    "fx": "RESEARCH_FX_ENABLED",
    "commodity": "RESEARCH_COMMODITIES_ENABLED",
}

# in-process fast path (hot symbols) — the SQLite row is the real cache
_PROC_CACHE_TTL_SECONDS = 300
_proc_cache: dict[str, dict] = {}
_locks: dict[str, threading.Lock] = {}
_guard = threading.Lock()


class ResearchUnavailable(Exception):
    """Config missing (EDGAR UA unset) — surfaces as 503."""


class ResearchFetchError(Exception):
    """Upstream data failure — surfaces as 502."""


class ResearchUnsupportedAsset(Exception):
    """The symbol resolves (candles/profile exist) but has no SEC
    statements — non-US listings, ETFs/funds. Surfaces as the
    'not available here' notice, not an error."""

    def __init__(self, symbol: str, quote_type: str | None = None):
        self.symbol = symbol
        self.quote_type = (quote_type or "").upper() or None
        if self.quote_type in {"ETF", "MUTUALFUND", "FUND", "CLOSED_END_FUND"}:
            msg = (f"{symbol} is a fund — ETFs and mutual funds don't publish "
                   "the 10-K/20-F/40-F financial statements this engine audits.")
        else:
            msg = (f"{symbol} isn't an SEC-registered operating company "
                   "(no 10-K/20-F/40-F filings), so there are no audited "
                   "statements to underwrite.")
        self.message = msg + (" Crypto (BTCUSD), forex (EURUSD) and "
                              "commodities (GC=F) have their own scorecards.")
        super().__init__(self.message)


def normalize_symbol(raw: str) -> str | None:
    sym = (raw or "").strip().upper()
    if not _SYMBOL_RE.match(sym):
        return None
    return sym


# schema

def init_research_tables(conn) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS research_scorecards (
            symbol      TEXT PRIMARY KEY,
            data_hash   TEXT NOT NULL,
            payload     TEXT NOT NULL,
            computed_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS research_reports (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            symbol TEXT NOT NULL,
            data_hash TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'complete',
            payload TEXT NOT NULL DEFAULT '',
            news_digest TEXT NOT NULL DEFAULT '',
            tokens_prompt INTEGER NOT NULL DEFAULT 0,
            tokens_completion INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL,
            FOREIGN KEY(user_id) REFERENCES users(id) ON DELETE CASCADE
        );

        CREATE INDEX IF NOT EXISTS idx_research_reports_user
            ON research_reports(user_id, created_at);

        CREATE TABLE IF NOT EXISTS research_jobs (
            job_id TEXT PRIMARY KEY,
            user_id INTEGER NOT NULL,
            symbol TEXT NOT NULL,
            data_hash TEXT NOT NULL DEFAULT '',
            report_id INTEGER,
            credits_used INTEGER NOT NULL DEFAULT 0,
            status TEXT NOT NULL DEFAULT 'queued',
            stage TEXT NOT NULL DEFAULT 'queued',
            progress INTEGER NOT NULL DEFAULT 0,
            error TEXT,
            heartbeat REAL NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            FOREIGN KEY(user_id) REFERENCES users(id) ON DELETE CASCADE
        );

        CREATE INDEX IF NOT EXISTS idx_research_jobs_user
            ON research_jobs(user_id, updated_at);

        CREATE TABLE IF NOT EXISTS research_ai_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL DEFAULT 0,
            report_id INTEGER,
            symbol TEXT NOT NULL DEFAULT '',
            section TEXT NOT NULL,
            model TEXT NOT NULL DEFAULT '',
            prompt_tokens INTEGER NOT NULL DEFAULT 0,
            completion_tokens INTEGER NOT NULL DEFAULT 0,
            cached INTEGER NOT NULL DEFAULT 0,
            grounding_retries INTEGER NOT NULL DEFAULT 0,
            key_source TEXT NOT NULL DEFAULT 'shared',
            latency_ms INTEGER NOT NULL DEFAULT 0,
            error TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL
        );

        CREATE INDEX IF NOT EXISTS idx_research_ai_events_report
            ON research_ai_events(report_id, created_at);
        """
    )
    conn.commit()

    # Idempotent migrations for tables created by earlier schema versions
    # (CREATE TABLE IF NOT EXISTS never alters an existing table — without
    # this, a boot-time DB keeps the old shape and every INSERT with the new
    # column 500s; the portfolio blueprint's _add_column pattern).
    def _add_column(table: str, column: str, ddl: str) -> None:
        cols = {row["name"] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}
        if cols and column not in cols:
            try:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")
                conn.commit()
            except Exception as exc:
                logger.warning("Migration %s.%s failed: %s", table, column, exc)

    _add_column("research_jobs", "credits_used", "INTEGER NOT NULL DEFAULT 0")
    _add_column("research_ai_events", "error", "TEXT NOT NULL DEFAULT ''")


def _lock_for(symbol: str) -> threading.Lock:
    with _guard:
        return _locks.setdefault(symbol, threading.Lock())


# data assembly

def fetch_candles(symbol: str, days: int = 430) -> list[dict] | None:
    """Daily closes for the engines. Default ~14 months (timing module);
    crypto passes ~8 years for the 200-week MA and ATH-drawdown math.
    None on failure — the engine degrades honestly."""
    try:
        import pandas as pd  # noqa: F401  (pipeline returns DataFrames)
        from data.pipeline import fetch_ohlcv

        end = dt_lib.date.today()
        start = end - dt_lib.timedelta(days=days)
        frame = fetch_ohlcv(symbol, start.isoformat(), end.isoformat(), interval="1d")
        if frame is None or frame.empty:
            return None
        return [
            {"date": str(idx.date()), "close": float(row["close"])}
            for idx, row in frame.iterrows()
        ]
    except Exception as exc:
        logger.info("research candles unavailable for %s: %s", symbol, exc)
        return None


def fetch_news(symbol: str) -> list[dict]:
    """Last 15 ticker-tagged headlines with their pipeline sentiment."""
    try:
        with db_connection() as conn:
            rows = conn.execute(
                """SELECT title, sentiment, extracted_at FROM news
                   WHERE affected_tickers LIKE ?
                   ORDER BY datetime(extracted_at) DESC LIMIT 15""",
                (f'%"{symbol}"%',),
            ).fetchall()
        return [{"title": r["title"], "sentiment": r["sentiment"] or "NEUTRAL",
                 "date": str(r["extracted_at"] or "")} for r in rows]
    except Exception as exc:
        logger.info("research news lookup failed for %s: %s", symbol, exc)
        return []


def fetch_profile(symbol: str) -> dict | None:
    try:
        from core.market_helpers import fetch_asset_profile

        return fetch_asset_profile(symbol)
    except Exception as exc:
        logger.info("research profile unavailable for %s: %s", symbol, exc)
        return None


def fetch_facts(symbol: str) -> dict | None:
    from data.edgar_client import (
        EdgarFetchError,
        EdgarNoData,
        EdgarUnconfigured,
        get_distilled_facts,
    )

    try:
        return get_distilled_facts(symbol)
    except EdgarNoData as exc:
        # CIK exists but no machine-readable statements (funds, trusts):
        # honest "no facts" — the router answers unsupported-asset.
        logger.info("no EDGAR statements for %s: %s", symbol, exc)
        return None
    except EdgarUnconfigured as exc:
        raise ResearchUnavailable(str(exc)) from exc
    except EdgarFetchError as exc:
        raise ResearchFetchError(f"SEC EDGAR fetch failed: {exc}") from exc


def fetch_rf() -> float | None:
    """Real risk-free rate for the reverse DCF, or None to use config default."""
    try:
        from core.macro_helpers import fetch_fred_series

        obs = fetch_fred_series("DGS10", years=1)
        if obs:
            return round(float(obs[-1]["value"]) / 100.0, 4)
    except Exception as exc:
        logger.info("research rf unavailable: %s", exc)
    return None


def fetch_signals(symbol: str) -> dict:
    """Assemble optional market-signal enrichments for symbol."""
    out: dict = {}
    try:
        from data.research_signals import assemble_signals

        out.update(assemble_signals(symbol))
    except Exception as exc:
        logger.info("signal assembly failed for %s: %s", symbol, exc)
    try:
        from data.gdelt_client import tone_for_symbol

        tone = tone_for_symbol(symbol)
        if tone:
            out["gdelt"] = tone
    except Exception as exc:
        logger.info("gdelt tone unavailable for %s: %s", symbol, exc)
    return out


# scorecard computation + caching

# Bump when the cached scorecard contract changes.
_CACHE_SCHEMA = 6


def _load_cached(symbol: str) -> dict | None:
    cutoff = (dt_lib.datetime.now(dt_lib.timezone.utc)
              - dt_lib.timedelta(hours=CFG["scorecard_ttl_hours"])
              ).strftime("%Y-%m-%d %H:%M:%S")
    with db_connection() as conn:
        row = conn.execute(
            "SELECT payload FROM research_scorecards WHERE symbol = ? AND computed_at >= ?",
            (symbol, cutoff),
        ).fetchone()
    if row is None:
        return None
    try:
        card = json.loads(row["payload"])
    except (TypeError, ValueError):
        return None
    if not isinstance(card, dict) or card.pop("cache_schema", 0) != _CACHE_SCHEMA:
        return None  # pre-fix row: recompute
    if card.get("asset_class") in MACRO_CLASSES:
        return card  # macro cards ride as_of; TTL above bounds staleness
    if not card.get("filing_vintage"):
        return None  # facts-less card (non-US/EDGAR outage): never serve stale
    return card


def _store(symbol: str, card: dict) -> None:
    if not (card.get("filing_vintage") or card.get("asset_class") in MACRO_CLASSES):
        return  # degraded equity cards are transient; caching poisons the symbol
    payload = dict(card)
    payload["cache_schema"] = _CACHE_SCHEMA
    with db_connection() as conn:
        conn.execute(
            """INSERT INTO research_scorecards (symbol, data_hash, payload, computed_at)
               VALUES (?, ?, ?, ?)
               ON CONFLICT(symbol) DO UPDATE SET data_hash=excluded.data_hash,
                 payload=excluded.payload, computed_at=excluded.computed_at""",
            (symbol, card.get("data_hash") or "", json.dumps(payload, ensure_ascii=False),
             dt_lib.datetime.now(dt_lib.timezone.utc).strftime("%Y-%m-%d %H:%M:%S")),
        )


def _macro_class_enabled(asset_class: str) -> bool:
    env = _MACRO_ENV_SWITCH.get(asset_class, "")
    return not env or (os.environ.get(env, "1").strip() or "1") not in {"0", "false", "FALSE"}


def _event_risk_enabled() -> bool:
    return (os.environ.get("RESEARCH_EVENT_RISK_ENABLED", "1").strip() or "1") \
        not in {"0", "false", "FALSE"}


def _calendar_rows() -> list[dict]:
    """Upcoming calendar rows for the event-risk block (TTL-cached upstream;
    hermetic tests neutralise it by stubbing ``_assemble_macro_market``)."""
    from core.macro_helpers import build_calendar

    payload = build_calendar(CFG["event_lookahead_days"])
    return (payload or {}).get("events") or []


def _assemble_macro_market(asset_class: str, display: str) -> dict:
    """Per-class market data for the macro engines (all keys None-safe)."""
    from data import macro_market_data as mmd

    out: dict = {}
    try:
        if asset_class == "crypto":
            bare = display[:-3] if display.endswith("USD") and len(display) > 4 else display
            pair = f"{bare}USDT"
            out["funding"] = mmd.fetch_funding(pair)
            out["oi"] = mmd.fetch_open_interest(pair)
            out["fear_greed"] = mmd.fetch_fear_greed()
            out["onchain"] = mmd.fetch_onchain(display)
            out["etf"] = mmd.fetch_etf_flows()
            out["stablecoins"] = mmd.fetch_stablecoins()
            out["regime"] = mmd.fetch_macro_regime()
        elif asset_class == "fx":
            out["base_rate"] = mmd.fetch_policy_rate(display[:3])
            out["quote_rate"] = mmd.fetch_policy_rate(display[3:6])
            out["cot"] = mmd.fetch_cot(display)
            out["regime"] = mmd.fetch_macro_regime()
        elif asset_class == "commodity":
            out["cot"] = mmd.fetch_cot(display)
            out["macro_backdrop"] = mmd.fetch_gold_backdrop() if display == "GC=F" else None
            out["curve"] = mmd.fetch_futures_curve(display)
            out["inventories"] = mmd.fetch_eia_inventories(display)
        if asset_class in ("fx", "commodity"):
            out["calendar_rows"] = _calendar_rows()
    except Exception as exc:
        logger.info("macro market assembly failed for %s: %s", display, exc)
    return out


def _macro_scorecard(display: str, yahoo_symbol: str, asset_class: str) -> dict:
    from core.macro_assets import (
        compute_commodity_scorecard,
        compute_crypto_scorecard,
        compute_fx_scorecard,
    )

    if not _macro_class_enabled(asset_class):
        raise ResearchUnsupportedAsset(display)

    profile = fetch_profile(yahoo_symbol) or {}
    days = CFG["crypto_history_days"] if asset_class == "crypto" else 430
    candles = fetch_candles(yahoo_symbol, days=days)
    if not candles:
        raise ResearchFetchError(f"unknown symbol or no data for {display}")
    name = profile.get("name") or display
    market = _assemble_macro_market(asset_class, display)

    if asset_class == "crypto":
        card = compute_crypto_scorecard(
            display, name, candles,
            funding=market.get("funding"), oi=market.get("oi"),
            fear_greed=market.get("fear_greed"),
            onchain=market.get("onchain"), etf=market.get("etf"),
            stablecoins=market.get("stablecoins"),
            regime=market.get("regime"))
    elif asset_class == "fx":
        card = compute_fx_scorecard(
            display, name, candles,
            base_rate=market.get("base_rate"), quote_rate=market.get("quote_rate"),
            cot=market.get("cot"), regime=market.get("regime"))
    else:
        card = compute_commodity_scorecard(
            display, name, candles,
            cot=market.get("cot"), macro_backdrop=market.get("macro_backdrop"),
            curve=market.get("curve"), inventories=market.get("inventories"))

    # Non-scored event-risk context — a calendar outage must never fail the
    # card, so the whole block degrades to absent (no null stubs).
    if asset_class in ("fx", "commodity") and _event_risk_enabled():
        try:
            from core.macro_assets import build_event_context

            ctx = build_event_context(
                market.get("calendar_rows"), asset_class, display,
                dt_lib.datetime.now(dt_lib.timezone.utc))
            if ctx:
                card["event_context"] = ctx
                try:
                    from data.macro_market_data import release_surprises

                    legs = ([display[:3], display[3:6]]
                            if asset_class == "fx" else ["USD"])
                    recent = release_surprises(
                        currencies=legs, limit=3, order="recent")["surprises"]
                    if recent:
                        ctx["recent_surprises"] = recent
                except Exception as exc:
                    logger.info("recent surprises unavailable for %s: %s",
                                display, exc)
        except Exception as exc:
            logger.info("event context unavailable for %s: %s", display, exc)

    card["computed_at"] = utc_now_iso_with_offset()
    card["name"] = name
    card["sector"] = profile.get("sector") or ""
    card["last_price"] = float(candles[-1]["close"])
    return card


def _equity_scorecard(symbol: str) -> dict:
    from core.stock_scorecard import compute_scorecard

    facts = fetch_facts(symbol)
    profile = fetch_profile(symbol)
    candles = fetch_candles(symbol)

    if facts is None:
        if profile is None and not candles:
            raise ResearchFetchError(f"unknown symbol or no data for {symbol}")
        raise ResearchUnsupportedAsset(symbol, (profile or {}).get("quote_type"))

    card = compute_scorecard(facts or {}, profile or {}, candles or [],
                             fetch_news(symbol), rf=fetch_rf(),
                             signals=fetch_signals(symbol))
    card["symbol"] = symbol
    card["computed_at"] = utc_now_iso_with_offset()
    # presentation fields the card header needs (engine stays pure)
    card["name"] = (profile or {}).get("name") or ""
    card["sector"] = (profile or {}).get("sector") or ""
    card["last_price"] = float(candles[-1]["close"]) if candles else None
    return card


def get_scorecard(symbol: str, *, force: bool = False) -> dict:
    """Global (not per-user) scorecard with single-flight per symbol.
    Routes equity symbols to the EDGAR engine and crypto/fx/commodity
    symbols to their macro engines."""
    symbol = normalize_symbol(symbol) or ""
    if not symbol:
        raise ResearchFetchError("invalid symbol")

    from core.macro_assets import classify_symbol

    asset_class, yahoo_symbol, display = classify_symbol(symbol)

    lock = _lock_for(symbol)
    with lock:
        now = time.time()
        hit = _proc_cache.get(symbol)
        if not force and hit and now - hit["ts"] < _PROC_CACHE_TTL_SECONDS:
            return hit["card"]

        if not force:
            cached = _load_cached(symbol)
            if cached is not None:
                _proc_cache[symbol] = {"ts": now, "card": cached}
                return cached

        if asset_class == "equity":
            card = _equity_scorecard(symbol)
        else:
            card = _macro_scorecard(display, yahoo_symbol, asset_class)

        _store(symbol, card)
        if card.get("filing_vintage") or card.get("asset_class") in MACRO_CLASSES:
            _proc_cache[symbol] = {"ts": time.time(), "card": card}
        return card


def get_scorecards(symbols: list[str]) -> list[dict]:
    """Batch fetch; per-symbol failures degrade to error entries, never fail
    the whole batch."""
    out: list[dict] = []
    for raw in symbols[:CFG["batch_max_symbols"]]:
        symbol = normalize_symbol(raw)
        if not symbol:
            out.append({"symbol": str(raw), "ok": False,
                        "error": "invalid symbol"})
            continue
        try:
            out.append({"symbol": symbol, "ok": True,
                        "scorecard": get_scorecard(symbol)})
        except ResearchUnsupportedAsset as exc:
            out.append({"symbol": symbol, "ok": False, "unsupported": True,
                        "error": str(exc)})
        except ResearchUnavailable as exc:
            out.append({"symbol": symbol, "ok": False, "error": str(exc),
                        "unconfigured": True})
        except ResearchFetchError as exc:
            out.append({"symbol": symbol, "ok": False, "error": str(exc)})
    return out


def edgar_configured() -> bool:
    from data.edgar_client import is_configured

    return is_configured()


def research_status() -> dict[str, Any]:
    """Config probe for /api/research/health."""
    from data.research_signals import signals_enabled
    from services import research_ai_client  # lazy: M3 module

    return {
        "edgar_configured": edgar_configured(),
        "ai_enabled": research_ai_client.enabled(),
        "ai_configured": research_ai_client.is_configured(),
        # "research" when DEEPSEEK_RESEARCH_API_KEY is set, "shared" while it
        # falls back to DEEPSEEK_BACKTEST_API_KEY — lets the operator verify spend
        # isolation without reading code (per-call truth lives in
        # research_ai_events.key_source).
        "key_source": research_ai_client.key_source(),
        "signals_enabled": signals_enabled(),
        "macro_classes": {cls: _macro_class_enabled(cls) for cls in MACRO_CLASSES},
        "score_version": 1,
        # card score_version by engine: equity 1, fx/commodity 2, crypto 3
        "onchain_enabled": (os.environ.get("RESEARCH_ONCHAIN_ENABLED", "1")
                            .strip() or "1") not in {"0", "false", "FALSE"},
        "event_risk_enabled": _event_risk_enabled(),
    }
