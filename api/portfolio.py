"""
Portfolio Suite API Blueprint.

Transaction ledger, CSV brokerage import/export, async analytics compute,
and rebalancing execution against the user's live holdings.
"""

from __future__ import annotations

import csv
import io
import json
import logging
import os
import re
import threading
import time
import uuid
from datetime import date
from typing import Any

import pandas as pd
from flask import Blueprint, Response, jsonify, request, session

from core.compute_queue import BoundedComputeQueue
from core.quota import enforce_daily_cap
from core.rate_limit import enforce_rate_limit
from core.utils import db_connection, login_required_json
from core.time_utils import utc_now_iso_with_offset
from core.shared import PLAN_LIMITS, get_user_plan, log_activity
from core import portfolio_engine as pe

logger = logging.getLogger(__name__)

portfolio_bp = Blueprint("portfolio_bp", __name__, url_prefix="/api/portfolio")


def _env_int(name: str, default: int) -> int:
    raw = (os.environ.get(name) or "").strip()
    try:
        return max(1, int(raw)) if raw else default
    except ValueError:
        return default


# in-memory job registry & bounded FIFO queue
_jobs: dict[str, dict] = {}
_jobs_lock = threading.Lock()
_portfolio_queue = BoundedComputeQueue(
    "portfolio",
    max_workers=_env_int("PORTFOLIO_MAX_CONCURRENT", 1),
    max_queue_size=_env_int("PORTFOLIO_MAX_QUEUE_SIZE", 25),
)


