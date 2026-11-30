"""Network-free unit tests for `core/macro_helpers.py` (cache, transforms, WGB parsers, seed fallbacks)."""
from __future__ import annotations

import datetime as dt
import json
import os
import threading
import time

import pytest

import core.macro_helpers as macro

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRATCH_DIR = os.path.join(REPO_ROOT, "scratch")


def _probe(name: str) -> str:
    """Read a captured probe fixture; skip the test if scratch/ is absent."""
    path = os.path.join(SCRATCH_DIR, name)
    if not os.path.exists(path):
        pytest.skip(f"probe fixture {name} not present (scratch/ is gitignored)")
    with open(path, "r", encoding="utf-8", errors="replace") as fh:
        return fh.read()


def _probe_json(name: str) -> dict:
    return json.loads(_probe(name))


# ---------------------------------------------------------------------------
# MacroCache
# ---------------------------------------------------------------------------


class TestMacroCache:
    def test_miss_then_hit(self):
        c = macro.MacroCache()
        calls = []

        def loader():
            calls.append(1)
            return {"v": len(calls)}

        assert c.get("k", 60, loader) == {"v": 1}   # miss → loader runs
        assert c.get("k", 60, loader) == {"v": 1}   # hit → loader NOT re-run
        assert len(calls) == 1

    def test_expiry_reloads(self):
        c = macro.MacroCache()
        calls = []

        def loader():
            calls.append(1)
            return {"v": len(calls)}

        assert c.get("k", 0.05, loader) == {"v": 1}
        time.sleep(0.06)
        assert c.get("k", 0.05, loader) == {"v": 2}  # TTL elapsed → reload
        assert len(calls) == 2

    def test_single_flight_threads(self):
        c = macro.MacroCache()
        entered = threading.Event()
        release = threading.Event()
        calls = []

        def loader():
            calls.append(1)
            entered.set()
            release.wait(2)
            return {"v": "ok"}

        results = []

        def worker():
            results.append(c.get("sf", 60, loader))

        threads = [threading.Thread(target=worker) for _ in range(5)]
        for t in threads:
            t.start()
        assert entered.wait(2), "loader never entered"
        time.sleep(0.1)  # stragglers queue on the key lock
        release.set()
        for t in threads:
            t.join(3)
        assert len(calls) == 1, "single-flight violated: loader ran more than once"
        assert results == [{"v": "ok"}] * 5

    def test_stale_while_revalidate_on_loader_failure(self):
        c = macro.MacroCache()
        assert c.get("s", 60, lambda: {"v": 1}) == {"v": 1}
        time.sleep(0.05)

        def bad_loader():
            raise RuntimeError("boom")

        # expired + loader fails → last-good value served, no raise
        assert c.get("s", 0.01, bad_loader) == {"v": 1}
        assert "boom" in c._store["s"]["last_error"]

    def test_raises_when_no_value_and_loader_fails(self):
        c = macro.MacroCache()

        def bad_loader():
            raise RuntimeError("boom")

        with pytest.raises(RuntimeError):
            c.get("missing", 60, bad_loader)

    def test_drop(self):
        c = macro.MacroCache()
        assert c.get("d", 60, lambda: {"v": 1}) == {"v": 1}
        c.drop("d")
        assert c.get("d", 60, lambda: {"v": 2}) == {"v": 2}

    def test_cached_refresh_bypasses_ttl(self):
        calls = []

        def loader():
            calls.append(1)
            return {"v": len(calls)}

        key = "test_cached_refresh_rk"
        try:
            assert macro.cached(key, 60, loader) == {"v": 1}
            assert macro.cached(key, 60, loader) == {"v": 1}       # cached
            assert macro.cached(key, 60, loader, refresh=True) == {"v": 2}  # bypassed
            assert len(calls) == 2
        finally:
            macro._CACHE.drop(key)


# ---------------------------------------------------------------------------
# Transforms
# ---------------------------------------------------------------------------


