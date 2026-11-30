"""HTML/SVG sanitizers and shared numeric parameter bounds validators."""
from __future__ import annotations

import math
import re
from typing import Any, Optional

import bleach
import defusedxml.ElementTree as DefusedET
import xml.etree.ElementTree as ET

# Serialize SVG with its conventional prefixes (<svg xmlns=...>, xlink:href)
# instead of ElementTree's ns0/ns1 defaults — cosmetic, but keeps cleaned
# files diff-friendly and byte-similar to their input.
ET.register_namespace("", "http://www.w3.org/2000/svg")
ET.register_namespace("xlink", "http://www.w3.org/1999/xlink")

# Blog HTML sanitization (bleach)

# Whitelist of formatting/structure/figure/table tags. Deliberately excludes
# iframe, script, style, form, input, button, object, embed, and any
# content-execution primitive. Iframe embeds (YouTube etc.) are NOT allowed:
# an admin who needs embeds should re-enable it consciously with a
# protocol/origin-constrained attribute filter, not by default.
BLOG_ALLOWED_TAGS = [
    "p", "br", "hr",
    "h1", "h2", "h3", "h4", "h5", "h6",
    "strong", "em", "b", "i", "u", "s",
    "blockquote", "pre", "code",
    "ul", "ol", "li",
    "a", "img",
    "figure", "figcaption",
    "table", "thead", "tbody", "tr", "th", "td",
    "div", "span",
]

BLOG_ALLOWED_ATTRIBUTES = {
    "a": ["href", "title", "target", "rel"],
    "img": ["src", "alt", "width", "height", "loading"],
    "code": ["class"],
    "pre": ["class"],
    "span": ["class"],
    "div": ["class"],
    "blockquote": ["class"],
}

# bleach applies one protocol list to all URI-valued attributes (href/src).
# Relative URLs (no scheme) remain allowed, so internal links keep working.
# data: URIs are intentionally NOT allowed — constraining data: to image/*
# payloads is not reliably expressible with bleach's flat protocol list.
BLOG_ALLOWED_PROTOCOLS = ["http", "https", "mailto"]


def sanitize_blog_html(html: str) -> str:
    """Return a whitelist-sanitized version of *html* for safe raw rendering.

    Disallowed tags are stripped (their inner text is kept as prose); ``on*``
    event handlers are dropped by bleach's attribute whitelist; URI-valued
    attributes are limited to http/https/mailto (plus relative URLs).
    Idempotent: sanitizing already-sanitized output is a no-op.
    """
    if not html or not isinstance(html, str):
        return ""
    return bleach.clean(
        html,
        tags=BLOG_ALLOWED_TAGS,
        attributes=BLOG_ALLOWED_ATTRIBUTES,
        protocols=BLOG_ALLOWED_PROTOCOLS,
        strip=True,
    )


def backfill_sanitize_blogs(conn) -> int:
    """Rewrite legacy blog rows through sanitize_blog_html (idempotent).

    Blogs saved before write-time sanitization shipped still carry whatever
    HTML was stored then — including anything unsafe — and pages.py renders
    body_html raw. The UPDATE only fires when sanitization actually changes
    the stored HTML, so clean rows are never touched on re-runs. Returns the
    number of rows rewritten (0 once every legacy row is clean).
    """
    updated = 0
    try:
        rows = conn.execute("SELECT id, body_html FROM blogs").fetchall()
    except Exception:
        # blogs table absent (fresh deploy before first post) — nothing to do
        return 0
    for row in rows:
        original = row["body_html"] or ""
        if not original:
            continue
        cleaned = sanitize_blog_html(original)
        if cleaned != original:
            conn.execute(
                "UPDATE blogs SET body_html = ? WHERE id = ?",
                (cleaned, row["id"]),
            )
            updated += 1
    return updated


# SVG sanitization (defusedxml parse + strict rebuild)

# Elements an uploaded SVG may contain. NOT allowed (dropped on sight):
# script, foreignObject (embedded HTML), animate/animateSet/animateTransform
# (can bind to event timing), image (external href), style (CSS url() /
# expression() vectors), a (SVG <a> can carry javascript: xlink:href), plus
# anything else unknown — default-deny.
SVG_ALLOWED_ELEMENTS = {
    "svg", "g", "path", "circle", "rect", "line", "polyline", "polygon",
    "ellipse", "text", "tspan", "title", "desc", "defs", "use",
    "linearGradient", "radialGradient", "stop", "clipPath", "mask",
    "pattern", "marker", "symbol",
}

# Presentation + geometry attributes an allowed element may keep. Namespace
# declarations (xmlns, xmlns:xlink) are handled by the serializer itself.
# Every on* handler is excluded by design (not listed), as are href /
# xlink:href — those get dedicated scheme filtering below.
SVG_ALLOWED_ATTRS = {
    "d", "cx", "cy", "r", "rx", "ry", "x", "y", "width", "height",
    "x1", "x2", "y1", "y2", "points", "transform",
    "fill", "stroke", "stroke-width", "opacity", "fill-opacity", "stroke-opacity",
    "viewBox", "offset", "stop-color", "stop-opacity",
    "gradientUnits", "patternUnits", "clip-path", "mask",
    "font-size", "font-family", "font-weight", "text-anchor",
    "dominant-baseline", "dy", "dx", "class", "id",
}

# href/xlink:href survives only on <use>, where only same-document fragment
# references are legitimate — cross-origin <use> is blocked by browsers anyway,
# so allowing http(s) here would only ever serve an exfiltration channel.
_SAFE_HREF_RE = re.compile(r"^#")


