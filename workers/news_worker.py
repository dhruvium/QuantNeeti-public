"""Background News Pipeline Worker.

Pluggable market news worker using optional user-configured provider keys
(``NEWS_API_KEY`` / ``FINNHUB_API_KEY``), local 6-stage NLP classification,
fuzzy deduplication, and retention pruning.
"""
from __future__ import annotations

import collections
import json
import logging
import os
import re
import sqlite3
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from difflib import SequenceMatcher
from pathlib import Path
from urllib.parse import urlparse

import requests

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from dotenv import load_dotenv  # noqa: E402

load_dotenv(_ROOT / ".env")

from core.env import embedded_workers_enabled  # noqa: E402
from core.utils import db_connection  # noqa: E402

logger = logging.getLogger("NewsWorker")
logger.setLevel(logging.INFO)

news_logs = collections.deque(maxlen=1000)


class NewsLogHandler(logging.Handler):
    def emit(self, record):
        try:
            msg = self.format(record)
            news_logs.append({
                "timestamp": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "level": record.levelname,
                "message": msg,
            })
        except Exception:
            self.handleError(record)


_handler = NewsLogHandler()
_handler.setFormatter(logging.Formatter("%(message)s"))
logger.addHandler(_handler)

_console = logging.StreamHandler(sys.stdout)
_console.setFormatter(logging.Formatter("[%(levelname)s] NewsWorker: %(message)s"))
logger.addHandler(_console)


def _split_mode() -> bool:
    return not embedded_workers_enabled()


if _split_mode():
    try:
        from core.worker_state import SqliteLogHandler

        logger.addHandler(SqliteLogHandler("news"))
    except Exception:
        pass


is_refreshing = False
refresh_lock = threading.Lock()
next_update_timestamp = None


def _persist_news_state() -> None:
    """Mirror liveness flags to SQLite in split mode (no-op otherwise)."""
    if not _split_mode():
        return
    try:
        from core.worker_state import set_state

        set_state(
            "news",
            datetime.now(timezone.utc).replace(tzinfo=None).isoformat(timespec="seconds"),
            is_refreshing=get_is_refreshing(),
            next_update_timestamp=next_update_timestamp,
        )
    except Exception:
        pass


def get_news_logs():
    return list(news_logs)


def get_next_update_timestamp():
    return next_update_timestamp


def get_is_refreshing():
    with refresh_lock:
        return is_refreshing


def trigger_manual_refresh():
    global is_refreshing
    try:
        from config.pricing_config import NEWS_CONFIG
        enabled = NEWS_CONFIG.get("enabled", True)
    except Exception:
        enabled = True

    if not enabled:
        return False, "Cannot trigger news refresh while news pipeline is disabled."

    with refresh_lock:
        if is_refreshing:
            return False, "News refresh is already in progress"
        is_refreshing = True

    def _run():
        global is_refreshing
        logger.info("Starting manual news sweep...")
        try:
            run_pipeline()
            logger.info("Manual news sweep completed successfully.")
        except Exception as exc:
            logger.error("Manual news sweep failed: %s", exc)
        finally:
            with refresh_lock:
                is_refreshing = False

    threading.Thread(target=_run, name="ManualNewsPipelineWorker").start()
    return True, "News refresh started"


# DATABASE & RETENTION ENGINE

def init_news_table():
    """Create the ``news`` and ``news_hashes`` tables if they don't exist."""
    conn = db_connection()
    conn.isolation_level = None
    conn.execute("BEGIN IMMEDIATE")
    try:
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
        for col_name, col_type in [
            ("sentiment", "TEXT DEFAULT 'NEUTRAL'"),
            ("summary", "TEXT DEFAULT ''"),
            ("sentiment_confidence", "REAL DEFAULT 0.5"),
            ("affected_tickers", "TEXT DEFAULT '[]'"),
            ("status", "TEXT DEFAULT 'ACCEPTED'"),
            ("rejection_reason", "TEXT DEFAULT ''"),
        ]:
            try:
                conn.execute(f"ALTER TABLE news ADD COLUMN {col_name} {col_type}")
            except sqlite3.OperationalError:
                pass
        conn.execute("COMMIT")
    except Exception as exc:
        conn.execute("ROLLBACK")
        logger.error("Migration error: %s", exc)
        raise exc
    finally:
        conn.close()


