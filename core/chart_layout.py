"""Compressed chart layout persistence in `user_settings` with conflict checks via `updated_at`."""

from __future__ import annotations

import base64
import datetime as dt
import json
import zlib

from core.utils import db_connection
from core.time_utils import to_naive_iso_micros, utc_now_naive_iso_micros

SECTION = "chart_layout"

# ── Caps: keep the row tiny and the endpoint abuse-proof ──
MAX_RAW_CHARS = 500_000          # raw layout JSON before compression
MAX_CHARTS = 25                  # named chart templates per user
MAX_STUDY_TEMPLATES = 50         # study templates per user
MAX_DRAWING_TOOLS = 20           # distinct drawing tools
MAX_DRAWINGS_PER_TOOL = 25       # drawing templates per tool
MAX_CONTENT_CHARS = 400_000      # individual chart/study/drawing content

_V = 1


class LayoutTooLargeError(ValueError):
    """Raised when a layout document exceeds the storage caps."""


class LayoutConflictError(ValueError):
    """Raised when the stored layout changed since the client last saw it."""


def empty_layout() -> dict:
    return {"charts": [], "studyTemplates": [], "drawingTemplates": {}}


def _check_content_length(content: str) -> None:
    # NEVER truncate: a sliced content string is invalid JSON that the chart
    # library silently fails to restore. Reject instead.
    if len(content) > MAX_CONTENT_CHARS:
        raise ValueError(
            f"Layout content too large ({len(content)} chars > {MAX_CONTENT_CHARS})."
        )


def _coerce_layout(doc: dict) -> dict:
    """Validate + normalize a client-supplied layout document.

    Unknown keys survive untouched (forward-compatible with newer library
    versions). Per-item content that exceeds ``MAX_CONTENT_CHARS`` is REJECTED
    (truncation would corrupt the stored chart state); counts above the caps
    are trimmed to the caps (the documented storage policy — the client
    adapter trims to the same caps before sending, so trimming is expected).
    """
    if not isinstance(doc, dict):
        raise ValueError("Layout must be a JSON object.")

    out = dict(doc)

    charts = doc.get("charts")
    if not isinstance(charts, list):
        raise ValueError("Layout 'charts' must be an array.")
    out["charts"] = []
    for c in charts[:MAX_CHARTS]:
        if not isinstance(c, dict) or not isinstance(c.get("content"), str):
            continue
        _check_content_length(c["content"])
        out["charts"].append(c)

    studies = doc.get("studyTemplates")
    if not isinstance(studies, list):
        raise ValueError("Layout 'studyTemplates' must be an array.")
    out["studyTemplates"] = []
    for s in studies[:MAX_STUDY_TEMPLATES]:
        if not isinstance(s, dict) or not isinstance(s.get("content"), str):
            continue
        _check_content_length(s["content"])
        out["studyTemplates"].append(s)

    drawings = doc.get("drawingTemplates")
    if drawings is None:
        out["drawingTemplates"] = {}
    else:
        if not isinstance(drawings, dict) or isinstance(drawings, list):
            raise ValueError("Layout 'drawingTemplates' must be an object.")
        trimmed = {}
        for tool, templates in list(drawings.items())[:MAX_DRAWING_TOOLS]:
            if not isinstance(templates, list):
                continue
            kept = []
            for t in templates[:MAX_DRAWINGS_PER_TOOL]:
                if not isinstance(t, dict) or not isinstance(t.get("content"), str):
                    continue
                _check_content_length(t["content"])
                kept.append(t)
            trimmed[tool] = kept
        out["drawingTemplates"] = trimmed

    return out


def pack_layout(doc: dict, raw: str | None = None) -> str:
    """Serialize + compress a layout document into the stored string.

    ``raw`` may be the already-serialized JSON (avoids a second dumps).
    """
    if raw is None:
        raw = json.dumps(doc, separators=(",", ":"), ensure_ascii=True)
    if len(raw) > MAX_RAW_CHARS:
        raise LayoutTooLargeError(
            f"Layout too large ({len(raw)} chars > {MAX_RAW_CHARS})."
        )
    compressed = zlib.compress(raw.encode("utf-8"), level=6)
    return json.dumps(
        {"v": _V, "z": base64.b64encode(compressed).decode("ascii"), "n": len(raw)},
        separators=(",", ":"),
    )


