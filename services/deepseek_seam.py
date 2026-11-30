"""Shared lazy DeepSeek client seam.

One implementation of the per-feature provider pattern (previously
duplicated in portfolio_ai_client and research_ai_client): a dedicated
``DEEPSEEK_<PREFIX>_API_KEY`` wins and falls back to the shared
``DEEPSEEK_BACKTEST_API_KEY``; one lazily-built client per prefix per process;
``key_source`` records which key served a call for spend attribution.

Kill switches differ per feature (``<FEATURE>_AI_ENABLED``) and stay in
the thin wrappers — this seam is provider-only.
"""

from __future__ import annotations

import logging
import os
import threading

logger = logging.getLogger(__name__)

_lock = threading.Lock()
_clients: dict[str, object] = {}
_client_keys: dict[str, str] = {}


def make_client(prefix: str):
    """Lazily-built shared ``DeepSeekClient`` for a feature prefix
    (``"PORTFOLIO"``, ``"RESEARCH"``).

    The client is rebuilt if the resolved key changes (e.g. the dedicated
    key is added to the environment after the shared fallback already built
    one) — otherwise telemetry could claim the dedicated key while spend
    still goes to the shared one.
    """
    key = prefix.lower()
    with _lock:
        client = _clients.get(key)
        api_key = resolve_api_key(prefix)
        cached = _client_keys.get(key)
        if client is None or api_key != cached:
            from core.nl_pipeline import DeepSeekClient

            model = (os.environ.get(f"DEEPSEEK_{prefix}_MODEL")
                     or os.environ.get("DEEPSEEK_MODEL") or "deepseek-chat")
            try:
                timeout = float(os.environ.get(f"DEEPSEEK_{prefix}_TIMEOUT", "120"))
            except ValueError:
                timeout = 120.0
            client = DeepSeekClient(api_key=api_key, model=model, timeout=timeout)
            _clients[key] = client
            _client_keys[key] = api_key
            logger.info("%s AI client ready (model=%s, timeout=%ss, key_source=%s)",
                        prefix.capitalize(), model, timeout, key_source(prefix))
        return client


def resolve_api_key(prefix: str) -> str:
    """Dedicated ``DEEPSEEK_{prefix}_API_KEY`` wins, else the shared
    ``DEEPSEEK_BACKTEST_API_KEY``, else empty."""
    dedicated = (os.environ.get(f"DEEPSEEK_{prefix}_API_KEY") or "").strip()
    if dedicated:
        return dedicated
    return (os.environ.get("DEEPSEEK_BACKTEST_API_KEY") or "").strip()


def key_source(prefix: str) -> str:
    """Which key serves calls for this prefix ("portfolio"/"research" | "shared")."""
    return prefix.lower() if (os.environ.get(f"DEEPSEEK_{prefix}_API_KEY") or "").strip() \
        else "shared"


def provider_key_present(prefix: str) -> bool:
    """True when a dedicated or shared provider key exists for this prefix."""
    return bool((os.environ.get(f"DEEPSEEK_{prefix}_API_KEY") or "").strip()
                or (os.environ.get("DEEPSEEK_BACKTEST_API_KEY") or "").strip())