def purge_old_records():
    """Delete articles older than NEWS_CONFIG retention_hours."""
    try:
        from config.pricing_config import NEWS_CONFIG
        retention_hours = max(1, int(NEWS_CONFIG.get("retention_hours", 2160)))
    except Exception:
        retention_hours = 2160
    conn = db_connection()
    conn.isolation_level = None
    conn.execute("BEGIN IMMEDIATE")
    try:
        cutoff = (datetime.now(timezone.utc) - timedelta(hours=retention_hours)).strftime("%Y-%m-%d %H:%M:%S")
        cursor = conn.execute("DELETE FROM news WHERE extracted_at < ?", (cutoff,))
        deleted = cursor.rowcount
        conn.execute("COMMIT")
    except Exception as exc:
        conn.execute("ROLLBACK")
        logger.error("Purge error: %s", exc)
        deleted = 0
    finally:
        conn.close()
    if deleted > 0:
        logger.info("Purged %d stale articles (>%d h old).", deleted, retention_hours)


def save_articles(articles):
    """Batch-insert articles; skips if title or link already exists."""
    from core.news_pipeline import compute_link_hash
    conn = db_connection()
    conn.isolation_level = None
    conn.execute("BEGIN IMMEDIATE")
    inserted = 0
    try:
        for a in articles:
            existing = conn.execute("SELECT id FROM news WHERE title = ?", (a["title"],)).fetchone()
            if existing:
                continue

            tickers_json = json.dumps(a.get("affected_tickers", []))
            cur = conn.execute(
                """INSERT OR IGNORE INTO news
                   (title, link, source, region, asset_class, extracted_at, sentiment, summary,
                    sentiment_confidence, affected_tickers, status, rejection_reason)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    a["title"], a["link"], a["source"],
                    a["region"], a["asset_class"], a["extracted_at"],
                    a.get("sentiment", "NEUTRAL"), a.get("summary", ""),
                    a.get("sentiment_confidence", 0.5),
                    tickers_json,
                    a.get("status", "ACCEPTED"),
                    a.get("rejection_reason", ""),
                ),
            )
            if cur.rowcount > 0:
                inserted += 1
                link_h = compute_link_hash(a["link"])
                conn.execute("INSERT OR IGNORE INTO news_hashes (link_hash) VALUES (?)", (link_h,))
        conn.execute("COMMIT")
    except Exception as exc:
        conn.execute("ROLLBACK")
        logger.error("Insert error: %s", exc)
    finally:
        conn.close()
    logger.info("Ingested %d new unique articles.", inserted)


# DEDUPLICATION & LOCAL CLASSIFICATION

_STOP_WORDS = frozenset({
    "a", "an", "the", "and", "or", "but", "if", "because", "as", "until", "while",
    "of", "at", "by", "for", "with", "about", "against", "between", "into", "through",
    "during", "before", "after", "above", "below", "to", "from", "up", "down", "in",
    "out", "on", "off", "over", "under", "again", "further", "then", "once", "here",
    "there", "when", "where", "why", "how", "all", "any", "both", "each", "few", "more",
    "most", "other", "some", "such", "no", "nor", "not", "only", "own", "same", "so",
    "than", "too", "very", "s", "t", "can", "will", "just", "don", "should", "now",
    "has", "have", "had", "is", "are", "was", "were", "been", "be", "being", "having",
    "do", "does", "did", "doing",
})


def _normalize_and_clean_title(title: str):
    t = title.lower().strip()
    t_clean = re.sub(r"[^\w\s]", " ", t)
    sig_words = {w for w in t_clean.split() if w not in _STOP_WORDS}
    return t, sig_words


def _is_duplicate(info1, info2, threshold: float = 0.60) -> bool:
    str1, words1 = info1
    str2, words2 = info2
    if str1 == str2:
        return True
    if len(str1) > 10 and len(str2) > 10 and (str1 in str2 or str2 in str1):
        return True
    segments1 = [s.strip() for s in re.split(r"[,;:]", str1) if len(s.strip().split()) >= 3]
    segments2 = [s.strip() for s in re.split(r"[,;:]", str2) if len(s.strip().split()) >= 3]
    for s1 in segments1:
        for s2 in segments2:
            if SequenceMatcher(None, s1, s2).ratio() >= 0.85:
                return True
    if not words1 or not words2:
        return False
    intersection = words1 & words2
    min_len = min(len(words1), len(words2))
    if min_len == 0:
        return False
    if len(intersection) / min_len >= threshold and (len(intersection) >= 3 or len(intersection) == min_len):
        return True
    return SequenceMatcher(None, str1, str2).ratio() >= 0.85


def _deduplicate_similar_titles(articles):
    if not articles:
        return []
    unique = []
    seen_infos = []
    for article in articles:
        info = _normalize_and_clean_title(article["title"])
        if not any(_is_duplicate(info, seen) for seen in seen_infos):
            unique.append(article)
            seen_infos.append(info)
    return unique


def _filter_new_articles(articles):
    if not articles:
        return []
    with db_connection() as conn:
        links = [a["link"] for a in articles]
        placeholders = ",".join("?" for _ in links)
        existing_links = {
            r["link"] for r in conn.execute(f"SELECT link FROM news WHERE link IN ({placeholders})", links).fetchall()
        }
        titles = [a["title"] for a in articles]
        placeholders_t = ",".join("?" for _ in titles)
        existing_titles = {
            r["title"] for r in conn.execute(f"SELECT title FROM news WHERE title IN ({placeholders_t})", titles).fetchall()
        }
        db_title_infos = [_normalize_and_clean_title(r["title"]) for r in conn.execute("SELECT title FROM news").fetchall()]

    new_articles = []
    for a in articles:
        if a["link"] in existing_links or a["title"] in existing_titles:
            continue
        info = _normalize_and_clean_title(a["title"])
        if any(_is_duplicate(info, db_info) for db_info in db_title_infos):
            continue
        new_articles.append(a)
    return new_articles


def classify_articles_ai(articles):
    """Process articles through the local 6-stage news pipeline."""
    from core.news_pipeline import process_headline
    processed = []
    for a in articles:
        res = process_headline(a.get("title") or "", a.get("link") or "")
        if res["status"] == "ACCEPTED":
            meta = res["metadata"]
            processed.append({
                **a,
                "title": res["headline"],
                "sentiment": meta["sentiment"].upper(),
                "sentiment_confidence": meta["sentiment_confidence"],
                "asset_class": meta["asset_class"].upper(),
                "affected_tickers": meta["affected_tickers"],
                "status": "ACCEPTED",
                "rejection_reason": "",
            })
    return processed


def _sanitize_error(exc) -> str:
    msg = str(exc)
    msg = re.sub(r"https?://finnhub\.io[^\s)]*", "[market-data-endpoint]", msg, flags=re.IGNORECASE)
    msg = re.sub(r"token=[a-zA-Z0-9_\-]+", "token=[REDACTED]", msg)
    msg = re.sub(r"apiKey=[a-zA-Z0-9_\-]+", "apiKey=[REDACTED]", msg, flags=re.IGNORECASE)
    msg = re.sub(r"Bearer\s+[a-zA-Z0-9_\-]+", "Bearer [REDACTED]", msg)
    return msg


# PLUGGABLE INGESTION ADAPTERS (BYOK — EMPTY BY DEFAULT)

def _ingest_finnhub(token: str):
    """Fetch market news when user supplies FINNHUB_API_KEY."""
    articles = []
    seen_keys = set()
    for category in ("general", "forex", "crypto", "merger"):
        url = f"https://finnhub.io/api/v1/news?category={category}&token={token}"
        try:
            res = requests.get(url, timeout=15)
            res.raise_for_status()
            data = res.json()
            if not isinstance(data, list):
                continue
            for item in data:
                article_id = item.get("id")
                article_url = (item.get("url") or "").strip()
                unique_key = f"id:{article_id}" if article_id is not None else f"url:{article_url}"
                if unique_key in seen_keys:
                    continue
                title = (item.get("headline") or "").strip()
                summary = (item.get("summary") or "").strip()
                if summary.lower() == title.lower():
                    summary = ""
                if not title or not article_url:
                    continue
                dt_s = item.get("datetime")
                dt_obj = datetime.fromtimestamp(dt_s, tz=timezone.utc) if dt_s else datetime.now(timezone.utc)
                asset = "CRYPTO" if category == "crypto" else ("FOREX" if category == "forex" else "EQUITIES")
                seen_keys.add(unique_key)
                articles.append({
                    "title": title,
                    "link": article_url,
                    "summary": summary,
                    "source": (item.get("source") or "Finnhub").strip(),
                    "region": "GLOBAL",
                    "asset_class": asset,
                    "extracted_at": dt_obj.strftime("%Y-%m-%d %H:%M:%S"),
                })
        except Exception as exc:
            logger.error("Finnhub category %s fetch error: %s", category, _sanitize_error(exc))
        time.sleep(1.0)
    return articles


def _ingest_news_api(api_key: str):
    """Placeholder hook for a custom NEWS_API_KEY provider (e.g. NewsAPI / Marketaux)."""
    if not api_key:
        return []
    # Users can plug in their preferred news provider endpoint here.
    endpoint = (os.environ.get("NEWS_API_ENDPOINT") or "").strip()
    if not endpoint:
        return []
    try:
        res = requests.get(endpoint, headers={"Authorization": f"Bearer {api_key}"}, timeout=15)
        res.raise_for_status()
        payload = res.json()
        items = payload.get("articles") if isinstance(payload, dict) else payload
        if not isinstance(items, list):
            return []
        out = []
        for item in items:
            if not isinstance(item, dict):
                continue
            title = str(item.get("title") or "").strip()
            link = str(item.get("url") or item.get("link") or "").strip()
            if not title or not link:
                continue
            out.append({
                "title": title,
                "link": link,
                "summary": str(item.get("description") or item.get("summary") or "").strip(),
                "source": str(item.get("source", {}).get("name") if isinstance(item.get("source"), dict) else item.get("source") or urlparse(link).netloc),
                "region": str(item.get("region") or "GLOBAL").upper(),
                "asset_class": str(item.get("asset_class") or "EQUITIES").upper(),
                "extracted_at": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"),
            })
        return out
    except Exception as exc:
        logger.error("Custom news endpoint fetch error: %s", _sanitize_error(exc))
        return []


def run_pipeline():
    """Execute one news sweep using user-configured provider keys (idle when unconfigured)."""
    purge_old_records()

    finnhub_key = (os.environ.get("FINNHUB_API_KEY") or "").strip()
    news_api_key = (os.environ.get("NEWS_API_KEY") or "").strip()

    if not finnhub_key and not news_api_key:
        logger.debug("No FINNHUB_API_KEY or NEWS_API_KEY configured — skipping news ingestion.")
        return

    all_raw_articles = []
    if news_api_key:
        all_raw_articles.extend(_ingest_news_api(news_api_key))
    if finnhub_key:
        all_raw_articles.extend(_ingest_finnhub(finnhub_key))

    deduplicated = _deduplicate_similar_titles(all_raw_articles)
    new_articles = _filter_new_articles(deduplicated)
    if not new_articles:
        return

    classified_articles = classify_articles_ai(new_articles)
    save_articles(classified_articles)


def start_news_pipeline():
    """Spawn a daemon thread that runs the pipeline on NEWS_CONFIG.sweep_interval_seconds."""

    def _loop():
        global next_update_timestamp, is_refreshing
        init_news_table()
        try:
            from core.news_pipeline import warm_models
            warm_models()
        except Exception as exc:
            logger.warning("Could not pre-warm ML models: %s", exc)
        while True:
            try:
                from config.pricing_config import NEWS_CONFIG
                interval = max(30, int(NEWS_CONFIG.get("sweep_interval_seconds", 60)))
                enabled = NEWS_CONFIG.get("enabled", True)
            except Exception:
                interval = 60
                enabled = True

            if not enabled:
                next_update_timestamp = None
                time.sleep(interval)
                continue

            with refresh_lock:
                if is_refreshing:
                    time.sleep(interval)
                    continue
                is_refreshing = True
            _persist_news_state()
            try:
                run_pipeline()
            except Exception as exc:
                logger.error("Pipeline sweep failed: %s", exc)
            finally:
                with refresh_lock:
                    is_refreshing = False
            _persist_news_state()
            next_update_timestamp = time.time() + interval
            time.sleep(interval)

    threading.Thread(target=_loop, daemon=True, name="NewsPipelineWorker").start()
    logger.info("News pipeline daemon started.")


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
    init_news_table()
    run_pipeline()
