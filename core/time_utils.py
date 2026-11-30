"""Canonical UTC timestamp helpers (naive ISO for DB text columns, +00:00 ISO for JSON APIs)."""
from __future__ import annotations

import datetime as _dt

# Naive UTC, seconds precision — the TEXT-column shape. ISO-8601 ordering
# matches lexicographic ordering at this precision, which is what the
# ``published_at <= ?`` comparisons rely on.
_ISO_TIMESPEC = "seconds"

# Longest value we will persist when the input cannot be parsed. Matches the
# historical lenient behaviour of the blog scheduled-at cleaner.
_MAX_FALLBACK_LEN = 30


def utc_now_naive() -> _dt.datetime:
    """Current UTC time as a naive ``datetime`` (for callers doing arithmetic).

    Use this rather than ``datetime.now(timezone.utc).replace(tzinfo=None)`` so
    the tz-naive convention is stated once. Format the result with
    :func:`to_naive_iso` when it is bound for a TEXT column.
    """
    return _dt.datetime.now(_dt.timezone.utc).replace(tzinfo=None)


def to_naive_iso(value: _dt.datetime) -> str:
    """Format a naive UTC ``datetime`` as the TEXT-column shape.

    An aware ``datetime`` is converted to UTC first, so a caller that forgot to
    strip the tzinfo cannot persist an offset-bearing value by accident.
    """
    if value.tzinfo is not None:
        value = value.astimezone(_dt.timezone.utc).replace(tzinfo=None)
    return value.isoformat(timespec=_ISO_TIMESPEC)


def utc_now_naive_iso() -> str:
    """Current UTC time as naive ``YYYY-MM-DDTHH:MM:SS`` (TEXT-column format)."""
    return to_naive_iso(utc_now_naive())


def to_naive_iso_micros(value: _dt.datetime) -> str:
    """Format a naive UTC ``datetime`` at microsecond precision (version tokens)."""
    return value.isoformat(timespec="microseconds")


def utc_now_naive_iso_micros() -> str:
    """Current UTC time as naive ``YYYY-MM-DDTHH:MM:SS.ffffff``.

    For columns used as an optimistic-concurrency token, where two saves inside
    the same second must produce different values — see ``core/chart_layout.py``.
    """
    return to_naive_iso_micros(utc_now_naive())


def utc_now_iso_with_offset() -> str:
    """Current UTC time as ``YYYY-MM-DDTHH:MM:SS+00:00`` — the JSON shape.

    Use this for any timestamp that becomes part of an API response. See the
    module docstring: the offset is what makes ``new Date(...)`` in the browser
    an absolute instant rather than a local-time guess, and several of these
    values are used for client-side age and staleness maths.
    """
    return _dt.datetime.now(_dt.timezone.utc).isoformat(timespec=_ISO_TIMESPEC)


def to_naive_utc_iso(value: str) -> str:
    """Normalise an ISO-8601 string to the naive-UTC TEXT-column format.

    Handles a trailing ``Z`` and numeric offsets (``+02:00``): offset-bearing
    input is converted to UTC and the offset dropped, so the result compares
    correctly against :func:`utc_now_naive_iso` output as a string. Also fills
    in the seconds field for HTML5 ``datetime-local`` input
    (``YYYY-MM-DDTHH:MM``).

    Values that do not contain a time component, or that fail to parse, are
    returned truncated to ``_MAX_FALLBACK_LEN`` rather than raising — callers
    store whatever an admin typed and rely on the ``<=`` comparison to treat a
    malformed value as "in the past".
    """
    raw = str(value).strip()
    if "T" not in raw:
        return raw[:_MAX_FALLBACK_LEN]

    candidate = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
    if len(candidate) == 16:  # YYYY-MM-DDTHH:MM
        candidate += ":00"
    try:
        parsed = _dt.datetime.fromisoformat(candidate)
    except ValueError:
        return raw[:_MAX_FALLBACK_LEN]

    if parsed.tzinfo is not None:
        parsed = parsed.astimezone(_dt.timezone.utc).replace(tzinfo=None)
    return parsed.isoformat(timespec=_ISO_TIMESPEC)