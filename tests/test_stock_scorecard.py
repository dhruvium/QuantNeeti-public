"""Deterministic equity scorecard golden tests across issuer archetypes."""

from __future__ import annotations

import math

import pytest

from core import stock_scorecard as sc
from config.research_config import RESEARCH_CONFIG as CFG


# fixture builders

def _pt(end: str, val: float, filed: str = "2025-02-01") -> dict:
    return {"end": end, "val": val, "accn": "0000000001-25-000001", "filed": filed}


def _dur(y1: float, y0: float, ttm: float | None = None) -> dict:
    return {
        "annual": [_pt("2023-12-31", y0), _pt("2024-12-31", y1)],
        "quarters": [],
        "ttm": ttm,
        "tag": "Test",
    }


def _inst(y1: float, y0: float) -> dict:
    return {
        "annual": [_pt("2023-12-31", y0), _pt("2024-12-31", y1)],
        "latest": _pt("2025-09-30", y1, filed="2025-11-01"),
        "tag": "Test",
    }


def strong_facts() -> dict:
    """Compounder. Hand-worked expectations:
    F = 9 (all nine Piotroski tests pass)
    Z = 1.2(150/600) + 1.4(300/600) + 3.3(90/600) + 0.6(1800/220) + 500/600
      = 7.24 (safe)
    M ≈ −2.79 (low)  [indices: DSRI 0.917, GMI 0.930, AQI 1.000, SGI 1.136,
                      DEPI 0.952, SGAI 1.042, TATA −0.067, LVGI 0.978]
    """
    return {
        "taxonomy": "us-gaap", "ifrs": False, "entity_name": "Strong Co",
        "vintage": "2025-02-01",
        "metrics": {
            "revenue": _dur(500, 440), "cogs": _dur(280, 260),
            "gross_profit": _dur(220, 180), "operating_income": _dur(90, 70),
            "net_income": _dur(70, 55), "cfo": _dur(110, 85),
            "capex": _dur(25, 20), "depreciation": _dur(20, 18),
            "sga": _dur(60, 55), "interest_expense": _dur(5, 5),
            "income_tax": _dur(12, 8), "pretax_income": _dur(82, 63),
            "sbc": _dur(5, 4), "shares_basic": _inst(100, 100),
            "shares_diluted": _dur(102, 101, ttm=102),
            "total_assets": _inst(600, 560), "current_assets": _inst(250, 230),
            "current_liabilities": _inst(100, 95), "total_liabilities": _inst(220, 210),
            "retained_earnings": _inst(300, 250), "equity": _inst(380, 350),
            "ppe_net": _inst(200, 190), "receivables": _inst(50, 48),
            "cash": _inst(80, 70), "debt_lt": _inst(60, 60), "debt_st": _inst(10, 10),
        },
    }


def distressed_facts() -> dict:
    """Decliner. Hand-worked: F = 2, Z ≈ 0.04 (distress), M ≈ −2.17 (watch)."""
    return {
        "taxonomy": "us-gaap", "ifrs": False, "entity_name": "Distress Co",
        "vintage": "2025-02-01",
        "metrics": {
            "revenue": _dur(200, 220), "gross_profit": _dur(30, 45),
            "operating_income": _dur(-20, -5), "net_income": _dur(-30, -10),
            "cfo": _dur(5, 10), "capex": _dur(5, 5), "depreciation": _dur(15, 15),
            "sga": _dur(40, 40), "interest_expense": _dur(18, 15),
            "shares_basic": _inst(110, 100),
            "total_assets": _inst(400, 430), "current_assets": _inst(90, 110),
            "current_liabilities": _inst(130, 120), "total_liabilities": _inst(350, 340),
            "retained_earnings": _inst(-80, -50), "equity": _inst(50, 90),
            "ppe_net": _inst(200, 210), "receivables": _inst(60, 40),
            "cash": _inst(10, 15), "debt_lt": _inst(200, 190), "debt_st": _inst(20, 15),
        },
    }


