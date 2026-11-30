"""Core database schema — CREATE TABLE IF NOT EXISTS for the local workbench.

Single-user local mode: seeds a default local workspace user (id=1) on init.
"""
from __future__ import annotations

import datetime as dt

from core.utils import db_connection


def init_db() -> None:
    with db_connection() as conn:
        # Local workspace user (single-user local mode)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                email TEXT NOT NULL UNIQUE,
                password_hash TEXT NOT NULL,
                role TEXT NOT NULL DEFAULT 'user',
                status TEXT NOT NULL DEFAULT 'active',
                created_at TEXT NOT NULL
            )
        """)

        # User profile (1:1 with users)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS user_profiles (
                user_id INTEGER PRIMARY KEY,
                full_name TEXT NOT NULL DEFAULT '',
                username TEXT NOT NULL UNIQUE DEFAULT '',
                phone TEXT NOT NULL DEFAULT '',
                address TEXT NOT NULL DEFAULT '',
                theme TEXT NOT NULL DEFAULT 'dark',
                language TEXT NOT NULL DEFAULT 'en',
                FOREIGN KEY(user_id) REFERENCES users(id) ON DELETE CASCADE
            )
        """)

        # Workspace plan state (local unlimited)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS subscriptions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL UNIQUE,
                plan TEXT NOT NULL DEFAULT 'unlimited',
                plan_expiry TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'active',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                FOREIGN KEY(user_id) REFERENCES users(id) ON DELETE CASCADE
            )
        """)

        # Usage counters (retained for schema compatibility)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS usage_limits (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                limit_type TEXT NOT NULL,
                used_count INTEGER NOT NULL DEFAULT 0,
                reset_date TEXT NOT NULL DEFAULT '',
                UNIQUE(user_id, limit_type),
                FOREIGN KEY(user_id) REFERENCES users(id) ON DELETE CASCADE
            )
        """)

        # Activity audit
        conn.execute("""
            CREATE TABLE IF NOT EXISTS activity_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                username TEXT NOT NULL DEFAULT '',
                activity_type TEXT NOT NULL,
                details TEXT NOT NULL DEFAULT '',
                ip_address TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                FOREIGN KEY(user_id) REFERENCES users(id) ON DELETE CASCADE
            )
        """)
        conn.execute("CREATE INDEX IF NOT EXISTS idx_activity_logs_created ON activity_logs (created_at DESC)")

        # App settings (per-user per-section)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS user_settings (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                section TEXT NOT NULL,
                settings_json TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                UNIQUE(user_id, section),
                FOREIGN KEY(user_id) REFERENCES users(id) ON DELETE CASCADE
            )
        """)

        # News articles (populated by background worker when configured)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS news (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                title TEXT,
                link TEXT UNIQUE,
                source TEXT,
                region TEXT,
                asset_class TEXT,
                extracted_at DATETIME,
                sentiment TEXT DEFAULT 'NEUTRAL',
                summary TEXT DEFAULT '',
                sentiment_confidence REAL DEFAULT 0.5,
                affected_tickers TEXT DEFAULT '[]',
                status TEXT DEFAULT 'ACCEPTED',
                rejection_reason TEXT DEFAULT ''
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS news_hashes (
                link_hash TEXT PRIMARY KEY,
                created_at DATETIME DEFAULT CURRENT_TIMESTAMP
            )
        """)

        # Rate limits table
        conn.execute("""
            CREATE TABLE IF NOT EXISTS rate_limits (
                key TEXT PRIMARY KEY,
                attempts INTEGER DEFAULT 1,
                last_attempt INTEGER,
                blocked_until INTEGER DEFAULT 0
            )
        """)

        # Seed default local workspace user (id=1) idempotently
        now_iso = dt.datetime.now(dt.timezone.utc).replace(tzinfo=None).isoformat(timespec="seconds")
        conn.execute(
            "INSERT OR IGNORE INTO users (id, email, password_hash, role, status, created_at) "
            "VALUES (1, 'local@localhost', '!', 'user', 'active', ?)",
            (now_iso,),
        )
        conn.execute(
            "INSERT OR IGNORE INTO user_profiles (user_id, full_name, username, theme, language) "
            "VALUES (1, 'Local Workspace', 'local', 'dark', 'en')"
        )
        conn.execute(
            "INSERT OR IGNORE INTO subscriptions (user_id, plan, plan_expiry, status, created_at, updated_at) "
            "VALUES (1, 'unlimited', '', 'active', ?, ?)",
            (now_iso, now_iso),
        )
        conn.commit()
