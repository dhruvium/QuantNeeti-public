"""
Market data & TradingView Blueprint.

Instrument search / trending, market-data OHLC, the TradingView UDF endpoints
(history, symbols, search), chart indicator computation, and the news feed.
Routes keep their original full paths.
"""

from __future__ import annotations

import datetime as dt
import json

import numpy as np
import pandas as pd
import requests as http_requests
from flask import Blueprint, current_app, jsonify, request, session

import config.binance_config as binance_config
import core.binance_data as binance_data
import core.chart_grid as chart_grid_mod
import core.chart_layout as chart_layout_mod
from core.indicators import IndicatorRegistry
from core.market_helpers import (
    TRENDING_INSTRUMENTS,
    exchange_from_symbol,
    fetch_asset_profile,
    fetch_ohlc,
    resolve_asset_name,
    resolve_yfinance_symbol,
)
from core.sanitizers import validate_indicator_params
from core.shared import NEWS_CONFIG, PLAN_LIMITS, get_user_plan
from core.rate_limit import enforce_rate_limit
from core.utils import (
    admin_required_json,
    bad_request,
    check_rate_limit,
    db_connection,
    login_required_json,
)

market_data_bp = Blueprint("market_data_bp", __name__)

_NEWS_TICKER_FETCH_SIZE = 50

# Crypto chart-grid helpers
# Per-user history budget scales softly with plan (a full 3x3 cold load is
# ~18 requests); the per-IP backstop reserves ≤50% of Binance's 6000/min IP
# weight budget for crypto history regardless of account count.


def _crypto_hist_limit() -> int:
    plan = (get_user_plan() or {}).get("plan", "free")
    return {"free": 60, "pro": 120, "elite": 240}.get(plan, 480)


def _client_ip() -> str:
    forwarded = request.headers.get("X-Forwarded-For", "")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.remote_addr or "unknown"


@market_data_bp.get("/api/search-instrument")
def search_instrument():
    """Proxy Yahoo Finance autocomplete to avoid CORS. Returns matching instruments."""
    guard = login_required_json()
    if guard:
        return guard
    blocked = enforce_rate_limit(
        f"search:{session['user_id']}", limit=30, window_seconds=60, block_duration=60
    )
    if blocked:
        return blocked
    query = request.args.get("q", "").strip()
    if len(query) < 1:
        return jsonify({"results": []})
    try:
        resp = http_requests.get(
            "https://query2.finance.yahoo.com/v1/finance/search",
            params={"q": query, "quotesCount": 8, "newsCount": 0, "enableFuzzyQuery": True},
            headers={"User-Agent": "Mozilla/5.0"},
            timeout=5,
        )
        data = resp.json()
        results = []
        for q in data.get("quotes", []):
            quote_type = q.get("typeDisp", q.get("quoteType", ""))
            results.append({
                "symbol": q.get("symbol", ""),
                "name": q.get("shortname") or q.get("longname") or "",
                "type": quote_type,
                "exchange": q.get("exchDisp", q.get("exchange", "")),
            })
        return jsonify({"results": results})
    except Exception as exc:
        current_app.logger.warning("Yahoo Finance search failed: %s", exc)
        return jsonify({"results": []})


@market_data_bp.get("/api/trending-instruments")
def trending_instruments():
    """Return a curated list of popular instruments across global markets."""
    guard = login_required_json()
    if guard:
        return guard
    blocked = enforce_rate_limit(
        f"trending:{session['user_id']}", limit=60, window_seconds=60, block_duration=60
    )
    if blocked:
        return blocked
    return jsonify({"trending": TRENDING_INSTRUMENTS})


@market_data_bp.get("/api/market-data")
def market_data():
    guard = login_required_json()
    if guard:
        return guard
    blocked = enforce_rate_limit(
        f"market:{session['user_id']}", limit=60, window_seconds=60, block_duration=120
    )
    if blocked:
        return blocked
    # Accept either `symbol` (new) or `ticker`+`exchange` (legacy)
    symbol = request.args.get("symbol", "").strip().upper()
    if not symbol:
        ticker = request.args.get("ticker", "").strip().upper()
        exchange = request.args.get("exchange", "").strip().upper()
        symbol = resolve_yfinance_symbol(ticker, exchange) if ticker else "AAPL"
    timeframe = request.args.get("timeframe", "1d")
    lookback = int(request.args.get("lookback", 500))
    try:
        return jsonify(
            {
                "symbol": symbol,
                "exchange": exchange_from_symbol(symbol),
                "timeframe": timeframe,
                "records": fetch_ohlc(symbol, timeframe, lookback),
            }
        )
    except Exception as exc:
        return bad_request(str(exc), 502)