class TestTransforms:
    def test_yoy_pct_math(self):
        obs = [
            {"date": "2024-01-01", "value": 100.0},
            {"date": "2025-01-01", "value": 110.0},
        ]
        yoy, change = macro.yoy_pct(obs)
        assert yoy == pytest.approx(10.0)
        assert change is None  # only one prior YoY computable

    def test_yoy_pct_change_pp(self):
        obs = [
            {"date": "2023-01-01", "value": 100.0},
            {"date": "2023-02-01", "value": 100.0},
            {"date": "2024-01-01", "value": 110.0},
            {"date": "2024-02-01", "value": 121.0},
        ]
        yoy, change = macro.yoy_pct(obs)
        assert yoy == pytest.approx(21.0)      # 121/100 - 1
        assert change == pytest.approx(11.0)   # 21.0 - 10.0 (prior YoY)

    def test_yoy_pct_not_computable(self):
        assert macro.yoy_pct([]) == (None, None)
        assert macro.yoy_pct([{"date": "2024-01-01", "value": 5.0}]) == (None, None)
        # zero prior value → undefined YoY
        assert macro.yoy_pct([
            {"date": "2023-01-01", "value": 0.0},
            {"date": "2024-01-01", "value": 5.0},
        ]) == (None, None)

    def test_obs_n_months_earlier_leap_day(self):
        """A Feb-29 release clamps to Feb 28 instead of raising and finds the prior-year obs."""
        obs = [
            {"date": "2023-02-28", "value": 0.5},
            {"date": "2023-03-29", "value": 0.7},
            {"date": "2024-02-29", "value": 1.0},   # leap-day observation
            {"date": "2024-03-29", "value": 2.0},
        ]
        # 2024-02-29 minus 12 months → 2023-02-28 (clamped) → matches 0.5
        r = macro._obs_n_months_earlier(obs, "2024-02-29", 12)
        assert r is not None and r["value"] == 0.5
        # non-leap paths unchanged
        r2 = macro._obs_n_months_earlier(obs, "2024-03-30", 12)  # → 2023-03-30 → 0.7
        assert r2 is not None and r2["value"] == 0.7
        # nothing on or before the shifted target → None, never an exception
        assert macro._obs_n_months_earlier(obs, "2023-03-01", 12) is None

    def test_risk_tier_boundaries(self):
        assert macro.risk_tier(None) == "LOW"
        assert macro.risk_tier(99.9) == "LOW"
        assert macro.risk_tier(100) == "MED"
        assert macro.risk_tier(199.9) == "MED"
        assert macro.risk_tier(200) == "ELEVATED"
        assert macro.risk_tier(349.9) == "ELEVATED"
        assert macro.risk_tier(350) == "HIGH"
        assert macro.risk_tier(13775.2) == "HIGH"

    def test_consensus_rating_median(self):
        assert macro.consensus_rating("AA", "Aa1", "AA", "AA") == "AA"
        assert macro.consensus_rating("A", "A2", "A") == "A"
        assert macro.consensus_rating(None, "Baa2", None, None) == "BBB"
        assert macro.consensus_rating("AAA", "Aaa", "AAA", "AAA") == "AAA"
        assert macro.consensus_rating("B-", "Caa1", "CCC+", "B (low)") == "B-"
        assert macro.consensus_rating(None, None, None, None) is None
        # non-grade placeholders are ignored, not counted
        assert macro.consensus_rating("NR", "Baa1", "-", "—") == "BBB+"

    def test_country_code_and_region(self):
        assert macro.country_code("United States") == "US"
        assert macro.country_code("Germany") == "DE"
        assert macro.country_code("Narnia") is None
        assert macro.country_code("") is None
        assert macro.region_name("US") == "United States"
        assert macro.region_name("XX") == "XX"
        # diacritic variant maps to the canonical code
        assert macro.country_code(macro._clean_country("Perù")) == "PE"

    def test_redact_exc_masks_keys(self):
        """P1 fix pinned: exception text with api_key/token must be masked."""
        import requests as _requests

        class _FakeResp:
            url = ("https://api.example.com/series/observations"
                   "?series_id=UNRATE&api_key=SUPERSECRET&file_type=json")

            def raise_for_status(self):
                raise _requests.HTTPError("404 for url: " + self.url)

        with pytest.raises(_requests.HTTPError) as excinfo:
            _FakeResp().raise_for_status()
        red = macro._redact_exc(excinfo.value)
        assert "SUPERSECRET" not in red
        assert "REDACTED" in red
        # token query params are masked too
        red2 = macro._redact_exc(RuntimeError("https://x/?token=abc123&from=2026-01-01"))
        assert "abc123" not in red2
        assert "REDACTED" in red2