def manipulator_facts() -> dict:
    """Engineered earnings games: receivables spike, margin collapse, income
    far above cash flow. Hand-worked: M ≈ +0.40 → elevated (> −1.78)."""
    return {
        "taxonomy": "us-gaap", "ifrs": False, "entity_name": "Manip Co",
        "vintage": "2025-02-01",
        "metrics": {
            "revenue": _dur(300, 250), "gross_profit": _dur(60, 100),
            "operating_income": _dur(30, 25), "net_income": _dur(40, 30),
            "cfo": _dur(5, 20), "capex": _dur(10, 10), "depreciation": _dur(10, 10),
            "sga": _dur(20, 15), "interest_expense": _dur(2, 2),
            "shares_basic": _inst(100, 100),
            "total_assets": _inst(250, 230), "current_assets": _inst(120, 110),
            "current_liabilities": _inst(50, 45), "total_liabilities": _inst(120, 110),
            "retained_earnings": _inst(60, 40), "equity": _inst(130, 120),
            "ppe_net": _inst(80, 85), "receivables": _inst(90, 30),
            "cash": _inst(20, 25), "debt_lt": _inst(30, 30), "debt_st": _inst(0, 0),
        },
    }


def rising_candles(n: int = 300, start: float = 100.0, drift: float = 0.001,
                   end_price: float | None = None) -> list[dict]:
    """Deterministic wiggle around a trend; optionally rescaled so the final
    close equals ``end_price`` (keeps price × shares consistent with the
    fixture's market cap — P/E math must see a coherent price)."""
    out = []
    price = start
    for i in range(n):
        wiggle = 0.004 * math.sin(i * 0.7) + 0.002 * math.cos(i * 0.31)
        price = price * (1 + drift + wiggle)
        out.append({"date": f"2026-{(i // 28) % 12 + 1:02d}-{i % 28 + 1:02d}",
                    "close": round(price, 4)})
    if end_price is not None and out and out[-1]["close"] > 0:
        factor = end_price / out[-1]["close"]
        for bar in out:
            bar["close"] = round(bar["close"] * factor, 6)
    return out


def _profile(symbol: str, sector: str, mktcap: float, beta: float = 1.0) -> dict:
    return {"symbol": symbol, "sector": sector, "industry": "Widgets",
            "market_cap": mktcap, "beta": beta, "shares_outstanding": 100}


# forensic goldens

def test_strong_company_golden():
    card = sc.compute_scorecard(
        strong_facts(), _profile("STRO", "Technology", 1800.0, 1.1), rising_candles(end_price=18.0))
    assert card["quality"] == {"value": 9, "band": "strong", "status": "ok",
                               "note": ""}
    assert card["distress"]["value"] == pytest.approx(7.24, abs=0.02)
    assert card["distress"]["band"] == "safe"
    assert card["manipulation"]["value"] == pytest.approx(-2.79, abs=0.02)
    assert card["manipulation"]["band"] == "low"


def test_distressed_company_golden():
    card = sc.compute_scorecard(
        distressed_facts(), _profile("DSTR", "Consumer Cyclical", 40.0, 1.5),
        rising_candles(n=300, drift=-0.002, end_price=0.40))
    assert card["quality"]["value"] == 2
    assert card["quality"]["band"] == "weak"
    assert card["distress"]["value"] == pytest.approx(0.0, abs=0.02)
    assert card["distress"]["band"] == "distress"
    assert card["manipulation"]["value"] == pytest.approx(-2.17, abs=0.03)
    assert card["manipulation"]["band"] == "watch"
    assert card["underwriting_score"]["value"] is not None
    assert card["underwriting_score"]["value"] < 35
    assert card["underwriting_score"]["deductions"], "visible deductions required"


def test_manipulator_flagged():
    card = sc.compute_scorecard(
        manipulator_facts(), _profile("MNIP", "Technology", 900.0), rising_candles())
    assert card["manipulation"]["value"] == pytest.approx(0.40, abs=0.05)
    assert card["manipulation"]["band"] == "elevated"


def test_m_score_requires_two_annuals():
    facts = strong_facts()
    facts["metrics"]["receivables"]["annual"] = facts["metrics"]["receivables"]["annual"][-1:]
    out = sc.beneish_m(facts, "standard")
    assert out["status"] == "unavailable"
    assert "two consecutive" in out["note"]


# issuer compatibility

def test_bank_gets_honest_degradation():
    card = sc.compute_scorecard(
        strong_facts(), _profile("BNK", "Financial Services", 1800.0), rising_candles())
    assert card["issuer_type"] == "financial"
    assert card["distress"]["status"] == "unavailable"
    assert "financial" in card["distress"]["note"]
    assert card["manipulation"]["status"] == "unavailable"
    assert card["quality"]["status"] == "partial"
    assert "subset" in card["quality"]["note"]
    assert card["valuation"]["multiples"]["ev_ebitda"]["status"] == "unavailable"
    # too little applicable evidence → composite withheld, never fabricated
    assert card["underwriting_score"]["value"] is None
    assert card["compat_note"]