@market_data_bp.get("/api/asset-profile")
def asset_profile():
    """Normalized instrument profile (sector, market cap, 52W range, ...).

    Served from a SQLite cache (24h TTL) over Yahoo ``.info``; NOT
    credit-gated. Never raises for data problems: on failure ``available``
    is false and the dashboard falls back to OHLC-derived statistics.
    """
    guard = login_required_json()
    if guard:
        return guard
    blocked = enforce_rate_limit(
        f"profile:{session['user_id']}", limit=30, window_seconds=60, block_duration=60
    )
    if blocked:
        return blocked
    symbol = request.args.get("symbol", "").strip().upper()
    if not symbol:
        return bad_request("Symbol is required.")
    try:
        profile = fetch_asset_profile(symbol)
    except Exception as exc:
        current_app.logger.warning("Asset profile fetch failed for %s: %s", symbol, exc)
        profile = None
    return jsonify({"symbol": symbol, "available": profile is not None, "profile": profile})


# TradingView Chart Data API — serves data for TradingView Advanced Charts


def _resolution_to_seconds(resolution: str, timeframe: str) -> int:
    """Convert a TradingView resolution or timeframe string into seconds per bar."""
    res = str(resolution or "").strip().upper()
    tf = str(timeframe or "").strip().lower()

    if res in ("1", "1M"):
        return 2592000 if res == "1M" else 60
    if res in ("3",):
        return 180
    if res in ("5",):
        return 300
    if res in ("15",):
        return 900
    if res in ("30",):
        return 1800
    if res in ("60", "1H"):
        return 3600
    if res in ("120", "2H"):
        return 7200
    if res in ("180", "3H"):
        return 10800
    if res in ("240", "4H"):
        return 14400
    if res in ("D", "1D"):
        return 86400
    if res in ("W", "1W"):
        return 604800

    if "m" in tf and "mo" not in tf:
        try:
            return int(tf.replace("m", "")) * 60
        except ValueError:
            pass
    if "h" in tf:
        try:
            return int(tf.replace("h", "")) * 3600
        except ValueError:
            pass
    if "d" in tf:
        return 86400
    if "wk" in tf or "w" in tf:
        return 604800
    if "mo" in tf:
        return 2592000

    return 3600


def _records_to_udf(records: list, from_ts: int, to_ts: int, enforce_from: bool = True) -> dict:
    """Filter OHLC records to [from, to] and build UDF parallel arrays.

    NOTE: dataframe_to_records emits "YYYY-MM-DD HH:MM:SS" (no 'T'), so parse
    both that and ISO "T" formats. Naive datetimes are interpreted as UTC —
    both the yfinance and Binance paths store UTC.
    When enforce_from is False (e.g. when lookback was explicitly requested via
    countBack), bars before from_ts are preserved so the chart can satisfy
    lookback requirements.
    """
    t_arr, o_arr, h_arr, l_arr, c_arr, v_arr = [], [], [], [], [], []
    for rec in records:
        dt_str = rec.get("datetime", "")
        try:
            parsed = dt.datetime.fromisoformat(dt_str.replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=dt.timezone.utc)
            ts = int(parsed.timestamp())
        except Exception:
            continue

        if enforce_from and from_ts and ts < from_ts:
            continue
        if to_ts and ts > to_ts:
            continue

        t_arr.append(ts)
        o_arr.append(float(rec.get("open", 0)))
        h_arr.append(float(rec.get("high", 0)))
        l_arr.append(float(rec.get("low", 0)))
        c_arr.append(float(rec.get("close", 0)))
        v_arr.append(float(rec.get("volume", 0)))

    if not t_arr:
        return {"s": "no_data"}
    return {"s": "ok", "t": t_arr, "o": o_arr, "h": h_arr, "l": l_arr, "c": c_arr, "v": v_arr}