class TestIndicatorRows:
    def test_m2_billions_to_trillions(self):
        spec = {"key": "m2", "name": "M2 Money Supply", "kind": "m2", "unit": "T USD"}
        obs = [
            {"date": "2025-07-01", "value": 21000.0},
            {"date": "2026-07-01", "value": 22100.0},
        ]
        ind = macro._indicator_from_obs(spec, obs)
        assert ind["value"] == 22.1
        assert ind["change_pct"] == pytest.approx(5.24, abs=0.01)
        assert ind["period"] == "2026-07-01"
        assert ind["unit"] == "T USD"

    def test_rate_kind_change_pp(self):
        spec = {"key": "unemployment", "name": "Unemployment Rate", "kind": "rate", "unit": "%"}
        obs = [
            {"date": "2026-06-01", "value": 4.0},
            {"date": "2026-07-01", "value": 4.25},
        ]
        ind = macro._indicator_from_obs(spec, obs)
        assert ind["value"] == 4.25
        assert ind["change_pct"] == 0.25
        assert ind["period"] == "2026-07-01"

    def test_yoy_kind(self):
        spec = {"key": "core_cpi", "name": "Core CPI (YoY)", "kind": "yoy", "unit": "%"}
        obs = [
            {"date": "2023-01-01", "value": 100.0},
            {"date": "2023-02-01", "value": 100.0},
            {"date": "2024-01-01", "value": 110.0},
            {"date": "2024-02-01", "value": 121.0},
        ]
        ind = macro._indicator_from_obs(spec, obs)
        assert ind["value"] == 21.0
        assert ind["change_pct"] == 11.0


# ---------------------------------------------------------------------------
# FRED client (network-free)
# ---------------------------------------------------------------------------


class TestFredClient:
    def test_disabled_returns_none(self):
        assert macro.fetch_fred_series("DGS10") is None


# ---------------------------------------------------------------------------
# Series catalog + grouped panels
# ---------------------------------------------------------------------------


class TestMacroCatalog:
    def test_group_structure(self):
        from config.macro_catalog import MACRO_GROUPS

        ids = [g["id"] for g in MACRO_GROUPS]
        assert ids and len(ids) == len(set(ids))
        for g in MACRO_GROUPS:
            assert g["label"], "group %s missing label" % g["id"]
            assert g["series"], "group %s has no series" % g["id"]

    def test_series_keys_unique_across_catalog(self):
        from config.macro_catalog import MACRO_GROUPS

        keys = [s["key"] for g in MACRO_GROUPS for s in g["series"]]
        assert len(keys) == len(set(keys)), "duplicate series key across groups"

    def test_series_spec_fields(self):
        import re

        from config.macro_catalog import MACRO_GROUPS

        for g in MACRO_GROUPS:
            for s in g["series"]:
                assert re.fullmatch(r"[A-Z0-9]+", s["series"]), s
                assert s["kind"] in ("rate", "yoy", "m2"), s
                assert isinstance(s["unit"], str) and s["unit"]
                assert s.get("scale", 1.0) > 0
                if "years" in s:
                    assert s["years"] > 0

    def test_headline_group_is_legacy_map(self):
        from config.macro_catalog import MACRO_GROUPS

        assert MACRO_GROUPS[0]["id"] == "headline"
        assert macro.US_INDICATOR_MAP is MACRO_GROUPS[0]["series"]
        assert [s["key"] for s in macro.US_INDICATOR_MAP] == [
            "real_gdp", "unemployment", "core_cpi", "ppi", "retail_sales",
            "nominal_gdp", "m2", "productivity",
        ]


