"""Portfolio compute services: transaction/config readers, market-data helpers, and analytics."""
from __future__ import annotations

import logging
import time
from datetime import date, datetime
from typing import Any, Optional

import numpy as np
import pandas as pd

from core import portfolio_engine as pe
from core.time_utils import utc_now_naive_iso
from core.utils import db_connection

logger = logging.getLogger(__name__)


# Full re-download window for the historical price cache. yfinance auto_adjust
# re-bases the ENTIRE adjusted-close series whenever a dividend/split occurs,
# but rows cached before that re-basing keep the old vintage — mixing them
# with fresh rows manufactures fake ±9% "return" days in the NAV series and
# inflates annualized volatility. Rows older than this window are rebuilt in
# full so vintages never mix for more than a week.
_PANEL_REBUILD_SECONDS = 7 * 24 * 3600


def _ensure_price_cache_columns(conn) -> None:
    """Self-heal price cache schemas (older installs lack the new columns)."""
    try:
        hist_cols = {r["name"] for r in conn.execute("PRAGMA table_info(portfolio_historical_prices)").fetchall()}
        if hist_cols and "adjusted_at" not in hist_cols:
            conn.execute("ALTER TABLE portfolio_historical_prices ADD COLUMN adjusted_at REAL")
            conn.commit()
        latest_cols = {r["name"] for r in conn.execute("PRAGMA table_info(portfolio_latest_prices)").fetchall()}
        if latest_cols:
            if "price_date" not in latest_cols:
                conn.execute("ALTER TABLE portfolio_latest_prices ADD COLUMN price_date TEXT NOT NULL DEFAULT ''")
                conn.commit()
            if "currency" not in latest_cols:
                conn.execute("ALTER TABLE portfolio_latest_prices ADD COLUMN currency TEXT")
                conn.commit()
    except Exception:
        logger.warning("Price cache column migration failed", exc_info=True)


def _tx_to_dict(row) -> dict:
    return {
        "id": row["id"],
        "user_id": row["user_id"],
        "ticker": row["ticker"],
        "action": row["action"],
        "quantity": row["quantity"],
        "price": row["price"],
        "timestamp": row["timestamp"],
        "commission": row["commission"],
        "source": row["source"] if "source" in row.keys() else "manual",
        "notes": row["notes"] if "notes" in row.keys() else "",
        "created_at": row["created_at"],
    }


def _default_config() -> dict:
    return {
        "starting_capital": 100000.0,
        "preset": "MVO",
        "confidence": 0.95,
        "horizon": 10,
        "shock_equity": -0.08,
        "shock_rate": 0.01,
        # slippage and commission are stored in basis points
        "execution_slippage": 45.0,
        "live_slippage": 45.0,
        "slippage_unit": "bps",
        "commission_bps": 0.0,
        "risk_mode": "portfolio",
        "manual_pv": 100000.0,
        "manual_vol": 0.22,
    }


