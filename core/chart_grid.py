"""Compressed per-user chart grid persistence in `user_settings` (section `chart_grid`)."""

from __future__ import annotations

import base64
import json
import logging
import re
import zlib

from core.utils import db_connection
from core.time_utils import utc_now_naive_iso

logger = logging.getLogger(__name__)

SECTION = "chart_grid"
VERSION = 1

# Raw JSON caps. Layouts make docs large (tens of KB per cell); 1 MB raw is
# the abuse ceiling. NEVER truncate silently — reject instead.
MAX_RAW_CHARS = 1_000_000
MAX_CELLS = 6

# 1 = 1×1, 4 = 2×2, 6 = 2×3 (3 columns × 2 rows).
VALID_GRID_SIZES = (1, 4, 6)
VALID_RESOLUTIONS = ("1", "5", "15", "30", "60", "120", "180", "240", "1D", "1W", "1M")
_SYMBOL_RE = re.compile(r"^BINANCE:[A-Z0-9]{5,20}$")

DEFAULT_GRID = {
    "version": VERSION,
    "gridSize": 1,
    "cells": [{"symbol": "BINANCE:BTCUSDT", "resolution": "15"}],
}


class GridTooLargeError(ValueError):
    """Raw document exceeds MAX_RAW_CHARS."""


def default_grid() -> dict:
    return json.loads(json.dumps(DEFAULT_GRID))


def _pack(doc: dict) -> str:
    raw = json.dumps(doc, separators=(",", ":"), ensure_ascii=True)
    return json.dumps(
        {"v": 1, "n": len(raw), "z": base64.b64encode(zlib.compress(raw.encode(), 9)).decode()}
    )


def _unpack(stored: str) -> dict | None:
    try:
        wrapper = json.loads(stored)
        if isinstance(wrapper.get("z"), str):
            doc = json.loads(zlib.decompress(base64.b64decode(wrapper["z"])))
            if isinstance(doc, dict):
                return doc
        # Legacy plain-JSON rows (pre-compression) still load.
        if isinstance(wrapper.get("cells"), list):
            return wrapper
    except (ValueError, TypeError, json.JSONDecodeError, zlib.error):
        pass
    return None


def coerce_grid(doc: dict) -> dict:
    """Normalize + validate a grid doc. Invalid CELLS are dropped, never
    fatal; the cells list is capped at MAX_CELLS (never by tier). Raises
    ValueError only for structurally unusable payloads."""
    if not isinstance(doc, dict):
        raise ValueError("Grid must be a JSON object.")
    if len(json.dumps(doc, separators=(",", ":"), ensure_ascii=True)) > MAX_RAW_CHARS:
        raise GridTooLargeError(f"Grid document too large (> {MAX_RAW_CHARS} chars).")

    size = doc.get("gridSize", 1)
    if size not in VALID_GRID_SIZES:
        raise ValueError(f"gridSize must be one of {list(VALID_GRID_SIZES)}.")

    cells = []
    raw_cells = doc.get("cells", [])
    if isinstance(raw_cells, list):
        for cell in raw_cells:
            if len(cells) >= MAX_CELLS:
                break
            if not isinstance(cell, dict):
                continue
            symbol = str(cell.get("symbol", "")).strip().upper()
            resolution = str(cell.get("resolution", "")).strip()
            if _SYMBOL_RE.match(symbol) and resolution in VALID_RESOLUTIONS:
                out = {"symbol": symbol, "resolution": resolution}
                if isinstance(cell.get("layout"), dict):  # opaque TV state
                    out["layout"] = cell["layout"]
                cells.append(out)
            else:
                logger.debug("dropping invalid grid cell: %r", cell)
    return {"version": VERSION, "gridSize": size, "cells": cells}


def get_grid(user_id: int) -> tuple[dict | None, str | None]:
    """Return (grid doc, updated_at). ``(None, None)`` when nothing valid is stored."""
    with db_connection() as conn:
        row = conn.execute(
            "SELECT settings_json, updated_at FROM user_settings "
            "WHERE user_id = ? AND section = ?",
            (user_id, SECTION),
        ).fetchone()
    if not row:
        return None, None
    unpacked = _unpack(row["settings_json"])
    if unpacked is None:
        logger.warning("corrupt chart_grid doc for user %s — treating as empty", user_id)
        return None, None
    try:
        return coerce_grid(unpacked), row["updated_at"]
    except (ValueError, TypeError):
        logger.warning("invalid chart_grid doc for user %s — treating as empty", user_id)
        return None, None


def save_grid(user_id: int, doc: dict) -> tuple[dict, str]:
    """Validate and store a grid doc (compressed). Returns (doc, updated_at).

    The tier does NOT truncate here: gating is display-side on the client and
    add-side on the client; the saved doc is the user's full configuration.
    """
    normalized = coerce_grid(doc)
    updated_at = utc_now_naive_iso()
    with db_connection() as conn:
        conn.execute(
            """
            INSERT INTO user_settings (user_id, section, settings_json, updated_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(user_id, section)
            DO UPDATE SET settings_json = excluded.settings_json,
                          updated_at = excluded.updated_at
            """,
            (user_id, SECTION, _pack(normalized), updated_at),
        )
    return normalized, updated_at
