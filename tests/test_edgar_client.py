"""EDGAR adapter tests — synthetic companyfacts payloads, no network.

Contracts pinned: tag fallback order, annual/quarter extraction, TTM only
when four consecutive quarters exist, restatement dedupe (latest filed
wins), IFRS taxonomy detection, CIK resolution from the cached map, and
honest unconfigured behavior.
"""

from __future__ import annotations

import json

import pytest

from data import edgar_client as ec


def _fact(val: float, start: str, end: str, form: str = "10-K",
          filed: str = "2025-02-01", accn: str = "0000000001-25-000001") -> dict:
    return {"val": val, "start": start, "end": end, "form": form,
            "filed": filed, "accn": accn, "fy": int(end[:4]), "fp": "FY"}


def _companyfacts(revenue: list[dict], assets: list[dict], *, taxonomy: str = "us-gaap",
                  extra: dict | None = None) -> dict:
    raw = {
        "cik": 1234567,
        "entityName": "Test Co",
        "facts": {
            taxonomy: {
                "RevenueFromContractWithCustomerExcludingAssessedTax": {
                    "label": "Revenue", "units": {"USD": revenue}
                },
                "Assets": {"label": "Assets", "units": {"USD": assets}},
            }
        },
    }
    if extra:
        raw["facts"][taxonomy].update(extra)
    return raw


