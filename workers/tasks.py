"""
Background Task Worker for Backtest Execution.

Uses Python threading (daemon threads) for asynchronous backtest execution,
suitable for SQLite-backed applications where Celery would be overkill.
Maintains an in-memory job registry for status polling.
"""

import hashlib
import json
import logging
import os
import threading
import time
import uuid
from typing import Any

import pandas as pd

from core.compute_queue import BoundedComputeQueue
from core.utils import db_connection
from core.backtester import Backtester
from data.pipeline import fetch_ohlcv


logger = logging.getLogger(__name__)


def _env_int(name: str, default: int) -> int:
    raw = (os.environ.get(name) or "").strip()
    try:
        return max(1, int(raw)) if raw else default
    except ValueError:
        return default


class QueueFullError(RuntimeError):
    """Raised when the global bounded compute queue is at capacity."""


class UserJobActiveError(RuntimeError):
    """Raised when a user already has an active queued or running job."""


# global job registry & bounded FIFO queue (1 vCPU / 6 GB protection)
# Maps job_id (UUID str) -> {status, progress, result, error, run_id}

_jobs: dict[str, dict] = {}
_jobs_lock = threading.Lock()
_backtest_queue = BoundedComputeQueue(
    "backtest",
    max_workers=_env_int("BACKTEST_MAX_CONCURRENT", 1),
    max_queue_size=_env_int("BACKTEST_MAX_QUEUE_SIZE", 25),
)


def check_backtest_capacity(user_id: int) -> tuple[bool, str | None, dict]:
    """Check per-user active job uniqueness and FIFO queue capacity."""
    return _backtest_queue.can_accept(user_id or 0)


def get_queue_position(job_id: str) -> int:
    """Return 1-based FIFO queue position for a queued backtest, or 0."""
    return _backtest_queue.queue_position(job_id)


def submit_backtest_task(
    run_id: int,
    strategy_config: dict,
    tickers: list[str],
    start_date: str,
    end_date: str,
    timeframe: str,
    user_id: int | None = None,
) -> str:
    """Submit a backtest to the bounded FIFO compute queue.

    Creates a tracking entry in the global jobs dict, persists ``job_id`` on
    ``backtest_runs``, and enqueues execution on ``_backtest_queue`` so a 1 vCPU
    host never spawns unbounded simultaneous Python backtester threads.
    """
    uid = user_id or 0
    ok, reason, _ = _backtest_queue.can_accept(uid)
    if not ok:
        if reason == "user_job_active":
            raise UserJobActiveError("You already have a backtest in progress.")
        raise QueueFullError("Backtest compute queue is full. Please try again shortly.")

    job_id: str = str(uuid.uuid4())

    with _jobs_lock:
        _jobs[job_id] = {
            "status":   "pending",
            "progress": 0,
            "result":   None,
            "error":    None,
            "run_id":   run_id,
            "user_id":  user_id,
        }

    # Persist the job_id on the backtest_runs row so status can be recovered
    # from the DB when the poll lands on a different gunicorn worker or after
    # a process restart (see get_job_status fallback below).
    try:
        conn = db_connection()
        try:
            conn.execute(
                "UPDATE backtest_runs SET job_id = ?, heartbeat = ? WHERE id = ?",
                (job_id, time.time(), run_id),
            )
            conn.commit()
        finally:
            conn.close()
    except Exception as exc:
        logger.error("Job %s: failed to persist job_id for run %d: %s", job_id, run_id, exc)

    enqueued, err_reason, queue_meta = _backtest_queue.submit(
        job_id,
        uid,
        lambda: _run_backtest(job_id, run_id, strategy_config, tickers, start_date, end_date, timeframe),
    )
    if not enqueued:
        with _jobs_lock:
            _jobs.pop(job_id, None)
        if err_reason == "user_job_active":
            raise UserJobActiveError("You already have a backtest in progress.")
        raise QueueFullError("Backtest compute queue is full. Please try again shortly.")

    logger.info(
        "Backtest job %s queued for run %d (queue_position=%s)",
        job_id, run_id, queue_meta.get("queue_position"),
    )
    return job_id


