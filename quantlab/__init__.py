"""QuantNeeti application package.

The Flask app is created exclusively through :func:`create_app` (the
application-factory pattern), which wires configuration, security
middleware, database schema/migrations, Blueprints and request guards in a
single documented order.
"""
from __future__ import annotations

from quantlab.factory import create_app

__all__ = ["create_app"]