class TestDistillFacts:
    def test_annual_and_instant_extraction(self):
        revenue = [
            _fact(500, "2024-01-01", "2024-12-31"),
            _fact(440, "2023-01-01", "2023-12-31", filed="2024-02-01"),
            _fact(400, "2022-01-01", "2022-12-31", filed="2023-02-01"),
        ]
        assets = [
            _fact(600, "", "2024-12-31"),
            _fact(560, "", "2023-12-31", filed="2024-02-01"),
        ]
        out = ec.distill_facts(_companyfacts(revenue, assets))
        assert out["taxonomy"] == "us-gaap"
        assert out["ifrs"] is False
        assert out["entity_name"] == "Test Co"
        assert out["vintage"] == "2025-02-01"
        rev = out["metrics"]["revenue"]
        assert [p["val"] for p in rev["annual"]] == [400, 440, 500]
        assert rev["annual"][-1]["end"] == "2024-12-31"
        inst = out["metrics"]["total_assets"]
        assert inst["annual"][-1]["val"] == 600
        assert inst["latest"]["val"] == 600

    def test_ttm_from_four_consecutive_quarters(self):
        quarters = [
            _fact(90, "2024-01-01", "2024-03-31", form="10-Q", filed="2024-05-01"),
            _fact(95, "2024-04-01", "2024-06-30", form="10-Q", filed="2024-08-01"),
            _fact(100, "2024-07-01", "2024-09-30", form="10-Q", filed="2024-11-01"),
            _fact(110, "2024-10-01", "2024-12-31", form="10-K", filed="2025-02-01"),
        ]
        assets = [_fact(600, "", "2024-12-31")]
        out = ec.distill_facts(_companyfacts(quarters, assets))
        assert out["metrics"]["revenue"]["ttm"] == pytest.approx(395.0)

    def test_ttm_withheld_when_quarters_not_consecutive(self):
        quarters = [
            _fact(90, "2024-01-01", "2024-03-31", form="10-Q", filed="2024-05-01"),
            _fact(95, "2024-04-01", "2024-06-30", form="10-Q", filed="2024-08-01"),
            _fact(100, "2024-07-01", "2024-09-30", form="10-Q", filed="2024-11-01"),
            # gap: next reported quarter is a year later
            _fact(110, "2025-10-01", "2025-12-31", form="10-K", filed="2026-02-01"),
        ]
        assets = [_fact(600, "", "2024-12-31")]
        out = ec.distill_facts(_companyfacts(quarters, assets))
        assert out["metrics"]["revenue"]["ttm"] is None

    def test_restatement_dedupe_keeps_latest_filed(self):
        revenue = [
            _fact(500, "2024-01-01", "2024-12-31", filed="2025-02-01"),
            _fact(505, "2024-01-01", "2024-12-31", filed="2025-06-01"),  # restated
        ]
        assets = [_fact(600, "", "2024-12-31")]
        out = ec.distill_facts(_companyfacts(revenue, assets))
        assert out["metrics"]["revenue"]["annual"][-1]["val"] == 505

    def test_tag_fallback_order(self):
        """Primary tag absent → first fallback used."""
        revenue = [
            _fact(500, "2024-01-01", "2024-12-31"),
        ]
        assets = [_fact(600, "", "2024-12-31")]
        raw = _companyfacts(revenue, assets)
        del raw["facts"]["us-gaap"]["RevenueFromContractWithCustomerExcludingAssessedTax"]
        raw["facts"]["us-gaap"]["Revenues"] = {"label": "R", "units": {"USD": revenue}}
        out = ec.distill_facts(raw)
        assert out["metrics"]["revenue"]["tag"] == "Revenues"

    def test_ifrs_taxonomy_detected(self):
        revenue = [_fact(500, "2024-01-01", "2024-12-31")]
        assets = [_fact(600, "", "2024-12-31")]
        raw = _companyfacts(revenue, assets, taxonomy="ifrs-full")
        out = ec.distill_facts(raw)
        assert out["taxonomy"] == "ifrs-full"
        assert out["ifrs"] is True

    def test_ifrs_tag_names_distill(self):
        """IFRS filers (20-F/40-F: TSM, ASML, SHEL…) report under ifrs-full
        with different element names — the shared TAG_MAP must match them."""
        raw = {
            "cik": 1234567,
            "entityName": "IFRS Co",
            "facts": {"ifrs-full": {
                "Revenue": {"label": "R", "units": {"USD": [
                    _fact(500, "2024-01-01", "2024-12-31", form="20-F")]}},
                "ProfitLoss": {"label": "PL", "units": {"USD": [
                    _fact(80, "2024-01-01", "2024-12-31", form="20-F")]}},
                "CashFlowsFromUsedInOperatingActivities": {"label": "CFO", "units": {"USD": [
                    _fact(120, "2024-01-01", "2024-12-31", form="20-F")]}},
                "Assets": {"label": "A", "units": {"USD": [
                    _fact(600, "", "2024-12-31", form="20-F")]}},
                "Equity": {"label": "EQ", "units": {"USD": [
                    _fact(380, "", "2024-12-31", form="20-F")]}},
                "CostOfSales": {"label": "COGS", "units": {"USD": [
                    _fact(280, "2024-01-01", "2024-12-31", form="20-F")]}},
            }},
        }
        out = ec.distill_facts(raw)
        m = out["metrics"]
        assert m["revenue"]["tag"] == "Revenue"
        assert m["revenue"]["annual"][-1]["val"] == 500
        assert m["net_income"]["annual"][-1]["val"] == 80
        assert m["cfo"]["annual"][-1]["val"] == 120
        assert m["equity"]["latest"]["val"] == 380
        assert m["cogs"]["annual"][-1]["val"] == 280

    def test_us_gaap_preferred_when_taxonomy_has_both(self):
        """A filer presenting both shapes keeps the us-gaap reading."""
        revenue = [_fact(500, "2024-01-01", "2024-12-31")]
        assets = [_fact(600, "", "2024-12-31")]
        raw = _companyfacts(revenue, assets)
        raw["facts"]["ifrs-full"] = {
            "Revenue": {"label": "R", "units": {"USD": [
                _fact(999, "2024-01-01", "2024-12-31")]}}
        }
        out = ec.distill_facts(raw)
        assert out["taxonomy"] == "us-gaap"
        assert out["metrics"]["revenue"]["annual"][-1]["val"] == 500

    def test_companyfacts_404_is_no_data_not_outage(self, monkeypatch):
        """ETFs/trusts have a CIK but no XBRL companyfacts — the 404 must
        carry EdgarNoData so the router can answer 'unsupported asset'
        instead of a 502."""
        monkeypatch.setenv("RESEARCH_EDGAR_USER_AGENT", "Test admin@test.com")

        class _Resp:
            status_code = 404

            def raise_for_status(self):
                raise RuntimeError("should not be reached")

        monkeypatch.setattr(ec.requests, "get", lambda *a, **k: _Resp())

        def _cik(symbol, **k):
            return 9876543

        monkeypatch.setattr(ec, "resolve_cik", _cik)
        with pytest.raises(ec.EdgarNoData):
            ec.get_distilled_facts("SPY")

    def test_ytd_quarters_do_not_pollute_annual(self):
        """A 9-month cumulative 10-Q period must not be read as annual."""
        revenue = [
            _fact(300, "2024-01-01", "2024-09-30", form="10-Q", filed="2024-11-01"),
        ]
        assets = [_fact(600, "", "2024-09-30")]
        out = ec.distill_facts(_companyfacts(revenue, assets))
        # nothing usable: the metric is dropped entirely, never half-fabricated
        assert "revenue" not in out["metrics"]

    def test_capex_sign_normalized(self):
        """Payments-to-acquire tags are outflow-positive by definition, but a
        minority of filers tag signed negatives — FCF math must not invert."""
        revenue = [_fact(500, "2024-01-01", "2024-12-31")]
        assets = [_fact(600, "", "2024-12-31")]
        capex = [
            _fact(-12.0, "2024-01-01", "2024-12-31"),
            _fact(-9.0, "2023-01-01", "2023-12-31", filed="2024-02-01"),
        ]
        raw = _companyfacts(revenue, assets,
                            extra={"PaymentsToAcquirePropertyPlantAndEquipment":
                                   {"label": "Capex", "units": {"USD": capex}}})
        out = ec.distill_facts(raw)
        node = out["metrics"]["capex"]
        assert [p["val"] for p in node["annual"]] == [9.0, 12.0]

    def test_empty_facts_yield_empty_metrics(self):
        out = ec.distill_facts({"cik": 1, "entityName": "X", "facts": {}})
        assert out["metrics"] == {}
        assert out["vintage"] == ""