@market_data_bp.post("/api/tv/history")
def tv_history():
    """Serve OHLC bars in TradingView-compatible array format.

    Accepts: { symbol, resolution, from (unix), to (unix), timeframe }
    Returns: { s: "ok", t: [...], o: [...], h: [...], l: [...], c: [...], v: [...] }

    Symbols prefixed "BINANCE:" route to the Binance crypto path (REST klines
    cached in ohlc_candles); every other symbol takes the yfinance path,
    byte-for-byte unchanged.
    """
    guard = login_required_json()
    if guard:
        return guard
    payload = request.get_json(force=True) or {}
    symbol = str(payload.get("symbol") or "").strip().upper()
    if not symbol:
        return jsonify({"s": "error", "errmsg": "Symbol is required."}), 400

    resolution = str(payload.get("resolution") or "").strip()
    timeframe = str(payload.get("timeframe") or "1d")
    from_ts = int(payload.get("from") or 0)
    to_ts = int(payload.get("to") or 0)

    try:
        requested = int(payload.get("lookback") or 0)
    except (TypeError, ValueError):
        requested = 0

    # Estimate lookback from resolution and time range with a generous buffer
    if requested:
        lookback = max(100, min(requested, 5000))
    elif from_ts and to_ts and to_ts > from_ts:
        bar_secs = _resolution_to_seconds(resolution, timeframe)
        span = to_ts - from_ts
        est_bars = int(span / bar_secs) + 20
        lookback = max(100, min(est_bars, 5000))
    else:
        lookback = 500

    # Prioritize countBack/lookback when explicitly requested by client
    enforce_from = not bool(requested)

    # ── Crypto branch: "BINANCE:" prefix is the only stateless routing signal
    # (the datafeed posts symbolInfo.ticker back, which carries the prefix).
    # A MALFORMED prefixed symbol falls through to Yahoo unchanged — the
    # equity path must never observe a difference.
    is_crypto = symbol.startswith(binance_data.BINANCE_PREFIX) and \
        binance_data.parse_binance_symbol(symbol) is not None
    if is_crypto and not binance_config.crypto_enabled():
        return jsonify({"s": "error", "errmsg": "Crypto charts are currently disabled."})
    if is_crypto:
        blocked = enforce_rate_limit(
            f"tvhist-crypto:{session['user_id']}",
            limit=_crypto_hist_limit(), window_seconds=60, block_duration=60,
        )
        if blocked:
            return blocked
        blocked_ip = enforce_rate_limit(
            f"tvhist-crypto-ip:{_client_ip()}",
            limit=300, window_seconds=60, block_duration=120,
        )
        if blocked_ip:
            return blocked_ip
        try:
            records = binance_data.fetch_binance_history(
                symbol, resolution=resolution, timeframe=timeframe,
                from_ts=from_ts, to_ts=to_ts, lookback=lookback,
            )
        except binance_data.BinanceError as exc:
            current_app.logger.warning("TV crypto history failed for %s: %s", symbol, exc)
            return jsonify({"s": "error", "errmsg": str(exc)})
        return jsonify(_records_to_udf(records, from_ts, to_ts, enforce_from=enforce_from))

    # Equities path (unchanged)
    try:
        records = fetch_ohlc(symbol, timeframe, lookback)
    except Exception as exc:
        current_app.logger.warning("TV history fetch failed for %s: %s", symbol, exc)
        return jsonify({"s": "error", "errmsg": str(exc)})

    if not records:
        return jsonify({"s": "no_data"})

    # Filter records to the requested time range and build arrays.
    return jsonify(_records_to_udf(records, from_ts, to_ts, enforce_from=enforce_from))


@market_data_bp.get("/api/tv/symbols")
def tv_symbols():
    """Resolve symbol info for TradingView charting library."""
    guard = login_required_json()
    if guard:
        return guard
    symbol = request.args.get("symbol", "").strip().upper()
    if not symbol:
        return jsonify({"error": "Symbol is required."}), 400

    # Crypto branch
    if symbol.startswith(binance_data.BINANCE_PREFIX):
        if not binance_config.crypto_enabled():
            return bad_request("Crypto charts are currently disabled.")
        bare = binance_data.parse_binance_symbol(symbol)
        if bare is None:
            return bad_request(f"Malformed Binance symbol: {symbol}")
        meta = binance_data.get_symbol_meta(bare)
        if meta is None:
            return bad_request(f"Unknown or non-trading Binance symbol: {bare}")
        return jsonify({
            # Legend shows the bare ticker ("BTCUSDT · 15 · BINANCE"). The
            # routing prefix lives ONLY in `ticker`: the datafeed posts
            # symbolInfo.ticker back to /api/tv/history, where the prefix is
            # the routing signal to the crypto path.
            "name": bare,
            "ticker": symbol,
            "description": bare,
            "type": "crypto",
            "exchange": "BINANCE",
            "listed_exchange": "BINANCE",
            # Crypto never closes; UTC keeps bar alignment (same rationale as
            # the equity response).
            "session": "24x7",
            "timezone": "Etc/UTC",
            "minmov": 1,
            # From PRICE_FILTER tickSize (a hardcoded 100 would round a
            # SHIB-class price into junk).
            "pricescale": binance_data.pricescale_from_tick_size(meta.get("tick_size", "")),
            "has_intraday": True,
            "has_daily": True,
            "has_weekly_and_monthly": True,
            # 24/7 market — TV must not synthesize gap bars.
            "has_empty_bars": False,
            "supported_resolutions": binance_data.CRYPTO_SUPPORTED_RESOLUTIONS,
            "volume_precision": binance_data.volume_precision_from_step_size(meta.get("step_size", "")),
            # The browser streams ticks directly from Binance (chart grid tab).
            "data_status": "streaming",
        })

    exchange_name = exchange_from_symbol(symbol)
    ticker_display = symbol.rsplit(".", 1)[0] if "." in symbol else symbol
    asset_name = resolve_asset_name(symbol)

    return jsonify({
        "name": symbol,
        "ticker": symbol,
        "description": asset_name or ticker_display,
        "type": "stock",
        "exchange": exchange_name or "NYSE",
        "listed_exchange": exchange_name or "NYSE",
        # Timestamps served by /api/tv/history are UTC epochs, so advertise UTC
        # (and a 24x7 session) to keep intraday bars aligned to their real clock time.
        "session": "24x7",
        "timezone": "Etc/UTC",
        "minmov": 1,
        "pricescale": 100,
        "has_intraday": True,
        "has_daily": True,
        "has_weekly_and_monthly": True,
        "supported_resolutions": ["1", "5", "15", "30", "60", "120", "240", "1D", "1W", "1M"],
        "volume_precision": 0,
        "data_status": "delayed_streaming",
    })


