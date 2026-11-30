"""Dedicated background-worker process.

Run the news + macro sweeps outside the web process:

    python -m workers.cli all      # news + macro
    python -m workers.cli news     # news pipeline only
    python -m workers.cli macro    # hourly macro-data refresher only
"""
from __future__ import annotations

import argparse
import os
import signal
import sys
import threading
from pathlib import Path

_ROOT = str(Path(__file__).resolve().parent.parent)
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)
os.chdir(_ROOT)

from dotenv import load_dotenv  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description="Quant Research Workbench background workers")
    parser.add_argument(
        "target",
        choices=["all", "news", "macro"],
        help="which worker set to run",
    )
    args = parser.parse_args()

    load_dotenv()
    from quantlab.logging_setup import configure_logging
    from quantlab.observability import init_error_tracking

    configure_logging("worker")
    init_error_tracking("worker")

    started = []
    if args.target in ("all", "news"):
        from workers.news_worker import start_news_pipeline

        start_news_pipeline()
        started.append("news")
    if args.target in ("all", "macro"):
        from workers.macro_worker import start_macro_worker

        start_macro_worker()
        started.append("macro")

    logging = __import__("logging").getLogger("workers.cli")
    logging.info("Workers running: %s — blocking until SIGTERM/SIGINT", ", ".join(started))

    stop = threading.Event()
    for name in ("SIGTERM", "SIGINT"):
        sig = getattr(signal, name, None)
        if sig is not None:
            try:
                signal.signal(sig, lambda *_: stop.set())
            except (ValueError, OSError):
                pass
    stop.wait()
    logging.info("Shutdown requested — exiting")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