def init_portfolio_tables(conn) -> None:
    """Create portfolio_transactions, portfolio_configs, and price caching tables."""
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS portfolio_transactions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            ticker TEXT NOT NULL,
            action TEXT NOT NULL,
            quantity REAL NOT NULL,
            price REAL NOT NULL,
            timestamp TEXT NOT NULL,
            commission REAL NOT NULL DEFAULT 0,
            source TEXT NOT NULL DEFAULT 'manual',
            notes TEXT NOT NULL DEFAULT '',
            currency TEXT NOT NULL DEFAULT 'USD',
            created_at TEXT NOT NULL,
            FOREIGN KEY(user_id) REFERENCES users(id) ON DELETE CASCADE
        );

        CREATE TABLE IF NOT EXISTS portfolio_configs (
            user_id INTEGER PRIMARY KEY,
            starting_capital REAL NOT NULL DEFAULT 100000.0,
            preset TEXT NOT NULL DEFAULT 'MVO',
            confidence REAL NOT NULL DEFAULT 0.95,
            horizon INTEGER NOT NULL DEFAULT 10,
            shock_equity REAL NOT NULL DEFAULT -0.08,
            shock_rate REAL NOT NULL DEFAULT 0.01,
            execution_slippage REAL NOT NULL DEFAULT 45.0,
            live_slippage REAL NOT NULL DEFAULT 45.0,
            slippage_unit TEXT NOT NULL DEFAULT 'bps',
            commission_bps REAL NOT NULL DEFAULT 0.0,
            risk_mode TEXT NOT NULL DEFAULT 'portfolio',
            manual_pv REAL NOT NULL DEFAULT 100000.0,
            manual_vol REAL NOT NULL DEFAULT 0.22,
            updated_at TEXT NOT NULL DEFAULT '',
            FOREIGN KEY(user_id) REFERENCES users(id) ON DELETE CASCADE
        );

        CREATE TABLE IF NOT EXISTS portfolio_latest_prices (
            ticker TEXT PRIMARY KEY,
            price REAL NOT NULL,
            last_updated REAL NOT NULL,
            price_date TEXT NOT NULL DEFAULT '',
            currency TEXT
        );

        CREATE TABLE IF NOT EXISTS portfolio_historical_prices (
            ticker TEXT NOT NULL,
            date TEXT NOT NULL,
            close REAL NOT NULL,
            adjusted_at REAL,
            PRIMARY KEY(ticker, date)
        );

        CREATE INDEX IF NOT EXISTS idx_portfolio_tx_user
            ON portfolio_transactions(user_id, timestamp);

        CREATE TABLE IF NOT EXISTS portfolio_jobs (
            job_id      TEXT PRIMARY KEY,
            user_id     INTEGER NOT NULL,
            kind        TEXT NOT NULL DEFAULT 'compute',
            status      TEXT NOT NULL DEFAULT 'pending',
            progress    INTEGER NOT NULL DEFAULT 0,
            error       TEXT,
            result_json TEXT,
            created_at  TEXT NOT NULL,
            updated_at  TEXT NOT NULL,
            heartbeat   REAL NOT NULL DEFAULT 0,
            FOREIGN KEY(user_id) REFERENCES users(id) ON DELETE CASCADE
        );

        CREATE INDEX IF NOT EXISTS idx_portfolio_jobs_user
            ON portfolio_jobs(user_id, updated_at);

        CREATE TABLE IF NOT EXISTS portfolio_transactions_archive (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            original_id INTEGER,
            user_id INTEGER NOT NULL,
            ticker TEXT NOT NULL,
            action TEXT NOT NULL,
            quantity REAL NOT NULL,
            price REAL NOT NULL,
            timestamp TEXT NOT NULL,
            commission REAL NOT NULL DEFAULT 0,
            source TEXT NOT NULL DEFAULT 'manual',
            notes TEXT NOT NULL DEFAULT '',
            currency TEXT NOT NULL DEFAULT 'USD',
            created_at TEXT NOT NULL,
            archived_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS broker_connections (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            broker TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'linked',
            account_label TEXT NOT NULL DEFAULT '',
            external_account_id TEXT NOT NULL DEFAULT '',
            backfill_days INTEGER,
            credentials_enc TEXT NOT NULL DEFAULT '',
            credentials_updated_at TEXT NOT NULL DEFAULT '',
            last_sync_at TEXT NOT NULL DEFAULT '',
            last_sync_result TEXT,
            created_at TEXT NOT NULL,
            FOREIGN KEY(user_id) REFERENCES users(id) ON DELETE CASCADE,
            UNIQUE(user_id, broker, external_account_id)
        );

        CREATE INDEX IF NOT EXISTS idx_broker_conn_user
            ON broker_connections(user_id, broker);
        """
    )
    conn.commit()

    # Schema migrations for tables created by older versions
    def _add_column(table: str, column: str, ddl: str) -> None:
        cols = {row["name"] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}
        if cols and column not in cols:
            try:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")
                conn.commit()
            except Exception as exc:
                logger.warning("Migration %s.%s failed: %s", table, column, exc)

    _add_column("portfolio_transactions", "currency", "TEXT NOT NULL DEFAULT 'USD'")
    _add_column("portfolio_transactions", "external_id", "TEXT NOT NULL DEFAULT ''")
    _add_column("portfolio_configs", "risk_mode", "TEXT NOT NULL DEFAULT 'portfolio'")
    _add_column("portfolio_configs", "manual_pv", "REAL NOT NULL DEFAULT 100000.0")
    _add_column("portfolio_configs", "manual_vol", "REAL NOT NULL DEFAULT 0.22")
    # Legacy rows keep the 'percent' marker until _get_config migrates them to bps
    _add_column("portfolio_configs", "slippage_unit", "TEXT NOT NULL DEFAULT 'percent'")
    _add_column("portfolio_configs", "commission_bps", "REAL NOT NULL DEFAULT 0.0")
    _add_column("portfolio_latest_prices", "price_date", "TEXT NOT NULL DEFAULT ''")
    _add_column("portfolio_latest_prices", "currency", "TEXT")
    _add_column("portfolio_historical_prices", "adjusted_at", "REAL")
    # Idempotency for synced/imported fills. Partial index: manual/CSV rows
    # keep external_id='' and must never collide with each other.
    conn.execute(
        """CREATE UNIQUE INDEX IF NOT EXISTS ux_pf_tx_external
           ON portfolio_transactions(user_id, source, external_id)
           WHERE external_id != ''"""
    )
    conn.commit()


# ── Price/compute services live in services/portfolio_service.py (D5) ──
from services.portfolio_service import (  # noqa: E402,F401  (legacy aliases)
    _tx_to_dict,
    _default_config,
    _get_config,
    _get_transactions,
    _fetch_price_panel,
    _fetch_price_snapshots,
    _fetch_latest_prices,
    _latest_prices,
    _avg_volumes,
    _infer_currency,
    _run_full_compute,
)


# CSV parsers

_HEADER_ALIASES = {
    "ticker": {"ticker", "symbol", "sym", "stock", "instrument", "security"},
    "action": {"action", "side", "trans type", "transaction type", "type", "buy/sell", "b/s"},
    "quantity": {"quantity", "qty", "shares", "amount", "filled qty", "fill qty"},
    "price": {"price", "trade price", "fill price", "avg price", "average price", "exec price"},
    "timestamp": {
        "timestamp", "date", "date/time", "datetime", "trade date", "activity date",
        "settle date", "execution time", "time",
    },
    "commission": {"commission", "fees", "fee", "comm", "comm/fee"},
}


def _norm_header(h: str) -> str:
    return re.sub(r"\s+", " ", (h or "").strip().lower())


def _map_headers(fieldnames: list[str]) -> dict[str, str]:
    """Map raw CSV headers to canonical field names."""
    mapping: dict[str, str] = {}
    norms = {_norm_header(f): f for f in fieldnames if f}
    for canon, aliases in _HEADER_ALIASES.items():
        for alias in aliases:
            if alias in norms:
                mapping[canon] = norms[alias]
                break
    return mapping


def detect_broker_format(fieldnames: list[str]) -> str:
    norms = {_norm_header(f) for f in fieldnames if f}
    if "trade price" in norms and "date/time" in norms:
        return "IBKR"
    if "activity date" in norms or ("trans type" in norms and "ticker" in norms):
        return "Robinhood"
    if "action" in norms and "symbol" in norms and "date" in norms and "price" in norms:
        return "Schwab"
    return "Generic"


def parse_brokerage_csv(text: str) -> tuple[list[dict], str, list[str]]:
    """
    Parse brokerage CSV content into transaction dicts.
    Returns (transactions, format_name, warnings).
    """
    # Strip BOM and find header line (skip IBKR preamble)
    raw = text.lstrip("\ufeff")
    lines = raw.splitlines()
    header_idx = 0
    for i, line in enumerate(lines[:30]):
        low = line.lower()
        if any(k in low for k in ("symbol", "ticker", "date", "quantity", "qty")):
            # need at least 2 known columns
            parts = [p.strip().lower() for p in next(csv.reader([line]))]
            hits = sum(
                1
                for p in parts
                for aliases in _HEADER_ALIASES.values()
                if p in aliases
            )
            if hits >= 2:
                header_idx = i
                break

    body = "\n".join(lines[header_idx:])
    reader = csv.DictReader(io.StringIO(body))
    if not reader.fieldnames:
        return [], "Unknown", ["Empty or unreadable CSV"]

    fmt = detect_broker_format(list(reader.fieldnames))
    mapping = _map_headers(list(reader.fieldnames))
    required = {"ticker", "quantity", "price", "timestamp"}
    missing = required - set(mapping)
    warnings: list[str] = []
    if missing:
        return [], fmt, [f"Missing required columns: {', '.join(sorted(missing))}"]

    txs: list[dict] = []
    for i, row in enumerate(reader, start=2):
        try:
            ticker = str(row.get(mapping["ticker"], "")).strip().upper()
            if not ticker or ticker.startswith("TOTAL"):
                continue
            qty_raw = str(row.get(mapping["quantity"], "0")).replace(",", "").strip()
            price_raw = str(row.get(mapping["price"], "0")).replace(",", "").replace("$", "").strip()
            if qty_raw in {"", "-"} or price_raw in {"", "-"}:
                continue
            qty = abs(float(qty_raw))
            price = abs(float(price_raw))
            ts_raw = str(row.get(mapping["timestamp"], "")).strip()
            if not ts_raw:
                continue
            # IBKR often "YYYYMMDD;HHMMSS" or "YYYY-MM-DD, HH:MM:SS"
            ts_raw = ts_raw.replace(";", " ").replace(",", " ")
            ts_date = pe._parse_date(ts_raw).isoformat()

            if "action" in mapping:
                action = pe._normalize_action(str(row.get(mapping["action"], "BUY")))
            else:
                # signed quantity convention
                try:
                    signed = float(qty_raw)
                    action = "SELL" if signed < 0 else "BUY"
                except ValueError:
                    action = "BUY"
            if action not in {"BUY", "SELL"}:
                # Schwab phrases like "Buy", "Sell", "Journal"
                action = pe._normalize_action(action)
            if action not in {"BUY", "SELL"}:
                warnings.append(f"Row {i}: skipped unsupported action")
                continue

            commission = 0.0
            if "commission" in mapping:
                c_raw = str(row.get(mapping["commission"], "0") or "0").replace(",", "").replace("$", "").strip()
                try:
                    commission = abs(float(c_raw)) if c_raw not in {"", "-"} else 0.0
                except ValueError:
                    commission = 0.0

            if qty <= 0 or price < 0:
                continue
            txs.append({
                "ticker": ticker,
                "action": action,
                "quantity": qty,
                "price": price,
                "timestamp": ts_date,
                "commission": commission,
                "source": f"import:{fmt.lower()}",
            })
        except Exception as exc:
            warnings.append(f"Row {i}: {exc}")
    return txs, fmt, warnings


# compute pipeline


# DB-backed job store
# Job state is persisted in the `portfolio_jobs` table so that ANY gunicorn
# worker (or a restarted process) can answer a status poll. The in-memory
# `_jobs` dict is kept only as a fast-path cache; the DB is authoritative.
_JOB_STALE_SECONDS = 30 * 60   # running jobs with no heartbeat this old are orphaned
_JOB_TTL_SECONDS = 24 * 60 * 60  # purge jobs older than this
_last_purge_ts: float = 0.0
_last_reap_ts: float = 0.0


def _create_job(job_id: str, user_id: int, kind: str = "compute") -> None:
    now = utc_now_iso_with_offset()
    with _jobs_lock:
        _jobs[job_id] = {
            "status": "pending",
            "progress": 0,
            "result": None,
            "error": None,
            "user_id": user_id,
        }
    conn = db_connection()
    try:
        conn.execute(
            """INSERT INTO portfolio_jobs
               (job_id, user_id, kind, status, progress, error, result_json, created_at, updated_at, heartbeat)
               VALUES (?, ?, ?, 'pending', 0, NULL, NULL, ?, ?, ?)""",
            (job_id, user_id, kind, now, now, time.time()),
        )
        conn.commit()
    finally:
        conn.close()


def _update_job(job_id: str, **kwargs: Any) -> None:
    """Persist a job update to SQLite (and mirror it in the fast-path cache)."""
    with _jobs_lock:
        if job_id in _jobs:
            _jobs[job_id].update(kwargs)
    if not kwargs:
        return
    kwargs = dict(kwargs)
    result = kwargs.pop("result", None)
    if result is not None:
        kwargs["result_json"] = json.dumps(result, default=str)
    kwargs.setdefault("heartbeat", time.time())
    kwargs["updated_at"] = utc_now_iso_with_offset()
    if not kwargs:
        return
    fields = ", ".join(f"{k} = ?" for k in kwargs)
    values = list(kwargs.values()) + [job_id]
    conn = db_connection()
    try:
        conn.execute(f"UPDATE portfolio_jobs SET {fields} WHERE job_id = ?", values)
        conn.commit()
    finally:
        conn.close()


def _get_job(job_id: str) -> dict | None:
    conn = db_connection()
    try:
        row = conn.execute(
            "SELECT * FROM portfolio_jobs WHERE job_id = ?", (job_id,)
        ).fetchone()
    finally:
        conn.close()
    if row is None:
        return None
    job = dict(row)
    if job.get("result_json"):
        try:
            job["result"] = json.loads(job["result_json"])
        except Exception:
            job["result"] = None
    job.pop("result_json", None)
    return job


def _reap_stale_jobs() -> None:
    """Mark pending/running jobs as orphaned when their heartbeat has gone stale
    (the owning process died — e.g. a redeploy mid-compute). Throttled so the
    1-second frontend polls don't hammer SQLite with writes."""
    global _last_reap_ts
    now = time.time()
    if now - _last_reap_ts < 30:
        return
    _last_reap_ts = now
    stale_before = now - _JOB_STALE_SECONDS
    conn = db_connection()
    try:
        conn.execute(
            """UPDATE portfolio_jobs
               SET status = 'orphaned',
                   error = 'Compute was interrupted (server restarted). Please re-run.',
                   updated_at = ?
               WHERE status IN ('pending', 'running') AND heartbeat < ?""",
            (utc_now_iso_with_offset(), stale_before),
        )
        conn.commit()
    finally:
        conn.close()


def _purge_old_jobs() -> None:
    """Delete jobs older than the TTL to bound table growth (throttled to ~hourly)."""
    global _last_purge_ts
    now = time.time()
    if now - _last_purge_ts < 3600:
        return
    _last_purge_ts = now
    cutoff_ts = now - _JOB_TTL_SECONDS
    conn = db_connection()
    try:
        conn.execute("DELETE FROM portfolio_jobs WHERE heartbeat < ?", (cutoff_ts,))
        conn.commit()
    finally:
        conn.close()


def _compute_worker(job_id: str, user_id: int, overrides: dict | None) -> None:
    try:
        _update_job(job_id, status="running", progress=10)
        result = _run_full_compute(user_id, overrides)
        _update_job(job_id, status="completed", progress=100, result=result, error=None)
    except Exception as exc:
        logger.exception("Portfolio compute failed")
        _update_job(job_id, status="failed", progress=100, error=str(exc))


# endpoints

@portfolio_bp.route("/ledger", methods=["GET"])
@login_required_json
def get_ledger():
    """Return holdings, transactions, cash, and config."""
    user_id: int = session["user_id"]
    conn = db_connection()
    try:
        txs = _get_transactions(conn, user_id)
        cfg = _get_config(conn, user_id)
    finally:
        conn.close()

    holdings = pe.current_holdings(txs)
    cash = pe.cash_balance(txs, cfg["starting_capital"])
    tickers = list(holdings.keys())
    snapshots: dict[str, dict] = {}
    if tickers and txs:
        try:
            snapshots = _fetch_price_snapshots(tickers)
        except Exception as exc:
            logger.warning("Ledger price fetch failed: %s", exc)
    latest_px = {t: m["price"] for t, m in snapshots.items()}
    for t in tickers:
        if t not in latest_px:
            for tx in reversed(txs):
                if str(tx["ticker"]).upper() == t:
                    latest_px[t] = float(tx["price"])
                    break

    asset_value = sum(holdings.get(t, 0.0) * latest_px.get(t, 0.0) for t in tickers)
    weights = pe.portfolio_weights_from_holdings(holdings, latest_px, cash)
    basis = pe.cost_basis(txs)
    positions = []
    for t, q in holdings.items():
        px = latest_px.get(t, 0.0)
        avg_cost = basis.get(t, {}).get("avg_cost", 0.0)
        positions.append({
            "ticker": t,
            "quantity": q,
            "price": px,
            "market_value": q * px,
            "weight": weights.get(t, 0.0),
            "avg_cost": avg_cost,
            "unrealized_pnl": (px - avg_cost) * q if avg_cost > 0 else None,
            "unrealized_pct": (px / avg_cost - 1.0) if avg_cost > 0 else None,
            "price_as_of": snapshots.get(t, {}).get("as_of", ""),
        })
    positions.sort(key=lambda r: abs(r["market_value"]), reverse=True)

    warnings = []
    if cash < 0:
        warnings.append("Cash balance is negative — a BUY overdrawed the ledger; NAV treats it as leverage.")

    price_dates = [m["as_of"] for m in snapshots.values() if m.get("as_of")]

    return jsonify({
        "config": cfg,
        "cash": cash,
        "asset_value": asset_value,
        "nav": cash + asset_value,
        "positions": positions,
        "weights": weights,
        "transactions": txs,
        "prices_as_of": max(price_dates) if price_dates else "",
        "warnings": warnings,
    }), 200


@portfolio_bp.route("/config", methods=["GET", "POST"])
@login_required_json
def portfolio_config():
    user_id: int = session["user_id"]
    conn = db_connection()
    try:
        if request.method == "GET":
            return jsonify(_get_config(conn, user_id)), 200

        data = request.get_json(silent=True) or {}
        cfg = _get_config(conn, user_id)
        for key in (
            "starting_capital", "preset", "confidence", "horizon",
            "shock_equity", "shock_rate", "execution_slippage", "live_slippage",
            "commission_bps",
        ):
            if key in data and data[key] is not None:
                cfg[key] = data[key]
        conn.execute(
            """
            INSERT INTO portfolio_configs (
                user_id, starting_capital, preset, confidence, horizon,
                shock_equity, shock_rate, execution_slippage, live_slippage,
                slippage_unit, commission_bps, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'bps', ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                starting_capital=excluded.starting_capital,
                preset=excluded.preset,
                confidence=excluded.confidence,
                horizon=excluded.horizon,
                shock_equity=excluded.shock_equity,
                shock_rate=excluded.shock_rate,
                execution_slippage=excluded.execution_slippage,
                live_slippage=excluded.live_slippage,
                slippage_unit='bps',
                commission_bps=excluded.commission_bps,
                updated_at=excluded.updated_at
            """,
            (
                user_id,
                float(cfg["starting_capital"]),
                str(cfg["preset"]),
                float(cfg["confidence"]),
                int(cfg["horizon"]),
                float(cfg["shock_equity"]),
                float(cfg["shock_rate"]),
                float(cfg["execution_slippage"]),
                float(cfg["live_slippage"]),
                float(cfg.get("commission_bps", 0.0)),
                utc_now_iso_with_offset(),
            ),
        )
        conn.commit()
        return jsonify(cfg), 200
    finally:
        conn.close()


@portfolio_bp.route("/transaction", methods=["POST"])
@login_required_json
def manage_transaction():
    """Add or delete a manual transaction.

    Body:
      action_type: 'add' | 'delete'
      For add: ticker, action (BUY/SELL), quantity, price, timestamp?, commission?
      For delete: id
    """
    user_id: int = session["user_id"]
    data = request.get_json(silent=True) or {}
    action_type = (data.get("action_type") or data.get("op") or "add").lower()

    conn = db_connection()
    try:
        if action_type == "clear":
            rows = conn.execute(
                "SELECT * FROM portfolio_transactions WHERE user_id = ?", (user_id,)
            ).fetchall()
            archived_at = utc_now_iso_with_offset()
            conn.executemany(
                """
                INSERT INTO portfolio_transactions_archive (
                    original_id, user_id, ticker, action, quantity, price, timestamp,
                    commission, source, notes, currency, created_at, archived_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        r["id"], r["user_id"], r["ticker"], r["action"], r["quantity"],
                        r["price"], r["timestamp"], r["commission"],
                        r["source"] if "source" in r.keys() else "manual",
                        r["notes"] if "notes" in r.keys() else "",
                        r["currency"] if "currency" in r.keys() else "USD",
                        r["created_at"], archived_at,
                    )
                    for r in rows
                ],
            )
            conn.execute("DELETE FROM portfolio_transactions WHERE user_id = ?", (user_id,))
            username = ""
            try:
                prof = conn.execute(
                    "SELECT username FROM user_profiles WHERE user_id = ?", (user_id,)
                ).fetchone()
                username = prof["username"] if prof else ""
            except Exception:
                pass
            log_activity(user_id, username, "portfolio_clear_ledger",
                         f"Cleared {len(rows)} transactions (archived to portfolio_transactions_archive)",
                         conn=conn)
            conn.commit()
            return jsonify({"ok": True, "cleared": True, "archived": len(rows)}), 200

        if action_type == "delete":
            tx_id = data.get("id")
            if not tx_id:
                return jsonify({"error": "id is required for delete"}), 400
            row = conn.execute(
                "SELECT user_id FROM portfolio_transactions WHERE id = ?", (tx_id,)
            ).fetchone()
            if row is None:
                return jsonify({"error": "Transaction not found"}), 404
            if row["user_id"] != user_id:
                return jsonify({"error": "Access denied"}), 403
            conn.execute("DELETE FROM portfolio_transactions WHERE id = ?", (tx_id,))
            conn.commit()
            return jsonify({"ok": True, "deleted": tx_id}), 200

        # add
        ticker = str(data.get("ticker") or "").strip().upper()
        action = pe._normalize_action(str(data.get("action") or ""))
        try:
            quantity = float(data.get("quantity"))
            price = float(data.get("price"))
        except (TypeError, ValueError):
            return jsonify({"error": "quantity and price must be numbers"}), 400
        commission = float(data.get("commission") or 0.0)
        ts = data.get("timestamp") or date.today().isoformat()
        try:
            ts = pe._parse_date(ts).isoformat()
        except Exception:
            return jsonify({"error": "Invalid timestamp"}), 400

        if not ticker:
            return jsonify({"error": "ticker is required"}), 400
        if action not in {"BUY", "SELL"}:
            return jsonify({"error": "action must be BUY or SELL"}), 400
        if quantity <= 0 or price < 0:
            return jsonify({"error": "quantity must be > 0 and price >= 0"}), 400

        # single-currency ledger: mixing INR/GBp/EUR prices into a USD NAV
        # corrupts every downstream metric, so non-USD entries are rejected
        currency = str(data.get("currency") or "").upper() or None
        basis = ""
        if currency is None:
            currency, basis = _infer_currency(ticker)
        if currency and currency != "USD":
            reason = f" ({basis})" if basis else ""
            return jsonify({
                "error": f"{ticker} trades in {currency}{reason}. Only USD-denominated "
                         f"instruments are supported — multi-currency entries corrupt NAV."
            }), 400

        txs = _get_transactions(conn, user_id)
        # prevent selling more than held
        if action == "SELL":
            held = pe.current_holdings(txs).get(ticker, 0.0)
            if quantity > held + 1e-9:
                return jsonify({"error": f"Cannot sell {quantity} {ticker}; held {held}"}), 400

        # cash guard: a BUY must not silently overdraw the ledger
        if action == "BUY":
            cfg = _get_config(conn, user_id)
            cash_now = pe.cash_balance(txs, float(cfg["starting_capital"]))
            needed = quantity * price + commission
            if needed > cash_now + 1e-9:
                return jsonify({
                    "error": f"Insufficient cash: this BUY needs {needed:,.2f} "
                             f"but only {cash_now:,.2f} is available. Raise starting capital or sell first."
                }), 400

        cur = conn.execute(
            """
            INSERT INTO portfolio_transactions (
                user_id, ticker, action, quantity, price, timestamp, commission, source, notes, currency, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                user_id, ticker, action, quantity, price, ts, commission,
                str(data.get("source") or "manual"),
                str(data.get("notes") or ""),
                "USD",
                utc_now_iso_with_offset(),
            ),
        )
        conn.commit()
        tx_id = cur.lastrowid
        row = conn.execute(
            "SELECT * FROM portfolio_transactions WHERE id = ?", (tx_id,)
        ).fetchone()
        return jsonify(_tx_to_dict(row)), 201
    finally:
        conn.close()


@portfolio_bp.route("/import", methods=["POST"])
@login_required_json
def import_csv():
    """Upload a brokerage CSV and append parsed trades to the ledger."""
    user_id: int = session["user_id"]
    if "file" not in request.files and "csv" not in request.form:
        return jsonify({"error": "Upload a CSV file under field 'file'"}), 400

    if "file" in request.files:
        f = request.files["file"]
        raw = f.read()
        try:
            text = raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            text = raw.decode("latin-1")
    else:
        text = request.form.get("csv") or ""

    txs, fmt, warnings = parse_brokerage_csv(text)
    if not txs:
        return jsonify({"error": "No valid transactions parsed", "format": fmt, "warnings": warnings}), 400

    # single-currency ledger: reject non-USD rows before they corrupt NAV
    non_usd = []
    for tx in txs:
        currency, basis = _infer_currency(tx["ticker"])
        if currency and currency != "USD":
            non_usd.append(tx)
    if non_usd:
        for tx in non_usd:
            txs.remove(tx)
        warnings.append(
            f"Skipped {len(non_usd)} non-USD transaction(s) ({', '.join(sorted({t['ticker'] for t in non_usd}))}) — "
            f"only USD-denominated instruments are supported."
        )
    if not txs:
        return jsonify({"error": "No USD transactions parsed", "format": fmt, "warnings": warnings}), 400

    conn = db_connection()
    try:
        cfg = _get_config(conn, user_id)
        # Project cash in trade-date order and warn when a BUY overdraws it —
        # broker CSVs often omit the deposit rows that funded the buys, so this
        # is surfaced as a warning rather than a hard failure.
        cash = pe.cash_balance(_get_transactions(conn, user_id), float(cfg["starting_capital"]))
        inserted = 0
        for tx in sorted(txs, key=lambda t: (t["timestamp"], t.get("source", ""))):
            notional = tx["quantity"] * tx["price"]
            if tx["action"] == "BUY":
                if notional + tx["commission"] > cash + 1e-9:
                    warnings.append(
                        f"{tx['timestamp']} BUY {tx['quantity']} {tx['ticker']} exceeds projected cash "
                        f"(deposits may be missing from this CSV) — imported anyway, cash will go negative."
                    )
                cash -= notional + tx["commission"]
            elif tx["action"] == "SELL":
                cash += notional - tx["commission"]
            conn.execute(
                """
                INSERT INTO portfolio_transactions (
                    user_id, ticker, action, quantity, price, timestamp, commission, source, notes, currency, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    user_id,
                    tx["ticker"],
                    tx["action"],
                    tx["quantity"],
                    tx["price"],
                    tx["timestamp"],
                    tx["commission"],
                    tx.get("source", f"import:{fmt.lower()}"),
                    "",
                    "USD",
                    utc_now_iso_with_offset(),
                ),
            )
            inserted += 1
        conn.commit()
    finally:
        conn.close()

    return jsonify({
        "ok": True,
        "format": fmt,
        "imported": inserted,
        "warnings": warnings,
    }), 201


@portfolio_bp.route("/export", methods=["GET"])
@login_required_json
def export_csv():
    user_id: int = session["user_id"]
    conn = db_connection()
    try:
        txs = _get_transactions(conn, user_id)
    finally:
        conn.close()

    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["Date", "Ticker", "Action", "Quantity", "Price", "Commission", "Source"])
    for tx in txs:
        writer.writerow([
            tx["timestamp"], tx["ticker"], tx["action"],
            tx["quantity"], tx["price"], tx["commission"], tx.get("source", ""),
        ])
    data = buf.getvalue()
    return Response(
        data,
        mimetype="text/csv",
        headers={"Content-Disposition": "attachment; filename=portfolio_transactions.csv"},
    )


@portfolio_bp.route("/compute", methods=["POST"])
@login_required_json
def compute():
    """Run full portfolio analytics asynchronously via the bounded FIFO queue."""
    user_id: int = session["user_id"]
    data = request.get_json(silent=True) or {}

    cap_ok, cap_reason, _ = _portfolio_queue.can_accept(user_id)
    if not cap_ok:
        if cap_reason == "user_job_active":
            return jsonify({
                "error": "A portfolio calculation is already running for your account. Please wait for it to finish.",
                "blocked": True,
                "fair_use_limit": True,
                "reason": "user_job_active",
            }), 429
        return jsonify({
            "error": "Portfolio compute queue is full right now. Please try again in a minute.",
            "blocked": True,
            "reason": "queue_full",
        }), 503

    burst_blocked = enforce_rate_limit(
        f"portfolio_compute:{user_id}",
        limit=5,
        window_seconds=60,
        block_duration=60,
        message="Too many portfolio compute requests. Please wait {wait} seconds.",
    )
    if burst_blocked:
        return burst_blocked

    cap_blocked = enforce_daily_cap("risk_refreshes", label="risk runs")
    if cap_blocked:
        return cap_blocked

    # persist config overrides if provided
    if data:
        conn = db_connection()
        try:
            cfg = _get_config(conn, user_id)
            changed = False
            for key in (
                "starting_capital", "preset", "confidence", "horizon",
                "shock_equity", "shock_rate", "execution_slippage", "live_slippage",
                "risk_mode", "manual_pv", "manual_vol", "commission_bps",
            ):
                if key in data and data[key] is not None:
                    cfg[key] = data[key]
                    changed = True
            if changed:
                conn.execute(
                    """
                    INSERT INTO portfolio_configs (
                        user_id, starting_capital, preset, confidence, horizon,
                        shock_equity, shock_rate, execution_slippage, live_slippage,
                        slippage_unit, commission_bps, risk_mode, manual_pv, manual_vol, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'bps', ?, ?, ?, ?, ?)
                    ON CONFLICT(user_id) DO UPDATE SET
                        starting_capital=excluded.starting_capital,
                        preset=excluded.preset,
                        confidence=excluded.confidence,
                        horizon=excluded.horizon,
                        shock_equity=excluded.shock_equity,
                        shock_rate=excluded.shock_rate,
                        execution_slippage=excluded.execution_slippage,
                        live_slippage=excluded.live_slippage,
                        slippage_unit='bps',
                        commission_bps=excluded.commission_bps,
                        risk_mode=excluded.risk_mode,
                        manual_pv=excluded.manual_pv,
                        manual_vol=excluded.manual_vol,
                        updated_at=excluded.updated_at
                    """,
                    (
                        user_id,
                        float(cfg["starting_capital"]),
                        str(cfg["preset"]),
                        float(cfg["confidence"]),
                        int(cfg["horizon"]),
                        float(cfg["shock_equity"]),
                        float(cfg["shock_rate"]),
                        float(cfg["execution_slippage"]),
                        float(cfg["live_slippage"]),
                        float(cfg.get("commission_bps", 0.0)),
                        str(cfg["risk_mode"]),
                        float(cfg["manual_pv"]),
                        float(cfg["manual_vol"]),
                        utc_now_iso_with_offset(),
                    ),
                )
                conn.commit()
        finally:
            conn.close()

    job_id = str(uuid.uuid4())
    _create_job(job_id, user_id)

    enqueued, err_reason, queue_meta = _portfolio_queue.submit(
        job_id,
        user_id,
        lambda: _compute_worker(job_id, user_id, data),
    )
    if not enqueued:
        _update_job(job_id, status="failed", progress=0, error="Queue limit reached.")
        if err_reason == "user_job_active":
            return jsonify({
                "error": "A portfolio calculation is already running for your account. Please wait for it to finish.",
                "blocked": True,
                "fair_use_limit": True,
            }), 429
        return jsonify({
            "error": "Portfolio compute queue is full right now. Please try again in a minute.",
            "blocked": True,
            "reason": "queue_full",
        }), 503

    return jsonify({
        "job_id": job_id,
        "status": "pending",
        "queue_position": queue_meta.get("queue_position", 0),
        "message": "Portfolio compute job queued",
    }), 202


@portfolio_bp.route("/job/<job_id>", methods=["GET"])
@login_required_json
def job_status(job_id: str):
    user_id: int = session["user_id"]
    _reap_stale_jobs()
    _purge_old_jobs()
    job = _get_job(job_id)
    if job is None:
        return jsonify({"error": "Job not found"}), 404
    if job.get("user_id") != user_id:
        return jsonify({"error": "Access denied"}), 403
    payload = {
        "job_id": job_id,
        "status": job["status"],
        "progress": job["progress"],
        "error": job["error"],
        "queue_position": _portfolio_queue.queue_position(job_id),
    }
    if job["status"] == "completed":
        payload["result"] = job["result"]
    return jsonify(payload), 200


@portfolio_bp.route("/last-compute", methods=["GET"])
@login_required_json
def last_compute():
    """Return the most recent completed compute result for the current user.

    Lets the frontend recover results after a refresh / on another device,
    instead of relying only on browser localStorage.
    """
    user_id: int = session["user_id"]
    conn = db_connection()
    try:
        row = conn.execute(
            """SELECT job_id, updated_at, result_json FROM portfolio_jobs
               WHERE user_id = ? AND kind = 'compute' AND status = 'completed'
               ORDER BY updated_at DESC LIMIT 1""",
            (user_id,),
        ).fetchone()
    finally:
        conn.close()
    if row is None:
        return jsonify({"result": None}), 200
    result = None
    if row["result_json"]:
        try:
            result = json.loads(row["result_json"])
        except Exception:
            result = None
    return jsonify({"result": result, "updated_at": row["updated_at"]}), 200


@portfolio_bp.route("/rebalance", methods=["POST"])
@login_required_json
def rebalance():
    """Generate and optionally execute rebalance orders toward target weights."""
    user_id: int = session["user_id"]
    burst_blocked = enforce_rate_limit(
        f"portfolio_rebalance:{user_id}",
        limit=10,
        window_seconds=60,
        block_duration=60,
        message="Too many rebalance requests. Please wait {wait} seconds.",
    )
    if burst_blocked:
        return burst_blocked
    cap_blocked = enforce_daily_cap("risk_refreshes", label="risk runs")
    if cap_blocked:
        return cap_blocked
    data = request.get_json(silent=True) or {}
    execute = bool(data.get("execute", True))
    preset = data.get("preset")
    target_weights = data.get("target_weights")
    slippage_bps = float(data.get("slippage_bps", 0.0))

    conn = db_connection()
    try:
        txs = _get_transactions(conn, user_id)
        cfg = _get_config(conn, user_id)
        if preset:
            cfg["preset"] = preset
            conn.execute(
                "UPDATE portfolio_configs SET preset = ?, updated_at = ? WHERE user_id = ?",
                (preset, utc_now_iso_with_offset(), user_id),
            )
            conn.commit()
    finally:
        conn.close()

    holdings = pe.current_holdings(txs)
    cash = pe.cash_balance(txs, cfg["starting_capital"])
    tickers = list(holdings.keys())
    if not tickers and not target_weights:
        return jsonify({"error": "No holdings to rebalance"}), 400

    from datetime import timedelta
    # Rebalancing requires covariance from historical returns; go back 2 years for stable calculations
    start = (date.today() - timedelta(days=365 * 2)).isoformat()
    panel = _fetch_price_panel(tickers, start=start) if tickers else pd.DataFrame()
    latest_px = _latest_prices(panel)
    for t in tickers:
        if t not in latest_px:
            for tx in reversed(txs):
                if str(tx["ticker"]).upper() == t:
                    latest_px[t] = float(tx["price"])
                    break

    if not target_weights:
        asset_rets = panel.pct_change().dropna(how="all") if not panel.empty else pd.DataFrame()
        target_weights = pe.optimize_weights(asset_rets, preset=str(cfg.get("preset", "MVO")))

    # ensure prices for target-only tickers
    for t in target_weights:
        if t not in latest_px:
            try:
                extra = _fetch_price_panel([t], start=start)
                latest_px.update(_latest_prices(extra))
            except Exception:
                logger.warning(
                    "rebalance: price fetch failed for %s — it will be valued at 0.0", t,
                    exc_info=True,
                )

    nav = cash + sum(holdings.get(t, 0.0) * latest_px.get(t, 0.0) for t in set(holdings) | set(target_weights))
    commission_bps = float(cfg.get("commission_bps", 0.0))
    orders, order_warnings = pe.rebalance_orders(
        holdings, latest_px, cash, target_weights,
        nav=nav,
        slippage_bps=slippage_bps or float(cfg.get("execution_slippage", 0.0)),
        commission_bps=commission_bps,
    )

    created = []
    if execute and orders:
        conn = db_connection()
        try:
            today = date.today().isoformat()
            for order in orders:
                cur = conn.execute(
                    """
                    INSERT INTO portfolio_transactions (
                        user_id, ticker, action, quantity, price, timestamp, commission, source, notes, currency, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        user_id,
                        order["ticker"],
                        order["action"],
                        order["quantity"],
                        order["price"],
                        today,
                        float(order.get("commission", 0.0)),
                        "rebalance",
                        order.get("reason", "rebalance"),
                        "USD",
                        utc_now_iso_with_offset(),
                    ),
                )
                created.append({**order, "id": cur.lastrowid})
            conn.commit()
        finally:
            conn.close()

    projected_cash = cash + sum(
        (o["notional"] - o.get("commission", 0.0)) if o["action"] == "SELL" else -(o["notional"] + o.get("commission", 0.0))
        for o in orders
    )

    return jsonify({
        "ok": True,
        "executed": execute,
        "target_weights": target_weights,
        "orders": created if execute else orders,
        "order_count": len(created if execute else orders),
        "warnings": order_warnings,
        "projected_cash": projected_cash,
    }), 200


@portfolio_bp.route("/slippage", methods=["POST"])
@login_required_json
def set_slippage():
    """Update live/execution slippage for drift diagnostics."""
    user_id: int = session["user_id"]
    data = request.get_json(silent=True) or {}
    conn = db_connection()
    try:
        cfg = _get_config(conn, user_id)
        if "live_slippage" in data:
            cfg["live_slippage"] = float(data["live_slippage"])
        if "execution_slippage" in data:
            cfg["execution_slippage"] = float(data["execution_slippage"])
        if "slippage" in data:
            # inject both for quick simulate
            cfg["live_slippage"] = float(data["slippage"])
        conn.execute(
            """
            UPDATE portfolio_configs
            SET live_slippage = ?, execution_slippage = ?, slippage_unit = 'bps', updated_at = ?
            WHERE user_id = ?
            """,
            (cfg["live_slippage"], cfg["execution_slippage"], utc_now_iso_with_offset(), user_id),
        )
        conn.commit()
        drift = pe.parameter_drift(
            live_slippage=cfg["live_slippage"],
            execution_slippage=cfg["execution_slippage"],
            live_weights={},
            model_weights={},
        )
        return jsonify({"config": cfg, "drift": drift}), 200
    finally:
        conn.close()


# Broker sync (read-only import from connected brokerages)
# Adapters/services live in services/brokers + services/broker_sync_service;
# these routes stay thin and reuse the shared job registry above.

import secrets as _secrets  # noqa: E402
from urllib.parse import quote as _url_quote  # noqa: E402

from flask import redirect as _redirect  # noqa: E402

from services import broker_sync_service as bss  # noqa: E402
from services.brokers import broker_catalog, get_adapter  # noqa: E402
from services.brokers.base import BrokerError  # noqa: E402

# key-paste brokers: the credential fields their connect form collects
_REQUIRED_KEY_FIELDS = {
    "t212": ["key"],
    "ibkr": ["token", "query_id"],
    "coinbase": ["api_key", "api_secret"],
    "traderepublic": ["code"],
    "binance": ["api_key", "api_secret"],
}


def _broker_sync_worker(job_id: str, user_id: int, connection_id: int) -> None:
    try:
        _update_job(job_id, status="running", progress=40)
        result = bss.run_sync_for_connection(user_id, connection_id)
        _update_job(job_id, status="completed", progress=100, result=result)
    except BrokerError as exc:
        logger.warning("Broker sync failed (conn %s): %s", connection_id, exc)
        _update_job(job_id, status="failed", progress=100, error=str(exc))
    except Exception as exc:
        logger.exception("Broker sync crashed (conn %s)", connection_id)
        _update_job(job_id, status="failed", progress=100, error=str(exc))


def _username(conn, user_id: int) -> str:
    try:
        prof = conn.execute(
            "SELECT username FROM user_profiles WHERE user_id = ?", (user_id,)
        ).fetchone()
        return prof["username"] if prof else ""
    except Exception:
        return ""


def _broker_redirect(status: str, message: str = "") -> Response:
    suffix = f":{_url_quote(message[:180])}" if message else ""
    return _redirect(f"/lab?broker_sync={status}{suffix}")


@portfolio_bp.route("/brokers", methods=["GET"])
@login_required_json
def brokers_list():
    """Broker catalog + the user's connections (credentials never leave)."""
    user_id: int = session["user_id"]
    conn = db_connection()
    try:
        return jsonify({
            "brokers": broker_catalog(),
            "connections": bss.get_connections(conn, user_id),
        }), 200
    finally:
        conn.close()


def _check_broker_sync_access():
    plan_data = get_user_plan()
    free_limits = PLAN_LIMITS["free"]
    limits = (plan_data["limits"] if plan_data else free_limits) or free_limits
    if not limits.get("broker_sync", False):
        return jsonify({
            "error": "Live brokerage sync is available on Pro and Elite plans.",
            "blocked": True,
            "key": "broker_sync",
            "plan": plan_data["plan"] if plan_data else "free",
        }), 403
    return None


@portfolio_bp.route("/brokers/<broker>/connect/start", methods=["POST"])
@login_required_json
def broker_connect_start(broker: str):
    """OAuth brokers or Trade Republic 2FA challenge initiation."""
    blocked = _check_broker_sync_access()
    if blocked:
        return blocked
    user_id: int = session["user_id"]
    try:
        adapter = get_adapter(broker)
        if broker == "traderepublic":
            data = request.get_json(silent=True) or {}
            phone = str(data.get("phone") or "").strip()
            pin = str(data.get("pin") or "").strip()
            if not phone or not pin:
                return jsonify({"error": "Phone number and 4-digit PIN are required"}), 400
            challenge = adapter.start_challenge(phone, pin)
            session["tr_flow"] = {
                "process_id": challenge["process_id"],
                "phone_masked": challenge["phone_masked"],
            }
            return jsonify({
                "ok": True,
                "process_id": challenge["process_id"],
                "phone_masked": challenge["phone_masked"],
                "step": "2fa",
            }), 200

        if adapter.method != "oauth":
            return jsonify({"error": f"{adapter.name} connects with pasted credentials"}), 400
        state = _secrets.token_urlsafe(24)
        flow: dict = {"broker": broker, "state": state, "user_id": user_id, "request": {}}
        if adapter.verifier_flow():
            flow["request"] = adapter.begin_verifier_flow()  # authorize_url + token pair
        session["broker_oauth"] = flow
        return jsonify({"authorize_url": flow["request"].get("authorize_url")
                                        or adapter.authorize_url(state)}), 200
    except BrokerError as exc:
        return jsonify({"error": str(exc)}), 400


@portfolio_bp.route("/brokers/<broker>/callback")
@login_required_json
def broker_oauth_callback(broker: str):
    """OAuth redirect target: exchange the code, store encrypted tokens."""
    flow = session.pop("broker_oauth", None)
    if not flow or flow.get("broker") != broker or flow.get("user_id") != session.get("user_id"):
        return _broker_redirect("error", "Stale login flow - try connecting again")
    if request.args.get("state") != flow["state"]:
        return _broker_redirect("error", "State mismatch - try connecting again")
    code = request.args.get("code", "")
    if not code:
        return _broker_redirect("error", "Authorization was cancelled")
    try:
        adapter = get_adapter(broker)
        if adapter.verifier_flow():
            return _broker_redirect("error", "This broker requires the verification-code flow")
        creds = adapter.exchange_code(code)
        return _finish_connect(session["user_id"], broker, adapter, creds, None)
    except BrokerError as exc:
        return _broker_redirect("error", str(exc))


def _finish_connect(user_id: int, broker: str, adapter, creds: dict,
                    backfill_days: int | None) -> tuple | Response:
    """Validate credentials, persist the connection, log it. Returns a JSON
    response (API flows) or a redirect (OAuth callback flow)."""
    meta = adapter.validate_credentials(creds)
    conn = db_connection()
    try:
        connection_id = bss.save_connection(
            conn, user_id, broker, creds, meta["label"],
            meta["external_account_id"], backfill_days,
        )
        log_activity(user_id, _username(conn, user_id), "portfolio_broker_connect",
                     f"Connected {adapter.name} (conn {connection_id})", conn=conn)
    finally:
        conn.close()
    return jsonify({"ok": True, "connection_id": connection_id}), 201


@portfolio_bp.route("/brokers/<broker>/connect/keys", methods=["POST"])
@login_required_json
def broker_connect_keys(broker: str):
    """Key-paste connect (T212, IBKR, Coinbase) or Trade Republic 2FA verification."""
    blocked = _check_broker_sync_access()
    if blocked:
        return blocked
    user_id: int = session["user_id"]
    data = request.get_json(silent=True) or {}
    try:
        adapter = get_adapter(broker)
        if broker == "traderepublic":
            code = str(data.get("code") or data.get("verifier") or "").strip()
            if not code:
                return jsonify({"error": "Missing verification code"}), 400
            tr_flow = session.pop("tr_flow", None) or {}
            process_id = str(data.get("process_id") or tr_flow.get("process_id") or "")
            phone_masked = tr_flow.get("phone_masked") or "Account"
            if not process_id:
                return jsonify({"error": "2FA session expired. Please re-enter your phone & PIN."}), 400
            creds = adapter.exchange_2fa(process_id, code, phone_masked=phone_masked)
        elif broker == "coinbase":
            api_key = str(data.get("api_key") or data.get("key") or "").strip()
            api_secret = str(data.get("api_secret") or data.get("secret") or "").strip()
            if not api_key or not api_secret:
                return jsonify({"error": "Missing: api_key, api_secret"}), 400
            creds = {"api_key": api_key, "api_secret": api_secret}
        elif broker == "binance":
            api_key = str(data.get("api_key") or data.get("key") or "").strip()
            api_secret = str(data.get("api_secret") or data.get("secret") or "").strip()
            symbols = str(data.get("symbols") or data.get("custom_symbols") or "").strip()
            if not api_key or not api_secret:
                return jsonify({"error": "Missing: api_key, api_secret"}), 400
            creds = {"api_key": api_key, "api_secret": api_secret}
            if symbols:
                creds["symbols"] = symbols
        elif broker in _REQUIRED_KEY_FIELDS:
            creds = {k: str(data.get(k) or "").strip() for k in _REQUIRED_KEY_FIELDS[broker]}
            missing = [k for k, v in creds.items() if not v]
            if missing:
                return jsonify({"error": f"Missing: {', '.join(missing)}"}), 400
        else:
            return jsonify({"error": f"{adapter.name} connects via secure sign-in"}), 400
        backfill = data.get("backfill_days")
        return _finish_connect(user_id, broker, adapter, creds,
                               int(backfill) if backfill else None)
    except BrokerError as exc:
        return jsonify({"error": str(exc)}), 400


@portfolio_bp.route("/brokers/connection/<int:connection_id>/sync", methods=["POST"])
@login_required_json
def broker_sync(connection_id: int):
    user_id: int = session["user_id"]
    conn = db_connection()
    try:
        bss.load_connection(conn, user_id, connection_id)  # existence/ownership check
    except BrokerError:
        return jsonify({"error": "Connection not found"}), 404
    finally:
        conn.close()
    job_id = str(uuid.uuid4())
    _create_job(job_id, user_id, kind="broker_sync")
    threading.Thread(
        target=_broker_sync_worker, args=(job_id, user_id, connection_id),
        daemon=True, name=f"broker-sync-{job_id[:8]}",
    ).start()
    return jsonify({"job_id": job_id, "status": "pending"}), 202


@portfolio_bp.route("/brokers/connection/<int:connection_id>/disconnect", methods=["POST"])
@login_required_json
def broker_disconnect(connection_id: int):
    user_id: int = session["user_id"]
    conn = db_connection()
    try:
        if not bss.disconnect(conn, user_id, connection_id):
            return jsonify({"error": "Connection not found"}), 404
        log_activity(user_id, _username(conn, user_id), "portfolio_broker_disconnect",
                     f"Disconnected broker connection {connection_id}", conn=conn)
    finally:
        conn.close()
    return jsonify({"ok": True}), 200


@portfolio_bp.route("/brokers/connection/<int:connection_id>/backfill", methods=["POST"])
@login_required_json
def broker_backfill(connection_id: int):
    """Widen the history window: set backfill_days and clear last_sync so the
    next sync re-pulls from the new start date (dedupe keeps it idempotent)."""
    user_id: int = session["user_id"]
    days = (request.get_json(silent=True) or {}).get("backfill_days")
    try:
        days = int(days)
    except (TypeError, ValueError):
        return jsonify({"error": "backfill_days must be a non-negative integer"}), 400
    if days < 0:
        return jsonify({"error": "backfill_days must be a non-negative integer"}), 400
    conn = db_connection()
    try:
        bss.load_connection(conn, user_id, connection_id)
        conn.execute(
            "UPDATE broker_connections SET backfill_days = ?, last_sync_at = '' WHERE id = ?",
            (days, connection_id),
        )
        conn.commit()
    except BrokerError:
        return jsonify({"error": "Connection not found"}), 404
    finally:
        conn.close()
    return jsonify({"ok": True}), 200
