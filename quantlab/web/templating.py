"""Template helpers: auto cache-busting for static assets."""
from __future__ import annotations

import os

from flask import url_for


def register_templating(app) -> None:
    """Auto-cache-busting for static files: appends the last-modified
    timestamp to static URLs (styles.css?q=1699...) so browsers pick up
    redeployed assets without manual invalidation.

    The file stat must resolve against ``app.static_folder`` — the factory
    points it at the PROJECT-root static dir, not the package dir. The
    original ``os.path.join(app.root_path, "static", ...)`` lookup always
    missed (quantlab/static does not exist) and the bare ``except OSError``
    silently disabled busting for every asset on every deploy — behind
    Cloudflare that meant up to 4h of stale JS after each release.
    """

    @app.context_processor
    def override_url_for():
        return dict(url_for=dated_url_for)

    def dated_url_for(endpoint, **values):
        if endpoint == "static":
            filename = values.get("filename", None)
            if filename:
                file_path = os.path.join(app.static_folder, filename)
                try:
                    values["q"] = int(os.stat(file_path).st_mtime)
                except OSError:
                    pass
        return url_for(endpoint, **values)