@market_data_bp.get("/api/tv/search")
def tv_search():
    """Search symbols for TradingView autocomplete (crypto locally + Yahoo proxy).

    ``?type=crypto`` returns only Binance pairs (the Chart grid picker);
    otherwise crypto matches are merged ahead of the Yahoo results.
    """
    guard = login_required_json()
    if guard:
        return guard
    query = request.args.get("q", "").strip()
    if len(query) < 1:
        return jsonify([])
    crypto_only = request.args.get("type", "").strip().lower() == "crypto"

    crypto_results: list = []
    if binance_config.crypto_enabled():
        crypto_results = binance_data.search_binance_symbols(query, limit=15)
    if crypto_only:
        return jsonify(crypto_results)

    # The one guard in this file that is NOT core.rate_limit's: a blocked caller
    # is not denied here. Only the Yahoo leg is dropped, because the crypto leg
    # above is already computed and costs nothing to hand back. Answering 429
    # would turn a usable response into an error.
    allowed, wait = check_rate_limit(
        f"tvsearch:{session['user_id']}", limit=30, window_seconds=60, block_duration=60
    )
    if not allowed:
        return jsonify(crypto_results)

    try:
        resp = http_requests.get(
            "https://query2.finance.yahoo.com/v1/finance/search",
            params={"q": query, "quotesCount": 8, "newsCount": 0, "enableFuzzyQuery": True},
            headers={"User-Agent": "Mozilla/5.0"},
            timeout=5,
        )
        data = resp.json()
        results = []
        for q in data.get("quotes", []):
            results.append({
                "symbol": q.get("symbol", ""),
                "full_name": q.get("symbol", ""),
                "description": q.get("shortname") or q.get("longname") or "",
                "exchange": q.get("exchDisp", q.get("exchange", "")),
                "type": q.get("typeDisp", q.get("quoteType", "")),
                "ticker": q.get("symbol", ""),
            })
        return jsonify((crypto_results + results)[:15])
    except Exception as exc:
        current_app.logger.warning("TV search failed: %s", exc)
        return jsonify(crypto_results)


# Chart Layout Persistence — TradingView layout save/load (compressed, per user)


@market_data_bp.get("/api/chart/layout")
def chart_layout_get():
    """Return the current user's saved TradingView chart layout.

    The layout document (chart templates, study templates, drawing templates)
    is stored compressed in ``user_settings``; this endpoint returns it
    decompressed so the front-end adapter can mutate it in place.
    """
    guard = login_required_json()
    if guard:
        return guard
    doc, updated_at = chart_layout_mod.get_layout(session["user_id"])
    return jsonify({
        "layout": doc,
        "has_layout": bool(doc.get("charts") or doc.get("studyTemplates") or doc.get("drawingTemplates")),
        "updated_at": updated_at,
    })


