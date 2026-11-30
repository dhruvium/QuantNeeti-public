"""Static-asset cache busting + JSON API error contract."""
from __future__ import annotations

import pytest


@pytest.fixture()
def client():
    from app import app

    app.config["TESTING"] = True
    with app.test_client() as c:
        yield c


def test_static_urls_are_versioned(client):
    """Every url_for('static') in rendered pages carries ?q=<mtime>."""
    html = client.get("/").get_data(as_text=True)
    assert 'src="/static/js/qn-core.js?q=' in html
    assert 'href="/static/css/styles.css?' in html
    assert 'q=' in html


def test_versioned_static_cache_is_immutable(client):
    resp = client.get("/static/js/app.js?q=123456")
    assert resp.status_code == 200
    assert resp.headers["Cache-Control"] == "public, max-age=31536000, immutable"


def test_unversioned_static_cache_is_bounded(client):
    resp = client.get("/static/js/app.js")
    assert resp.status_code == 200
    assert resp.headers["Cache-Control"] == "public, max-age=300, must-revalidate"


def test_api_unhandled_exception_returns_json():
    from quantlab import create_app

    app = create_app()
    app.config["TESTING"] = True
    app.config["PROPAGATE_EXCEPTIONS"] = False

    def _boom():
        raise ValueError("kaboom")

    app.add_url_rule("/api/__test_boom", "test_boom", _boom)
    with app.test_client() as c:
        resp = c.get("/api/__test_boom")
    assert resp.status_code == 500
    assert resp.is_json
    assert "Internal server error" in resp.get_json()["error"]


def test_api_http_errors_are_json(client):
    resp = client.get("/api/definitely-not-a-route")
    assert resp.status_code == 404
    assert resp.is_json


def test_non_api_errors_stay_html(client):
    resp = client.get("/definitely-not-a-page")
    assert resp.status_code == 404
    assert not resp.is_json