def test_reit_gets_honest_degradation():
    card = sc.compute_scorecard(
        strong_facts(), _profile("RRT", "Real Estate", 1800.0), rising_candles())
    assert card["issuer_type"] == "reit"
    assert "P/FFO" in card["valuation"]["multiples"]["pe_ttm"]["note"]
    assert card["valuation"]["implied_growth"]["status"] == "unavailable"


def test_pre_revenue_biotech():
    facts = strong_facts()
    facts["metrics"]["revenue"] = _dur(0.0, 0.0)
    card = sc.compute_scorecard(
        facts, {"symbol": "BIOX", "sector": "Healthcare",
                "industry": "Biotechnology", "market_cap": 500.0, "beta": 1.2},
        rising_candles())
    assert card["issuer_type"] == "pre_revenue"
    assert card["distress"]["status"] == "unavailable"
    # cash runway: 80 cash / 60 sga ≈ 1.3 years
    assert card["context"]["cash_runway_years"] == pytest.approx(1.3, abs=0.05)


def test_ifrs_filer_detected():
    facts = strong_facts()
    facts["ifrs"] = True
    facts["taxonomy"] = "ifrs-full"
    card = sc.compute_scorecard(
        facts, _profile("IFSA", "Technology", 1800.0), rising_candles())
    assert card["issuer_type"] == "ifrs"
    assert card["compat_note"].startswith("IFRS filer")


def test_utility_uses_z_double_prime():
    card = sc.compute_scorecard(
        strong_facts(), _profile("UTL", "Utilities", 1800.0, 0.5), rising_candles())
    assert card["issuer_type"] == "utility"
    assert "Z″" in card["distress"]["note"] or "Z\"" in card["distress"]["note"]


# reverse DCF + scenarios

def test_reverse_dcf_round_trip():
    """DCF at the solved implied growth must reproduce the market cap."""
    facts = strong_facts()
    out = sc.reverse_dcf(facts, 1800.0, 1.1, "standard", CFG["rf_default"], price=18.0)
    assert out["status"] == "ok"
    g = out["value"]
    a = out["scenarios"]["assumptions"]
    pv = sc._dcf_value(a["fcf_base"], g, a["wacc"], a["growth_years"],
                       a["fade_years"], a["terminal_growth"])
    assert pv == pytest.approx(1800.0, rel=0.01)
    # per-share scenarios: bull > base > bear, base ≈ last price by construction
    s = out["scenarios"]
    assert s["bull"]["per_share"] > s["base"]["per_share"] > s["bear"]["per_share"]
    assert s["base"]["per_share"] == pytest.approx(18.0, rel=0.02)
    assert s["base"]["pct_vs_last"] == pytest.approx(0.0, abs=0.5)


def test_scenarios_are_per_share_never_firm_dollars():
    """Raw firm-level dollars ($trillions) must never reach the card."""
    card = sc.compute_scorecard(
        strong_facts(), _profile("STRO", "Technology", 1800.0, 1.1),
        rising_candles(end_price=18.0))
    s = card["valuation"]["scenarios"]
    assert s is not None
    for key in ("bear", "base", "bull"):
        assert set(s[key]) == {"per_share", "pct_vs_last"}
        assert s[key]["per_share"] < 1000  # a share price, not a firm value
    assert -100 < s[key]["pct_vs_last"] < 100


def test_reverse_dcf_unsolvable_price_has_growth_ladder():
    out = sc.reverse_dcf(strong_facts(), 5_000_000.0, 1.1, "standard", 0.042,
                         price=18.0)
    assert out["status"] == "unavailable"
    assert "solvable range" in out["note"]
    ladder = out["growth_ladder"]
    assert [step["growth"] for step in ladder] == [0.0, 0.05, 0.10, 0.15, 0.20]
    prices = [step["per_share"] for step in ladder]
    assert prices == sorted(prices)  # more growth → worth more
    assert all(step["pct_vs_last"] is not None for step in ladder)


def test_negative_fcf_unavailable():
    facts = strong_facts()
    facts["metrics"]["cfo"] = _dur(-50, -40)
    out = sc.reverse_dcf(facts, 1800.0, 1.1, "standard", 0.042)
    assert out["status"] == "unavailable"
    assert "negative" in out["note"]


# checklist + score transparency

