"""
API-level tests for the Macro Economics blueprint (/api/macro/*).

Network-free: FRED/Finnhub keys are stripped and requests.get/post are
monkeypatched to raise, so every request either exercises the live-build
path through a monkeypatched builder or falls back to the committed seeds.
Covers:
* All 6 endpoints return 200 with the exact contract keys (plan Section 3).
* ?query= / ?tier= / ?impact= / ?days= filters.
* ?refresh=1 bypasses the TTL cache (loader call-count proof).
* Seed fallback: a raising build_* still yields 200 + source="seed".
"""
from __future__ import annotations

import datetime as dt

import pytest

from app import app
import core.macro_helpers as macro

client = app.test_client()

ENDPOINTS = [
    "/api/macro/us-indicators",
    "/api/macro/series-groups",
    "/api/macro/series?group=headline",
    "/api/macro/calendar",
    "/api/macro/central-bank-rates",
    "/api/macro/sovereign-yields",
    "/api/macro/credit-ratings",
    "/api/macro/cds-risk",
    "/api/macro/surprises",
]

# path suffix → payload data key (for seed-count assertions)
DATA_KEYS = {
    "us-indicators": "indicators",
    "calendar": "events",
    "central-bank-rates": "rates",
    "sovereign-yields": "yields",
    "credit-ratings": "ratings",
    "cds-risk": "cds",
}


@pytest.fixture(autouse=True)
def _logged_in():
    with client.session_transaction() as sess:
        sess["user_id"] = 1
    yield


@pytest.fixture(autouse=True)
def _network_off(monkeypatch):
    """Guarantee zero network: no API keys + requests.get/post hard-fail."""
    monkeypatch.delenv("FINNHUB_API_KEY", raising=False)

    def _deny(*args, **kwargs):
        raise AssertionError("network call attempted in macro API test")

    monkeypatch.setattr(macro.requests, "get", _deny)
    monkeypatch.setattr(macro.requests, "post", _deny)
    yield
    macro._CACHE._store.clear()  # never leak cache state between tests
    macro._CACHE._fail_until.clear()  # ...nor failure-cooldown state


# ---------------------------------------------------------------------------
# Endpoint availability + contract shapes (seed path — deterministic)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("path", ENDPOINTS)
def test_all_endpoints_200(path):
    assert client.get(path).status_code == 200


def test_us_indicators_shape():
    d = client.get("/api/macro/us-indicators").get_json()
    assert d["source"] == "seed"
    assert set(d) == {"updated_at", "source", "indicators"}
    assert len(d["indicators"]) == 8
    for ind in d["indicators"]:
        assert set(ind) == {"key", "name", "value", "change_pct", "unit", "period"}
    assert [i["key"] for i in d["indicators"]] == [
        "real_gdp", "unemployment", "core_cpi", "ppi", "retail_sales",
        "nominal_gdp", "m2", "productivity",
    ]


def test_series_groups_shape():
    d = client.get("/api/macro/series-groups").get_json()
    assert d["source"] == "catalog"
    assert set(d) == {"updated_at", "source", "groups"}
    ids = [g["id"] for g in d["groups"]]
    assert ids == ["headline", "inflation", "labor", "housing", "rates",
                   "liquidity", "conditions"]
    for g in d["groups"]:
        assert set(g) == {"id", "label", "series"}
        assert g["series"]
        for row in g["series"]:
            assert set(row) == {"key", "name", "unit", "kind"}


def test_series_headline_seed_shape():
    d = client.get("/api/macro/series?group=headline").get_json()
    assert d["source"] == "seed"
    assert set(d) == {"updated_at", "source", "group", "series"}
    assert d["group"] == "headline"
    assert len(d["series"]) == 8
    kinds = {r["key"]: r["kind"] for r in d["series"]}
    assert kinds["real_gdp"] == "rate"
    assert kinds["core_cpi"] == "yoy"
    assert kinds["m2"] == "m2"


def test_series_unknown_group_returns_400():
    r = client.get("/api/macro/series?group=bogus")
    assert r.status_code == 400
    assert "error" in r.get_json()
    # missing group param behaves the same way
    assert client.get("/api/macro/series").status_code == 400


def test_series_group_seed_fallback_empty(monkeypatch):
    """Non-headline groups carry no fabricated seeds: total upstream failure
    → 200 with source="seed" and an EMPTY series list."""

    def boom(group_id, refresh=False):
        raise RuntimeError("simulated upstream outage")

    monkeypatch.setattr(macro, "build_series_group", boom)
    r = client.get("/api/macro/series?group=conditions&refresh=1")
    assert r.status_code == 200
    d = r.get_json()
    assert d["source"] == "seed"
    assert d["group"] == "conditions"
    assert d["series"] == []


