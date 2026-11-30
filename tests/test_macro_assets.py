"""Multi-asset scorecard engine and adapter parse tests using synthetic market data."""

from __future__ import annotations

import datetime as dt
import random

import pytest

from core import macro_assets as ma


@pytest.fixture(autouse=True)
def _clean_macro_cache():
    """The macro adapters cache to the shared SQLite dev DB — wipe around
    every test so cached payloads and release history never leak between
    cases."""
    from data import macro_market_data as mmd
    from core.utils import db_connection

    mmd._ensure_tables()  # first import in a fresh DB creates the tables
    def _wipe():
        with db_connection() as conn:
            conn.execute("DELETE FROM macro_market_cache")
            conn.execute("DELETE FROM macro_releases")
    _wipe()
    yield
    _wipe()


def _candles(n: int = 300, drift: float = 0.002, seed: int = 7) -> list[dict]:
    random.seed(seed)
    out, price = [], 100.0
    for i in range(n):
        price *= 1 + drift + random.uniform(-0.012, 0.012)
        out.append({"date": f"2026-{(i // 28) % 12 + 1:02d}-{i % 28 + 1:02d}",
                    "close": round(price, 4)})
    return out


def _candles_long(days: int = 2900, start: str = "2018-06-01",
                  drift: float = 0.0006, seed: int = 11) -> list[dict]:
    """Sequential true dates over years — weekly structure / ATH windows."""
    import datetime as dt

    random.seed(seed)
    day0 = dt.date.fromisoformat(start)
    out, price = [], 100.0
    for i in range(days):
        price *= 1 + drift + random.uniform(-0.02, 0.02)
        out.append({"date": (day0 + dt.timedelta(days=i)).isoformat(),
                    "close": round(price, 4)})
    return out


class TestClassification:
    def test_table(self):
        cases = {
            "AAPL": ("equity", "AAPL", "AAPL"),
            "NVDA": ("equity", "NVDA", "NVDA"),
            "SPY": ("equity", "SPY", "SPY"),
            "RELIANCE.NS": ("equity", "RELIANCE.NS", "RELIANCE.NS"),
            "BTC-USD": ("crypto", "BTC-USD", "BTCUSD"),
            "BTCUSD": ("crypto", "BTC-USD", "BTCUSD"),
            "ETHUSD": ("crypto", "ETH-USD", "ETHUSD"),
            "SOL-USD": ("crypto", "SOL-USD", "SOLUSD"),
            "EURUSD": ("fx", "EURUSD=X", "EURUSD"),
            "EURUSD=X": ("fx", "EURUSD=X", "EURUSD"),
            "USDJPY": ("fx", "USDJPY=X", "USDJPY"),
            "GC=F": ("commodity", "GC=F", "GC=F"),
            "CL=F": ("commodity", "CL=F", "CL=F"),
        }
        for raw, expected in cases.items():
            assert ma.classify_symbol(raw) == expected, raw

    def test_junk_stays_equity(self):
        assert ma.classify_symbol("ZZZZZZ")[0] == "equity"  # not a known pair
        assert ma.classify_symbol("")[0] == "equity"
        assert ma.classify_symbol("abc")[0] == "equity"

    def test_usdjpy_display_and_yahoo(self):
        cls, yahoo, display = ma.classify_symbol("USDJPY")
        assert cls == "fx" and yahoo == "USDJPY=X" and display == "USDJPY"


class TestBandScore:
    def test_edges(self):
        bands = [(0, 100), (1, 85), (1e9, 10)]
        assert ma._band_score(-0.2, bands) == 100
        assert ma._band_score(0.0, bands) == 100
        assert ma._band_score(0.5, bands) == 85   # 0 < v <= 1 -> second bucket
        assert ma._band_score(1.0, bands) == 85   # boundary is inclusive
        assert ma._band_score(42, bands) == 10

    def test_config_sanity(self):
        from config.research_config import RESEARCH_CONFIG as cfg

        assert sum(cfg["crypto_driver_weights"].values()) == 100
        for cls, weights in cfg["macro_weights"].items():
            assert sum(weights.values()) == 100, cls
        for name, bands in cfg["crypto_bands"].items():
            edges = [e for e, _ in bands]
            assert edges == sorted(edges), f"{name} band edges must ascend"
            assert all(0 <= s <= 100 for _, s in bands), name


