"""Network-free unit tests for `workers/macro_worker.py` (macro builders monkeypatched)."""
from __future__ import annotations

import pytest

import workers.macro_worker as mw


@pytest.fixture
def recorded(monkeypatch):
    """Patch every macro builder; record call args; all succeed."""
    calls = []

    def fake_group(group_id, refresh=False):
        calls.append(("group:" + group_id, refresh))

    def fake_calendar(days, refresh=False):
        calls.append(("calendar", refresh, days))

    def simple(name):
        def _builder(refresh=False):
            calls.append((name, refresh))

        return _builder

    monkeypatch.setattr("core.macro_helpers.build_series_group", fake_group)
    monkeypatch.setattr("core.macro_helpers.build_calendar", fake_calendar)
    monkeypatch.setattr("core.macro_helpers.build_sovereign_yields", simple("yields"))
    monkeypatch.setattr("core.macro_helpers.build_central_bank_rates", simple("cb_rates"))
    monkeypatch.setattr("core.macro_helpers.build_cds_risk", simple("cds"))
    monkeypatch.setattr("core.macro_helpers.build_ratings", simple("ratings"))
    monkeypatch.setattr(mw, "harvest_release_actuals", lambda: calls.append(("releases",)))
    return calls


class TestRunMacroSweep:
    def test_forces_groups_and_calendar_natural_wgb(self, recorded):
        summary = mw.run_macro_sweep()
        by_name = {c[0]: c for c in recorded}

        # 7 FRED groups, all force-refreshed
        groups = [c for c in recorded if c[0].startswith("group:")]
        assert len(groups) == 7
        assert all(c[1] is True for c in groups)
        assert {c[0] for c in groups} == {
            "group:headline", "group:inflation", "group:labor", "group:housing",
            "group:rates", "group:liquidity", "group:conditions",
        }
        # calendar forced, on the window the UI uses
        assert by_name["calendar"] == ("calendar", True, 14)
        # WGB datasets: natural refresh (refresh=False → TTL-gated)
        for name in ("yields", "cb_rates", "cds", "ratings"):
            assert by_name[name][1] is False
        assert set(summary.values()) == {"ok"}
        assert len(summary) == 13  # 7 groups + calendar + releases + 4 WGB sets

    def test_failure_does_not_abort_sweep(self, monkeypatch):
        calls = []

        def fake_group(group_id, refresh=False):
            calls.append(group_id)
            if group_id == "housing":
                raise RuntimeError("upstream down")

        def ok(name):
            def _builder(refresh=False):
                calls.append(name)

            return _builder

        monkeypatch.setattr("core.macro_helpers.build_series_group", fake_group)
        monkeypatch.setattr("core.macro_helpers.build_calendar", lambda *a, **k: calls.append("calendar"))
        monkeypatch.setattr("core.macro_helpers.build_sovereign_yields", ok("yields"))
        monkeypatch.setattr("core.macro_helpers.build_central_bank_rates", ok("cb_rates"))
        monkeypatch.setattr("core.macro_helpers.build_cds_risk", ok("cds"))
        monkeypatch.setattr("core.macro_helpers.build_ratings", ok("ratings"))
        monkeypatch.setattr(mw, "harvest_release_actuals", ok("releases"))

        summary = mw.run_macro_sweep()
        assert summary["group:housing"] == "failed"
        assert summary["group:rates"] == "ok"          # later group still ran
        assert summary["calendar"] == "ok"             # calendar still ran
        assert all(summary[n] == "ok" for n in ("yields", "cb_rates", "cds",
                                                "ratings", "releases"))
        assert "housing" not in calls[1:] or calls.count("housing") == 1

    def test_harvest_failure_reports_failed(self, monkeypatch):
        monkeypatch.setattr("core.macro_helpers.build_series_group",
                            lambda *a, **k: None)
        monkeypatch.setattr("core.macro_helpers.build_calendar", lambda *a, **k: None)
        for name in ("build_sovereign_yields", "build_central_bank_rates",
                     "build_cds_risk", "build_ratings"):
            monkeypatch.setattr(f"core.macro_helpers.{name}", lambda *a, **k: None)

        def _boom():
            raise RuntimeError("forexfactory down")

        monkeypatch.setattr(mw, "harvest_release_actuals", _boom)
        summary = mw.run_macro_sweep()
        assert summary["releases"] == "failed"
        assert summary["calendar"] == "ok"  # the sweep itself survived


class TestReleaseHarvest:
    def test_harvest_pulls_both_weekly_files(self, monkeypatch):
        import core.macro_helpers as macro
        from data import macro_market_data as mmd

        pulled, stored = [], []

        def _fake_fetch(name):
            pulled.append(name)
            return [{"title": "CPI m/m", "country": "USD",
                     "date": "2026-09-15T12:30:00+00:00", "actual": "0.3%",
                     "forecast": "0.2%", "previous": "0.1%", "impact": "High"},
                    {"title": "Undated", "country": "USD", "date": "2026-09-15",
                     "actual": "1", "forecast": "1", "impact": "high"}]

        def _fake_capture(rows):
            stored.extend(rows)
            return len(rows)

        monkeypatch.setattr(macro, "fetch_ff_calendar_file", _fake_fetch)
        monkeypatch.setattr(mmd, "capture_releases", _fake_capture)
        assert mw.harvest_release_actuals() == 2  # both weekly files, one row each
        assert pulled == list(macro.FOREXFACTORY_FILES)
        assert [r["event_key"] for r in stored] == ["usd|cpi m/m"] * 2
        assert stored[0]["impact"] == "high"  # normalised
        assert stored[0]["previous"] == "0.1%"


class TestKnobs:
    def test_interval_clamped(self, monkeypatch):
        monkeypatch.setenv("MACRO_REFRESH_INTERVAL", "60")
        assert mw._interval() == 300          # floor enforces minimum cadence
        monkeypatch.setenv("MACRO_REFRESH_INTERVAL", "7200")
        assert mw._interval() == 7200

    def test_interval_junk_falls_back_to_default(self, monkeypatch):
        monkeypatch.setenv("MACRO_REFRESH_INTERVAL", "abc")
        assert mw._interval() == 3600

    def test_enabled_default_and_kill_switch(self, monkeypatch):
        monkeypatch.delenv("MACRO_REFRESH_ENABLED", raising=False)
        assert mw._enabled() is True
        for val in ("0", "false", "no"):
            monkeypatch.setenv("MACRO_REFRESH_ENABLED", val)
            assert mw._enabled() is False
