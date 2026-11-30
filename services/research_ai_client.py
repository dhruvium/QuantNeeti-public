"""Research AI client seam — thin feature wrapper over ``deepseek_seam``.

Provider plumbing (dedicated key fallback, lazy client, spend attribution)
lives in the shared seam; this module only carries the Research kill
switch (which gates the LLM report layer ONLY — the deterministic
scorecard keeps working) and the feature's public surface.
"""

from __future__ import annotations

import os

from services import deepseek_seam


def enabled() -> bool:
    """Kill switch: RESEARCH_AI_ENABLED=0 idles the report layer only."""
    return (os.environ.get("RESEARCH_AI_ENABLED", "1").strip().lower()
            not in ("0", "false", "no"))


def is_configured() -> bool:
    return enabled() and deepseek_seam.provider_key_present("RESEARCH")


def get_client():
    return deepseek_seam.make_client("RESEARCH")


def key_source() -> str:
    return deepseek_seam.key_source("RESEARCH")
