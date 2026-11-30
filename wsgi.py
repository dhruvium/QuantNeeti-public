"""Production WSGI entry point.

    gunicorn wsgi:app --workers 2 --bind 0.0.0.0:8000

Importing the ``app`` module runs the full entry-point path (factory +
schema/migrations + blueprint registration), including the guarded
background-worker startup — identical semantics to ``gunicorn app:app``.
"""
from app import app  # noqa: F401