class TestResolveCik:
    def test_cached_ticker_row_resolves(self):
        import datetime as dt
        from core.utils import db_connection

        ec._ensure_tables()
        now = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        with db_connection() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO edgar_tickers (ticker, cik, title, refreshed_at) "
                "VALUES ('STRO', 1234567, 'Strong Co', ?)", (now,))
        assert ec.resolve_cik("STRO") == 1234567

    def test_case_insensitive(self):
        assert ec.resolve_cik("stro") == 1234567

    def test_unknown_symbol_returns_none(self, monkeypatch):
        def _empty_map(*_a, **_k):
            return {}  # upstream reachable but symbol absent
        monkeypatch.setattr(ec, "_get_json", _empty_map)
        assert ec.resolve_cik("NOPE") is None


class TestUnconfigured:
    def test_user_agent_required(self, monkeypatch):
        monkeypatch.delenv("RESEARCH_EDGAR_USER_AGENT", raising=False)
        assert ec.is_configured() is False
        with pytest.raises(ec.EdgarUnconfigured):
            ec.user_agent()

    def test_configured_when_env_set(self, monkeypatch):
        monkeypatch.setenv("RESEARCH_EDGAR_USER_AGENT", "Test admin@test.com")
        assert ec.is_configured() is True

    def test_resolve_cik_surfaces_unconfigured(self, monkeypatch):
        """Missing UA is a config error: it must raise EdgarUnconfigured, never swallow silently."""
        monkeypatch.delenv("RESEARCH_EDGAR_USER_AGENT", raising=False)
        with pytest.raises(ec.EdgarUnconfigured):
            ec.resolve_cik("AAPL")


class TestCacheRoundtrip:
    def test_distilled_payload_is_json_serializable(self):
        revenue = [_fact(500, "2024-01-01", "2024-12-31")]
        assets = [_fact(600, "", "2024-12-31")]
        out = ec.distill_facts(_companyfacts(revenue, assets))
        blob = json.dumps(out)
        assert json.loads(blob)["metrics"]["revenue"]["annual"][-1]["val"] == 500