def test_score_is_deduction_transparent():
    card = sc.compute_scorecard(
        strong_facts(), _profile("STRO", "Technology", 1800.0, 1.1), rising_candles(end_price=18.0))
    score = card["underwriting_score"]
    assert score["value"] == 100
    assert score["deductions"] == []
    # every checklist item is pass/fail/na with a human detail
    for item in card["checklist"]:
        assert item["status"] in {"pass", "fail", "na"}
        assert item["detail"]


def test_checklist_categories_present():
    card = sc.compute_scorecard(
        strong_facts(), _profile("STRO", "Technology", 1800.0, 1.1), rising_candles(end_price=18.0))
    cats = {i["category"] for i in card["checklist"]}
    # no signals passed -> positioning items are na but still carry the category
    assert cats == {"business_quality", "fragility", "price", "positioning"}
    # timing is context, never a scored category
    assert "timing" not in cats
    # the Phase-1 items are present and honest without signal data
    by_item = {i["item"]: i for i in card["checklist"]}
    assert by_item["insider_net_flow"]["status"] == "na"
    assert by_item["short_interest"]["status"] == "na"


def test_failing_items_drive_score_down_with_visible_deductions():
    card = sc.compute_scorecard(
        manipulator_facts(), _profile("MNIP", "Technology", 5000.0), rising_candles(end_price=50.0))
    score = card["underwriting_score"]
    if score["value"] is not None:
        failed = [i for i in card["checklist"] if i["status"] == "fail"]
        assert len(score["deductions"]) == len(failed)
        assert score["value"] < 100


# engine multiples

def test_multiples_engine_computed():
    card = sc.compute_scorecard(
        strong_facts(), _profile("STRO", "Technology", 1800.0, 1.1), rising_candles(end_price=18.0))
    m = card["valuation"]["multiples"]
    # P/E on the diluted EPS basis: 18 / (70/102) ≈ 26.2 vs Tech p75 38
    assert m["pe_ttm"]["value"] == pytest.approx(26.2, abs=0.15)
    assert m["pe_ttm"]["band"] == "fair"
    # FCF = 110 − 25 = 85 → yield 4.72% vs Tech quartiles (inverted bands)
    assert m["fcf_yield"]["value"] == pytest.approx(4.72, abs=0.02)
    assert m["fcf_yield"]["band"] == "cheap"
    # P/B = 1800 / 380 = 4.74 (fair vs 3.5–8.5; 1-decimal display rounding)
    assert m["pb"]["value"] == pytest.approx(4.74, abs=0.05)


def test_no_percentile_fields():
    """A static quartile seed must never emit fake percentile values."""
    card = sc.compute_scorecard(
        strong_facts(), _profile("STRO", "Technology", 1800.0, 1.1), rising_candles(end_price=18.0))
    for mult in card["valuation"]["multiples"].values():
        assert "percentile" not in mult


# timing + hash

def test_timing_context_not_scored():
    card = sc.compute_scorecard(
        strong_facts(), _profile("STRO", "Technology", 1800.0, 1.1), rising_candles(end_price=18.0))
    t = card["timing"]
    assert t["twelve_minus_one"]["status"] == "ok"
    assert t["sma200"]["status"] == "ok"
    assert t["vol_1y"]["status"] == "ok"
    assert 0 < t["vol_1y"]["value"] < 0.20  # gentle synthetic series


def test_timing_insufficient_history_degrades():
    card = sc.compute_scorecard(
        strong_facts(), _profile("STRO", "Technology", 1800.0, 1.1),
        rising_candles(n=100))
    assert card["timing"]["twelve_minus_one"]["status"] == "unavailable"
    assert card["timing"]["sma200"]["status"] == "unavailable"


def test_data_hash_stable_and_price_sensitive():
    p = _profile("STRO", "Technology", 1800.0, 1.1)
    c1 = sc.compute_scorecard(strong_facts(), p, rising_candles())
    c2 = sc.compute_scorecard(strong_facts(), p, rising_candles())
    assert c1["data_hash"] == c2["data_hash"]
    candles_later = rising_candles() + [{"date": "2026-12-31", "close": 999.0}]
    c3 = sc.compute_scorecard(strong_facts(), p, candles_later)
    assert c3["data_hash"] != c1["data_hash"]


