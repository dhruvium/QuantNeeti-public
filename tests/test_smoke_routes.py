"""Smoke tests: verify public workbench pages, core APIs, omitted SaaS routes, and static assets."""
from app import app
from flask import url_for
import pytest

WORKBENCH_ROUTES = [
    ("GET", "/", {200}),
    ("GET", "/lab", {200}),
    ("GET", "/favicon.ico", {200}),
    ("GET", "/api/auth/me", {200}),
    ("GET", "/api/pricing", {200}),
    ("GET", "/api/credits", {200}),
    ("GET", "/api/settings", {200}),
    ("GET", "/api/account/export", {200}),
    ("GET", "/api/trending-instruments", {200}),
    ("GET", "/api/tv/symbols?symbol=AAPL", {200}),
    ("GET", "/api/tv/search?q=AAPL", {200}),
    ("GET", "/api/chart/indicator-list", {200}),
    ("GET", "/api/news/config", {200}),
    ("POST", "/api/v1/dashboard/init", {200}),
]

OMITTED_SAAS_ROUTES = [
    ("GET", "/auth"),
    ("GET", "/pricing"),
    ("GET", "/about"),
    ("GET", "/contact"),
    ("GET", "/privacy"),
    ("GET", "/terms"),
    ("GET", "/accessibility"),
    ("GET", "/blog"),
    ("GET", "/knowledge-base"),
    ("GET", "/admin"),
    ("GET", "/api/admin/users"),
    ("POST", "/api/stripe/webhook"),
]


@pytest.fixture
def client():
    app.config["TESTING"] = True
    with app.test_client() as c:
        yield c


@pytest.mark.parametrize("method,path,expected", WORKBENCH_ROUTES)
def test_workbench_routes(client, method, path, expected):
    r = client.open(path, method=method)
    assert r.status_code in expected, f"Failed on {method} {path}: got {r.status_code}"


@pytest.mark.parametrize("method,path", OMITTED_SAAS_ROUTES)
def test_omitted_saas_routes_return_404(client, method, path):
    r = client.open(path, method=method)
    assert r.status_code == 404, f"Expected 404 for {method} {path}, got {r.status_code}"


def test_static_assets_serving(client):
    for asset in ("/static/js/app.js", "/static/js/tv-chart.js", "/static/css/styles.css"):
        r = client.get(asset)
        assert r.status_code == 200


def test_url_for_across_blueprints():
    with app.test_request_context("/"):
        assert url_for("pages_bp.lab_page") in ("/", "/lab")
