"""Explicit cache policy for static assets.

The origin previously sent no Cache-Control on /static/* responses, so
Cloudflare injected its default Browser Cache TTL (14400s = 4h). Combined
with the broken url_for cache-buster (see web/templating.py) visitors kept
running pre-deploy JavaScript for hours after every release.

With the ?q=<mtime> busting repaired, a changed file gets a NEW URL, so a
versioned URL is safe to cache as immutable for a year — new deploy, new
URL, instant invalidation at every layer. Anything requested without a
version param (uploads, direct links) gets a short TTL with mandatory
etag revalidation so no proxy ever substitutes a multi-hour TTL again.
"""
from __future__ import annotations

from flask import Flask, request

_VERSIONED_CACHE = "public, max-age=31536000, immutable"
_UNVERSIONED_CACHE = "public, max-age=300, must-revalidate"


def register_static_cache(app: Flask) -> None:
    @app.after_request
    def set_static_cache_headers(response):
        if request.path.startswith("/static/"):
            response.headers["Cache-Control"] = (
                _VERSIONED_CACHE if request.args.get("q") else _UNVERSIONED_CACHE
            )
        return response