def get_job_status(job_id: str) -> dict | None:
    """Get the current status of a backtest job.

    Args:
        job_id: UUID string returned by submit_backtest_task.

    Returns:
        A dict with {status, progress, error} or None if the job_id is unknown.
        Does not expose internal user_id.
    """
    reap_stale_backtests()

    with _jobs_lock:
        job = _jobs.get(job_id)

    if job is None:
        # Fall back to the durable backtest_runs row: either the poll landed on
        # a different gunicorn worker (each has its own _jobs) or the process
        # that owned the job restarted.
        try:
            conn = db_connection()
            try:
                row = conn.execute(
                    "SELECT id, user_id, status, progress, error_message FROM backtest_runs WHERE job_id = ?",
                    (job_id,),
                ).fetchone()
            finally:
                conn.close()
        except Exception as exc:
            logger.error("Job %s: DB fallback lookup failed: %s", job_id, exc)
            row = None
        if row is None:
            return None
        return {
            "job_id":         job_id,
            "status":         row["status"],
            "progress":       row["progress"] or 0,
            "error":          row["error_message"],
            "run_id":         row["id"],
            "user_id":        row["user_id"],
            "queue_position": _backtest_queue.queue_position(job_id),
        }

    return {
        "job_id":         job_id,
        "status":         job["status"],
        "progress":       job["progress"],
        "error":          job["error"],
        "run_id":         job.get("run_id"),
        "user_id":        job.get("user_id"),  # stripped by API before response
        "queue_position": _backtest_queue.queue_position(job_id),
    }


# internal worker function

def _update_job(job_id: str, **kwargs: Any) -> None:
    """Thread-safe update of a job's fields in the global registry.

    Args:
        job_id: The job to update.
        **kwargs: Arbitrary key-value pairs to merge into the job dict.
    """
    with _jobs_lock:
        if job_id in _jobs:
            _jobs[job_id].update(kwargs)


