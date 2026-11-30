"""HTTP cache-control helpers for public HTML routes (`Cache-Control` + `Vary: Cookie`)."""
from __future__ import annotations

import functools
from collections.abc import Callable
from typing import Any

from flask import Response, current_app

#: How long a stale copy may keep being served while a revalidation runs in
#: the background. Removes the thundering herd on TTL expiry without extending
#: how long the cached copy is considered fresh.
_DEFAULT_SWR = 60


def _add_vary(response: Response, token: str) -> None:
    """Add one token to Vary, keeping the tokens already present."""
    existing = [t.strip() for t in response.headers.get("Vary", "").split(",") if t.strip()]
    if token.lower() not in {t.lower() for t in existing}:
        existing.append(token)
    response.headers["Vary"] = ", ".join(existing)


def public_cache(
    edge_max_age: int,
    *,
    browser_max_age: int = 0,
    stale_while_revalidate: int = _DEFAULT_SWR,
) -> Callable:
    """Set `Cache-Control` and `Vary: Cookie` on HTTP 200 responses."""
    def decorator(view: Callable) -> Callable:
        @functools.wraps(view)
        def wrapper(*args: Any, **kwargs: Any) -> Response:
            response = current_app.make_response(view(*args, **kwargs))
            if response.status_code == 200:
                response.headers["Cache-Control"] = (
                    f"public, max-age={browser_max_age}, s-maxage={edge_max_age}, "
                    f"stale-while-revalidate={stale_while_revalidate}"
                )
                _add_vary(response, "Cookie")
            return response

        return wrapper

    return decorator