def test_calendar_shape(fake_calendar_seed):
    d = client.get("/api/macro/calendar").get_json()
    assert d["source"] == "seed"
    assert set(d) == {"updated_at", "source", "events"}
    assert len(d["events"]) == 40
    for ev in d["events"]:
        assert set(ev) == {"date", "time", "currency", "region", "name",
                           "actual", "forecast", "previous", "impact"}


def test_central_bank_rates_shape():
    d = client.get("/api/macro/central-bank-rates").get_json()
    assert d["source"] == "seed"
    assert set(d) == {"updated_at", "source", "rates"}
    assert len(d["rates"]) == 13
    for row in d["rates"]:
        assert set(row) == {"country", "code", "rate", "chg_bp", "updated"}


def test_sovereign_yields_shape():
    d = client.get("/api/macro/sovereign-yields").get_json()
    assert d["source"] == "seed"
    assert set(d) == {"updated_at", "source", "yields"}
    assert len(d["yields"]) == 20
    for row in d["yields"]:
        assert set(row) == {"country", "code", "yield_10y", "vs_us_bp", "vs_ger_bp",
                            "yield_2y", "yield_5y", "curve"}
        assert set(row["curve"]) == {"spread_10_2_bp", "spread_5_2_bp", "spread_2_1_bp"}


def test_credit_ratings_shape():
    d = client.get("/api/macro/credit-ratings").get_json()
    assert d["source"] == "seed"
    assert set(d) == {"updated_at", "source", "ratings"}
    assert len(d["ratings"]) == 74
    for row in d["ratings"]:
        assert set(row) == {"country", "agencies", "consensus", "tier"}
        assert set(row["agencies"]) == {"sp", "moodys", "fitch", "dbrs"}


def test_cds_risk_shape():
    d = client.get("/api/macro/cds-risk").get_json()
    assert d["source"] == "seed"
    assert set(d) == {"updated_at", "source", "cds"}
    assert len(d["cds"]) == 30
    for row in d["cds"]:
        assert set(row) == {"country", "code", "cds_bp", "tier"}
        assert row["tier"] in {"HIGH", "ELEVATED", "MED", "LOW"}


# ---------------------------------------------------------------------------
# Filters
# ---------------------------------------------------------------------------


def test_calendar_impact_filter(fake_calendar_seed):
    d = client.get("/api/macro/calendar").get_json()
    assert len(d["events"]) == 40

    high = client.get("/api/macro/calendar?impact=high").get_json()
    assert 0 < len(high["events"]) < 40
    assert all(e["impact"] == "high" for e in high["events"])

    medium = client.get("/api/macro/calendar?impact=medium").get_json()
    # "medium" means HIGH + MEDIUM (only low excluded), mirroring the UI toggle.
    assert all(e["impact"] in ("high", "medium") for e in medium["events"])
    assert len(medium["events"]) > len(high["events"])
    assert all(e["impact"] != "low" for e in medium["events"])

    # unknown impact → behaves like "all" (never errors)
    bogus = client.get("/api/macro/calendar?impact=bogus").get_json()
    assert len(bogus["events"]) == 40


def test_calendar_days_filter_and_clamping(fake_calendar_seed):
    """Hermetic via fake_calendar_seed so relative forward windows remain stable."""
    all30 = client.get("/api/macro/calendar?days=30").get_json()["events"]
    cutoff5 = (dt.date.today() + dt.timedelta(days=5)).isoformat()
    d5 = client.get("/api/macro/calendar?days=5").get_json()
    assert 0 < len(d5["events"]) < len(all30)
    assert all(e["date"] <= cutoff5 for e in d5["events"])
    # clamping: 0→1, 999→30, junk→14
    assert (len(client.get("/api/macro/calendar?days=0").get_json()["events"])
            == len(client.get("/api/macro/calendar?days=1").get_json()["events"]))
    assert (len(client.get("/api/macro/calendar?days=999").get_json()["events"])
            == len(all30))
    assert (len(client.get("/api/macro/calendar?days=abc").get_json()["events"])
            == len(client.get("/api/macro/calendar?days=14").get_json()["events"]))


def test_ratings_query_filter():
    india = client.get("/api/macro/credit-ratings?query=india").get_json()
    assert india["ratings"] and all("india" in r["country"].lower() for r in india["ratings"])
    assert any(r["country"] == "India" for r in india["ratings"])
    assert client.get("/api/macro/credit-ratings?query=zzzz").get_json()["ratings"] == []


def test_ratings_tier_filter():
    prime = client.get("/api/macro/credit-ratings?tier=prime").get_json()
    assert prime["ratings"] and all(r["tier"] == "prime" for r in prime["ratings"])

    junk = client.get("/api/macro/credit-ratings?tier=junk").get_json()
    assert junk["ratings"] and all(r["tier"] == "junk" for r in junk["ratings"])

    # unknown tier → unfiltered (74 rows)
    assert len(client.get("/api/macro/credit-ratings?tier=nonsense").get_json()["ratings"]) == 74


