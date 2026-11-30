"""Canonical site identity for local/public deployment."""

from __future__ import annotations

import os

DEFAULT_SITE_URL = "http://localhost:5000"


def canonical_base_url() -> str:
    """The configured origin (defaults to http://localhost:5000)."""
    url = (os.environ.get("SITE_URL") or "").strip().rstrip("/")
    return url or DEFAULT_SITE_URL