class TestSeriesGroup:
    @staticmethod
    def _group(group_id):
        from config.macro_catalog import MACRO_GROUPS

        return next(g for g in MACRO_GROUPS if g["id"] == group_id)

    def test_rows_have_kind_and_scale(self, monkeypatch):

        def fake_fetch(series_id, years=None):
            return [{"date": "2025-06-01", "value": 100000.0},
                    {"date": "2026-06-01", "value": 110000.0}]

        monkeypatch.setattr(macro, "fetch_fred_series", fake_fetch)
        payload = macro._load_series_group_live(self._group("labor"))
        assert payload["source"] == "fred"
        assert payload["group"] == "labor"
        rows = {r["key"]: r for r in payload["series"]}
        for r in payload["series"]:
            assert set(r) == {"key", "name", "value", "change_pct", "unit", "period", "kind"}
        # PAYEMS: rate kind + scale 0.001 → 110.0 M jobs, change +10.0
        assert rows["payrolls"]["value"] == pytest.approx(110.0)
        assert rows["payrolls"]["change_pct"] == pytest.approx(10.0)
        assert rows["payrolls"]["kind"] == "rate"

    def test_yoy_kind_row(self, monkeypatch):

        def fake_fetch(series_id, years=None):
            return [
                {"date": "2024-06-01", "value": 100.0},
                {"date": "2025-06-01", "value": 105.0},
                {"date": "2026-06-01", "value": 121.0},
            ]

        monkeypatch.setattr(macro, "fetch_fred_series", fake_fetch)
        payload = macro._load_series_group_live(self._group("inflation"))
        rows = {r["key"]: r for r in payload["series"]}
        assert rows["cpi"]["kind"] == "yoy"
        assert rows["cpi"]["value"] == pytest.approx(15.24, abs=0.01)  # 121/105 - 1
        assert rows["cpi"]["change_pct"] == pytest.approx(10.24, abs=0.01)  # vs 5.0 prior

    def test_partial_failure_mixed_with_null_row(self, monkeypatch):

        def fake_fetch(series_id, years=None):
            if series_id == "CPIAUCSL":
                raise RuntimeError("boom")
            return [{"date": "2026-06-01", "value": 5.0}]

        monkeypatch.setattr(macro, "fetch_fred_series", fake_fetch)
        payload = macro._load_series_group_live(self._group("inflation"))
        assert payload["source"] == "mixed"
        rows = {r["key"]: r for r in payload["series"]}
        assert len(payload["series"]) == 6  # failed slot stays in place
        assert rows["cpi"]["value"] is None
        # single obs → YoY not computable (None); rate-kind row still live
        assert rows["pce"]["value"] is None
        assert rows["median_cpi"]["value"] == pytest.approx(5.0)

    def test_all_fail_raises(self, monkeypatch):

        def boom(*a, **k):
            raise RuntimeError("boom")

        monkeypatch.setattr(macro, "fetch_fred_series", boom)
        with pytest.raises(RuntimeError):
            macro._load_series_group_live(self._group("liquidity"))

    def test_headline_group_delegates_to_us_indicators(self, monkeypatch):
        monkeypatch.setattr(
            macro, "_load_us_indicators_live",
            lambda: {"updated_at": "x", "source": "fred", "indicators": [
                {"key": "m2", "name": "M2 Money Supply", "value": 22.1,
                 "change_pct": 3.4, "unit": "T USD", "period": "2026-07-01"},
            ]},
        )
        macro._CACHE.drop("us_indicators")
        try:
            payload = macro.build_series_group("headline")
            assert payload["group"] == "headline"
            # conftest boots the embedded macro worker, whose first sweep can
            # repopulate the shared cache key between our drop and read — so
            # assert on the delegation contract, not on which loader won.
            assert payload["source"] in ("fred", "mixed")
            assert payload["updated_at"]
            m2_rows = [s for s in payload["series"] if s["key"] == "m2"]
            assert m2_rows and m2_rows[0]["kind"] == "m2"  # catalog kind applied
        finally:
            macro._CACHE.drop("us_indicators")

    def test_unknown_group(self):
        assert not macro.has_series_group("nope")
        with pytest.raises(KeyError):
            macro.build_series_group("nope")
        with pytest.raises(KeyError):
            macro.seed_series_group("nope")

    def test_seed_series_group(self):
        empty = macro.seed_series_group("inflation")
        assert empty["source"] == "seed"
        assert empty["series"] == []  # no fabricated data for non-headline groups
        head = macro.seed_series_group("headline")
        assert head["source"] == "seed"
        assert len(head["series"]) == 8
        assert all("kind" in r for r in head["series"])

    def test_series_groups_payload(self):
        payload = macro.series_groups_payload()
        assert payload["source"] == "catalog"
        ids = [g["id"] for g in payload["groups"]]
        assert ids == ["headline", "inflation", "labor", "housing", "rates",
                       "liquidity", "conditions"]
        head = payload["groups"][0]
        assert set(head) == {"id", "label", "series"}
        for row in head["series"]:
            assert set(row) == {"key", "name", "unit", "kind"}  # no value/period


# ---------------------------------------------------------------------------
# Economic calendar — ForexFactory primary, Finnhub fallback
# ---------------------------------------------------------------------------