def test_triggers_evaluated_against_live_values():
    """Strong card: every trigger clear. Distressed card: fcf_yield tripped."""
    strong = sc.compute_scorecard(
        strong_facts(), _profile("STRO", "Technology", 1800.0, 1.1),
        rising_candles(end_price=18.0))
    assert strong["triggers"], "triggers must be evaluated, not static"
    for t in strong["triggers"]:
        assert {"metric", "op", "threshold", "current", "state"} <= set(t)
        assert t["state"] == "clear"
    fcy = next(t for t in strong["triggers"] if t["metric"] == "fcf_yield")
    assert fcy["current"] == pytest.approx(4.72, abs=0.05)  # percent, one unit

    distressed = sc.compute_scorecard(
        distressed_facts(), _profile("DSTR", "Consumer Cyclical", 40.0, 1.5),
        rising_candles(n=300, drift=-0.002, end_price=0.40))
    tripped = [t for t in distressed["triggers"] if t["state"] == "tripped"]
    assert any(t["metric"] == "fcf_yield" for t in tripped)


def test_beneish_watch_passes_checklist():
    """The distressed fixture lands M ≈ −2.17 (watch band): caution, not a
    failed check (v2 P1.4)."""
    card = sc.compute_scorecard(
        distressed_facts(), _profile("DSTR", "Consumer Cyclical", 40.0, 1.5),
        rising_candles(n=300, drift=-0.002, end_price=0.40))
    assert card["manipulation"]["band"] == "watch"
    item = next(i for i in card["checklist"] if i["item"] == "beneish_m")
    assert item["status"] == "pass"
    assert "watch zone" in item["detail"]


def test_roic_uses_invested_capital():
    """Invested capital = equity + debt − cash (380 + 70 − 80 = 370), not the
    old total-assets basis (600). NOPAT = 90 × (1 − 12/82) ≈ 76.8 → ≈20.8%."""
    card = sc.compute_scorecard(
        strong_facts(), _profile("STRO", "Technology", 1800.0, 1.1),
        rising_candles(end_price=18.0))
    item = next(i for i in card["checklist"] if i["item"] == "roic_vs_wacc")
    assert item["status"] == "pass"
    assert "20.8%" in item["detail"]
    assert "total-assets" not in item["detail"]


def test_roic_falls_back_to_total_assets_with_note():
    facts = strong_facts()
    facts["metrics"].pop("equity")
    card = sc.compute_scorecard(
        facts, _profile("STRO", "Technology", 1800.0, 1.1), rising_candles(end_price=18.0))
    item = next(i for i in card["checklist"] if i["item"] == "roic_vs_wacc")
    assert "total-assets basis" in item["detail"]


def test_empty_facts_never_fabricate():
    card = sc.compute_scorecard({}, {"symbol": "X", "sector": "Technology"},
                                rising_candles())
    assert card["quality"]["status"] == "unavailable"
    assert card["distress"]["status"] == "unavailable"
    assert card["manipulation"]["status"] == "unavailable"
    assert card["underwriting_score"]["value"] is None
    assert card["insufficient"]


class TestVerdictBands:
    """One plain word under the score — engine-computed, never AI-written,
    never buy/sell (advice line). Bands pinned at their edges."""

    def test_band_edges(self):
        f = sc.verdict_from_score
        assert f({"value": None})["word"] == "insufficient data"
        assert f({})["word"] == "insufficient data"
        assert f({"value": 100})["word"] == "bullish"
        assert f({"value": 70})["word"] == "bullish"
        assert f({"value": 69})["word"] == "likely bullish"
        assert f({"value": 55})["word"] == "likely bullish"
        assert f({"value": 54})["word"] == "mixed"
        assert f({"value": 45})["word"] == "mixed"
        assert f({"value": 44})["word"] == "likely bearish"
        assert f({"value": 30})["word"] == "likely bearish"
        assert f({"value": 29})["word"] == "bearish"
        assert f({"value": 0})["word"] == "bearish"

    def test_tones_and_score_roundtrip(self):
        out = sc.verdict_from_score({"value": 80})
        assert out == {"word": "bullish", "tone": "good", "score": 80}
        assert sc.verdict_from_score({"value": 10})["tone"] == "bad"
        assert sc.verdict_from_score({"value": None})["score"] is None

    def test_card_carries_verdict(self):
        card = sc.compute_scorecard(
            strong_facts(), _profile("STRO", "Technology", 1800.0, 1.1),
            rising_candles(end_price=18.0))
        assert card["verdict"]["word"] == "bullish"      # strong facts score 100
        assert card["verdict"]["score"] == card["underwriting_score"]["value"]

    def test_withheld_score_yields_insufficient_data(self):
        card = sc.compute_scorecard({}, None, [])  # no facts at all
        assert card["underwriting_score"]["value"] is None
        assert card["verdict"]["word"] == "insufficient data"
        assert card["verdict"]["tone"] == "na"