class TestCryptoEngineV3:
    ONCHAIN = {
        "mvrv_z": 2.4, "aviv": 1.1, "rp": 50000.0, "rp_lth": 68000.0,
        "rp_sth": 71000.0, "cointime_price": 44000.0, "sopr_lth": 1.04,
        "realized_cap_30d_pct": 1.2, "as_of": "2026-09-15",
        "source": "researchbitcoin.net",
    }
    ETF = {"net_usd_m": -450.0, "avg_daily_usd_m": -45.0, "window_days": 10,
           "last_date": "15 Sep 2026", "as_of": "15 Sep 2026"}
    STABLE = {"total_supply_usd": 3.1e11, "change_30d_pct": 1.2,
              "as_of": "2026-09-16"}
    REGIME = {"dxy_slope_30d": -1.4, "real10_slope_30d": -0.05,
              "m2_yoy_pct": 2.1, "as_of": "2026-09-12"}
    FUNDING = {"pct_window": 0.73, "ann_current_pct": 6.97, "as_of": "2026-09-14"}
    OI = {"oi_change_7d_pct": -5.9, "as_of": "2026-09-14"}
    FG = {"value": 57, "label": "Greed", "state": "GREED",
          "days_in_state": 9, "percentile_1y": 0.907, "as_of": "2026-09-14"}

    def _run(self, candles=None, **kw):
        args = dict(onchain=self.ONCHAIN, etf=self.ETF,
                    stablecoins=self.STABLE, regime=self.REGIME,
                    funding=self.FUNDING, oi=self.OI, fear_greed=self.FG)
        args.update(kw)
        return ma.compute_crypto_scorecard(
            "BTCUSD", "Bitcoin", candles or _candles_long(), **args)

    def test_full_coverage_composite(self):
        card = self._run()
        score = card["underwriting_score"]
        assert score["coverage"] == 1.0
        assert score["capped"] is False
        assert 0 <= score["value"] <= 100
        assert set(score["layers"]) == {"cycle", "flows", "positioning",
                                        "trend", "sentiment", "macro"}
        for slot in score["layers"].values():
            assert slot["live"] == slot["total"]
            assert slot["score"] is not None
        assert card["score_version"] == 3
        assert card["risk"]["allocations_pct"]["moderate"] > 0
        assert card["signals"]["onchain"] == self.ONCHAIN

    def test_thin_coverage_withholds_then_caps(self):
        # only positioning + trend + sentiment live -> 37% coverage: withheld
        card = self._run(onchain=None, etf=None, stablecoins=None, regime=None)
        score = card["underwriting_score"]
        assert score["value"] is None
        assert "too little evidence" in score["note"]
        # + flows + macro (72%) -> computed but capped
        card = self._run(onchain=None)
        score = card["underwriting_score"]
        assert score["value"] is not None
        assert score["capped"] is True
        assert score["value"] <= 85
        by_item = {i["item"]: i for i in card["checklist"]}
        assert by_item["mvrv_z"]["status"] == "na"
        assert by_item["etf_flow"]["score"] == 35  # -45/day sits in the (0, 35) bucket

    def test_danger_combo_deleveraging(self):
        weak = _candles_long()
        base = weak[-8]["close"]
        for i in range(1, 8):
            weak[-8 + i]["close"] = round(base * (1 - 0.015 * i), 4)
        card = self._run(candles=weak, funding={"pct_window": 0.80,
                                                "as_of": "2026-09-14"},
                         oi={"oi_change_7d_pct": -12.0,
                             "as_of": "2026-09-14"})
        item = {i["item"]: i for i in card["checklist"]}["oi_quadrant"]
        assert item["score"] == 25
        assert "DELEVERAGING" in item["detail"]

    def test_oi_quadrant_states(self):
        # OI up + price up -> new money (deterministic rising tail)
        up = _candles_long()
        base = up[-8]["close"]
        for i in range(1, 8):
            up[-8 + i]["close"] = round(base * (1 + 0.012 * i), 4)
        card = self._run(candles=up, oi={"oi_change_7d_pct": 8.0,
                                         "as_of": "2026-09-14"})
        item = {i["item"]: i for i in card["checklist"]}["oi_quadrant"]
        assert item["score"] == 70 and "new money" in item["detail"]

    def test_halving_math(self):
        card = self._run()  # last candle 2018-06-01 + 2899d ≈ 2026-05-18
        days = ma._halving_phase_days(card["as_of"])
        assert days is not None and days > 365  # past the 2024-04-20 halving
        assert 0 <= ma._band_score(days, ma.CFG["crypto_bands"]["halving_phase"]) <= 100

    def test_weekly_structure_needs_history(self):
        short = self._run(candles=_candles())  # ~1y: no weekly read
        item = {i["item"]: i for i in short["checklist"]}["weekly_structure"]
        assert item["status"] == "na"
        long_card = self._run()  # ~8y
        item = {i["item"]: i for i in long_card["checklist"]}["weekly_structure"]
        assert item["score"] is not None

    def test_mixed_status_emitted(self):
        # price 1.2x the average holder cost lands in the 45 'mixed' bucket
        candles = _candles_long()
        price = candles[-1]["close"]
        card = self._run(onchain={**self.ONCHAIN, "rp": round(price / 1.2, 2)})
        item = {i["item"]: i for i in card["checklist"]}["price_vs_rp"]
        assert item["score"] == 45
        assert item["status"] == "mixed"

    def test_trigger_rows_share_shape(self):
        card = self._run()
        metrics = {t["metric"] for t in card["triggers"]}
        assert {"mvrv_z", "funding_pct_window", "fear_greed",
                "etf_avg_daily_usd_m"} <= metrics
        for t in card["triggers"]:
            assert {"metric", "op", "threshold", "current", "state"} <= set(t)

    def test_data_hash_sensitive_to_vintage(self):
        a = self._run()
        b = self._run(onchain={**self.ONCHAIN, "as_of": "2026-09-16"})
        assert a["data_hash"] != b["data_hash"]

    def test_card_shape(self):
        card = self._run()
        assert card["asset_class"] == "crypto"
        assert card["symbol"] == "BTCUSD"
        assert card["underwriting_score"]["max"] == 100
        assert card["computed_at"] is None  # service stamps wall clock
        assert card["layer_labels"]["cycle"]


