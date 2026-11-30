"""Observability tests: request correlation and error-tracking opt-in."""
from __future__ import annotations

import logging

import pytest


@pytest.fixture()
def client():
    from app import app

    c = app.test_client()
    yield c


def test_every_response_carries_unique_request_id(client):
    r1 = client.get("/")
    r2 = client.get("/")
    rid1 = r1.headers.get("X-Request-ID")
    rid2 = r2.headers.get("X-Request-ID")
    assert rid1 and len(rid1) == 16
    assert rid2 and len(rid2) == 16
    assert rid1 != rid2


def test_request_id_flows_into_json_logs(client):
    from quantlab.logging_setup import JsonFormatter

    client.get("/")
    record = logging.LogRecord(
        "test.logger", logging.INFO, __file__, 1, "hello", (), None
    )
    formatted = JsonFormatter("test").format(record)
    import json as _json

    data = _json.loads(formatted)
    assert len(data.get("request_id", "")) == 16


def test_init_error_tracking_noop_without_dsn(monkeypatch):
    from quantlab.observability import init_error_tracking

    monkeypatch.delenv("SENTRY_DSN", raising=False)
    assert init_error_tracking("test") is False


def test_init_error_tracking_activates_with_dsn(monkeypatch):
    sentry_sdk = pytest.importorskip("sentry_sdk")

    calls = {}
    monkeypatch.setattr(sentry_sdk, "init", lambda **kw: calls.update(kw))
    monkeypatch.setattr(sentry_sdk, "set_tag", lambda *a, **kw: None)
    monkeypatch.setenv("SENTRY_DSN", "https://key@o0.ingest.sentry.io/123")

    from quantlab.observability import init_error_tracking

    assert init_error_tracking("web") is True
    assert calls["dsn"].startswith("https://")
    assert calls["traces_sample_rate"] == 0.0
