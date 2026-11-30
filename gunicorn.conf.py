# Gunicorn configuration for QuantNeeti (loaded via `gunicorn -c gunicorn.conf.py`).
#
# Sizing notes:
# - The app runs background workers as in-process threads and executes
#   backtests inside request threads ("Celery is overkill" by design), so
#   long requests are expected: timeout is raised accordingly.
# - SQLite WAL tolerates concurrent readers; keep worker count modest on
#   small VMs (2 GB RAM class) — each worker loads pandas/sklearn (~250 MB).
import multiprocessing
import os

bind = os.environ.get("GUNICORN_BIND", "0.0.0.0:8000")

# Per-worker RSS budget. Each worker imports pandas/scipy/sklearn (~250 MB),
# and memory is NOT shared between workers.
_WORKER_RSS_MB = 250
# Fraction of total RAM the worker pool may claim, leaving headroom for the
# OS, the in-process background workers, and per-request peak allocations.
_RAM_BUDGET_FRACTION = 0.5


def _total_ram_mb() -> int | None:
    """Physical RAM in MiB, or None when the platform cannot report it."""
    try:
        return os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES") // (1024 * 1024)
    except (AttributeError, ValueError, OSError):
        return None


def _default_workers() -> int:
    """Smaller of the CPU- and RAM-affordable worker counts, as a safe default.

    The previous default was ``min(2, cpu*2+1)``, which evaluated to exactly 2
    on every machine — the CPU term was dead. Combined with embedded background
    workers (see app.py) and nginx serving no static files, that pinned the whole
    site to 8 concurrent requests. Size to the smaller of the CPU and RAM
    budgets instead, and let GUNICORN_WORKERS override for a known host.
    """
    by_cpu = multiprocessing.cpu_count() * 2 + 1
    ram_mb = _total_ram_mb()
    if not ram_mb:
        return 2  # unknown platform: keep the old conservative default
    by_ram = max(1, int(ram_mb * _RAM_BUDGET_FRACTION) // _WORKER_RSS_MB)
    return max(1, min(by_cpu, by_ram))


def _env_int(name: str, default: int) -> int:
    """Env var as int, with a blank value (a bare ``NAME=`` in .env) as unset.

    Blank has to mean "unset" rather than "0": ``int("")`` raises ValueError,
    which would abort the boot of an otherwise correctly configured host.
    Garbage still raises — a typo should stop the boot, not be swallowed.
    """
    raw = (os.environ.get(name) or "").strip()
    return int(raw) if raw else default


workers = _env_int("GUNICORN_WORKERS", _default_workers())
threads = _env_int("GUNICORN_THREADS", 4)


def _embedded_workers_enabled() -> bool:
    """Whether app.py will start the background sweeps in this process.

    The canonical definition is ``core.env.embedded_workers_enabled()``, but this
    module cannot import it: gunicorn loads this file from its own working
    directory before the project is guaranteed importable, and the arbiter must
    not boot the application. So the expression is repeated here — and
    ``tests/test_gunicorn_config.py`` asserts the two agree on every accepted
    spelling, which is what keeps the copy honest.
    """
    return os.environ.get("WEB_EMBEDDED_WORKERS", "1").strip().lower() not in (
        "0", "false", "no",
    )


def on_starting(server) -> None:
    """Warn about the duplicate-sweep topology, which is only knowable here.

    Every sweep is a process-local daemon thread started by app.py, so N
    gunicorn workers means N copies of each one running against the same
    database: duplicate news ingestion, macro refreshes, blog scheduling and
    subscription reconciliation. This is the one place the worker count and
    the WEB_EMBEDDED_WORKERS flag are both visible.
    """
    if workers > 1 and _embedded_workers_enabled():
        server.log.warning(
            "WEB_EMBEDDED_WORKERS is on with %d gunicorn workers: every "
            "background sweep will run %d times against the same database. "
            "Set WEB_EMBEDDED_WORKERS=0 and run `python -m workers.cli all` "
            "(compose.yml's `split` profile) when serving with more than one "
            "worker.",
            workers, workers,
        )

# Long-running backtest/pricing requests AND the NL strategy pipeline
# (understand + compile model calls; a reasoning model on a detailed prompt
# can take 2+ minutes, with one transport retry). Any reverse proxy in front
# (nginx, Cloudflare, ALB) must allow at least this long — see deploy/README.
timeout = 300
graceful_timeout = 30
keepalive = 5

# Logs to container/journald stdout/stderr
accesslog = "-"
errorlog = "-"
loglevel = os.environ.get("GUNICORN_LOGLEVEL", "info")
access_log_format = '%({x-forwarded-for}i)s %(l)s %(u)s %(t)s "%(r)s" %(s)s %(b)s %(M)sms'

# Recycle workers to bound slow leaks without killing in-flight requests
max_requests = 1000
max_requests_jitter = 100

# Kill workers that ignore graceful shutdown
kill_timeout = 15
