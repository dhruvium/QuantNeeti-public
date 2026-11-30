"""Scheduled macro-data refresher.

Runs the Macro terminal's public upstream fetches (economic calendar,
sovereign yields / CB rates / CDS / ratings) on a fixed cadence so
the in-process TTL caches stay warm.
"""
from __future__ import annotations

import logging
import os
import threading
import time

logger = logging.getLogger(__name__)

DEFAULT_INTERVAL_SECONDS = 3600  # 1 hour
MIN_INTERVAL_SECONDS = 300       # minimum polling interval (5 min)


def _interval() -> int:
    raw = os.environ.get("MACRO_REFRESH_INTERVAL", str(DEFAULT_INTERVAL_SECONDS))
    try:
        return max(MIN_INTERVAL_SECONDS, int(raw))
    except (TypeError, ValueError):
        return DEFAULT_INTERVAL_SECONDS


def _enabled() -> bool:
    return os.environ.get("MACRO_REFRESH_ENABLED", "1").strip().lower() not in (
        "0", "false", "no",
    )


def harvest_release_actuals() -> int:
    """Persist this week's release actuals for the surprise tracker.

    Free calendar sources publish no archive (ForexFactory monthly files
    404; Finnhub history is premium), so history accrues one week at a
    time — a series earns its z-score once ``surprise_min_history``
    observations exist. Nothing is fabricated to shortcut that.
    """
    import core.macro_helpers as macro
    from data import macro_market_data as mmd

    stored = 0
    for name in macro.FOREXFACTORY_FILES:
        raw = macro.fetch_ff_calendar_file(name)
        if raw is None:
            continue  # nextweek not published yet — thisweek carries the actuals
        stored += mmd.capture_releases(macro.ff_release_rows(raw))
    return stored


def run_macro_sweep() -> dict:
    """Run one cache refresh pass and return `{dataset: "ok" | "failed"}`."""
    import core.macro_helpers as macro
    from config.macro_catalog import MACRO_GROUPS

    summary: dict[str, str] = {}

    # Fresh datasets — force-refresh every sweep (bypasses the TTL; a failure
    # keeps serving the last-good payload via stale-while-revalidate).
    for group in MACRO_GROUPS:
        try:
            macro.build_series_group(group["id"], refresh=True)
            summary["group:" + group["id"]] = "ok"
        except Exception as exc:
            summary["group:" + group["id"]] = "failed"
            logger.warning("macro sweep: group %s failed: %s", group["id"], exc)

    try:
        macro.build_calendar(14, refresh=True)  # 14 = the window the UI uses
        summary["calendar"] = "ok"
    except Exception as exc:
        summary["calendar"] = "failed"
        logger.warning("macro sweep: calendar failed: %s", exc)

    try:
        harvest_release_actuals()
        summary["releases"] = "ok"
    except Exception as exc:
        summary["releases"] = "failed"
        logger.warning("macro sweep: release harvest failed: %s", exc)

    # Natural-cadence datasets: refresh=False only hits upstream once their
    # TTL has expired — hourly sweeps keep their 12h/24h/7d cadence intact.
    for name, builder in (
        ("yields", macro.build_sovereign_yields),
        ("cb_rates", macro.build_central_bank_rates),
        ("cds", macro.build_cds_risk),
        ("ratings", macro.build_ratings),
    ):
        try:
            builder()
            summary[name] = "ok"
        except Exception as exc:
            summary[name] = "failed"
            logger.warning("macro sweep: %s failed: %s", name, exc)

    return summary


def start_macro_worker() -> None:
    """Spawn the daemon refresher thread (sweep-first, then every interval)."""

    def _loop():
        while True:
            interval = _interval()
            if not _enabled():
                logger.info(
                    "Macro refresher disabled via MACRO_REFRESH_ENABLED — idling %d s.", interval)
                time.sleep(interval)
                continue
            started = time.time()
            try:
                summary = run_macro_sweep()
                failed = [k for k, v in summary.items() if v == "failed"]
                logger.info(
                    "Macro sweep complete in %.1fs: %d datasets ok, %d failed%s. Sleeping %d s.",
                    time.time() - started, len(summary) - len(failed), len(failed),
                    (" (" + ", ".join(failed) + ")") if failed else "", interval,
                )
            except Exception as exc:
                logger.error("Macro sweep crashed: %s", exc)
            time.sleep(interval)

    t = threading.Thread(target=_loop, daemon=True, name="MacroRefreshWorker")
    t.start()
    logger.info("Macro data refresher daemon started (every %d s).", _interval())