class TestForexFactoryCalendar:
    @staticmethod
    def _fake_ff_response(rows):
        class FakeResp:
            def raise_for_status(self):
                pass

            def json(self):
                return rows

        return FakeResp()

    def _ff_rows(self):
        """Two-file payload: thisweek + nextweek, with noise rows."""
        d1 = (dt.date.today() + dt.timedelta(days=1)).isoformat()
        d2 = (dt.date.today() + dt.timedelta(days=2)).isoformat()
        d9 = (dt.date.today() + dt.timedelta(days=9)).isoformat()
        past = (dt.date.today() - dt.timedelta(days=1)).isoformat()
        far = (dt.date.today() + dt.timedelta(days=25)).isoformat()
        thisweek = [
            {"title": "CPI m/m", "country": "USD", "impact": "High",
             "date": f"{d1}T08:30:00-04:00", "forecast": "0.2%", "previous": "0.3%"},
            {"title": "Crude Oil Inventories", "country": "USD", "impact": "Medium",
             "date": f"{d2}T10:30:00-04:00", "previous": "1.2M"},
            {"title": "Retail Sales", "country": "USD", "impact": "Holiday",
             "date": f"{d2}T00:00:00-04:00"},  # holiday row → skipped
            {"title": "All-Day Event", "country": "USD", "impact": "Low",
             "date": d2},  # date-only → skipped
            {"title": "Old Event", "country": "USD", "impact": "High",
             "date": f"{past}T08:30:00-04:00"},  # before window → skipped
        ]
        nextweek = [
            {"title": "BOJ Rate Statement", "country": "JPY", "impact": "High",
             "date": f"{d9}T03:00:00+09:00"},
            {"title": "Far Beyond Window", "country": "EUR", "impact": "Medium",
             "date": f"{far}T10:00:00+02:00"},
        ]
        return [thisweek, nextweek]

    def test_ff_primary(self, monkeypatch):
        rows = self._ff_rows()

        def fake_get(url, **kw):
            if "thisweek" in url:
                return self._fake_ff_response(rows[0])
            return self._fake_ff_response(rows[1])

        monkeypatch.setattr(macro.requests, "get", fake_get)
        payload = macro._load_calendar_forexfactory(14)
        assert payload["source"] == "forexfactory"
        events = payload["events"]
        # 3 survive: CPI, Crude, BOJ (holiday/date-only/past/beyond-window skipped)
        assert len(events) == 3
        assert all(set(ev) == {"date", "time", "when", "currency", "region",
                               "name", "actual", "forecast", "previous", "impact"}
                   for ev in events)
        assert all(ev["impact"] in ("high", "medium") for ev in events)
        cpi = events[0]
        assert cpi["name"] == "CPI m/m"
        assert cpi["currency"] == "USD"
        assert cpi["region"] == "United States"
        assert len(cpi["time"]) == 5
        assert cpi["forecast"] == "0.2%"
        assert payload["events"] == sorted(events, key=lambda e: (e["date"], e["time"]))

    def test_ff_wrong_shape_raises(self, monkeypatch):
        monkeypatch.setattr(
            macro.requests, "get", lambda *a, **k: self._fake_ff_response({"economicCalendar": []}))
        with pytest.raises(RuntimeError):
            macro._load_calendar_forexfactory(14)

    def test_ff_failure_falls_back_to_finnhub(self, monkeypatch):
        finnhub_payload = {"economicCalendar": [
            {"time": "2030-01-01 08:30:00", "country": "US", "event": "Test Event",
             "actual": None, "estimate": "1.0", "prev": "2.0", "impact": "high"},
        ]}

        def fake_get(url, **kw):
            if "faireconomy" in url:
                raise RuntimeError("forexfactory down")
            return self._fake_ff_response(finnhub_payload)

        monkeypatch.setattr(macro.requests, "get", fake_get)
        monkeypatch.setenv("FINNHUB_API_KEY", "test-key")
        payload = macro._load_calendar_live(14)
        assert payload["source"] == "finnhub"
        assert payload["events"][0]["name"] == "Test Event"

    def test_both_fail_raises(self, monkeypatch):
        monkeypatch.delenv("FINNHUB_API_KEY", raising=False)

        def boom(*a, **k):
            raise RuntimeError("down")

        monkeypatch.setattr(macro.requests, "get", boom)
        with pytest.raises(RuntimeError):
            macro._load_calendar_live(14)