class TestFxEngine:
    def test_negative_carry_fails(self):
        card = ma.compute_fx_scorecard(
            "EURUSD", "Euro / US Dollar", _candles(),
            base_rate=2.15, quote_rate=4.33)
        by_item = {i["item"]: i for i in card["checklist"]}
        assert by_item["carry"]["status"] == "fail"
        assert "−2.18pp" in by_item["carry"]["detail"] or "-2.18pp" in by_item["carry"]["detail"]

    def test_carry_na_without_rates(self):
        card = ma.compute_fx_scorecard("EURUSD", "Euro", _candles())
        by_item = {i["item"]: i for i in card["checklist"]}
        assert by_item["carry"]["status"] == "na"

    def test_crowded_cot_fails(self):
        card = ma.compute_fx_scorecard(
            "EURUSD", "Euro", _candles(),
            cot={"net_pct_oi": 12.5, "percentile": 0.94, "n_reports": 160,
                 "as_of": "2026-09-08"})
        by_item = {i["item"]: i for i in card["checklist"]}
        assert by_item["cot_positioning"]["status"] == "fail"
        assert "crowded" in by_item["cot_positioning"]["detail"]

    def test_short_history_valuation_na(self):
        card = ma.compute_fx_scorecard("EURUSD", "Euro", _candles(n=50))
        by_item = {i["item"]: i for i in card["checklist"]}
        assert by_item["valuation_stretch"]["status"] == "na"

    def test_carry_quality_and_regime_ride_signals(self):
        card = ma.compute_fx_scorecard(
            "USDJPY", "Dollar Yen", _candles(),
            base_rate=4.33, quote_rate=0.75,
            regime={"dxy_slope_30d": 1.2, "vix": 18.5, "as_of": "2026-09-12"})
        cq = card["signals"]["carry_quality"]
        assert cq["carry_pp"] == 3.58
        assert cq["ratio"] == round(3.58 / cq["vol_ann_pct"], 2)
        assert cq["vol_ann_pct"] > 0
        assert card["signals"]["macro_regime"]["vix"] == 18.5
        # context only: the scored checklist is unchanged
        assert {i["item"] for i in card["checklist"]} == {
            "trend_200d", "carry", "valuation_stretch", "cot_positioning"}

    def test_carry_quality_absent_without_rates(self):
        card = ma.compute_fx_scorecard("EURUSD", "Euro", _candles())
        assert card["signals"]["carry_quality"] is None


class TestCommodityEngine:
    def test_gold_rising_yields_headwind(self):
        card = ma.compute_commodity_scorecard(
            "GC=F", "Gold futures", _candles(),
            macro_backdrop={"change_1y_pp": 1.2, "as_of": "2026-09-12"})
        by_item = {i["item"]: i for i in card["checklist"]}
        assert by_item["macro_backdrop"]["status"] == "fail"

    def test_neutral_cot_passes(self):
        card = ma.compute_commodity_scorecard(
            "GC=F", "Gold futures", _candles(),
            cot={"net_pct_oi": 55.0, "percentile": 0.42, "n_reports": 160,
                 "as_of": "2026-09-08"})
        by_item = {i["item"]: i for i in card["checklist"]}
        assert by_item["cot_positioning"]["status"] == "pass"

    def test_all_na_withholds_score(self):
        card = ma.compute_commodity_scorecard("NG=F", "Natgas", _candles(n=100))
        assert card["underwriting_score"]["value"] is None
        assert "too little evidence" in card["underwriting_score"]["note"]

    @staticmethod
    def _curve(front=75.0, deferred=70.0):
        return {"front_close": front, "deferred_close": deferred,
                "months_gap": 12, "front_contract": "CLV26.NYM",
                "deferred_contract": "CLV27.NYM",
                "front_as_of": "2026-09-15", "deferred_as_of": "2026-09-15"}

    def test_roll_yield_backwardation_passes(self):
        card = ma.compute_commodity_scorecard("CL=F", "Crude", _candles(),
                                              curve=self._curve())
        by_item = {i["item"]: i for i in card["checklist"]}
        # ln(75/70)×12/12 ≈ +6.9%/yr → pass
        assert by_item["roll_yield"]["status"] == "pass"
        assert "backwardated" in by_item["roll_yield"]["detail"]
        assert any(t["metric"] == "roll_yield_ann_pct" for t in card["triggers"])

    def test_roll_yield_deep_contango_fails(self):
        card = ma.compute_commodity_scorecard("NG=F", "Gas", _candles(),
                                              curve=self._curve(2.7, 3.35))
        by_item = {i["item"]: i for i in card["checklist"]}
        # ln(2.7/3.35) ≈ −21.6%/yr → deep-contango fail
        assert by_item["roll_yield"]["status"] == "fail"
        assert "contango" in by_item["roll_yield"]["detail"]

    def test_roll_yield_and_inventories_na_when_absent(self):
        card = ma.compute_commodity_scorecard("GC=F", "Gold", _candles())
        by_item = {i["item"]: i for i in card["checklist"]}
        assert by_item["roll_yield"]["status"] == "na"
        assert by_item["inventory_pressure"]["status"] == "na"

    def test_inventory_glut_fails_tight_passes(self):
        base = {"latest": 500.0, "avg_5y": 450.0, "as_of": "2026-09-11",
                "seasonal": True}
        glut = ma.compute_commodity_scorecard(
            "CL=F", "Crude", _candles(), inventories={**base, "pct_vs_5y": 11.2})
        tight = ma.compute_commodity_scorecard(
            "CL=F", "Crude", _candles(), inventories={**base, "pct_vs_5y": -3.0})
        g = {i["item"]: i for i in glut["checklist"]}["inventory_pressure"]
        t = {i["item"]: i for i in tight["checklist"]}["inventory_pressure"]
        assert g["status"] == "fail" and "glut" in g["detail"]
        assert t["status"] == "pass" and "seasonal" in t["detail"]
        assert any(tr["metric"] == "inventory_vs_5y_pct"
                   for tr in glut["triggers"])

    def test_curve_and_inventory_vintages_feed_data_hash(self):
        a = ma.compute_commodity_scorecard(
            "CL=F", "Crude", _candles(), curve=self._curve(),
            inventories={"pct_vs_5y": 1.0, "as_of": "2026-09-11"})
        b = ma.compute_commodity_scorecard(
            "CL=F", "Crude", _candles(), curve=self._curve(),
            inventories={"pct_vs_5y": 1.0, "as_of": "2026-09-18"})
        assert a["data_hash"] != b["data_hash"]


