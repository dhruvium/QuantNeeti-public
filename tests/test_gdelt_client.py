"""GDELT tone adapter tests — synthetic timeline payloads, no network.

Contracts pinned: both GDELT date shapes normalize to ISO, the 30d/prior
split arithmetic, honest None on empty/garbage, and the query quoting for
the symbol hook."""

from __future__ import annotations

import pytest

from data import gdelt_client as gc


@pytest.fixture(autouse=True)
def _clean_cache():
    from core.utils import db_connection
    from data.macro_market_data import _ensure_tables

    _ensure_tables()
    with db_connection() as conn:
        conn.execute("DELETE FROM macro_market_cache WHERE key LIKE 'gdelt:%'")
    yield
    with db_connection() as conn:
        conn.execute("DELETE FROM macro_market_cache WHERE key LIKE 'gdelt:%'")


class _FakeResponse:
    def __init__(self, payload):
        self._payload = payload
        self.status_code = 200

    def raise_for_status(self):
        pass

    def json(self):
        return self._payload


def _gdelt_dates_payload(n_days: int = 90, value_fn=lambda i: -1.0 + 0.02 * i):
    """GDELT stamps points '20260815T000000Z'; dates are consecutive so the
    30-calendar-day split equals the last 30 points exactly."""
    import datetime as dt_lib

    start = dt_lib.date(2026, 6, 15)
    data = []
    for i in range(n_days):
        day = start + dt_lib.timedelta(days=i)
        data.append({"date": day.strftime("%Y%m%d") + "T000000Z",
                     "value": round(value_fn(i), 3)})
    return {"timeline": [{"series": "Average Tone", "data": data}]}


class TestTone:
    def test_gdelt_date_shape_normalized(self, monkeypatch):
        monkeypatch.setattr(gc.requests, "get",
                            lambda *a, **k: _FakeResponse(_gdelt_dates_payload(60)))
        out = gc.fetch_tone('"AAPL"')
        assert out["as_of"].startswith("2026-") and len(out["as_of"]) == 10
        assert "T000000Z" not in out["as_of"]

    def test_30d_vs_prior_split(self, monkeypatch):
        # last 30 points tone +5, first 60 tone −5 -> clear regime shift
        payload = _gdelt_dates_payload(
            90, value_fn=lambda i: 5.0 if i >= 60 else -5.0)
        monkeypatch.setattr(gc.requests, "get",
                            lambda *a, **k: _FakeResponse(payload))
        out = gc.fetch_tone('"AAPL"')
        assert out["avg_30d"] == pytest.approx(5.0)
        assert out["avg_prior_60d"] == pytest.approx(-5.0)
        assert out["n_days"] == 90

    def test_iso_shape_also_accepted(self, monkeypatch):
        data = [{"date": f"2026-09-{d:02d}", "value": -0.5} for d in range(1, 11)]
        monkeypatch.setattr(gc.requests, "get",
                            lambda *a, **k: _FakeResponse({"timeline": [{"data": data}]}))
        out = gc.fetch_tone("gold")
        assert out["avg_30d"] == pytest.approx(-0.5)
        assert out["avg_prior_60d"] is None  # nothing before the window

    def test_empty_returns_none(self, monkeypatch):
        monkeypatch.setattr(gc.requests, "get",
                            lambda *a, **k: _FakeResponse({"timeline": []}))
        assert gc.fetch_tone("nope") is None

    def test_transport_failure_returns_none(self, monkeypatch):
        def _boom(*a, **k):
            raise RuntimeError("rate limited")

        monkeypatch.setattr(gc.requests, "get", _boom)
        assert gc.fetch_tone("nope") is None

    def test_symbol_hook_quotes_the_ticker(self, monkeypatch):
        seen = {}

        def _fake_get(url, params=None, timeout=None, headers=None):
            seen["params"] = params
            return _FakeResponse(_gdelt_dates_payload(45))

        monkeypatch.setattr(gc.requests, "get", _fake_get)
        gc.tone_for_symbol("aapl")
        assert seen["params"]["query"] == '"AAPL"'
        assert seen["params"]["mode"] == "timelinetone"
