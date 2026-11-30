"""Binance spot market data: REST klines, symbol metadata, and OHLCV aggregation."""

from __future__ import annotations

import datetime as dt
import json
import logging
import re
import threading
import time
from collections import deque
from decimal import Decimal, InvalidOperation
from pathlib import Path

import pandas as pd
import requests

import config.binance_config as binance_config
from data.ohlc_store import (
    get_latest_date,
    get_stored_candles,
    upsert_candles,
)

logger = logging.getLogger("core.binance_data")

BINANCE_PREFIX = "BINANCE:"
_SYMBOL_RE = re.compile(r"^[A-Z0-9]{3,20}$")

# Interval maps
# Three namespaces never to be conflated: TV resolution strings (client),
# legacy yfinance-style timeframe strings (client), Binance intervals (server).
# The ohlc_store ``interval`` column for crypto rows always uses the Binance
# interval string; crypto rows can't collide with equity rows because the DB
# symbol carries the "BINANCE:" prefix.

TV_RESOLUTION_TO_BINANCE = {
    "1": "1m", "5": "5m", "15": "15m", "30": "30m", "60": "1h",
    "120": "2h", "180": "3h", "240": "4h",
    "1D": "1d", "D": "1d", "1W": "1w", "W": "1w", "1M": "1M", "M": "1M",
}

TIMEFRAME_ALIASES = {  # legacy client 'timeframe' strings → Binance interval
    "1m": "1m", "5m": "5m", "15m": "15m", "30m": "30m", "1h": "1h",
    "2h": "2h", "3h": "3h", "4h": "4h", "1d": "1d", "1wk": "1w", "1mo": "1M",
}

INTERVAL_SECONDS = {
    "1m": 60, "5m": 300, "15m": 900, "30m": 1800, "1h": 3600,
    "2h": 7200, "3h": 10800, "4h": 14400, "1d": 86400, "1w": 604800,
    "1M": 2592000,  # approx (30d) — staleness heuristic only, never bar math
}

# Resolutions advertised to the TradingView datafeed for BINANCE: symbols.
CRYPTO_SUPPORTED_RESOLUTIONS = ["1", "5", "15", "30", "60", "120", "180", "240", "1D", "1W", "1M"]

# Curated quick-add chips for the Chart grid (a code change, like
# TRENDING_INSTRUMENTS in core.market_helpers — not env-configurable).
CRYPTO_QUICK_PICKS = [
    "BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT", "XRPUSDT",
    "DOGEUSDT", "ADAUSDT", "AVAXUSDT", "LINKUSDT",
]

# Derivation rule: target interval ← (source interval, N constituents).
# 3h is the only derived chart timeframe; the 5m-based rows are the
# Phase-2 research-pipeline option (kept here as documentation of intent).
DERIVED_FROM = {"3h": ("1h", 3)}

_MS_PER_H = 3_600_000
_3H_MS = 10_800_000


# Errors

class BinanceError(Exception):
    """Base error for all Binance data failures."""

    def __init__(self, message: str, http_status: int | None = None, binance_code: int | None = None):
        super().__init__(message)
        self.http_status = http_status
        self.binance_code = binance_code


class BinanceSymbolError(BinanceError):
    """Unknown, malformed, or non-TRADING symbol."""


class BinanceRateLimitedError(BinanceError):
    """429/418 from Binance after exhausting retries — never hammer a ban."""


class BinanceUnavailableError(BinanceError):
    """5xx / network / timeout after exhausting retries."""


# Interval & symbol resolution

def resolve_binance_interval(resolution: str | None, timeframe: str | None) -> str | None:
    """Map a TV resolution (preferred) or legacy timeframe to a Binance interval.

    Resolution wins; the timeframe field is a fallback for older clients.
    ``None`` means unmappable — the caller rejects the request.
    """
    res = (resolution or "").strip()
    if res in TV_RESOLUTION_TO_BINANCE:
        return TV_RESOLUTION_TO_BINANCE[res]
    return TIMEFRAME_ALIASES.get((timeframe or "").strip())