class TestEventContext:
    """Non-scored scheduled-release awareness (pure function, fixed NOW)."""

    NOW = dt.datetime(2026, 9, 16, 12, 0, tzinfo=dt.timezone.utc)

    @staticmethod
    def _row(when, currency="USD", name="CPI m/m", impact="high"):
        return {"date": when[:10], "time": when[11:16], "when": when,
                "currency": currency, "region": "", "name": name,
                "actual": None, "forecast": "0.2%", "previous": "0.1%",
                "impact": impact}

    def test_fx_watches_both_legs(self):
        rows = [self._row("2026-09-18T12:30:00+00:00", "USD", "FOMC"),
                self._row("2026-09-17T06:00:00+00:00", "EUR", "German ZEW")]
        ctx = ma.build_event_context(rows, "fx", "EURUSD", self.NOW)
        assert ctx["next_event"]["name"] == "German ZEW"
        assert ctx["next_event"]["currency"] == "EUR"
        assert ctx["next_event"]["hours_until"] == 18.0

    def test_commodity_watches_usd_only(self):
        rows = [self._row("2026-09-17T06:00:00+00:00", "EUR")]
        assert ma.build_event_context(rows, "commodity", "GC=F", self.NOW) is None
        rows.append(self._row("2026-09-18T12:30:00+00:00", "US", "FOMC"))
        ctx = ma.build_event_context(rows, "commodity", "GC=F", self.NOW)
        assert ctx["next_event"]["name"] == "FOMC"

    def test_offset_stamp_gives_absolute_hours(self):
        # 08:30 New York (EDT) = 12:30 UTC — 30 minutes from NOW
        rows = [self._row("2026-09-16T08:30:00-04:00", "US", "CPI m/m")]
        ctx = ma.build_event_context(rows, "commodity", "CL=F", self.NOW)
        assert ctx["next_event"]["hours_until"] == 0.5
        assert ctx["in_event_window"] is True
        assert ctx["window_hours"] == ma.CFG["event_window_hours"]

    def test_no_when_falls_back_to_utc_date_time(self):
        row = self._row("2026-09-17T00:30:00+00:00", "USD")
        del row["when"]
        ctx = ma.build_event_context([row], "fx", "USDCHF", self.NOW)
        assert ctx["next_event"]["hours_until"] == 12.5

    def test_low_impact_and_past_rows_ignored(self):
        rows = [self._row("2026-09-16T13:00:00+00:00", impact="medium"),
                self._row("2026-09-16T11:00:00+00:00"),  # already past
                self._row("2026-09-19T13:00:00+00:00", name="FOMC")]
        ctx = ma.build_event_context(rows, "fx", "USDCAD", self.NOW)
        assert ctx["next_event"]["name"] == "FOMC"

    def test_horizon_and_cap(self):
        # first event 10h out (inside the window), then a run past it
        rows = [self._row("2026-09-16T22:00:00+00:00", name="Near")]
        rows += [self._row(f"2026-09-{d:02d}T13:00:00+00:00", name=f"Ev{d}")
                 for d in range(17, 30)]
        rows.append(self._row("2026-10-30T13:00:00+00:00", name="FarFOMC"))
        ctx = ma.build_event_context(rows, "fx", "AUDUSD", self.NOW)
        assert ctx["next_event"]["name"] == "Near"
        assert len(ctx["events_next_7d"]) == 5  # capped
        assert ctx["in_event_window"] is True
        beyond = ma.build_event_context([rows[-1]], "fx", "AUDUSD", self.NOW)
        assert beyond["next_event"]["name"] == "FarFOMC"  # still the next event
        assert beyond["events_next_7d"] == []              # but outside the horizon

    def test_empty_or_nothing_relevant_returns_none(self):
        assert ma.build_event_context(None, "fx", "EURUSD", self.NOW) is None
        assert ma.build_event_context([], "fx", "EURUSD", self.NOW) is None
        assert ma.build_event_context(
            [self._row("2026-09-17T13:00:00+00:00", "GBP")], "fx", "EURUSD",
            self.NOW) is None  # GBP is neither leg