def unpack_layout(stored: str) -> dict:
    """Decode + decompress a stored string back into the layout document.

    Returns an empty layout on any corruption — a broken row must never
    crash the chart page. Decompression is BOUNDED so a tampered row cannot
    act as a zip bomb (future writers may store rows this module didn't cap).
    """
    try:
        wrapper = json.loads(stored)
        if wrapper.get("v") != _V or not isinstance(wrapper.get("z"), str):
            return empty_layout()
        blob = base64.b64decode(wrapper["z"])
        if len(blob) > MAX_RAW_CHARS * 2:  # compressed data can't legitimately exceed raw
            return empty_layout()
        decomp = zlib.decompressobj()
        raw = decomp.decompress(blob, MAX_RAW_CHARS + 1)
        if not decomp.eof or len(raw) > MAX_RAW_CHARS:
            return empty_layout()  # exceeds the cap → treat as corrupt
        expected_n = wrapper.get("n")
        if isinstance(expected_n, int) and abs(len(raw) - expected_n) > 1024:
            return empty_layout()
        doc = json.loads(raw)
        if not isinstance(doc, dict):
            return empty_layout()
        return doc
    except Exception:
        return empty_layout()


def get_layout(user_id: int) -> tuple[dict, str]:
    """Return (layout doc, updated_at iso) for a user. Empty layout if none."""
    with db_connection() as conn:
        row = conn.execute(
            "SELECT settings_json, updated_at FROM user_settings "
            "WHERE user_id = ? AND section = ?",
            (user_id, SECTION),
        ).fetchone()
    if not row:
        return empty_layout(), ""
    return unpack_layout(row["settings_json"]), row["updated_at"]


def save_layout(user_id: int, doc: dict, base_updated_at: str | None = None) -> tuple[dict, str]:
    """Validate, compress and store a layout doc.

    Returns (stored_size_bytes_info, updated_at). Raises:
      - ValueError            for structurally invalid payloads
      - LayoutTooLargeError   when the raw document exceeds MAX_RAW_CHARS
                              (checked on the RAW incoming JSON BEFORE
                              normalization, so an oversized upload is
                              rejected outright, never silently truncated)
      - LayoutConflictError   when ``base_updated_at`` (the client's last-seen
                              updated_at) differs from the stored row's —
                              another tab saved since the client loaded.
    """
    # Pre-check on the raw incoming document — the authoritative size gate.
    raw_incoming = json.dumps(doc, separators=(",", ":"), ensure_ascii=True)
    if len(raw_incoming) > MAX_RAW_CHARS:
        raise LayoutTooLargeError(
            f"Layout too large ({len(raw_incoming)} chars > {MAX_RAW_CHARS})."
        )
    normalized = _coerce_layout(doc)

    with db_connection() as conn:
        row = conn.execute(
            "SELECT updated_at FROM user_settings WHERE user_id = ? AND section = ?",
            (user_id, SECTION),
        ).fetchone()
        stored_at = row["updated_at"] if row else ""
        if base_updated_at is not None and stored_at != base_updated_at:
            raise LayoutConflictError(
                "Layout changed in another tab. Reload and try again."
            )
        # updated_at doubles as the version token, so it must STRICTLY
        # advance on every save. Wall clocks (especially Windows') have
        # coarse granularity: two saves inside one tick would otherwise
        # produce identical stamps and make versions indistinguishable.
        updated_at = utc_now_naive_iso_micros()
        if stored_at and updated_at <= stored_at:
            try:
                prev = dt.datetime.fromisoformat(stored_at)
                updated_at = to_naive_iso_micros(prev + dt.timedelta(microseconds=1))
            except ValueError:
                # Unparseable stored stamp (legacy row): keep the fresh one.
                pass
        stored = pack_layout(normalized, raw=None)
        conn.execute(
            """
            INSERT INTO user_settings (user_id, section, settings_json, updated_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(user_id, section)
            DO UPDATE SET settings_json = excluded.settings_json,
                          updated_at = excluded.updated_at
            """,
            (user_id, SECTION, stored, updated_at),
        )
    return {
        "stored_chars": len(stored),
        "raw_chars": len(raw_incoming),
        "charts": len(normalized.get("charts", [])),
        "study_templates": len(normalized.get("studyTemplates", [])),
    }, updated_at