# ---------------------------------------------------------------------------
# WGB parsers — pinned against the REAL captured probes
# ---------------------------------------------------------------------------


class TestWgbParsers:
    def test_parse_wgb_table_cbrates_probe(self):
        data = _probe_json("probe_cbrates_v1_main.txt")
        rows = macro.parse_wgb_table(data.get("rates", ""))
        assert len(rows) == 75
        # header row must be rejected by the country-name guard
        header = rows[0]
        assert "Central Bank Rate" in header
        assert not macro._is_country_name("Country▴")
        countries = [
            macro._clean_country(r[1])
            for r in rows if len(r) >= 5 and macro._is_country_name(r[1])
        ]
        assert "Argentina" in countries
        assert len(countries) >= 60

    def test_parse_wgb_table_cds_probe(self):
        data = _probe_json("probe_cds_v1_main.txt")
        rows = macro.parse_wgb_table(data.get("table", ""))
        parsed = [
            r for r in rows
            if len(r) >= 4 and macro._is_country_name(r[1])
            and macro._parse_bp(r[3]) is not None
        ]
        assert len(parsed) == 30
        assert parsed[0][1] == "Sweden"
        assert macro._parse_bp(parsed[0][3]) == pytest.approx(6.69)

    def test_parse_wgb_table_yields_probe(self):
        data = _probe_json("probe_spread_v1_table-home.txt")
        rows = macro.parse_wgb_table(data.get("html", ""))
        parsed = [
            r for r in rows
            if len(r) >= 6 and macro._is_country_name(r[1])
            and macro._parse_pct(r[2]) is not None
        ]
        assert len(parsed) == 71
        assert parsed[0][1] == "Switzerland"
        assert macro._parse_pct(parsed[0][2]) == pytest.approx(0.378)

    def test_parse_wgb_table_inverse_probe(self):
        data = _probe_json("probe_inverse_v1_main.txt")
        rows = macro.parse_wgb_table(data.get("tableDetail", ""))
        parsed = [
            r for r in rows
            if len(r) >= 4 and macro._is_country_name(r[1])
            and macro._parse_bp(r[2]) is not None
        ]
        assert len(parsed) == 67
        assert parsed[0][1] == "Ukraine"
        assert macro._parse_bp(parsed[0][2]) == pytest.approx(-1242.5)

    def test_parse_wgb_table_simple(self):
        assert macro.parse_wgb_table("") == []
        assert macro.parse_wgb_table("<table><tr><td>a</td><td>b</td></tr></table>") == [["a", "b"]]

    def test_parse_pct_and_bp(self):
        assert macro._parse_pct("0.378%") == pytest.approx(0.378)
        assert macro._parse_pct("4.35 %") == pytest.approx(4.35)
        assert macro._parse_pct("-1.2%") == pytest.approx(-1.2)
        assert macro._parse_pct("n.a.") is None
        assert macro._parse_bp("-282.1 bp") == pytest.approx(-282.1)
        assert macro._parse_bp("0 bp") == 0.0
        assert macro._parse_bp("+25 bp") == pytest.approx(25.0)
        assert macro._parse_bp("n.a.") is None
        assert macro._parse_bp("") is None

    def test_clean_country(self):
        assert macro._clean_country("Sweden (*)") == "Sweden"
        assert macro._clean_country("  Peru  ") == "Peru"


# ---------------------------------------------------------------------------
# Live build_* pipelines — wgb_post_json / requests monkeypatched to probes
# ---------------------------------------------------------------------------


@pytest.fixture
def probe_wgb(monkeypatch):
    """Serve the captured WGB payloads from scratch/probe_*.txt."""
    routes = {
        "spread/v1/table-home": "probe_spread_v1_table-home.txt",
        "inverse/v1/main": "probe_inverse_v1_main.txt",
        "cbrates/v1/main": "probe_cbrates_v1_main.txt",
        "cds/v1/main": "probe_cds_v1_main.txt",
        "ratings/v1/main": "probe_ratings_v1_main.txt",
    }
    probes = {route: _probe_json(fn) for route, fn in routes.items()}
    calls = []

    def fake_wgb(route, referer=None):
        calls.append(route)
        if route not in probes:
            raise RuntimeError(f"no probe captured for {route}")
        return probes[route]

    monkeypatch.setattr(macro, "wgb_post_json", fake_wgb)
    return calls