class TestReleaseSurprises:
    """Pure surprise math — parsing and z-scores, honest nulls."""

    def test_parse_release_value(self):
        cases = {
            "0.2%": 0.2, "−0.5%": -0.5, "312K": 312000.0, "(1.2K)": -1200.0,
            "1,234": 1234.0, "1.5M": 1.5e6, "0.75": 0.75, "(0.3%)": -0.3,
        }
        for raw, expected in cases.items():
            assert ma.parse_release_value(raw) == expected, raw
        for bad in (None, "", "--", "-", "N/A", "<", "TBD"):
            assert ma.parse_release_value(bad) is None, bad

    @staticmethod
    def _series(actuals, forecasts=None):
        forecasts = forecasts if forecasts is not None else ["0"] * len(actuals)
        return [{"scheduled_at": f"2026-{m:02d}-12T12:30:00+00:00",
                 "actual": str(a), "forecast": str(f)}
                for m, (a, f) in enumerate(zip(actuals, forecasts), start=1)]

    def test_zscore_math(self):
        # history surprises 1..8 (mean 4.5, population σ = √5.25), latest 9
        releases = self._series(list(range(1, 10)))
        out = ma.surprise_zscores(releases, "usd|cpi m/m")
        assert out["z"] == 1.96  # (9 − 4.5) / √5.25
        assert out["n_history"] == 8
        assert out["latest_surprise"] == 9.0
        assert out["as_of"] == "2026-09-12T12:30:00+00:00"

    def test_input_order_does_not_matter(self):
        shuffled = self._series(list(range(1, 10)))
        shuffled.reverse()
        assert (ma.surprise_zscores(shuffled, "k")
                == ma.surprise_zscores(self._series(list(range(1, 10))), "k"))

    def test_thin_or_lopsided_history_returns_none(self):
        assert ma.surprise_zscores(self._series(range(1, 9)), "k") is None  # 8 < 8+1
        # newest row missing a side -> it drops out, history too short
        rows = self._series(range(1, 10))
        rows[-1]["forecast"] = None
        assert ma.surprise_zscores(rows, "k") is None
        # zero variance in history -> z undefined, not zero
        assert ma.surprise_zscores(self._series([5] * 8 + [9]), "k") is None


class TestCotCodeMap:
    def test_verified_codes_present(self):
        # Each market lives in one report (TFF: FX; Disaggregated: commodities);
        # an invalid code returns an empty Socrata page and reports na.
        from data.macro_market_data import COT_DISAGG_CODES, COT_TFF_CODES

        assert len(COT_TFF_CODES) == 6 and len(COT_DISAGG_CODES) == 6
        assert not (set(COT_TFF_CODES) & set(COT_DISAGG_CODES))
        # gold is 088691, NOT 048741 (that's the 5-year agency note —
        # pinned after a live mixup); EUR FX is 099741 in TFF
        assert COT_DISAGG_CODES["GC=F"] == "088691"
        assert COT_TFF_CODES["EURUSD"] == "099741"


class _FakeResponse:
    def __init__(self, payload, status=200):
        self._payload = payload
        self.status_code = status

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")

    def json(self):
        return self._payload


