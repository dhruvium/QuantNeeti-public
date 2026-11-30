"""Broker sync service: connections CRUD, credential vault, sync pipeline.

A sync pulls executed trades from one connection, normalizes them into the
USD-only ledger, and upserts idempotently on (user_id, source, external_id)
— re-running a sync (or overlapping windows) never duplicates rows.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
from base64 import urlsafe_b64encode
from datetime import datetime, timedelta, timezone

from cryptography.fernet import Fernet, InvalidToken

from core.utils import db_connection
from core.time_utils import utc_now_iso_with_offset
from services.brokers import AuthExpired, BrokerAdapter, BrokerError, get_adapter
from services.brokers.normalize import to_ledger_rows

logger = logging.getLogger(__name__)

_CONNECTION_COLUMNS = (
    "id, user_id, broker, status, account_label, external_account_id, backfill_days, "
    "last_sync_at, last_sync_result, created_at"
)
_OVERLAP_DAYS = 1  # re-fetch window guarding late-settling fills


# credential vault

def _fernet() -> Fernet:
    """BROKER_ENC_KEY (a Fernet key) in production; derived from SECRET_KEY in
    dev so the feature works out of the box without new config. Rotating
    SECRET_KEY invalidates stored credentials — set BROKER_ENC_KEY to pin it."""
    raw = os.environ.get("BROKER_ENC_KEY") or os.environ.get("SECRET_KEY")
    if not raw:
        raise BrokerError("Credential storage is not available on this server yet", "not_configured")
    key = urlsafe_b64encode(hashlib.sha256(raw.encode()).digest())
    return Fernet(key)


def encrypt_credentials(creds: dict) -> str:
    return _fernet().encrypt(json.dumps(creds).encode()).decode()


def decrypt_credentials(blob: str) -> dict:
    try:
        return json.loads(_fernet().decrypt(blob.encode()))
    except (InvalidToken, ValueError):
        raise AuthExpired("Stored credentials are unreadable - reconnect required")


# connection CRUD

def get_connections(conn, user_id: int) -> list[dict]:
    rows = conn.execute(
        f"SELECT {_CONNECTION_COLUMNS} FROM broker_connections WHERE user_id = ? ORDER BY id",
        (user_id,),
    ).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        if d.get("last_sync_result"):
            try:
                d["last_sync_result"] = json.loads(d["last_sync_result"])
            except ValueError:
                d["last_sync_result"] = None
        out.append(d)
    return out


def save_connection(conn, user_id: int, broker_id: str, creds: dict,
                    label: str, external_account_id: str, backfill_days: int | None) -> int:
    conn.execute(
        """INSERT INTO broker_connections
           (user_id, broker, status, account_label, external_account_id, backfill_days,
            credentials_enc, credentials_updated_at, last_sync_at, last_sync_result, created_at)
           VALUES (?, ?, 'linked', ?, ?, ?, ?, ?, '', NULL, ?)
           ON CONFLICT(user_id, broker, external_account_id) DO UPDATE SET
             status = 'linked', account_label = excluded.account_label,
             credentials_enc = excluded.credentials_enc,
             credentials_updated_at = excluded.credentials_updated_at,
             backfill_days = excluded.backfill_days""",
        (user_id, broker_id, label, external_account_id, backfill_days,
         encrypt_credentials(creds), utc_now_iso_with_offset(), utc_now_iso_with_offset()),
    )
    conn.commit()
    row = conn.execute(
        "SELECT id FROM broker_connections WHERE user_id = ? AND broker = ? AND external_account_id = ?",
        (user_id, broker_id, external_account_id),
    ).fetchone()
    return int(row["id"])


def load_connection(conn, user_id: int, connection_id: int) -> dict:
    row = conn.execute(
        "SELECT * FROM broker_connections WHERE id = ? AND user_id = ?",
        (connection_id, user_id),
    ).fetchone()
    if row is None:
        raise BrokerError("Connection not found", "not_found")
    return dict(row)


def set_status(conn, connection_id: int, status: str, result: dict | None = None) -> None:
    assignments, values = ["status = ?"], [status]
    if result is not None:
        assignments.append("last_sync_result = ?")
        values.append(json.dumps(result, default=str))
    values.append(connection_id)
    conn.execute(
        f"UPDATE broker_connections SET {', '.join(assignments)} WHERE id = ?", values
    )
    conn.commit()


def disconnect(conn, user_id: int, connection_id: int) -> bool:
    """Delete credentials + row; imported ledger rows stay (they're history)."""
    cur = conn.execute(
        "DELETE FROM broker_connections WHERE id = ? AND user_id = ?", (connection_id, user_id)
    )
    conn.commit()
    return cur.rowcount > 0


# sync pipeline

def _since_for(row: dict) -> str | None:
    """Incremental window: last sync minus overlap, else the backfill choice."""
    if row.get("last_sync_at"):
        dt = datetime.fromisoformat(row["last_sync_at"]) - timedelta(days=_OVERLAP_DAYS)
        return dt.date().isoformat()
    days = row.get("backfill_days") or 0
    if days > 0:
        return (datetime.now(timezone.utc) - timedelta(days=days)).date().isoformat()
    return None  # all available history


def run_sync_for_connection(user_id: int, connection_id: int,
                            adapter: BrokerAdapter | None = None) -> dict:
    """Load a connection, fetch + upsert its trades. Runs on a worker thread."""
    conn = db_connection()
    try:
        row = load_connection(conn, user_id, connection_id)
        adapter = adapter or get_adapter(row["broker"])
        creds = decrypt_credentials(row["credentials_enc"])
        try:
            creds = adapter.refresh(creds)  # no-op when tokens are long-lived
            source = f"sync:{row['broker']}"
            trades = adapter.fetch_trades(creds, _since_for(row))
            rows, skip = to_ledger_rows(trades, source)
            imported = _upsert_transactions(conn, user_id, rows)
        except AuthExpired as exc:
            set_status(conn, connection_id, "needs_reauth", {"error": str(exc)})
            raise
        result = {
            "broker": row["broker"],
            "imported": imported,
            "duplicates": max(len(rows) - imported, 0),
            "skipped_non_usd": skip["non_usd"],
            "non_usd_tickers": skip["non_usd_tickers"],
            "skipped_invalid": skip["invalid"],
            "synced_at": utc_now_iso_with_offset(),
        }
        conn.execute(
            "UPDATE broker_connections SET last_sync_at = ?, last_sync_result = ?, status = 'linked' WHERE id = ?",
            (utc_now_iso_with_offset(), json.dumps(result, default=str), connection_id),
        )
        conn.commit()
        return result
    finally:
        conn.close()


def _upsert_transactions(conn, user_id: int, rows: list[dict]) -> int:
    """INSERT OR IGNORE on the (user_id, source, external_id) unique index —
    partial (external_id != '') so manual/CSV rows never collide."""
    inserted = 0
    for r in rows:
        cur = conn.execute(
            """INSERT OR IGNORE INTO portfolio_transactions (
                   user_id, ticker, action, quantity, price, timestamp,
                   commission, source, notes, currency, created_at, external_id
               ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, '', 'USD', ?, ?)""",
            (user_id, r["ticker"], r["action"], r["quantity"], r["price"], r["timestamp"],
             r["commission"], r["source"], utc_now_iso_with_offset(), r["external_id"]),
        )
        inserted += cur.rowcount
    conn.commit()
    return inserted