def _run_backtest(
    job_id: str,
    run_id: int,
    strategy_config: dict,
    tickers: list[str],
    start_date: str,
    end_date: str,
    timeframe: str,
) -> None:
    """Execute a backtest job in a background thread and persist results or failure."""
    start_time_ms = int(time.time() * 1000)

    try:
        # mark running
        _update_job(job_id, status="running", progress=5)
        _update_db_status(run_id, "running")
        _update_db_progress(run_id, 5)

        # fetch market data
        _update_job(job_id, progress=10)
        _update_db_progress(run_id, 10)
        logger.info("Job %s: fetching OHLCV data for %s", job_id, tickers)

        requested = list(dict.fromkeys(
            t.strip().upper() for t in (tickers or [])
            if isinstance(t, str) and t.strip()
        )) or ["AAPL"]

        frames: list[pd.DataFrame] = []
        failed_tickers: list[str] = []
        for ticker_symbol in requested:
            try:
                ohlcv = fetch_ohlcv(
                    ticker=ticker_symbol,
                    start=start_date,
                    end=end_date,
                    interval=timeframe,
                )
            except Exception as exc:
                logger.warning("Job %s: no data for %s: %s", job_id, ticker_symbol, exc)
                failed_tickers.append(ticker_symbol)
                continue
            if ohlcv is None or len(ohlcv) < 2:
                failed_tickers.append(ticker_symbol)
                continue
            frame = ohlcv.copy()
            frame["ticker"] = ticker_symbol
            # fetch_ohlcv carries dates ONLY as the DatetimeIndex; concat
            # below discards indexes (ignore_index=True), which used to leave
            # the Backtester dateless — it then silently substituted bar
            # indices as dates (breaking the monthly heatmap, trade dates,
            # CAGR and benchmark alignment). Materialize dates as a column.
            if "date" not in frame.columns:
                frame = frame.reset_index()
                if "date" not in frame.columns:
                    frame = frame.rename(columns={frame.columns[0]: "date"})
            frames.append(frame)

        if not frames:
            raise RuntimeError(
                f"No market data available for any of: {', '.join(requested)}"
            )
        if failed_tickers:
            logger.warning(
                "Job %s: skipped tickers without data: %s", job_id, ", ".join(failed_tickers)
            )
        ohlcv_data = pd.concat(frames, ignore_index=True)

        _update_job(job_id, progress=30)
        _update_db_progress(run_id, 30)

        # run backtester
        logger.info("Job %s: running backtester", job_id)

        strategy_params = {
            "rulesets": strategy_config.get("rulesets", []),
            "entry_rules": strategy_config.get("entry_rules", {}),
            "exit_rules": strategy_config.get("exit_rules", {}),
            "settings": {
                **(strategy_config.get("settings") or {}),
                "initial_capital": strategy_config.get("initial_capital", 100_000.0),
                "commission_bps": strategy_config.get("commission_bps", 10.0),
                "slippage_bps": strategy_config.get("slippage_bps", 5.0),
            }
        }

        # Benchmark data for benchmark-relative metrics (alpha/beta/tracking
        # error). Fetch failures degrade gracefully — the engine omits the
        # metrics and records a warning.
        benchmark_symbol = (strategy_params["settings"].get("benchmark") or "").strip()
        benchmark_data = None
        if benchmark_symbol:
            try:
                benchmark_data = fetch_ohlcv(
                    ticker=benchmark_symbol,
                    start=start_date,
                    end=end_date,
                    interval=timeframe,
                )
            except Exception as exc:
                logger.warning(
                    "Job %s: benchmark %s unavailable: %s", job_id, benchmark_symbol, exc
                )

        backtester = Backtester(
            strategy_config=strategy_params,
            data=ohlcv_data,
            benchmark_data=benchmark_data,
        )
        if failed_tickers:
            backtester.warnings.append(
                "Skipped tickers with no data: " + ", ".join(failed_tickers)
            )

        # Throttle DB progress writes (every 10 pts) to avoid churning SQLite,
        # but keep the liveness heartbeat fresh even during long quiet stretches
        # so a healthy slow run is never reaped.
        last_db_progress = {"value": 0}
        last_beat = {"ts": time.time()}

        def progress_cb(p):
            _update_job(job_id, progress=p)
            now_t = time.time()
            if p - last_db_progress["value"] >= 10 or p >= 100:
                last_db_progress["value"] = p
                last_beat["ts"] = now_t
                _update_db_progress(run_id, p)
            elif now_t - last_beat["ts"] > 60:
                last_beat["ts"] = now_t
                _touch_heartbeat(run_id)

        results = backtester.run(
            progress_callback=progress_cb,
            executor=strategy_config.get("executor", "event_driven"),
        )

        # bias framework: lint, trial ledger, scorecard
        from core.bias_engine import (
            count_strategy_trials,
            lint_strategy_config,
            robustness_scorecard,
        )

        lint_warnings = lint_strategy_config(
            {"rulesets": strategy_params["rulesets"]},
            strategy_params["settings"],
            bars=len(frames[0]) if frames else None,
            tickers=len(requested),
        )
        results.warnings[:0] = lint_warnings

        try:
            conn = db_connection()
            try:
                run_row = conn.execute(
                    "SELECT strategy_id FROM backtest_runs WHERE id = ?", (run_id,)
                ).fetchone()
                trials = count_strategy_trials(run_row["strategy_id"], conn) if run_row else 1
            finally:
                conn.close()
        except Exception as exc:
            logger.warning("Job %s: trial ledger unavailable: %s", job_id, exc)
            trials = 1

        benchmark_closes = Backtester._benchmark_close_map(benchmark_data)
        results.metrics["robustness"] = robustness_scorecard(
            results, trials=trials, settings=strategy_params["settings"],
            benchmark_closes=benchmark_closes,
            price_closes=frames[0]["close"].to_numpy(dtype=float) if frames else None,
        )
        # Regulatory fingerprint: identifies the exact configuration that
        # produced these results (stamped on exports).
        results.metrics["config_fingerprint"] = hashlib.sha256(
            json.dumps({"rulesets": strategy_params["rulesets"],
                        "settings": strategy_params["settings"]},
                       sort_keys=True, default=str).encode()
        ).hexdigest()[:16]

        # extract result components
        metrics: dict = results.metrics
        equity_curve: list = results.equity_curve
        trade_log: list = [t.__dict__ if hasattr(t, "__dict__") else t for t in results.trade_log]
        warnings: list = results.warnings
        execution_time_ms: int = int(time.time() * 1000) - start_time_ms

        import zlib
        def compress_json(obj) -> bytes:
            if obj is None:
                return None
            return zlib.compress(json.dumps(obj).encode('utf-8'), level=9)

        # persist to database
        conn = db_connection()
        try:
            conn.execute(
                """UPDATE backtest_runs
                   SET status = 'completed',
                       metrics = ?,
                       equity_curve = ?,
                       trade_log = ?,
                       warnings = ?,
                       execution_time_ms = ?
                   WHERE id = ?""",
                (
                    compress_json(metrics),
                    compress_json(equity_curve),
                    compress_json(trade_log),
                    compress_json(warnings),
                    execution_time_ms,
                    run_id,
                ),
            )
            conn.commit()
        finally:
            conn.close()

        _update_db_progress(run_id, 100)
        _update_job(job_id, status="completed", progress=100, result={
            "run_id":           run_id,
            "metrics":          metrics,
            "execution_time_ms": execution_time_ms,
        })
        logger.info("Job %s: completed in %d ms", job_id, execution_time_ms)

    except Exception as exc:
        execution_time_ms = int(time.time() * 1000) - start_time_ms
        error_message = str(exc)
        logger.exception("Job %s failed: %s", job_id, error_message)

        # mark failed in database
        try:
            conn = db_connection()
            try:
                conn.execute(
                    """UPDATE backtest_runs
                       SET status = 'failed',
                           error_message = ?,
                           execution_time_ms = ?
                       WHERE id = ?""",
                    (error_message, execution_time_ms, run_id),
                )
                conn.commit()
            finally:
                conn.close()
        except Exception as db_exc:
            logger.error("Job %s: failed to update DB after error: %s", job_id, db_exc)

        _update_db_progress(run_id, 0)
        _update_job(job_id, status="failed", progress=0, error=error_message)

        # Secure Server-Side Credit Refund
        # Only refund if credits were actually charged (not subscription quota)
        try:
            credit_charged = strategy_config.get("_credit_charged", 0)
            refund_user_id = strategy_config.get("_user_id")
            refund_run_id = strategy_config.get("_run_id", run_id)

            if refund_user_id and credit_charged > 0:
                from core.utils import refund_credits
                refund_result = refund_credits(
                    user_id=refund_user_id,
                    amount=credit_charged,
                    feature_name="backtest_run",
                    description=f"Automated refund: backtest run #{refund_run_id} failed ({error_message[:100]})",
                    run_id=refund_run_id,
                )
                logger.info(
                    "Job %s: Refund result for user %s, run %s: %s",
                    job_id, refund_user_id, refund_run_id, refund_result,
                )
        except Exception as refund_err:
            logger.error("Job %s: credit refund failed: %s", job_id, refund_err)