class TestMacroDataAdapters:
    """Adapter parse contracts with mocked network responses."""

    def test_cot_tff_parse_and_percentile(self, monkeypatch):
        import data.macro_market_data as mmd

        rows = []
        for i in range(20):
            rows.append({
                "report_date_as_yyyy_mm_dd": f"2026-{(i // 4) + 1:02d}-{(i % 28) + 1:02d}T00:00:00.000",
                "open_interest_all": "100000",
                "asset_mgr_positions_long": str(30000 + i * 50),
                "asset_mgr_positions_short": "10000",
                "lev_money_positions_long": "10000",
                "lev_money_positions_short": str(20000 - i * 50),
            })
        seen: dict = {}

        def _fake_get(url, params=None, timeout=None):
            seen["url"] = url
            seen["select"] = (params or {}).get("$select", "")
            return _FakeResponse(rows)

        monkeypatch.setattr(mmd.requests, "get", _fake_get)
        out = mmd.fetch_cot("EURUSD")
        assert out["report"] == "tff"
        assert out["code"] == "099741"
        assert seen["url"] == mmd.COT_TFF_BASE
        for field in ("asset_mgr_positions_long", "lev_money_positions_short"):
            assert field in seen["select"]  # TFF drops the _all suffix here
        # AM+LF net rises monotonically -> latest at the top of the window
        assert out["percentile"] == 1.0
        latest = 30000 + 19 * 50 + 10000 - 10000 - (20000 - 19 * 50)
        assert out["net_pct_oi"] == round(latest / 100000 * 100, 2)
        assert out["n_reports"] == 20
        assert "producer_net_pct_oi" not in out  # TFF carries no producers

    def test_cot_disaggregated_parse_with_producer(self, monkeypatch):
        import data.macro_market_data as mmd

        rows = [{
            "report_date_as_yyyy_mm_dd": f"2026-09-{d:02d}T00:00:00.000",
            "open_interest_all": "200000",
            "m_money_positions_long_all": str(80000 + d * 100),
            "m_money_positions_short_all": "20000",
            "prod_merc_positions_long": "15000",
            "prod_merc_positions_short": "45000",
        } for d in range(1, 11)]

        monkeypatch.setattr(mmd.requests, "get",
                            lambda url, params=None, timeout=None:
                            _FakeResponse(rows))
        out = mmd.fetch_cot("GC=F")
        assert out["report"] == "disaggregated"
        assert out["code"] == "088691"
        assert out["n_reports"] == 10
        # managed-money net rises with d -> top percentile; producer net is
        # carried as unscored hedging context
        assert out["percentile"] == 1.0
        assert out["producer_net_pct_oi"] == round((15000 - 45000)
                                                   / 200000 * 100, 2)

    def test_cot_unknown_market_returns_none(self, monkeypatch):
        import data.macro_market_data as mmd

        monkeypatch.setattr(mmd.requests, "get",
                            lambda *a, **k: _FakeResponse([]))
        assert mmd.fetch_cot("XX=F") is None

    def test_fng_parse(self, monkeypatch):
        import data.macro_market_data as mmd

        data = [{"value": "61", "value_classification": "Greed",
                 "timestamp": "1789257600"},
                {"value": "63", "value_classification": "Greed",
                 "timestamp": "1789171200"}]
        monkeypatch.setattr(mmd.requests, "get",
                            lambda *a, **k: _FakeResponse({"data": data}))
        out = mmd.fetch_fear_greed()
        assert out["value"] == 61  # data[0] carries the newest timestamp
        assert out["label"] == "Greed"
        assert out["as_of"] == "2026-09-13"  # epoch 1789257600 (UTC)

    def test_funding_parse(self, monkeypatch):
        import data.macro_market_data as mmd

        rates = ["0.00001"] * 99 + ["0.0001"]
        calls = {"n": 0}

        def _fake_get(url, params=None, timeout=None):
            calls["n"] += 1
            if "premiumIndex" in url:
                return _FakeResponse({"symbol": "BTCUSDT",
                                      "lastFundingRate": "0.0001"})
            return _FakeResponse(
                [{"fundingRate": r} for r in rates])

        monkeypatch.setattr(mmd.requests, "get", _fake_get)
        out = mmd.fetch_funding("BTCUSDT")
        assert out["current_8h"] == 0.0001
        assert out["pct_window"] == 1.0  # top of the window
        assert out["ann_current_pct"] == round(0.0001 * 3 * 365 * 100, 2)
        assert calls["n"] == 2

    def test_open_interest_parse(self, monkeypatch):
        import data.macro_market_data as mmd

        rows = [{"sumOpenInterest": str(1000 + i * 10),
                 "sumOpenInterestValue": str(1e8 + i * 1e6),
                 "timestamp": 1789000000000 + i * 86400000}
                for i in range(30)]

        monkeypatch.setattr(mmd.requests, "get",
                            lambda *a, **k: _FakeResponse(rows))
        out = mmd.fetch_open_interest("BTCUSDT")
        assert out["oi_now"] == 1290.0
        assert out["oi_change_7d_pct"] == round((1290.0 / 1000.0 - 1) * 100, 2)
        assert out["oi_notional_usd"] > 0

    def test_policy_rate_via_fred(self, monkeypatch):
        import data.macro_market_data as mmd

        def _fake_fred(series_id, years=None):
            assert series_id == "DFF"
            return [{"date": "2026-09-01", "value": 4.33},
                    {"date": "2026-09-12", "value": 4.21}]

        import core.macro_helpers as mh
        monkeypatch.setattr(mh, "fetch_fred_series", _fake_fred)
        assert mmd.fetch_policy_rate("USD") == 4.21

    def test_stablecoin_history_parse(self):
        import data.macro_market_data as mmd

        rows = ([{"date": "1511913600", "totalCirculatingUSD": {"peggedUSD": 100.0}}]
                + [{"date": str(1511913600 + i * 86400),
                    "totalCirculatingUSD": {"peggedUSD": 100.0 + i}}
                   for i in range(1, 31)]
                + [{"date": "broken"}, {"totalCirculatingUSD": {"peggedUSD": 1.0}}])
        out = mmd._parse_stablecoin_history(rows)
        assert out is not None
        assert out["total_supply_usd"] == 130.0
        assert out["change_30d_pct"] == round((130.0 / 100.0 - 1) * 100.0, 2)
        assert out["as_of"] == "2017-12-29"  # epoch 1511913600 + 30d

    def test_farside_table_parse(self):
        import data.macro_market_data as mmd

        def _row(date, ibit, total):
            return (f'<tr><td><span class="tabletext">{date}</span></td>'
                    f'<td><div align="right"><span class="tabletext">{ibit}</span></div></td>'
                    f'<td><div align="right"><span class="tabletext">{total}</span></div></td></tr>')

        html = (
            '<table class="etf"><thead><tr><td><span class="tabletext">Date</span></td>'
            '<td><span class="tabletext">IBIT</span></td>'
            '<td><span class="tabletext">&nbsp;Total</span></td></tr></thead><tbody>'
            + _row("08 Sep 2026", "0.0", "10.0")
            + _row("09 Sep 2026", "1.1", "12.0")
            + _row("10 Sep 2026", "(2.2)", "(8.0)")
            + _row("11 Sep 2026", "205.9", "216.7")
            + _row("14 Sep 2026",
                   '<span class="redFont">(201.2)</span>', '(236.5)')
            + ('<tr style="background-color: #eaeffa !important;">'
               '<td><span class="tabletext">Total</span></td>'
               '<td><div align="right"><span class="tabletext">63,976</span></div></td>'
               '<td><div align="right"><span class="tabletext">54,933</span></div></td></tr>')
            + "</tbody></table>")
        out = mmd._parse_farside_table(html)
        # 10 + 12 - 8 + 216.7 - 236.5 = -5.8
        assert out["net_usd_m"] == -5.8
        assert out["avg_daily_usd_m"] == round(-5.8 / 5, 1)
        assert out["window_days"] == 5  # the Total summary row is excluded
        assert out["last_date"] == "14 Sep 2026"

    def test_farside_layout_change_returns_none(self):
        import data.macro_market_data as mmd

        assert mmd._parse_farside_table("<html>redesigned</html>") is None

    def test_rb_series_parse_skips_junk(self):
        import data.macro_market_data as mmd

        payload = {"status": "success", "data": [
            {"time": "2026-09-14T00:00:00Z", "value": 2.41},
            {"time": "2026-09-15T00:00:00Z"},  # missing value
            {"time": "2026-09-16T00:00:00Z", "value": 2.44}]}
        assert mmd._parse_rb_series(payload) == [("2026-09-14", 2.41),
                                                 ("2026-09-16", 2.44)]
        assert mmd._parse_rb_series({"data": []}) == []
        assert mmd._parse_rb_series(None) == []

    def test_onchain_bundle(self, monkeypatch):
        import data.macro_market_data as mmd

        monkeypatch.setenv("RESEARCHBITCOIN_TOKEN", "tok")
        calls = {"n": 0}

        def _fake_rb(token, family, field, from_time):
            calls["n"] += 1
            assert token == "tok" and from_time.count("-") == 2
            if family == "realizedcap":
                return [("2026-08-15", 1.0e12)] * 30 + [("2026-09-15", 1.02e12)]
            return [("2026-09-15", 2.4)]

        monkeypatch.setattr(mmd, "_rb_fetch", _fake_rb)
        out = mmd.fetch_onchain("BTCUSD")
        assert out["mvrv_z"] == 2.4
        assert out["realized_cap_30d_pct"] == 2.0
        assert out["as_of"] == "2026-09-15"
        assert calls["n"] == len(mmd._RB_SERIES)

    def test_onchain_gates(self, monkeypatch):
        import data.macro_market_data as mmd

        monkeypatch.delenv("RESEARCHBITCOIN_TOKEN", raising=False)
        assert mmd.fetch_onchain("BTCUSD") is None  # no token -> honest na
        monkeypatch.setenv("RESEARCHBITCOIN_TOKEN", "tok")
        assert mmd.fetch_onchain("ETHUSD") is None  # v2 catalog is BTC-only
        monkeypatch.setenv("RESEARCH_ONCHAIN_ENABLED", "0")
        assert mmd.fetch_onchain("BTCUSD") is None  # kill switch

    def test_macro_regime_via_fred(self, monkeypatch):
        import data.macro_market_data as mmd
        import core.macro_helpers as mh

        def _series(flat, last):
            return ([{"date": f"2026-08-{d:02d}", "value": flat}
                     for d in range(1, 21)]
                    + [{"date": "2026-09-01", "value": last}])

        def _fake_fred(series_id, years=None):
            return {
                "M2SL": [{"date": f"2025-{m:02d}-01", "value": 100.0}
                         for m in range(1, 13)]
                         + [{"date": "2026-01-01", "value": 103.0}],
                "DGS1": _series(4.0, 4.2),
                "DGS1MO": _series(4.1, 4.05),
                "VIXCLS": _series(20.0, 22.0),
            }.get(series_id, _series(100.0, 102.0))  # DTWEXBGS / DFII10

        monkeypatch.setattr(mh, "fetch_fred_series", _fake_fred)
        out = mmd.fetch_macro_regime()
        assert out["dxy_slope_30d"] == 2.0
        assert out["real10_slope_30d"] == 2.0
        assert out["m2_yoy_pct"] == 3.0
        assert out["as_of"] == "2026-09-01"
        # policy-path proxy: (4.2−4.05) now vs (4.0−4.1) 30d ago
        assert out["fed_front_end_pp"] == 0.15
        assert out["fed_front_end_chg_30d_pp"] == 0.25
        assert out["vix"] == 22.0
        assert out["vix_chg_30d"] == 2.0

    def test_futures_curve_legs(self, monkeypatch):
        import pandas as pd
        import data.macro_market_data as mmd
        import data.pipeline as pipeline

        calls: list[str] = []

        def _fake_ohlcv(ticker, start, end, interval="1d", **kw):
            calls.append(ticker)
            px = 80.0 if len(calls) == 1 else 70.0  # front / deferred
            return pd.DataFrame({"close": [px]},
                                index=pd.to_datetime(["2026-09-15"]))

        monkeypatch.setattr(pipeline, "fetch_ohlcv", _fake_ohlcv)
        out = mmd.fetch_futures_curve("CL=F")
        assert out["months_gap"] >= 11
        assert out["front_close"] == 80.0 and out["deferred_close"] == 70.0
        assert out["front_as_of"] == "2026-09-15"
        assert out["front_contract"] != out["deferred_contract"]
        assert calls[0].startswith("CL") and calls[0].endswith(".NYM")
        assert calls[1].endswith(".NYM") and calls[1].startswith("CL")

    def test_futures_curve_missing_leg_is_none(self, monkeypatch):
        import pandas as pd
        import data.macro_market_data as mmd
        import data.pipeline as pipeline

        calls: list[str] = []

        def _fake_ohlcv(ticker, start, end, interval="1d", **kw):
            if calls:  # deferred leg not listed yet (e.g. far platinum)
                raise RuntimeError("no data")
            calls.append(ticker)
            return pd.DataFrame({"close": [1800.0]},
                                index=pd.to_datetime(["2026-09-15"]))

        monkeypatch.setattr(pipeline, "fetch_ohlcv", _fake_ohlcv)
        assert mmd.fetch_futures_curve("PL=F") is None

    def test_futures_curve_unknown_symbol_is_none(self):
        import data.macro_market_data as mmd

        assert mmd.fetch_futures_curve("XX=F") is None

    def test_eia_inventories_parse_and_gates(self, monkeypatch):
        import data.macro_market_data as mmd

        monkeypatch.delenv("EIA_API_KEY", raising=False)
        assert mmd.fetch_eia_inventories("CL=F") is None  # key absent → na
        assert mmd.fetch_eia_inventories("GC=F") is None  # non-energy → na

        monkeypatch.setenv("EIA_API_KEY", "test-key")
        rows = []
        d = dt.date(2020, 9, 18)
        for i in range(313):  # 6y of weekly points ending this week
            rows.append({"period": (d + dt.timedelta(weeks=i)).isoformat(),
                         "value": str(100 + i)})  # trend +1/week
        seen: dict = {}

        def _fake_get(url, params=None, timeout=None):
            seen["url"] = url
            seen["params"] = params
            return _FakeResponse({"response": {"data": rows}})

        monkeypatch.setattr(mmd.requests, "get", _fake_get)
        out = mmd.fetch_eia_inventories("CL=F")
        assert seen["url"].startswith("https://api.eia.gov/v2/")
        assert seen["params"]["api_key"] == "test-key"
        assert out["as_of"] == rows[-1]["period"]
        assert out["latest"] == 100 + 312
        assert out["seasonal"] is True
        assert isinstance(out["pct_vs_5y"], float)  # vs the 5 same-week years

    def test_release_capture_and_surprises(self):
        import data.macro_market_data as mmd

        def _rows(key, title, currency, impact="high"):
            return [{"event_key": key, "title": title, "currency": currency,
                     "scheduled_at": f"2026-{m:02d}-12T12:30:00+00:00",
                     "actual": str(m), "forecast": "0", "previous": "",
                     "impact": impact}
                    for m in range(1, 10)]

        assert mmd.capture_releases([]) == 0
        assert mmd.capture_releases(_rows("usd|cpi m/m", "CPI m/m", "USD")) == 9
        assert mmd.capture_releases(_rows("usd|cpi m/m", "CPI m/m", "USD")) == 9  # idempotent
        mmd.capture_releases(_rows("eur|ecb rate", "ECB Rate", "EUR",
                                   impact="medium"))

        out = mmd.release_surprises(currency="usd", limit=5)
        assert out["source"] == "macro_releases"
        assert out["note"] == ""
        assert [s["event_key"] for s in out["surprises"]] == ["usd|cpi m/m"]
        entry = out["surprises"][0]
        assert entry["title"] == "CPI m/m" and entry["currency"] == "USD"
        assert entry["z"] == 1.96

        # currency filter with the 2-letter alias + thin table -> honest empty
        out = mmd.release_surprises(currency="JP")
        assert out["surprises"] == [] and "accruing" in out["note"]


class TestVerdictEmission:
    """Every macro engine stamps the shared deterministic verdict block."""

    def test_fx_card_carries_verdict(self):
        card = ma.compute_fx_scorecard("EURUSD", "Euro", _candles())
        v = card["verdict"]
        assert {"word", "tone", "score"} <= set(v)
        assert v["score"] == card["underwriting_score"]["value"]
        assert v["word"] in {"bullish", "likely bullish", "mixed",
                             "likely bearish", "bearish", "insufficient data"}

    def test_withheld_score_is_insufficient_data(self):
        card = ma.compute_commodity_scorecard("NG=F", "Natgas", _candles(n=100))
        assert card["underwriting_score"]["value"] is None
        assert card["verdict"]["word"] == "insufficient data"
        assert card["verdict"]["tone"] == "na"

    def test_crypto_v3_verdict_present(self):
        # graded crypto card flows through the same _finish contract
        card = ma.compute_crypto_scorecard("BTCUSD", "Bitcoin", _candles())
        assert "verdict" in card
        assert card["verdict"]["word"] == "insufficient data"  # no market data → na score