# ---------------------------------------------------------------------------
# Cache semantics: ?refresh=1 bypasses the TTL cache
# ---------------------------------------------------------------------------


def test_refresh_bypasses_cache(monkeypatch):
    # Keep the REAL build_cds_risk (which owns the TTL cache); make the
    # underlying loader observable so we can prove cache-hit vs refresh.
    calls = []

    def fake_loader():
        calls.append(1)
        return {"updated_at": "x", "source": "wgb",
                "cds": [{"country": "US", "code": "US", "cds_bp": 1.0, "tier": "LOW"}]}

    monkeypatch.setattr(macro, "_load_cds_live", fake_loader)

    assert client.get("/api/macro/cds-risk").status_code == 200
    assert client.get("/api/macro/cds-risk").status_code == 200
    assert len(calls) == 1                        # 2nd request served from cache

    r = client.get("/api/macro/cds-risk?refresh=1")
    assert r.status_code == 200
    assert r.get_json()["source"] == "wgb"
    assert len(calls) == 2                        # refresh bypassed the cache

    client.get("/api/macro/cds-risk")
    assert len(calls) == 2                        # cached again afterwards


# ---------------------------------------------------------------------------
# Seed fallback: live builder raises → endpoint still 200 with source="seed"
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("path,data_key,seed_count", [
    ("/api/macro/us-indicators", "indicators", 8),
    ("/api/macro/central-bank-rates", "rates", 13),
    ("/api/macro/sovereign-yields", "yields", 20),
    ("/api/macro/credit-ratings", "ratings", 74),
    ("/api/macro/cds-risk", "cds", 30),
])
def test_seed_fallback_when_build_raises(path, data_key, seed_count, monkeypatch):
    build_attr = {
        "us-indicators": "build_us_indicators",
        "central-bank-rates": "build_central_bank_rates",
        "sovereign-yields": "build_sovereign_yields",
        "credit-ratings": "build_ratings",
        "cds-risk": "build_cds_risk",
    }[path.rsplit("/", 1)[-1]]

    def boom(refresh=False):
        raise RuntimeError("simulated upstream outage")

    monkeypatch.setattr(macro, build_attr, boom)
    r = client.get(path + "?refresh=1")
    assert r.status_code == 200
    d = r.get_json()
    assert d["source"] == "seed"
    assert len(d[data_key]) == seed_count


def test_calendar_seed_fallback(monkeypatch, fake_calendar_seed):
    def boom(days=14, refresh=False):
        raise RuntimeError("simulated upstream outage")

    monkeypatch.setattr(macro, "build_calendar", boom)
    r = client.get("/api/macro/calendar?refresh=1")
    assert r.status_code == 200
    d = r.get_json()
    assert d["source"] == "seed"
    assert len(d["events"]) == 40


# ---------------------------------------------------------------------------
# Release surprises (DB-backed — no upstream, no seed)
# ---------------------------------------------------------------------------


class TestSurprisesEndpoint:
    @pytest.fixture(autouse=True)
    def _wipe_releases(self):
        from core.utils import db_connection
        from data import macro_market_data as mmd

        mmd._ensure_tables()

        def _wipe():
            with db_connection() as conn:
                conn.execute("DELETE FROM macro_releases")

        _wipe()
        yield
        _wipe()

    def test_surprises_shape_and_math(self):
        from data import macro_market_data as mmd

        mmd.capture_releases([
            {"event_key": "usd|cpi m/m", "title": "CPI m/m", "currency": "USD",
             "scheduled_at": f"2026-{m:02d}-12T12:30:00+00:00",
             "actual": str(m), "forecast": "0", "previous": "",
             "impact": "high"}
            for m in range(1, 10)])
        d = client.get("/api/macro/surprises?currency=USD").get_json()
        assert d["source"] == "macro_releases"
        assert d["note"] == ""
        assert len(d["surprises"]) == 1
        entry = d["surprises"][0]
        assert entry["event_key"] == "usd|cpi m/m"
        assert entry["z"] == 1.96  # history 1..8 (mean 4.5, σ √5.25), latest 9
        assert {"event_key", "as_of", "latest_surprise", "z", "n_history",
                "title", "currency", "impact"} <= set(entry)

    def test_empty_history_is_honest(self):
        d = client.get("/api/macro/surprises").get_json()
        assert d["surprises"] == []
        assert "accruing" in d["note"]

    def test_limit_clamped(self):
        d = client.get("/api/macro/surprises?limit=9999").get_json()
        assert isinstance(d["surprises"], list)