class TestLiveBuilds:
    def test_build_sovereign_yields(self, probe_wgb):
        payload = macro._load_yields_live()
        assert payload["source"] == "wgb"
        assert len(payload["yields"]) == 71
        top = payload["yields"][0]
        assert set(top) == {"country", "code", "yield_10y", "vs_us_bp", "vs_ger_bp",
                            "yield_2y", "yield_5y", "curve"}
        assert set(top["curve"]) == {"spread_10_2_bp", "spread_5_2_bp", "spread_2_1_bp"}
        # sorted by 10Y descending
        assert payload["yields"] == sorted(
            payload["yields"], key=lambda r: r["yield_10y"] or 0.0, reverse=True)
        # 2Y = 10Y − (10Y−2Y) — inverse-derived math
        turk = next(r for r in payload["yields"] if r["country"] == "Turkey")
        assert turk["yield_10y"] == pytest.approx(35.11, abs=0.01)
        assert turk["yield_2y"] == pytest.approx(41.26, abs=0.01)  # 35.11 − (−615/100)
        # inversion detection: 8 inverted curves in the probe
        inverted = [r for r in payload["yields"]
                    if r["curve"].get("spread_10_2_bp") is not None
                    and r["curve"]["spread_10_2_bp"] < 0]
        assert len(inverted) == 8
        assert probe_wgb == ["spread/v1/table-home", "inverse/v1/main"]

    def test_build_us_indicators_seed_fallback(self):
        payload = macro.seed_us_indicators()
        assert payload["source"] == "seed"
        assert len(payload["indicators"]) == 8

    def test_build_central_bank_rates(self, probe_wgb):
        payload = macro._load_cbrates_live()
        assert payload["source"] == "wgb"
        assert len(payload["rates"]) == 13  # 12 from probe + Euro Area static supplement
        for row in payload["rates"]:
            assert set(row) == {"country", "code", "rate", "chg_bp", "updated"}
        by_name = {r["country"]: r for r in payload["rates"]}
        assert by_name["United States"]["rate"] == 3.75
        assert by_name["Euro Area"]["rate"] == 1.9  # CB_STATIC_SUPPLEMENT
        assert all(r["country"] in macro.MAJOR_CENTRAL_BANKS for r in payload["rates"])

    def test_build_cds_risk(self, probe_wgb):
        payload = macro._load_cds_live()
        assert payload["source"] == "wgb"
        assert len(payload["cds"]) == 30
        for row in payload["cds"]:
            assert set(row) == {"country", "code", "cds_bp", "tier"}
            assert row["tier"] in {"HIGH", "ELEVATED", "MED", "LOW"}
        assert payload["cds"] == sorted(payload["cds"], key=lambda r: r["cds_bp"], reverse=True)
        top = payload["cds"][0]
        assert top["country"] == "Russia" and top["tier"] == "HIGH"
        assert payload["cds"][-1]["country"] in ("Germany", "Sweden")

    def test_build_ratings(self, probe_wgb):
        payload = macro._load_ratings_live()
        assert payload["source"] == "wgb"
        assert len(payload["ratings"]) == 74
        for row in payload["ratings"]:
            assert set(row) == {"country", "agencies", "consensus", "tier"}
            assert set(row["agencies"]) == {"sp", "moodys", "fitch", "dbrs"}
        assert payload["ratings"] == sorted(
            payload["ratings"], key=lambda r: r["country"].lower())
        argentina = next(r for r in payload["ratings"] if r["country"] == "Argentina")
        assert argentina["consensus"] == "B-"
        assert argentina["tier"] == "high-spec"

    def test_build_calendar_live(self, monkeypatch):
        fin = _probe_json("probe_finnhub_calendar.json")

        class FakeResp:
            def raise_for_status(self):
                pass

            def json(self):
                return fin

        monkeypatch.setattr(macro.requests, "get", lambda *a, **k: FakeResp())
        monkeypatch.setenv("FINNHUB_API_KEY", "test-key")
        payload = macro._load_calendar_live(14)
        assert payload["source"] == "finnhub"
        assert len(payload["events"]) == 200  # capped
        for ev in payload["events"]:
            assert set(ev) == {"date", "time", "currency", "region", "name",
                               "actual", "forecast", "previous", "impact"}
            assert len(ev["time"]) == 5
        assert any(ev["impact"] == "high" for ev in payload["events"])
        assert any(ev["impact"] == "medium" for ev in payload["events"])
        assert payload["events"] == sorted(payload["events"], key=lambda e: (e["date"], e["time"]))