def _local_name(tag: str) -> str:
    """Strip any XML namespace from *tag*: '{http://…}path' -> 'path'."""
    return tag.rsplit("}", 1)[-1] if tag.startswith("{") else tag


def _href_allowed(value: str) -> bool:
    """href/xlink:href is allowed only as a same-document #fragment (<use>)."""
    return bool(_SAFE_HREF_RE.match(value.strip()))


def _clean_element(elem: ET.Element) -> None:
    """Recursively drop disallowed children/attributes of *elem* (in place)."""
    for child in list(elem):
        if _local_name(child.tag) not in SVG_ALLOWED_ELEMENTS:
            elem.remove(child)
            continue
        _clean_element(child)

    for attr in list(elem.attrib.keys()):
        local = _local_name(attr)
        if local in ("href", "xlink:href"):
            if not _href_allowed(elem.attrib[attr]):
                del elem.attrib[attr]
            continue
        # on* handlers are never in SVG_ALLOWED_ATTRS, so the whitelist alone
        # drops them; the explicit check documents intent.
        if local.startswith("on") or local not in SVG_ALLOWED_ATTRS:
            del elem.attrib[attr]


def sanitize_svg(data: bytes) -> str:
    """Parse *data* as SVG and return a sanitized standalone SVG document.

    The document is rebuilt from a strict element/attribute whitelist with
    defusedxml (entities/DTD-based attacks rejected at parse time). Only the
    cleaned serialization is ever written to disk by callers.

    Raises:
        ValueError: on unparseable input, non-SVG root element, or unsafe
            XML constructs (DTD/entities) — callers map this to HTTP 400.
    """
    try:
        root = DefusedET.fromstring(data)
    except Exception as exc:  # defusedxml raises various parse/DTD errors
        raise ValueError(f"Unparseable SVG: {exc}") from exc

    if _local_name(root.tag) != "svg":
        raise ValueError("Invalid or unsafe SVG file.")

    _clean_element(root)
    return ET.tostring(root, encoding="unicode")


# Indicator parameter validation (shared: chart API + rule AST leaves)

# Keys treated as lookback-style "periods": bounded to [1, 500] so a single
# request can never ask an indicator for a 10**9-bar window. Matched on the
# lowercase key containing "period"/"length" or being a known window key.
_PERIOD_LIKE_KEYS = {
    "fast", "slow", "signal", "tenkan", "kijun", "displacement",
    "levels", "bins",
}
_GENERIC_NUMERIC_LIMIT = 1e6
_MAX_PARAM_ENTRIES = 16
_MAX_PARAM_KEY_LEN = 32
_SAFE_STRING_PARAM_RE = re.compile(r"^[A-Za-z0-9_]*$")
# Params are splatted into indicator compute(self, df, **kw) calls; these
# names collide with the positional parameters and would raise a TypeError at
# compute time (backtest worker / chart endpoint), so they never validate.
_RESERVED_PARAM_KEYS = {"self", "df"}


def _is_period_like(key: str) -> bool:
    k = key.lower()
    return k in _PERIOD_LIKE_KEYS or "period" in k or "length" in k


def validate_indicator_params(
    params: Any,
    *,
    allow_strings: bool = False,
    context: str = "params",
) -> Optional[str]:
    """Validate an indicator ``params`` mapping; return an error string or None.

    Rules:
      * ``params`` must be a dict with <= 16 entries, string keys <= 32 chars.
      * Numeric values (bool excluded) must be finite; period-like keys are
        bounded to [1, 500], all other numerics to [-1e6, 1e6].
      * String values are rejected unless ``allow_strings`` is set — and then
        only short identifier-like values. The legacy chart-indicator API has
        no shipped UI callers, so it uses the strict numeric-only mode; the
        rule-engine validator allows strings because the shipped strategy
        builder legitimately sends ``source: "close"`` / ``method: "standard"``
        (pure column selectors / enums — no eval anywhere in compute paths).
    """
    if params is None:
        return None
    if not isinstance(params, dict):
        return f"{context} must be an object."

    if len(params) > _MAX_PARAM_ENTRIES:
        return f"{context} has too many entries (max {_MAX_PARAM_ENTRIES})."

    for key, value in params.items():
        if not isinstance(key, str) or not key or len(key) > _MAX_PARAM_KEY_LEN:
            return f"{context} has an invalid parameter name."
        if key in _RESERVED_PARAM_KEYS:
            return f"{context} uses a reserved parameter name ('{key}')."
        if isinstance(value, bool):
            return f"Parameter '{key}' must be a number."
        if isinstance(value, (int, float)):
            if not math.isfinite(value):
                return f"Parameter '{key}' must be a finite number."
            if _is_period_like(key):
                if not (1 <= value <= 500):
                    return f"Parameter '{key}' must be between 1 and 500."
            else:
                if not (-_GENERIC_NUMERIC_LIMIT <= value <= _GENERIC_NUMERIC_LIMIT):
                    return f"Parameter '{key}' must be between -1e6 and 1e6."
        elif isinstance(value, str):
            if not allow_strings:
                return f"Parameter '{key}' must be a number."
            if len(value) > _MAX_PARAM_KEY_LEN or not _SAFE_STRING_PARAM_RE.match(value):
                return f"Parameter '{key}' has an invalid value."
        else:
            return f"Parameter '{key}' must be a number."
    return None