@market_data_bp.put("/api/chart/layout")
def chart_layout_put():
    """Store the current user's entire TradingView layout document.

    Body: {"layout": {...}, "base_updated_at": "<iso from last GET/PUT>"}.
    The document is validated, capped, compressed (zlib + base64) and upserted
    as a single row — one small row per user, never one row per save.
    Returns 409 when ``base_updated_at`` is stale (another tab saved first).
    """
    guard = login_required_json()
    if guard:
        return guard
    # Per-route body cap (no global MAX_CONTENT_LENGTH — blog/portfolio uploads
    # must stay unaffected). request.get_json() must never parse a huge body.
    if request.content_length is not None and request.content_length > 2 * 1024 * 1024:
        return bad_request("Request body too large.", 413)
    blocked = enforce_rate_limit(
        f"chart-layout:{session['user_id']}", limit=60, window_seconds=60, block_duration=60
    )
    if blocked:
        return blocked
    payload = request.get_json(force=True, silent=True) or {}
    doc = payload.get("layout")
    if not isinstance(doc, dict):
        return bad_request("Layout payload must be an object with a 'layout' key.")
    base_updated_at = payload.get("base_updated_at")
    if base_updated_at is not None and not isinstance(base_updated_at, str):
        return bad_request("'base_updated_at' must be a string.")

    plan_data = get_user_plan()
    free_limits = PLAN_LIMITS["free"]
    limits = (plan_data["limits"] if plan_data else free_limits) or free_limits
    max_layouts = int(limits.get("max_chart_layouts", 10) or 10)
    charts = doc.get("charts")
    if isinstance(charts, list) and len(charts) > max_layouts:
        return jsonify({
            "error": f"You can save up to {max_layouts} chart layouts per account.",
            "blocked": True,
            "key": "max_chart_layouts",
            "limit": max_layouts,
        }), 403

    try:
        stats, updated_at = chart_layout_mod.save_layout(
            session["user_id"], doc, base_updated_at=base_updated_at
        )
    except chart_layout_mod.LayoutTooLargeError as exc:
        return bad_request(str(exc), 413)
    except chart_layout_mod.LayoutConflictError as exc:
        return jsonify({"error": str(exc), "conflict": True}), 409
    except ValueError as exc:
        return bad_request(str(exc), 400)
    return jsonify({"saved": True, "updated_at": updated_at, "stats": stats})


# Chart Grid (crypto) — quick picks, per-user grid layout, ops health


@market_data_bp.get("/api/chart/crypto-symbols")
def chart_crypto_symbols():
    """Curated Binance quick-add chips + the WS endpoints the client should use
    (so the browser never hardcodes Binance hosts)."""
    guard = login_required_json()
    if guard:
        return guard
    blocked = enforce_rate_limit(
        f"cryptopicks:{session['user_id']}", limit=30, window_seconds=60, block_duration=60
    )
    if blocked:
        return blocked
    enabled = binance_config.crypto_enabled()
    return jsonify({
        "symbols": binance_data.quick_pick_symbols() if enabled else [],
        "ws": {
            "primary": binance_config.ws_primary() if enabled else None,
            "fallback": binance_config.ws_fallback() if enabled else None,
        },
        "resolutions": binance_data.CRYPTO_SUPPORTED_RESOLUTIONS,
    })


@market_data_bp.get("/api/chart/grid")
def chart_grid_get():
    """Return the user's saved Chart-grid layout (cells + grid size)."""
    guard = login_required_json()
    if guard:
        return guard
    doc, updated_at = chart_grid_mod.get_grid(session["user_id"])
    return jsonify({"grid": doc, "updated_at": updated_at})


@market_data_bp.put("/api/chart/grid")
def chart_grid_put():
    """Save the user's Chart-grid layout.

    Body: {"grid": {version, gridSize, cells:[{symbol, resolution, layout?}]}}.
    The doc carries each cell's TradingView chart state (indicators/drawings)
    in `layout` and is stored zlib-compressed; cells cap at MAX_CELLS (6) —
    the tier never truncates the SAVED config (gating is display-side on the
    client). Last-write-wins by design (BroadcastChannel keeps tabs aligned).
    """
    guard = login_required_json()
    if guard:
        return guard
    if request.content_length is not None and request.content_length > 2 * 1024 * 1024:
        return bad_request("Request body too large.", 413)
    blocked = enforce_rate_limit(
        f"chart-grid:{session['user_id']}", limit=60, window_seconds=60, block_duration=60
    )
    if blocked:
        return blocked
    payload = request.get_json(force=True, silent=True) or {}
    doc = payload.get("grid")
    if not isinstance(doc, dict):
        return bad_request("Payload must be an object with a 'grid' key.")
    try:
        stored, updated_at = chart_grid_mod.save_grid(session["user_id"], doc)
    except chart_grid_mod.GridTooLargeError as exc:
        return bad_request(str(exc), 413)
    except ValueError as exc:
        return bad_request(str(exc))
    return jsonify({"saved": True, "grid": stored, "updated_at": updated_at})


