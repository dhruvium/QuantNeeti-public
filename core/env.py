"""Environment-mode parsing, in one place."""
from __future__ import annotations

import os

_DEVELOPMENT = "development"
_PRODUCTION = "production"
_FALSY = ("0", "false", "no")


def flask_env() -> str:
    """Normalised ``FLASK_ENV``: 'development', 'production', or '' when unset."""
    return (os.environ.get("FLASK_ENV") or "").strip().lower()


def is_development() -> bool:
    """``FLASK_ENV=development``."""
    return flask_env() == _DEVELOPMENT


def is_production() -> bool:
    """``FLASK_ENV=production``."""
    return flask_env() == _PRODUCTION


def embedded_workers_enabled() -> bool:
    """Whether *this* process starts the background sweep threads."""
    return os.environ.get("WEB_EMBEDDED_WORKERS", "1").strip().lower() not in _FALSY