def _get_config(conn, user_id: int) -> dict:
    row = conn.execute(
        "SELECT * FROM portfolio_configs WHERE user_id = ?", (user_id,)
    ).fetchone()
    if not row:
        cfg = _default_config()
        conn.execute(
            """
            INSERT INTO portfolio_configs (
                user_id, starting_capital, preset, confidence, horizon,
                shock_equity, shock_rate, execution_slippage, live_slippage,
                risk_mode, manual_pv, manual_vol, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                user_id,
                cfg["starting_capital"],
                cfg["preset"],
                cfg["confidence"],
                cfg["horizon"],
                cfg["shock_equity"],
                cfg["shock_rate"],
                cfg["execution_slippage"],
                cfg["live_slippage"],
                cfg["risk_mode"],
                cfg["manual_pv"],
                cfg["manual_vol"],
                utc_now_naive_iso(),
            ),
        )
        conn.commit()
        return cfg

    # Safely extract with fallbacks in case schema was not yet migrated
    cfg = {
        "starting_capital": float(row["starting_capital"]),
        "preset": row["preset"],
        "confidence": float(row["confidence"]),
        "horizon": int(row["horizon"]),
        "shock_equity": float(row["shock_equity"]),
        "shock_rate": float(row["shock_rate"]),
        "execution_slippage": float(row["execution_slippage"]),
        "live_slippage": float(row["live_slippage"]),
        "risk_mode": row["risk_mode"] if "risk_mode" in row.keys() else "portfolio",
        "manual_pv": float(row["manual_pv"]) if "manual_pv" in row.keys() else 100000.0,
        "manual_vol": float(row["manual_vol"]) if "manual_vol" in row.keys() else 0.22,
        "commission_bps": float(row["commission_bps"]) if "commission_bps" in row.keys() else 0.0,
    }
    # One-time unit migration: legacy rows stored slippage as percent (0.45
    # meaning 0.45%); everything downstream now speaks bps. Legacy rows are
    # identified by the slippage_unit marker column.
    unit = row["slippage_unit"] if "slippage_unit" in row.keys() else "percent"
    if unit != "bps":
        cfg["execution_slippage"] = round(cfg["execution_slippage"] * 100.0, 6)
        cfg["live_slippage"] = round(cfg["live_slippage"] * 100.0, 6)
        try:
            conn.execute(
                "UPDATE portfolio_configs SET execution_slippage = ?, live_slippage = ?, slippage_unit = 'bps' WHERE user_id = ?",
                (cfg["execution_slippage"], cfg["live_slippage"], user_id),
            )
            conn.commit()
        except Exception:
            logger.warning("Slippage bps migration failed for user %s", user_id, exc_info=True)
    return cfg


def _get_transactions(conn, user_id: int) -> list[dict]:
    rows = conn.execute(
        """
        SELECT * FROM portfolio_transactions
        WHERE user_id = ?
        ORDER BY timestamp ASC, id ASC
        """,
        (user_id,),
    ).fetchall()
    return [_tx_to_dict(r) for r in rows]


def _fetch_price_panel(tickers: list[str], start: str, end: Optional[str] = None) -> pd.DataFrame:
    """Fetch adjusted close panel for tickers utilizing the local SQLite time-series cache.

    Cache rows carry an ``adjusted_at`` fetch stamp. When the oldest row in the
    requested range is older than ``_PANEL_REBUILD_SECONDS`` the range is
    re-downloaded in full, so adjusted-close vintages (yfinance re-bases the
    whole series on dividends/splits) never mix for more than a week — mixing
    them manufactures fake jump days in the NAV series and inflates volatility.
    """
    from datetime import date, timedelta
    from data.pipeline import fetch_ohlcv

    end = end or date.today().isoformat()
    datetime.strptime(start, "%Y-%m-%d").date()
    datetime.strptime(end, "%Y-%m-%d").date()

    # We define the last complete business day as our refresh threshold
    today = date.today()
    last_biz = today
    # Go back to Friday if today is Saturday or Sunday
    while last_biz.weekday() >= 5:
        last_biz -= timedelta(days=1)

    conn = db_connection()
    frames = {}

    try:
        _ensure_price_cache_columns(conn)
        now_ts = time.time()

        for ticker in tickers:
            t_upper = ticker.upper()

            # Check what we have in SQLite cache
            cached = conn.execute(
                """
                SELECT date, close, adjusted_at FROM portfolio_historical_prices
                WHERE ticker = ? AND date >= ? AND date <= ?
                ORDER BY date ASC
                """,
                (t_upper, start, end),
            ).fetchall()

            cached_dict = {r["date"]: r["close"] for r in cached}

            # A stale vintage (rows fetched before an auto_adjust re-basing)
            # corrupts the return series — rebuild the whole range then.
            oldest_fetch = None
            if cached and "adjusted_at" in cached[0].keys():
                stamps = [r["adjusted_at"] for r in cached if r["adjusted_at"]]
                oldest_fetch = min(stamps) if stamps else 0.0
            vintage_stale = bool(cached) and (oldest_fetch is None or (now_ts - oldest_fetch) > _PANEL_REBUILD_SECONDS)

            # Determine if we need to fetch updates from yfinance
            need_fetch = True
            if cached and not vintage_stale:
                max_date_str = max(cached_dict.keys())
                max_date = datetime.strptime(max_date_str, "%Y-%m-%d").date()
                # If we have data up to the last business day, we don't need to query yfinance
                if max_date >= last_biz:
                    need_fetch = False

            if need_fetch:
                download_start = start
                if cached and not vintage_stale:
                    max_date_str = max(cached_dict.keys())
                    max_date_obj = datetime.strptime(max_date_str, "%Y-%m-%d").date()
                    # Start downloading from 2 days prior to max_date to handle overlap/corrections
                    download_start = (max_date_obj - timedelta(days=2)).isoformat()

                try:
                    if vintage_stale:
                        logger.info("Rebuilding stale-vintage price cache for %s from %s", t_upper, download_start)
                    else:
                        logger.info("Local Cache Miss for %s [fetching starting from %s]", t_upper, download_start)
                    df = fetch_ohlcv(ticker=t_upper, start=download_start, end=end, interval="1d", validate=True)
                    if df is not None and not df.empty and "close" in df.columns:
                        rows = []
                        for dt, row in df.iterrows():
                            close_val = float(row["close"])
                            if not np.isfinite(close_val):
                                continue
                            dt_str = pd.Timestamp(dt).strftime("%Y-%m-%d")
                            rows.append((t_upper, dt_str, close_val, now_ts))
                        if rows:
                            conn.executemany(
                                """
                                INSERT OR REPLACE INTO portfolio_historical_prices (ticker, date, close, adjusted_at)
                                VALUES (?, ?, ?, ?)
                                """,
                                rows,
                            )
                            conn.commit()

                            # Re-query the full range from the database
                            cached = conn.execute(
                                """
                                SELECT date, close FROM portfolio_historical_prices
                                WHERE ticker = ? AND date >= ? AND date <= ?
                                ORDER BY date ASC
                                """,
                                (t_upper, start, end),
                            ).fetchall()
                            cached_dict = {r["date"]: r["close"] for r in cached}
                except Exception as exc:
                    logger.warning("Failed to fetch fresh prices for %s: %s", t_upper, exc)

            if cached_dict:
                idx = pd.to_datetime(list(cached_dict.keys()))
                close = pd.Series(list(cached_dict.values()), index=idx)
                frames[t_upper] = close
    finally:
        conn.close()

    if not frames:
        return pd.DataFrame()

    panel = pd.DataFrame(frames).sort_index().ffill()
    return panel


def _fetch_price_snapshots(tickers: list[str]) -> dict[str, dict]:
    """Single spot-mark source for every module (ledger, compute, ADV, rebalance).

    Returns {ticker: {"price": float, "as_of": "YYYY-MM-DD", "currency": str|None}}.
    yfinance 5-day close with a 15-minute SQLite cache; falls back to the
    historical close cache. Callers fall back to last trade price themselves.
    """
    import yfinance as yf

    if not tickers:
        return {}

    now = time.time()
    ttl = 900  # 15 minutes
    conn = db_connection()
    out: dict[str, dict] = {}
    missing = []

    try:
        _ensure_price_cache_columns(conn)
        # Check cache
        for t in tickers:
            t_upper = t.upper()
            row = conn.execute(
                "SELECT price, last_updated, price_date, currency FROM portfolio_latest_prices WHERE ticker = ?",
                (t_upper,)
            ).fetchone()
            if row and (now - row["last_updated"] < ttl):
                out[t_upper] = {
                    "price": float(row["price"]),
                    "as_of": (row["price_date"] or "") if "price_date" in row.keys() else "",
                    "currency": row["currency"] if "currency" in row.keys() else None,
                }
            else:
                missing.append(t_upper)

        if missing:
            logger.info("Cache miss for latest prices of: %s", missing)
            try:
                # yf.download is very fast for period="5d"
                data = yf.download(tickers=missing, period="5d", group_by="ticker", progress=False)
                for t_miss in missing:
                    px = None
                    px_date = ""
                    if len(missing) == 1:
                        df = data
                    else:
                        df = data[t_miss] if t_miss in getattr(data.columns, "levels", []) else pd.DataFrame()

                    if not df.empty and "Close" in df.columns:
                        valid_series = df["Close"].dropna()
                        if not valid_series.empty:
                            px = float(valid_series.iloc[-1])
                            px_date = pd.Timestamp(valid_series.index[-1]).strftime("%Y-%m-%d")

                    if px is None:
                        # Fallback to historical cache if yfinance failed
                        hist_row = conn.execute(
                            "SELECT close, date FROM portfolio_historical_prices WHERE ticker = ? ORDER BY date DESC LIMIT 1",
                            (t_miss,)
                        ).fetchone()
                        if hist_row:
                            px = float(hist_row["close"])
                            px_date = hist_row["date"]

                    if px is not None:
                        out[t_miss] = {"price": px, "as_of": px_date, "currency": None}
                        conn.execute(
                            "INSERT OR REPLACE INTO portfolio_latest_prices (ticker, price, last_updated, price_date, currency) VALUES (?, ?, ?, ?, ?)",
                            (t_miss, px, now, px_date, None)
                        )
                conn.commit()
            except Exception as e:
                logger.warning("Batch latest price fetch failed: %s", e)
                # Fallback to whatever we have in historical database
                for t_miss in missing:
                    hist_row = conn.execute(
                        "SELECT close, date FROM portfolio_historical_prices WHERE ticker = ? ORDER BY date DESC LIMIT 1",
                        (t_miss,)
                    ).fetchone()
                    if hist_row:
                        out[t_miss] = {"price": float(hist_row["close"]), "as_of": hist_row["date"], "currency": None}
    finally:
        conn.close()

    return out


def _fetch_latest_prices(tickers: list[str]) -> dict[str, float]:
    """Price-only view of _fetch_price_snapshots for legacy call sites."""
    return {t: m["price"] for t, m in _fetch_price_snapshots(tickers).items()}


# Exchange-suffix → listing currency. Transactions in anything but USD are
# rejected at entry: summing INR/GBp/EUR prices into a USD NAV corrupts
# every downstream metric.
_SUFFIX_CURRENCY = {
    ".NS": "INR", ".BO": "INR", ".TO": "CAD", ".V": "CAD", ".VO": "CAD",
    ".L": "GBp", ".PA": "EUR", ".F": "EUR", ".DE": "EUR", ".AS": "EUR",
    ".BR": "EUR", ".MI": "EUR", ".SW": "CHF", ".HK": "HKD", ".SZ": "CNY",
    ".SS": "CNY", ".T": "JPY", ".AX": "AUD", ".SI": "SGD", ".KS": "KRW",
    ".KQ": "KRW", ".TW": "TWD", ".SA": "BRL",
}


def _detect_currency(ticker: str) -> str | None:
    """Best-effort listing currency for a ticker via yfinance (cached)."""
    import yfinance as yf

    t = ticker.upper().strip()
    if not t:
        return None
    conn = db_connection()
    try:
        row = conn.execute(
            "SELECT currency FROM portfolio_latest_prices WHERE ticker = ?", (t,)
        ).fetchone()
        if row and "currency" in row.keys() and row["currency"]:
            return str(row["currency"]).upper()
    finally:
        conn.close()
    cur = None
    try:
        fi = yf.Ticker(t).fast_info
        try:
            cur = fi.get("currency")
        except Exception:
            cur = None
        if not cur:
            cur = getattr(fi, "currency", None)
    except Exception:
        cur = None
    if cur:
        cur = str(cur).upper()
        try:
            conn = db_connection()
            try:
                conn.execute(
                    "UPDATE portfolio_latest_prices SET currency = ? WHERE ticker = ?", (cur, t)
                )
                conn.commit()
            finally:
                conn.close()
        except Exception:
            logger.warning("Currency cache write failed for %s", t, exc_info=True)
    return cur


def _infer_currency(ticker: str) -> tuple[str | None, str]:
    """(currency, basis) — currency None means USD/unknown."""
    t = ticker.upper().strip()
    for suffix, cur in _SUFFIX_CURRENCY.items():
        if t.endswith(suffix):
            return cur, f"exchange suffix '{suffix}'"
    detected = _detect_currency(t)
    if detected and detected not in {"USD", "USDT"}:
        return detected, "exchange listing data"
    return None, ""


def _latest_prices(panel: pd.DataFrame) -> dict[str, float]:
    if panel is None or panel.empty:
        return {}
    last = panel.ffill().iloc[-1]
    return {str(c): float(last[c]) for c in panel.columns if pd.notna(last[c])}


def _avg_volumes(tickers: list[str], start: str, end: Optional[str] = None) -> dict[str, float]:
    from data.pipeline import fetch_ohlcv

    end = end or date.today().isoformat()
    out = {}
    for t in tickers:
        try:
            df = fetch_ohlcv(ticker=t, start=start, end=end, interval="1d", validate=True)
            if df is not None and not df.empty and "volume" in df.columns:
                out[t.upper()] = float(df["volume"].tail(20).mean())
        except Exception as exc:
            logger.warning("avg-volume fetch failed for %s: %s", t, exc)
    return out


def _run_full_compute(user_id: int, overrides: dict | None = None) -> dict[str, Any]:
    conn = db_connection()
    try:
        txs = _get_transactions(conn, user_id)
        cfg = _get_config(conn, user_id)
        if overrides:
            cfg.update({k: overrides[k] for k in overrides if k in cfg or k in {
                "starting_capital", "preset", "confidence", "horizon",
                "shock_equity", "shock_rate", "execution_slippage", "live_slippage",
                "mc_dist", "n_paths", "risk_mode", "manual_pv", "manual_vol",
            }})
    finally:
        conn.close()

    starting_capital = float(cfg["starting_capital"])
    holdings = pe.current_holdings(txs)
    cash = pe.cash_balance(txs, starting_capital)

    tickers = sorted(holdings.keys())
    # factor proxy ETFs
    factor_etfs = ["SPY", "IWM", "IVE", "IVW", "QUAL", "USMV", "MTUM"]
    fetch_list = sorted(set(tickers) | set(factor_etfs))

    from datetime import timedelta
    two_years_ago = date.today() - timedelta(days=365 * 2)
    first_tx_date = None
    if txs:
        first_tx_date = min(pe._parse_date(t["timestamp"]) for t in txs)
        # Ensure we have at least 1 year of price history before the first trade for rolling metrics
        start = min(two_years_ago, first_tx_date - timedelta(days=365)).isoformat()
    else:
        start = two_years_ago.isoformat()

    panel = _fetch_price_panel(fetch_list, start=start) if fetch_list else pd.DataFrame()
    asset_panel = panel[[c for c in tickers if c in panel.columns]] if tickers and not panel.empty else pd.DataFrame()

    compiled = pe.compile_nav(txs, starting_capital, asset_panel if not asset_panel.empty else panel)
    nav = compiled["nav"]
    rets = compiled["returns"]
    metrics = pe.performance_metrics(nav)
    dd = pe.drawdown_series(nav)

    # Unified spot marks — same source and timestamp as the Ledger tab, so the
    # Ledger KPIs and the compute's ledger snapshot can never disagree on price.
    snapshots = _fetch_price_snapshots(tickers) if tickers else {}
    latest_px = {t: m["price"] for t, m in snapshots.items()}
    panel_last = _latest_prices(asset_panel) if not asset_panel.empty else {}
    # fill missing prices from panel close, then from last trade
    for t in tickers:
        if t not in latest_px and t in panel_last:
            latest_px[t] = panel_last[t]
    for t in tickers:
        if t not in latest_px:
            for tx in reversed(txs):
                if str(tx["ticker"]).upper() == t:
                    latest_px[t] = float(tx["price"])
                    break

    weights = pe.portfolio_weights_from_holdings(holdings, latest_px, cash)
    asset_value = sum(holdings.get(t, 0.0) * latest_px.get(t, 0.0) for t in tickers)
    ending_nav = float(nav.iloc[-1]) if len(nav) else starting_capital

    # asset return series for optimizers / correlation
    if not asset_panel.empty:
        asset_rets = asset_panel.pct_change().dropna(how="all")
    else:
        asset_rets = pd.DataFrame()

    corr = pe.correlation_matrix(asset_rets)

    # factor regression — simple returns on BOTH sides (log vs simple mixing
    # distorts loadings)
    factor_px_cols = [c for c in factor_etfs if c in panel.columns]
    factor_panel = panel[factor_px_cols] if factor_px_cols else panel
    factors = pe.build_factor_proxies(factor_panel if not factor_panel.empty else asset_panel)
    factor_res = pe.factor_regression(rets, factors)

    # Monte Carlo & Stress Test Data Interception for Manual Sandbox Mode
    risk_mode = cfg.get("risk_mode", "portfolio")
    ending_nav_risk = ending_nav
    rets_risk = rets
    nav_risk = nav

    if risk_mode == "manual":
        ending_nav_risk = float(cfg.get("manual_pv", 100000.0))
        m_vol = float(cfg.get("manual_vol", 0.22))
        daily_vol = m_vol / np.sqrt(252.0)
        # Generate 252 synthetic daily returns representing the custom volatility
        rets_risk = pd.Series(np.random.default_rng(42).normal(0.0, daily_vol, 252))
        nav_risk = pd.Series([ending_nav_risk] * 252)

    # Monte Carlo
    conf = float(cfg.get("confidence", 0.95))
    horizon = int(cfg.get("horizon", 10))
    n_paths = int((overrides or {}).get("n_paths", 10_000))
    mc_dist = str((overrides or {}).get("mc_dist", "gbm"))
    mc = pe.monte_carlo_var(
        rets_risk,
        horizon=horizon,
        confidence=conf,
        n_paths=n_paths,
        dist=mc_dist,
        portfolio_value=ending_nav_risk,
    )

    # stress
    stress = pe.historical_stress(
        nav_risk,
        rets_risk,
        ending_nav_risk,
        shocks=[
            {"name": "Equity shock", "type": "equity", "shock": float(cfg.get("shock_equity", -0.08))},
            {"name": "Equity -20%", "type": "equity", "shock": -0.20},
            {"name": "Rate shock", "type": "rate", "shock": float(cfg.get("shock_rate", 0.01)), "duration_proxy": -4.0},
            {"name": "Vol spike 2x", "type": "vol", "multiplier": 2.0},
            {"name": "GFC -40%", "type": "equity", "shock": -0.40},
            {"name": "COVID -34%", "type": "equity", "shock": -0.34},
        ],
    )

    # Benchmark: SPY over the SAME window as the NAV series, so the equity
    # curve overlay and the excess return describe one comparable period.
    bench_ticker = ""
    bench_total_return = None
    bench_points = []
    if "SPY" in panel.columns and len(nav) > 1:
        spy = panel["SPY"].dropna()
        spy = spy.reindex(nav.index).ffill().bfill()
        if len(spy) > 1 and spy.iloc[0]:
            bench_ticker = "SPY"
            bench_total_return = float(spy.iloc[-1] / spy.iloc[0] - 1.0)
            bench_series = (spy / spy.iloc[0]) * float(nav.iloc[0])
            bench_points = pe.series_to_points(bench_series)
            metrics["excess_return"] = metrics["total_return"] - bench_total_return
            metrics["benchmark_ticker"] = bench_ticker

    # Brinson: period asset returns over the HOLDING period (the same window
    # the Performance tab describes), not the full 2-year lookback panel.
    holding_panel = asset_panel
    if first_tx_date is not None and not asset_panel.empty:
        holding_panel = asset_panel[asset_panel.index >= pd.Timestamp(first_tx_date)]
    asset_period_rets = {}
    bench_rets = {}
    if not holding_panel.empty and len(holding_panel) > 1:
        for c in holding_panel.columns:
            s = holding_panel[c].dropna()
            if len(s) > 1:
                asset_period_rets[c] = float(s.iloc[-1] / s.iloc[0] - 1.0)
        if bench_ticker and len(nav) > 1:
            bench_rets = {c: bench_total_return for c in asset_period_rets}
    asset_w = {k: v for k, v in weights.items() if k != "CASH"}
    w_sum = sum(asset_w.values()) or 1.0
    asset_w = {k: v / w_sum for k, v in asset_w.items()}
    brinson = pe.brinson_fachler(asset_w, asset_period_rets, benchmark_returns=bench_rets or None)
    attribution_meta = {
        "benchmark": bench_ticker or "held tickers (equal weight)",
        "window_start": str(holding_panel.index[0].date()) if len(holding_panel) else "",
        "window_end": str(holding_panel.index[-1].date()) if len(holding_panel) else "",
    }

    # optimizers
    preset = str(cfg.get("preset", "MVO"))
    target = pe.optimize_weights(asset_rets, preset=preset) if not asset_rets.empty else {}
    targets = {
        "MVO": pe.optimize_mvo(asset_rets) if not asset_rets.empty else {},
        "Risk Parity": pe.optimize_risk_parity(asset_rets) if not asset_rets.empty else {},
        "Black-Litterman": pe.optimize_black_litterman(asset_rets) if not asset_rets.empty else {},
    }

    # drift (slippage values are in bps)
    drift = pe.parameter_drift(
        live_slippage=float(cfg.get("live_slippage", 45.0)),
        execution_slippage=float(cfg.get("execution_slippage", 45.0)),
        live_weights=asset_w,
        model_weights=target or asset_w,
    )

    # liquidity
    start_vol = start
    adv = _avg_volumes(tickers, start=start_vol) if tickers else {}
    liquidity = pe.liquidity_limits(holdings, latest_px, adv)

    basis = pe.cost_basis(txs)
    positions = []
    for t, q in holdings.items():
        px = latest_px.get(t, 0.0)
        avg_cost = basis.get(t, {}).get("avg_cost", 0.0)
        unrealized = (px - avg_cost) * q if avg_cost > 0 else None
        positions.append({
            "ticker": t,
            "quantity": q,
            "price": px,
            "market_value": q * px,
            "weight": weights.get(t, 0.0),
            "avg_cost": avg_cost,
            "unrealized_pnl": unrealized,
            "unrealized_pct": (px / avg_cost - 1.0) if avg_cost > 0 else None,
            "price_as_of": snapshots.get(t, {}).get("as_of", ""),
        })
    positions.sort(key=lambda r: abs(r["market_value"]), reverse=True)

    warnings = []
    if cash < 0:
        warnings.append("Cash balance is negative — a BUY overdrawed the ledger; metrics treat it as leverage.")

    gaps = []
    for t in sorted(set(asset_w) | set(target)):
        gaps.append({
            "ticker": t,
            "current_weight": asset_w.get(t, 0.0),
            "target_weight": target.get(t, 0.0),
            "gap": target.get(t, 0.0) - asset_w.get(t, 0.0),
        })

    prices_as_of = ""
    dates = [m["as_of"] for m in snapshots.values() if m.get("as_of")]
    if dates:
        prices_as_of = max(dates)

    return {
        "config": cfg,
        "computed_at": utc_now_naive_iso(),
        "prices_as_of": prices_as_of,
        "warnings": warnings,
        "ledger": {
            "starting_capital": starting_capital,
            "cash": cash,
            "asset_value": asset_value,
            "nav": ending_nav,
            "positions": positions,
            "weights": weights,
            "transaction_count": len(txs),
            "transactions": txs,
        },
        "performance": {
            "metrics": metrics,
            "nav": pe.series_to_points(nav),
            "drawdown": pe.series_to_points(dd),
            "returns": pe.series_to_points(rets),
            "benchmark": {
                "ticker": bench_ticker,
                "points": bench_points,
                "total_return": bench_total_return,
            },
        },
        "factors": {
            **factor_res,
            "correlation": corr,
            "liquidity": liquidity,
        },
        "risk": {
            "monte_carlo": mc,
            "stress": stress,
        },
        "attribution": {
            "brinson": brinson,
            "drift": drift,
            "meta": attribution_meta,
        },
        "rebalance": {
            "preset": preset,
            "target_weights": target,
            "targets": targets,
            "gaps": gaps,
            "current_weights": asset_w,
        },
    }