@market_data_bp.get("/api/chart/health")
def chart_health():
    """Ops view of the Binance data layer (active base, cache ages, weight use)."""
    guard = admin_required_json()
    if guard:
        return guard
    health = binance_data.health_snapshot()
    rows = []
    try:
        with db_connection() as conn:
            for row in conn.execute(
                "SELECT symbol, interval, COUNT(*) AS rows, MAX(datetime) AS latest "
                "FROM ohlc_candles WHERE symbol LIKE 'BINANCE:%' "
                "GROUP BY symbol, interval ORDER BY MAX(datetime) DESC LIMIT 100"
            ):
                rows.append({
                    "symbol": row["symbol"],
                    "interval": row["interval"],
                    "rows": row["rows"],
                    "latest": row["latest"],
                })
    except Exception as exc:  # noqa: BLE001 — health must never 500
        current_app.logger.warning("chart health candle query failed: %s", exc)
    health["candles"] = rows
    return jsonify(health)


# Chart Indicator API — serves indicator data for chart overlays (legacy)

# Indicator pane placement hints
INDICATOR_PANE_MAP: dict[str, str] = {
    # Trend — overlay on main price pane
    "SMA": "main", "EMA": "main", "WMA": "main", "SMMA_RMA": "main",
    "HULLMA": "main", "VWMA": "main", "DEMA": "main", "TEMA": "main",
    "TRIX": "main", "KAMA": "main", "LINREGSLOPE": "main",
    "PARABOLICSAR": "main", "ICHIMOKU": "main", "SUPERTREND": "main",
    # Momentum — separate pane (oscillators)
    "VORTEX": "separate",
    "RSI": "separate", "STOCHASTIC": "separate", "STOCHRSI": "separate",
    "CCI": "separate", "WILLIAMSR": "separate", "ROC": "separate",
    "MOMENTUM": "separate", "AO": "separate", "TSI": "separate",
    "ULTOSC": "separate", "FISHER": "separate", "RVI": "separate",
    # Trend (multi-output) — main pane
    "MACD": "separate", "ADX": "separate", "AROON": "separate",
    # Volatility — main pane (bands) or separate
    "BBANDS": "main", "KELTNER": "main", "DONCHIAN": "main",
    "ATR": "separate", "STDDEV": "separate", "HISTVOL": "separate",
    "CHAIKINVOL": "separate", "BBWIDTH": "separate",
    # Volume — separate pane
    "OBV": "separate", "VWAP": "main", "AD": "separate", "CMF": "separate",
    "MFI": "separate", "VOLOSC": "separate", "EMV": "separate",
    "FORCE": "separate", "KLINGER": "separate",
}


@market_data_bp.get("/api/chart/indicator-list")
def chart_indicator_list():
    """Return all registered indicators with metadata for the chart indicator selector."""
    guard = login_required_json()
    if guard:
        return guard
    blocked = enforce_rate_limit(
        f"chartind:{session['user_id']}", limit=30, window_seconds=60, block_duration=60
    )
    if blocked:
        return blocked
    import inspect
    result = {}
    for name in IndicatorRegistry.list_all():
        ind = IndicatorRegistry.get(name)
        if not ind:
            continue
        sig = inspect.signature(ind.compute)
        params = {}
        for pname, param in sig.parameters.items():
            if pname in ("self", "df", "kw"):
                continue
            default = param.default if param.default is not inspect.Parameter.empty else None
            params[pname] = default
        result[name] = {
            "name": name,
            "category": ind.category(),
            "params": params,
            "description": ind.__class__.__doc__ or "",
            "paneId": INDICATOR_PANE_MAP.get(name, "separate"),
            "displayType": "line",
        }
    return jsonify(result)


# Hard limits for the indicator-compute endpoint: an unauthenticated caller
# could formerly burn CPU/memory with lookback=10**9 or 1k indicators at
# period=10**9. lookback is clamped (not rejected) so oversized values from
# stale clients degrade gracefully; the indicator count is a hard 400.
MAX_CHART_INDICATORS = 12
CHART_LOOKBACK_MIN = 50
CHART_LOOKBACK_MAX = 1000