def parse_binance_symbol(symbol: str) -> str | None:
    """``"BINANCE:BTCUSDT"`` → ``"BTCUSDT"``; anything else → ``None``.

    ``None`` means "not ours" — the caller falls through to the yfinance
    path unchanged (backward-compatibility requirement).
    """
    s = (symbol or "").strip().upper()
    if not s.startswith(BINANCE_PREFIX):
        return None
    bare = s[len(BINANCE_PREFIX):]
    if not bare or ":" in bare or not _SYMBOL_RE.match(bare):
        return None
    return bare


def _interval_ms(interval: str) -> int:
    return INTERVAL_SECONDS[interval] * 1000


def _utc_str_to_ms(value: str) -> int:
    parsed = dt.datetime.strptime(value, "%Y-%m-%d %H:%M:%S").replace(tzinfo=dt.timezone.utc)
    return int(parsed.timestamp() * 1000)


def _ms_to_utc_str(ms: int) -> str:
    return dt.datetime.fromtimestamp(ms / 1000, tz=dt.timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


# OHLCV aggregation (shared helper)

def aggregate_ohlcv(df: pd.DataFrame, source_interval: str, target_interval: str) -> pd.DataFrame:
    """Aggregate an OHLCV frame (UTC bar-OPEN DatetimeIndex) to a higher interval.

    Groups are epoch-aligned (``origin='epoch'`` is mandatory — pandas' default
    origin would anchor groups to the frame's first timestamp and silently
    mis-align 3h buckets), labelled by group open time. Groups with zero
    constituent bars are dropped (zero-trade gaps stay gaps — never backfilled).
    A partial final group is kept: it is the forming bar.

    Raises ValueError if the source interval does not divide the target.
    """
    src = pd.Timedelta(source_interval)
    tgt = pd.Timedelta(target_interval)
    if src >= tgt or tgt % src != pd.Timedelta(0):
        raise ValueError(f"{source_interval} does not divide {target_interval}")
    out = (
        df.sort_index()
        .resample(target_interval, label="left", closed="left", origin="epoch")
        .agg({"open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum"})
        .dropna(subset=["open"])
    )
    return out


# REST client: weight throttle, retries, sticky base failover

_session: requests.Session | None = None
_session_lock = threading.Lock()

_base_lock = threading.Lock()
_active_base: str | None = None        # None → primary
_fallback_since: float | None = None   # monotonic timestamp of the switch

_weight_lock = threading.Lock()
_weight_events: deque[tuple[float, int]] = deque()  # (monotonic_ts, weight), 60s window

# 418 is a full IP ban: after logging it once we suspend all fetches for the
# Retry-After window instead of hammering the ban (per-process cooldown).
_banned_until: float = 0.0


def _get_session() -> requests.Session:
    global _session
    if _session is None:
        with _session_lock:
            if _session is None:
                s = requests.Session()
                s.headers.update({"User-Agent": "QuantResearchLab/1.0"})
                _session = s
    return _session


def _acquire_weight(weight: int) -> None:
    """Process-level fixed-window throttle shared by every Binance request.

    Blocks (sleeps) until the per-worker 60s budget admits ``weight`` more
    units. Conservative on purpose: Binance allows 6000 weight/min/IP and we
    budget 1800 per gunicorn worker (2 workers → 60% of the IP budget).
    """
    budget = binance_config.weight_budget_per_min()
    while True:
        with _weight_lock:
            now = time.monotonic()
            while _weight_events and now - _weight_events[0][0] > 60.0:
                _weight_events.popleft()
            used = sum(w for _, w in _weight_events)
            if used + weight <= budget:
                _weight_events.append((now, weight))
                return
            wait = max(0.5, 60.0 - (now - _weight_events[0][0]))
        time.sleep(min(wait, 5.0))


def _weight_used_last_minute() -> int:
    with _weight_lock:
        now = time.monotonic()
        return sum(w for ts, w in _weight_events if now - ts <= 60.0)


def _current_base() -> str:
    with _base_lock:
        if _active_base:
            # Re-probe the primary once the sticky window has elapsed.
            if _fallback_since is not None and \
                    time.monotonic() - _fallback_since > binance_config.fallback_sticky_seconds():
                return binance_config.rest_primary()
            return _active_base
        return binance_config.rest_primary()


def _switch_to_fallback(reason: str) -> bool:
    """Sticky-switch to the fallback base. Returns False if already there or unconfigured."""
    global _active_base, _fallback_since
    fallback = binance_config.rest_fallback()
    if not fallback:
        return False
    with _base_lock:
        if _active_base == fallback:
            return False
        _active_base = fallback
        _fallback_since = time.monotonic()
    logger.warning("binance primary unusable (%s) — switching to fallback %s for %ds",
                   reason, fallback, binance_config.fallback_sticky_seconds())
    return True


def _retry_after_seconds(resp: requests.Response, default: int) -> int:
    try:
        return max(1, int(resp.headers.get("Retry-After") or default))
    except (TypeError, ValueError):
        return default


def _reset_to_primary() -> None:
    global _active_base, _fallback_since
    with _base_lock:
        _active_base = None
        _fallback_since = None


def _get(path: str, params: dict, weight: int):
    """GET {base}{path} with the weight throttle, sticky base failover, and retries.

    Status handling (attempt-capped, never looping forever):
      200 → json
      429 → honor Retry-After, retry (≤2), then BinanceRateLimitedError
      418 → IP ban: log CRITICAL once, cooldown, raise BinanceRateLimitedError
      451 → geo-block: sticky failover and retry there
      5xx → exponential backoff, then BinanceUnavailableError
      other 4xx → parsed {"code","msg"} → BinanceError / BinanceSymbolError
      network error → sticky failover and retry, then BinanceUnavailableError
    """
    global _banned_until
    banned = _banned_until - time.monotonic()
    if banned > 0:
        raise BinanceRateLimitedError(f"Binance IP ban cooldown: {int(banned)}s remaining.")

    _acquire_weight(weight)
    max_retries = max(0, binance_config.max_retries())
    attempt = 0
    while True:
        base = _current_base()
        if not base:
            raise BinanceUnavailableError("Binance endpoints are not configured.")
        try:
            resp = _get_session().get(
                base + path, params=params,
                timeout=(5, binance_config.http_timeout()),
            )
        except requests.RequestException as exc:
            attempt += 1
            if _switch_to_fallback(f"connect error: {exc}") and attempt <= max_retries + 1:
                continue
            raise BinanceUnavailableError(f"Binance unreachable: {exc}") from exc

        if resp.status_code == 200:
            try:
                return resp.json()
            except ValueError as exc:
                raise BinanceUnavailableError(f"Binance returned invalid JSON: {exc}") from exc

        if resp.status_code == 429:
            wait = _retry_after_seconds(resp, 5)
            logger.warning("binance 429 rate-limited; honoring Retry-After=%ss (attempt %d)", wait, attempt)
            if attempt >= 2:
                raise BinanceRateLimitedError("Binance rate limit persisted after retries.")
            attempt += 1
            time.sleep(min(wait, 60))
            continue

        if resp.status_code == 418:
            wait = _retry_after_seconds(resp, 120)
            _banned_until = time.monotonic() + wait
            logger.critical("binance IP BANNED (418) — Retry-After=%ss; suspending klines fetches", wait)
            raise BinanceRateLimitedError(f"Binance IP banned; retry after {wait}s.")

        if resp.status_code == 451:
            if _switch_to_fallback("451 geo-block") and attempt <= max_retries + 1:
                attempt += 1
                continue
            raise BinanceUnavailableError("Binance primary and fallback both geo-blocked (451).")

        if resp.status_code >= 500:
            attempt += 1
            if attempt > max_retries:
                raise BinanceUnavailableError(
                    f"Binance server error {resp.status_code} after {attempt - 1} retries.")
            time.sleep(min(0.5 * (2 ** attempt), 15))
            continue

        # Other 4xx: a real API rejection — no retry.
        try:
            body = resp.json()
        except ValueError:
            body = {}
        code = body.get("code")
        msg = body.get("msg") or f"HTTP {resp.status_code}"
        if code == -1121:
            raise BinanceSymbolError(f"Unknown Binance symbol: {params.get('symbol', '?')} ({msg})",
                                     http_status=resp.status_code, binance_code=code)
        raise BinanceError(f"Binance API error: {msg}", http_status=resp.status_code, binance_code=code)


# Klines fetching

def fetch_binance_klines(bare_symbol: str, interval: str,
                         start_ms: int | None = None, end_ms: int | None = None,
                         max_bars: int = 0) -> list[dict]:
    """Fetch klines from ``GET /api/v3/klines`` with 1000-bar pagination.

    Returns ascending bars as dicts:
      ``{"open_time_ms", "datetime" ("YYYY-MM-DD HH:MM:SS" UTC), open/high/low/close/volume (float)}``
    """
    if interval == "3h":
        raise ValueError("3h is derived — fetch 1h and aggregate (see fetch_binance_history)")
    limit_total = max_bars or binance_config.klines_max_bars()
    max_pages = binance_config.klines_max_pages()

    bars: list[dict] = []
    cursor = start_ms
    pages = 0
    while len(bars) < limit_total and pages < max_pages:
        params: dict = {"symbol": bare_symbol, "interval": interval, "limit": 1000}
        if cursor:
            params["startTime"] = int(cursor)
        if end_ms:
            params["endTime"] = int(end_ms)
        payload = _get("/api/v3/klines", params, weight=10)
        if not isinstance(payload, list):
            raise BinanceUnavailableError("Unexpected klines payload shape from Binance.")
        pages += 1
        page_bars = 0
        for row in payload:
            open_ms = int(row[0])
            bars.append({
                "open_time_ms": open_ms,
                "datetime": _ms_to_utc_str(open_ms),
                "open": float(row[1]),
                "high": float(row[2]),
                "low": float(row[3]),
                "close": float(row[4]),
                "volume": float(row[5]),
            })
            page_bars += 1
        logger.info("binance klines symbol=%s interval=%s start=%s bars=%d pages=%d base=%s",
                    bare_symbol, interval, params.get("startTime", "-"), len(bars), pages,
                    _current_base())
        if page_bars < 1000:
            break  # exhausted the available range (hit present or end)
        # startTime is inclusive on Binance — +1ms or the boundary bar repeats.
        cursor = bars[-1]["open_time_ms"] + 1
    return bars


def klines_to_dataframe(bars: list[dict]) -> pd.DataFrame:
    """Convert :func:`fetch_binance_klines` output to the store-ready frame
    (naive-UTC ``DatetimeIndex`` named ``date`` + open/high/low/close/volume)."""
    if not bars:
        return pd.DataFrame(columns=["open", "high", "low", "close", "volume"])
    df = pd.DataFrame(bars)
    index = pd.to_datetime(df.pop("datetime"), format="%Y-%m-%d %H:%M:%S")
    df.index = index
    df.index.name = "date"
    return df[["open", "high", "low", "close", "volume"]]


def _fetch_and_upsert(bare: str, db_symbol: str, interval: str, start_ms: int,
                      end_ms: int | None = None) -> pd.DataFrame:
    """Fetch a page range and upsert it; a DB failure must not lose the data."""
    bars = fetch_binance_klines(bare, interval, start_ms=start_ms, end_ms=end_ms)
    df = klines_to_dataframe(bars)
    if df.empty:
        return df
    try:
        upsert_candles(db_symbol, interval, df)
    except Exception as exc:  # noqa: BLE001 — serve fetched bars even if the store hiccups
        logger.warning("binance upsert failed for %s @ %s: %s (serving fetched bars)", db_symbol, interval, exc)
    return df


# Derived 3h layer

def _ensure_3h_layer(db_symbol: str, lookback: int) -> None:
    """Rebuild the derived ``3h`` layer from stored ``1h`` bars when stale.

    Idempotent: only rewrites when the stored 3h tail lags the bucket covering
    the stored 1h tail (covers both newly closed buckets and the forming one).
    """
    needed_1h = min(lookback * 3 + 6, binance_config.klines_max_bars())
    h1 = get_stored_candles(db_symbol, "1h", limit=needed_1h)
    if h1.empty:
        return
    latest_3h = get_latest_date(db_symbol, "3h")
    covering_bucket_ms = (int(h1.index.max().timestamp() * 1000) // _3H_MS) * _3H_MS
    if latest_3h is not None and _utc_str_to_ms(latest_3h) >= covering_bucket_ms:
        return  # 3h layer already current
    try:
        upsert_candles(db_symbol, "3h", aggregate_ohlcv(h1, "1h", "3h"))
    except Exception as exc:  # noqa: BLE001
        logger.warning("binance 3h rebuild failed for %s: %s", db_symbol, exc)


# History entry point

def _staleness_ms(interval: str) -> int:
    auto = 2 * _interval_ms(interval)
    override = binance_config.klines_cache_min_age()
    return max(auto, override * 1000) if override > 0 else auto


def fetch_binance_history(tv_symbol: str, resolution: str | None = None, timeframe: str | None = None,
                          from_ts: int = 0, to_ts: int = 0, lookback: int = 500) -> list[dict]:
    """Serve OHLCV history for a ``BINANCE:`` symbol, cache-first.

    Mirrors the incremental flow of ``core.market_helpers.fetch_ohlc``
    (get latest → fetch only newer → upsert → serve from store) minus the
    synthetic fallback: if Binance and the cache both fail, raises — never
    fabricates bars.
    """
    bare = parse_binance_symbol(tv_symbol)
    if bare is None:
        raise BinanceSymbolError(f"Malformed Binance symbol: {tv_symbol!r}")
    interval = resolve_binance_interval(resolution, timeframe)
    if interval is None:
        raise BinanceSymbolError(f"Unsupported resolution {resolution!r} for {tv_symbol}")
    lookback = max(1, min(lookback, binance_config.klines_max_bars()))
    db_symbol = tv_symbol  # stored WITH the prefix (namespace isolation)
    base_interval = DERIVED_FROM[interval][0] if interval in DERIVED_FROM else interval

    latest = get_latest_date(db_symbol, base_interval)
    now_ms = int(time.time() * 1000)
    stale_after_ms = _staleness_ms(interval)
    fetched_ok = True

    if latest is None:
        # _interval_ms() already returns ms — no extra ×1000. For 3h the
        # window is lookback×3h of *1h* bars (the derived layer's source).
        start_ms = now_ms - lookback * _interval_ms(interval)
        if interval in DERIVED_FROM:
            # Align start to the 3h bucket boundary so partial groups aren't stored.
            start_ms = (start_ms // _3H_MS) * _3H_MS
        try:
            _fetch_and_upsert(bare, db_symbol, base_interval, start_ms=start_ms)
        except BinanceError as exc:
            fetched_ok = False
            logger.warning("binance initial fill failed for %s @ %s: %s", db_symbol, base_interval, exc)
    else:
        tail_age = now_ms - _utc_str_to_ms(latest)
        if tail_age > stale_after_ms:
            try:
                # start at tail+1ms to overlap the forming bar; upsert dedupes.
                _fetch_and_upsert(bare, db_symbol, base_interval,
                                  start_ms=_utc_str_to_ms(latest) + 1)
            except BinanceError as exc:
                fetched_ok = False
                logger.warning(
                    "binance incremental refresh failed for %s @ %s (tail age %ds): %s",
                    db_symbol, base_interval, tail_age // 1000, exc)

    if interval == "3h":
        _ensure_3h_layer(db_symbol, lookback)

    records_df = get_stored_candles(db_symbol, interval, limit=lookback)
    if not records_df.empty:
        if not fetched_ok:
            logger.warning("serving cached store for %s @ %s after fetch failure", db_symbol, interval)
        from core.market_helpers import dataframe_to_records
        return dataframe_to_records(records_df)

    # Store empty and (possibly) fetch failed. For a pure backfill window the
    # cache is simply absent, so this is an error either way — never synthetic.
    raise BinanceUnavailableError(
        f"No history available for {tv_symbol} @ {interval} "
        f"(Binance fetch {'failed' if not fetched_ok else 'returned no data'}).")


# exchangeInfo metadata cache
# One JSON blob in cache/ (atomic write), filtered to TRADING symbols, loaded
# into memory once per TTL per worker. Used for search, symbol validation,
# pricescale/volume_precision, and the quick-pick endpoint.

_exinfo_lock = threading.Lock()
_exinfo_symbols: dict | None = None
_exinfo_loaded_at: float = 0.0


def _read_exinfo_file(path: Path) -> dict | None:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(raw.get("symbols"), dict) and raw.get("fetched_at"):
            return raw
    except (OSError, ValueError):
        pass
    return None


def _write_exinfo_file(path: Path, symbols: dict) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        payload = {
            "fetched_at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
            "fetched_at_epoch": int(time.time()),
            "symbols": symbols,
        }
        tmp.write_text(json.dumps(payload), encoding="utf-8")
        tmp.replace(path)  # atomic on the same filesystem
    except OSError as exc:
        logger.warning("binance exchangeInfo cache write failed: %s", exc)


def load_exchange_info(force: bool = False) -> dict:
    """Return the ``{SYMBOL: meta}`` map (TRADING symbols only), cached.

    Warm memory → warm file → live refresh. A failed refresh serves the
    last-good copy; only a cold start with a failed refresh yields ``{}``
    (metadata callers then use safe defaults).
    """
    global _exinfo_symbols, _exinfo_loaded_at
    ttl = binance_config.exchangeinfo_ttl()
    now = time.monotonic()
    if not force and _exinfo_symbols is not None and now - _exinfo_loaded_at < ttl:
        return _exinfo_symbols

    path = Path(binance_config.exchangeinfo_path())
    file_data = _read_exinfo_file(path)
    file_age = (time.time() - file_data["fetched_at_epoch"]) if file_data else None
    if file_data is not None and file_age is not None and file_age < ttl:
        with _exinfo_lock:
            _exinfo_symbols = file_data["symbols"]
            _exinfo_loaded_at = now
        return _exinfo_symbols

    try:
        raw = _get("/api/v3/exchangeInfo", {}, weight=20)
        symbols: dict = {}
        for s in raw.get("symbols", []):
            if s.get("status") != "TRADING":
                continue
            tick_size, step_size = "", ""
            for f in s.get("filters", []):
                if f.get("filterType") == "PRICE_FILTER":
                    tick_size = f.get("tickSize", "")
                elif f.get("filterType") == "LOT_SIZE":
                    step_size = f.get("stepSize", "")
            symbols[s.get("symbol", "")] = {
                "status": "TRADING",
                "base_asset": s.get("baseAsset", ""),
                "quote_asset": s.get("quoteAsset", ""),
                "tick_size": tick_size,
                "step_size": step_size,
            }
        logger.info("binance exchangeInfo refreshed: %d symbols (previous age %ss)",
                    len(symbols), int(file_age) if file_age is not None else "n/a")
        _write_exinfo_file(path, symbols)
        with _exinfo_lock:
            _exinfo_symbols = symbols
            _exinfo_loaded_at = now
        return symbols
    except BinanceError as exc:
        logger.warning("binance exchangeInfo refresh failed: %s", exc)
        if _exinfo_symbols is not None:
            return _exinfo_symbols
        if file_data is not None:
            with _exinfo_lock:
                _exinfo_symbols = file_data["symbols"]
                _exinfo_loaded_at = now
            return _exinfo_symbols
        return {}


def get_symbol_meta(bare: str) -> dict | None:
    """Metadata for a bare Binance symbol, or ``None`` if unknown/not TRADING."""
    info = load_exchange_info()
    return info.get(bare)


def pricescale_from_tick_size(tick_size: str) -> int:
    """``'0.01000000'`` → 100; ``'0.00000100'`` → 1000000; bad input → 100.

    Pure decimal-string arithmetic — no float round-trip — clamped to
    [1, 1e9] for TradingView safety.
    """
    try:
        tick = Decimal(str(tick_size)).normalize()
        if tick <= 0:
            return 100
        scale = int(Decimal(1) / tick)
        return max(1, min(scale, 1_000_000_000))
    except (InvalidOperation, ZeroDivisionError, ValueError):
        return 100


def volume_precision_from_step_size(step_size: str) -> int:
    """LOT_SIZE stepSize decimals: ``'0.00010000'`` → 4; ``'1'`` → 0; bad → 2."""
    try:
        step = Decimal(str(step_size)).normalize()
        return max(0, -step.as_tuple().exponent)
    except (InvalidOperation, ValueError):
        return 2


def search_binance_symbols(query: str, limit: int = 15) -> list[dict]:
    """Local, zero-cost search over the exchangeInfo cache (no Binance cost).

    Ranking: exact/prefix on symbol, then base asset, then quote asset, then
    substring; ties prefer USDT quotes, then alphabetical. ``""`` returns the
    curated quick picks.
    """
    info = load_exchange_info()
    q = (query or "").strip().upper()
    if not q:
        ranked = [(0, 0, sym) for sym in CRYPTO_QUICK_PICKS if sym in info]
        ranked.sort()
        picks = [sym for _, _, sym in ranked] or list(info.keys())[:limit]
        return [_search_row(sym, info[sym]) for sym in picks[:limit]]

    q = q.removeprefix(BINANCE_PREFIX)
    scored: list[tuple[int, int, str]] = []
    for sym, meta in info.items():
        base = meta.get("base_asset", "")
        quote = meta.get("quote_asset", "")
        if sym.startswith(q):
            score = 0
        elif base.startswith(q):
            score = 1
        elif quote.startswith(q):
            score = 2
        elif q in sym or q in base or q in quote:
            score = 3
        else:
            continue
        usdt_bonus = 0 if quote == "USDT" else 1
        scored.append((score, usdt_bonus, sym))
    scored.sort()
    return [_search_row(sym, info[sym]) for _, _, sym in scored[:limit]]


def _search_row(sym: str, meta: dict) -> dict:
    base = meta.get("base_asset", "")
    quote = meta.get("quote_asset", "")
    return {
        "symbol": sym,
        # ticker/full_name carry the prefix: the TV datafeed round-trips
        # symbolInfo.ticker back to /api/tv/history, where the prefix IS
        # the routing signal to the Binance path.
        "ticker": BINANCE_PREFIX + sym,
        "full_name": BINANCE_PREFIX + sym,
        "description": f"{base} / {quote}" if base and quote else sym,
        "exchange": "BINANCE",
        "type": "crypto",
    }


def quick_pick_symbols() -> list[dict]:
    """Curated quick-add chips, filtered to TRADING at serve time."""
    info = load_exchange_info()
    out = []
    for sym in CRYPTO_QUICK_PICKS:
        meta = info.get(sym)
        if meta is None:
            continue
        out.append({
            "symbol": sym,
            "tv_symbol": BINANCE_PREFIX + sym,
            "description": f"{meta.get('base_asset', '')} / {meta.get('quote_asset', '')}",
            "pricescale": pricescale_from_tick_size(meta.get("tick_size", "")),
        })
    return out


def health_snapshot() -> dict:
    """Ops view for GET /api/chart/health (admin-gated)."""
    exinfo = load_exchange_info()
    return {
        "enabled": binance_config.crypto_enabled(),
        "active_rest_base": _current_base(),
        "exchange_info": {
            "age_seconds": int(time.monotonic() - _exinfo_loaded_at) if _exinfo_symbols is not None else None,
            "symbols": len(exinfo),
            "path": binance_config.exchangeinfo_path(),
        },
        "weight_budget": {
            "per_minute": binance_config.weight_budget_per_min(),
            "used_last_minute": _weight_used_last_minute(),
        },
    }


def reset_caches_for_tests() -> None:
    """Test hook: clear in-memory caches and the sticky-failover state."""
    global _exinfo_symbols, _exinfo_loaded_at, _active_base, _fallback_since, _banned_until
    with _exinfo_lock:
        _exinfo_symbols = None
        _exinfo_loaded_at = 0.0
    with _base_lock:
        _active_base = None
        _fallback_since = None
    _banned_until = 0.0
    with _weight_lock:
        _weight_events.clear()
