"""Shared rate-limit guard helper and uniform HTTP 429 JSON response builder."""
from __future__ import annotations

from flask import Response, jsonify

import core.utils as _utils

#: Default wording, identical to what the frontend already falls back to when a
#: 402/429 body carries no ``message`` (``static/js/app.js``), so both shapes
#: read alike to the user.
DEFAULT_MESSAGE = "Rate limit exceeded"


def blocked_response(wait: int, message: str = DEFAULT_MESSAGE) -> tuple[Response, int]:
    """The single 429 body: ``{"error": <prose>, "retry_after": <seconds>}``.

    ``message`` may contain ``{wait}``, which is replaced with the number of
    seconds the caller must wait; a message without it is used verbatim. The
    substitution is opt-in so a message containing a literal brace cannot blow
    up here.
    """
    text = message.format(wait=wait) if "{wait}" in message else message
    return jsonify({"error": text, "retry_after": wait}), 429


def enforce_rate_limit(
    key: str,
    *,
    limit: int,
    window_seconds: int = 600,
    block_duration: int = 900,
    message: str = DEFAULT_MESSAGE,
) -> tuple[Response, int] | None:
    """Check one rate limit; return the 429 response when the caller is blocked.

    Returns ``None`` when the call may proceed, so a caller reads::

        blocked = enforce_rate_limit(f"topup:{user_id}", limit=10, window_seconds=3600)
        if blocked:
            return blocked

    The defaults are ``core.utils.check_rate_limit``'s own — this wrapper adds no
    policy of its own, so a caller that states only some arguments gets exactly
    the behaviour it would have had calling the util directly.
    """
    allowed, wait = _utils.check_rate_limit(
        key, limit=limit, window_seconds=window_seconds, block_duration=block_duration
    )
    if allowed:
        return None
    return blocked_response(wait, message)