@market_data_bp.post("/api/chart/indicators")
def chart_indicators():
    """Compute requested indicators on OHLC data for the chart.

    Accepts: {symbol, timeframe, lookback, indicators: [{name, params}]}
    Returns: {ohlc: [...], indicators: {NAME: {type, data, paneId}}}

    lookback is clamped to [50, 1000]; at most 12 indicators per request;
    each indicator's params must be numeric and bounded (period-like keys
    1..500, others ±1e6) — invalid params reject that indicator only.
    """
    guard = login_required_json()
    if guard:
        return guard
    blocked = enforce_rate_limit(
        f"chartind:{session['user_id']}", limit=30, window_seconds=60, block_duration=60
    )
    if blocked:
        return blocked

    # Per-route body cap (same rationale as chart-layout above): reject
    # oversized bodies BEFORE the JSON parse, so a huge payload can't burn
    # memory even though the indicator count is hard-capped right after.
    if request.content_length is not None and request.content_length > 2 * 1024 * 1024:
        return bad_request("Request body too large.", 413)

    payload = request.get_json(force=True) or {}
    symbol = str(payload.get("symbol") or "").strip().upper()
    timeframe = str(payload.get("timeframe") or "1d")
    try:
        lookback = int(payload.get("lookback") or 500)
    except (TypeError, ValueError, OverflowError):
        # OverflowError: JSON parsers accept 1e309 -> float('inf')
        return bad_request("Invalid lookback value.")
    lookback = max(CHART_LOOKBACK_MIN, min(lookback, CHART_LOOKBACK_MAX))
    requested_indicators = payload.get("indicators", [])

    if not symbol:
        return bad_request("Symbol is required.")

    if not isinstance(requested_indicators, list) or not requested_indicators:
        return bad_request("At least one indicator is required.")
    if len(requested_indicators) > MAX_CHART_INDICATORS:
        return bad_request(f"Too many indicators requested (max {MAX_CHART_INDICATORS}).")

    # Fetch OHLC data
    try:
        records = fetch_ohlc(symbol, timeframe, lookback)
    except Exception as exc:
        return bad_request(f"Failed to fetch OHLC data: {str(exc)}", 502)

    if not records:
        return bad_request("No OHLC data available for this symbol.", 502)

    # Build DataFrame
    df = pd.DataFrame(records)
    df.columns = [c.lower().strip() for c in df.columns]
    for col in ["open", "high", "low", "close"]:
        if col not in df.columns:
            return bad_request(f"Missing required column: {col}")
        df[col] = pd.to_numeric(df[col], errors="coerce")
    if "volume" not in df.columns:
        df["volume"] = 0
    else:
        df["volume"] = pd.to_numeric(df["volume"], errors="coerce").fillna(0)

    # Compute each requested indicator
    timestamps = [r["datetime"] for r in records]
    result_indicators = {}

    for req in requested_indicators:
        # Entries must be objects; a bare string/list must not 500 the route.
        if not isinstance(req, dict):
            result_indicators[str(req)[:50] or "indicator"] = {
                "error": "Each indicator entry must be an object with 'name' and optional 'params'."
            }
            continue
        ind_name = str(req.get("name") or "").strip().upper()
        # Result key: a client-supplied 'id' must be a non-empty string — any
        # other JSON value (list/dict) is an unhashable dict key and would
        # 500 the route.
        req_id = req.get("id")
        result_key = req_id if isinstance(req_id, str) and req_id else ind_name
        raw_params = req.get("params", {})
        if not ind_name:
            continue

        ind = IndicatorRegistry.get(ind_name)
        if not ind:
            result_indicators[result_key] = {"error": f"Unknown indicator: {ind_name}"}
            continue

        # Reject unsafe params for THIS indicator only (bounded numerics); the
        # rest of the request still computes.
        param_error = validate_indicator_params(
            raw_params, allow_strings=False, context=f"params for {ind_name}"
        )
        if param_error:
            result_indicators[result_key] = {"error": param_error}
            continue
        ind_params = raw_params or {}

        try:
            result = ind.compute(df, **{k: v for k, v in ind_params.items() if k != "kw"})
            pane_id = INDICATOR_PANE_MAP.get(ind_name, "separate")

            if isinstance(result, pd.DataFrame):
                # Multi-output indicator (e.g. BBANDS, MACD)
                series_list = {}
                for col_name in result.columns:
                    col_data = result[col_name]
                    cleaned = [None if (isinstance(v, float) and (np.isnan(v) or np.isinf(v))) else v for v in col_data.tolist()]
                    series_list[col_name] = cleaned
                result_indicators[result_key] = {
                    "type": "multi",
                    "paneId": pane_id,
                    "series": series_list,
                    "timestamps": timestamps,
                }
            elif isinstance(result, pd.Series):
                # Single-output indicator
                cleaned = [None if (isinstance(v, float) and (np.isnan(v) or np.isinf(v))) else v for v in result.tolist()]
                result_indicators[result_key] = {
                    "type": "line",
                    "paneId": pane_id,
                    "data": cleaned,
                    "timestamps": timestamps,
                }
            else:
                result_indicators[result_key] = {"error": f"Unexpected output type: {type(result)}"}
        except Exception as exc:
            result_indicators[result_key] = {"error": str(exc)}

    return jsonify({
        "ohlc": records,
        "indicators": result_indicators,
    })