# ---------------------------------------------------------------------------
# Seed fallbacks + safe_build
# ---------------------------------------------------------------------------


class TestSeedFallbacks:
    def test_us_indicators_seed(self):
        payload = macro.seed_us_indicators()
        assert payload["source"] == "seed"
        assert len(payload["indicators"]) == 8
        assert [i["key"] for i in payload["indicators"]] == [
            "real_gdp", "unemployment", "core_cpi", "ppi", "retail_sales",
            "nominal_gdp", "m2", "productivity",
        ]

    def test_seed_counts(self):
        assert len(macro.seed_sovereign_yields()["yields"]) == 20
        assert len(macro.seed_central_bank_rates()["rates"]) == 13
        assert len(macro.seed_cds_risk()["cds"]) == 30
        assert len(macro.seed_ratings()["ratings"]) == 74

    def test_seed_calendar_window(self, fake_calendar_seed):
        payload = macro.seed_calendar(14)
        assert payload["source"] == "seed"
        cutoff = (dt.date.today() + dt.timedelta(days=14)).isoformat()
        assert len(payload["events"]) == 40
        assert all(e["date"] <= cutoff for e in payload["events"])
        # narrow window trims
        narrow = macro.seed_calendar(3)
        assert 0 < len(narrow["events"]) < 40


class TestSafeBuild:
    def test_falls_back_to_seed_on_failure(self, monkeypatch):
        def boom(refresh=False):
            raise RuntimeError("upstream down")

        payload = macro.safe_build(boom, macro.seed_cds_risk)
        assert payload["source"] == "seed"
        assert len(payload["cds"]) == 30

    def test_passes_refresh_through(self, monkeypatch):
        seen = []

        def ok(refresh=False):
            seen.append(refresh)
            return {"source": "wgb", "cds": []}

        macro.safe_build(ok, macro.seed_cds_risk, refresh=True)
        assert seen == [True]

    def test_live_result_wins(self, monkeypatch):
        def live(refresh=False):
            return {"source": "wgb", "cds": [{"country": "US", "code": "US",
                                              "cds_bp": 1.0, "tier": "LOW"}]}

        payload = macro.safe_build(live, macro.seed_cds_risk)
        assert payload["source"] == "wgb"


# ---------------------------------------------------------------------------
# ForexFactory release harvest (surprise-tracker feed)
# ---------------------------------------------------------------------------


class TestFfReleaseHarvest:
    def test_ff_release_rows_needs_both_sides(self):
        raw = [
            {"title": "CPI m/m", "country": "USD",
             "date": "2026-09-15T12:30:00+00:00", "actual": "0.3%",
             "forecast": "0.2%", "previous": "0.1%", "impact": "High"},
            {"title": "Future event", "country": "USD",
             "date": "2026-09-20T12:30:00+00:00", "actual": None,
             "forecast": "0.2%", "impact": "high"},          # no actual yet
            {"title": "No forecast", "country": "USD",
             "date": "2026-09-14T12:30:00+00:00", "actual": "1",
             "forecast": None, "impact": "high"},            # no forecast
            {"title": "Undated", "country": "USD", "date": "2026-09-14",
             "actual": "1", "forecast": "1", "impact": "high"},  # date-only
        ]
        rows = macro.ff_release_rows(raw)
        assert len(rows) == 1
        r = rows[0]
        assert r["event_key"] == "usd|cpi m/m"
        assert r["impact"] == "high"  # normalised lowercase
        assert r["previous"] == "0.1%"

    def test_fetch_ff_calendar_file_shape_guard(self, monkeypatch):
        class _Resp:
            def raise_for_status(self):
                pass

            def json(self):
                return {"economicCalendar": []}  # dict, not list

        monkeypatch.setattr(macro.requests, "get", lambda *a, **k: _Resp())
        with pytest.raises(RuntimeError):
            macro.fetch_ff_calendar_file("ff_calendar_thisweek.json")

    def test_fetch_ff_calendar_file_404_is_none(self, monkeypatch):
        import requests as rq

        class _NotFound:
            status_code = 404

            def raise_for_status(self):
                raise rq.HTTPError("404", response=self)

        monkeypatch.setattr(macro.requests, "get", lambda *a, **k: _NotFound())
        assert macro.fetch_ff_calendar_file("ff_calendar_nextweek.json") is None
