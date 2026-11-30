"""Pins the naive-UTC TEXT-column timestamp contract (core/time_utils.py).

The blog visibility filters compare ``published_at <= ?`` as strings, so an
offset-bearing timestamp silently hides a row. These tests exist because that
exact shape drifted in once already (a tz-aware ``published_at`` in the sitemap
test excluded the post it had just published).
"""
from __future__ import annotations

import datetime as dt

from core.time_utils import to_naive_utc_iso, utc_now_naive_iso


def test_utc_now_naive_iso_shape():
    value = utc_now_naive_iso()
    assert len(value) == 19, value
    assert value[4] == "-" and value[10] == "T" and value[13] == ":"
    # Parses as a NAIVE datetime — no offset, no 'Z'.
    assert dt.datetime.fromisoformat(value).tzinfo is None
    assert "+" not in value


def test_utc_now_naive_iso_is_utc_not_local():
    delta = abs(
        dt.datetime.fromisoformat(utc_now_naive_iso())
        - dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)
    )
    assert delta < dt.timedelta(seconds=5)


def test_offsets_are_converted_to_utc_and_dropped():
    # +02:00 local == 08:00 UTC
    assert to_naive_utc_iso("2026-07-01T10:00:00+02:00") == "2026-07-01T08:00:00"
    assert to_naive_utc_iso("2026-07-01T08:00:00+00:00") == "2026-07-01T08:00:00"
    # Negative offset: -05:00 local == 13:00 UTC
    assert to_naive_utc_iso("2026-07-01T08:00:00-05:00") == "2026-07-01T13:00:00"


def test_trailing_z_is_normalised():
    assert to_naive_utc_iso("2026-07-01T08:00:00Z") == "2026-07-01T08:00:00"
    # 'Z' on an HTML5 minute-precision value
    assert to_naive_utc_iso("2026-07-01T08:00Z") == "2026-07-01T08:00:00"


def test_html5_datetime_local_gets_seconds():
    assert to_naive_utc_iso("2026-07-01T08:00") == "2026-07-01T08:00:00"


def test_seconds_precision_truncates_microseconds():
    assert to_naive_utc_iso("2026-07-01T08:00:00.987654") == "2026-07-01T08:00:00"


def test_naive_input_passes_through_unchanged():
    assert to_naive_utc_iso("2026-07-01T08:00:00") == "2026-07-01T08:00:00"


def test_unparseable_and_dateless_input_never_raises():
    # No time component -> truncated verbatim (treated as "long past" by <=).
    assert to_naive_utc_iso("2026-07-01") == "2026-07-01"
    assert to_naive_utc_iso("not-a-date") == "not-a-date"
    assert to_naive_utc_iso("") == ""


def test_normalised_value_sorts_before_a_later_naive_cutoff():
    """The property the blog filters actually depend on."""
    published = to_naive_utc_iso("2026-07-01T10:00:00+02:00")  # -> 08:00:00 UTC
    assert published <= "2026-07-01T09:00:00"
    # A raw offset value would NOT have satisfied this — the regression.
    assert not ("2026-07-01T10:00:00+02:00" <= "2026-07-01T09:00:00")