# News API

@market_data_bp.get("/api/news/config")
def get_news_config():
    """Client-facing news settings: global ops + this user's plan-tier limits."""
    guard = login_required_json()
    if guard:
        return guard
    free_limits = PLAN_LIMITS["free"]
    plan_data = get_user_plan()
    limits = (plan_data["limits"] if plan_data else free_limits) or free_limits
    plan_name = plan_data["plan"] if plan_data else "free"
    global_on = bool(NEWS_CONFIG.get("enabled", True))
    plan_on = bool(limits.get("news_enabled", True))
    display_limit = int(limits.get("news_display_limit", 250) or 250)
    ticker_display = int(limits.get("news_ticker_display_count", 15) or 15)
    delay_minutes = int(limits.get("news_delay_minutes", 0) or 0)
    return jsonify({
        "enabled": global_on and plan_on,
        "global_enabled": global_on,
        "plan_enabled": plan_on,
        "plan": plan_name,
        "display_limit": max(1, display_limit),
        "delay_minutes": delay_minutes,
        "ticker_limit": _NEWS_TICKER_FETCH_SIZE,
        "ticker_display_count": max(1, ticker_display),
        "client_refresh_seconds": int(NEWS_CONFIG.get("client_refresh_seconds", 300)),
    })


@market_data_bp.get("/api/news")
def get_news():
    """Return filtered, sorted news articles from the pre-populated cache."""
    guard = login_required_json()
    if guard:
        return guard
    if not NEWS_CONFIG.get("enabled", True):
        return jsonify({"error": "News is currently disabled."}), 403

    free_limits = PLAN_LIMITS["free"]
    plan_data = get_user_plan()
    limits = (plan_data["limits"] if plan_data else free_limits) or free_limits
    if not limits.get("news_enabled", True):
        return jsonify({
            "error": "News is not included in your plan.",
            "blocked": True,
            "plan": plan_data["plan"] if plan_data else "free",
            "key": "news_enabled",
        }), 403

    asset_class = request.args.get("asset_class", "").upper().strip()
    region = request.args.get("region", "").upper().strip()
    sentiment = request.args.get("sentiment", "").upper().strip()

    # Allow display limit configured for this plan as the absolute ceiling
    display_limit = int(limits.get("news_display_limit", 250) or 250)
    delay_minutes = int(limits.get("news_delay_minutes", 0) or 0)

    requested_limit = request.args.get("limit", type=int)
    offset = request.args.get("offset", 0, type=int)
    if offset is None or offset < 0:
        offset = 0

    if requested_limit is not None and requested_limit > 0:
        limit = min(requested_limit, display_limit)
    else:
        limit = min(50, display_limit)

    query = "SELECT id, title, link, summary, source, region, asset_class, extracted_at, sentiment, sentiment_confidence, affected_tickers FROM news"
    params: list = []
    conditions: list[str] = []

    if delay_minutes > 0:
        conditions.append("datetime(extracted_at) <= datetime('now', ?)")
        params.append(f"-{delay_minutes} minutes")

    if asset_class and asset_class != "ALL":
        conditions.append("asset_class = ?")
        params.append(asset_class)
    if region and region != "ALL":
        conditions.append("region = ?")
        params.append(region)
    if sentiment and sentiment != "ALL":
        conditions.append("sentiment = ?")
        params.append(sentiment)

    if conditions:
        query += " WHERE " + " AND ".join(conditions)

    # Mixed timestamp formats exist in the table (pipeline writes ISO-'T'
    # with microseconds; other writers use 'YYYY-MM-DD HH:MM:SS'). Raw string
    # ordering ranks ALL 'T'-formatted rows above ALL space-formatted ones
    # regardless of actual recency — sort by parsed datetime instead.
    query += " ORDER BY datetime(extracted_at) DESC LIMIT ? OFFSET ?"
    params.extend([limit, offset])

    with db_connection() as conn:
        rows = conn.execute(query, params).fetchall()

    items = []
    for r in rows:
        d = dict(r)
        if isinstance(d.get("affected_tickers"), str):
            try:
                d["affected_tickers"] = json.loads(d["affected_tickers"])
            except Exception:
                d["affected_tickers"] = []
        items.append(d)

    return jsonify(items)
