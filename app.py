from __future__ import annotations

import logging
import os

from dotenv import load_dotenv

load_dotenv()

from core.env import embedded_workers_enabled  # noqa: E402
from quantlab import create_app  # noqa: E402
from quantlab.logging_setup import configure_logging  # noqa: E402
from quantlab.observability import init_error_tracking  # noqa: E402

configure_logging("web")
init_error_tracking("web")

app = create_app()

_log = logging.getLogger(__name__)
_EMBEDDED_WORKERS = embedded_workers_enabled()

_EMBEDDED_WORKER_STARTERS = (
    ("news pipeline", "workers.news_worker", "start_news_pipeline"),
    ("macro refresher", "workers.macro_worker", "start_macro_worker"),
)


def _start_embedded_workers() -> None:
    """Start background sweeps in this process, isolating failures."""
    import importlib

    started: list[str] = []
    for label, module_name, attr in _EMBEDDED_WORKER_STARTERS:
        try:
            starter = getattr(importlib.import_module(module_name), attr)
            starter()
            started.append(label)
        except Exception as exc:
            _log.error("%s failed to start: %s", label.capitalize(), exc)
    if started:
        _log.info("Embedded background workers started: %s", ", ".join(started))


if _EMBEDDED_WORKERS and (not app.debug or os.environ.get("WERKZEUG_RUN_MAIN") == "true"):
    _start_embedded_workers()


if __name__ == "__main__":
    app.run(debug=True)