def _update_db_status(run_id: int, status: str) -> None:
    """Update the status column of a backtest_runs row.

    Args:
        run_id: Primary key of the backtest_runs record.
        status: New status string (e.g. 'running', 'completed', 'failed').
    """
    conn = db_connection()
    try:
        conn.execute(
            "UPDATE backtest_runs SET status = ? WHERE id = ?",
            (status, run_id),
        )
        conn.commit()
    finally:
        conn.close()


def _update_db_progress(run_id: int, progress: int) -> None:
    """Persist job progress on the backtest_runs row so status polls can be
    answered from the DB when the in-memory registry isn't visible (different
    gunicorn worker or process restart). Also refreshes the liveness
    heartbeat consumed by _reap_stale_backtests()."""
    conn = db_connection()
    try:
        conn.execute(
            "UPDATE backtest_runs SET progress = ?, heartbeat = ? WHERE id = ?",
            (progress, time.time(), run_id),
        )
        conn.commit()
    finally:
        conn.close()


def _touch_heartbeat(run_id: int) -> None:
    """Liveness-only refresh for long quiet stretches between progress steps."""
    conn = db_connection()
    try:
        conn.execute(
            "UPDATE backtest_runs SET heartbeat = ? WHERE id = ?",
            (time.time(), run_id),
        )
        conn.commit()
    finally:
        conn.close()


# orphan reaping (B1)
# Daemon threads die with their gunicorn worker on recycle/redeploy/crash;
# without a reaper their rows freeze at 'running' forever. Mirrors the proven
# portfolio_jobs pattern (api/portfolio.py): stale-heartbeat rows are marked
# 'orphaned' and their credit fallback is refunded idempotently.

_BACKTEST_STALE_SECONDS = 30 * 60   # no heartbeat this old => owner is gone
_reap_last_ts: float = 0.0


def reap_stale_backtests() -> None:
    """Mark pending/running backtests with a stale heartbeat as 'orphaned'
    and refund any charged credits. Throttled to at most one sweep per 30s."""
    global _reap_last_ts
    now = time.time()
    if now - _reap_last_ts < 30:
        return
    _last = now
    _reap_last_ts = _last
    stale_before = now - _BACKTEST_STALE_SECONDS

    conn = db_connection()
    try:
        victims = conn.execute(
            """SELECT id, user_id, credit_charged FROM backtest_runs
               WHERE status IN ('pending', 'running')
                 AND COALESCE(heartbeat, 0) < ?""",
            (stale_before,),
        ).fetchall()
        if victims:
            conn.execute(
                """UPDATE backtest_runs
                   SET status = 'orphaned',
                       error_message = 'Backtest was interrupted (server restarted). Please re-run.'
                 WHERE status IN ('pending', 'running')
                   AND COALESCE(heartbeat, 0) < ?""",
                (stale_before,),
            )
            conn.commit()
    finally:
        conn.close()

    # Refund outside the write lock; refund_credits verifies a matching
    # deduction transaction exists, so this is idempotent per run.
    if victims:
        from core.utils import refund_credits

        for row in victims:
            charged = row["credit_charged"] or 0
            if row["user_id"] and charged > 0:
                try:
                    refund_credits(
                        user_id=row["user_id"],
                        amount=charged,
                        feature_name="backtest_run",
                        description=(
                            "Automated refund: backtest run #"
                            f"{row['id']} was interrupted (server restart)"
                        ),
                        run_id=row["id"],
                    )
                    logger.info(
                        "Reaped run %d (user %s) as orphaned; refunded %d credits",
                        row["id"], row["user_id"], charged,
                    )
                except Exception as exc:
                    logger.error("Reaper refund failed for run %d: %s", row["id"], exc)
