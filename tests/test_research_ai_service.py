"""Research AI service tests — LLM stubbed, no network, no provider key.

Contracts pinned: tolerance number-grounding (and its exemptions), the
section validator ladder (shape/citations/advice/hard-grounding), the
deterministic synthesis fallback, job idempotency, partial-delivery
refunds, core-section failure full refund, and the stale-heartbeat reaper.
"""

from __future__ import annotations

import re
import time

import pytest

from core.utils import db_connection
from services import research_ai_client, research_ai_service as ras
from services import research_service as rsvc


# fixtures

def _card() -> dict:
    from core.stock_scorecard import compute_scorecard

    def _pt(end, val):
        return {"end": end, "val": val, "accn": "A", "filed": "2025-02-01"}

    def _dur(y1, y0):
        return {"annual": [_pt("2023-12-31", y0), _pt("2024-12-31", y1)],
                "quarters": [], "ttm": None, "tag": "T"}

    def _inst(y1, y0):
        return {"annual": [_pt("2023-12-31", y0), _pt("2024-12-31", y1)],
                "latest": _pt("2024-12-31", y1), "tag": "T"}

    facts = {"taxonomy": "us-gaap", "ifrs": False, "entity_name": "Strong Co",
             "vintage": "2025-02-01", "metrics": {
                 "revenue": _dur(500, 440), "gross_profit": _dur(220, 180),
                 "operating_income": _dur(90, 70), "net_income": _dur(70, 55),
                 "cfo": _dur(110, 85), "capex": _dur(25, 20),
                 "depreciation": _dur(20, 18), "sga": _dur(60, 55),
                 "interest_expense": _dur(5, 5), "shares_basic": _inst(100, 100),
                 "total_assets": _inst(600, 560), "current_assets": _inst(250, 230),
                 "current_liabilities": _inst(100, 95),
                 "total_liabilities": _inst(220, 210),
                 "retained_earnings": _inst(300, 250), "equity": _inst(380, 350),
                 "ppe_net": _inst(200, 190), "receivables": _inst(50, 48),
                 "cash": _inst(80, 70), "debt_lt": _inst(60, 60),
                 "debt_st": _inst(10, 10)}}

    import math
    candles, price = [], 100.0
    for i in range(300):
        price *= 1.001 + 0.004 * math.sin(i * 0.7)
        candles.append({"date": f"2026-01-{(i % 28) + 1:02d}", "close": round(price, 4)})
    factor = 18.0 / candles[-1]["close"]
    for bar in candles:
        bar["close"] = round(bar["close"] * factor, 6)

    card = compute_scorecard(
        facts, {"symbol": "STRO", "sector": "Technology", "market_cap": 1800.0,
                "beta": 1.1, "industry": "Widgets"}, candles)
    card["symbol"] = "STRO"
    return card, facts


def _valid_body(key: str) -> str:
    filler = (" The engine's filings-based context is the only source for these "
              "figures, and anything not present there is called out as missing "
              "rather than estimated.")
    if key == "financials":
        return ("Revenue reached 500 in the latest fiscal year, up from 440 the "
                "year before, with operating income of 90." + filler)
    if key == "valuation":
        return ("The engine solves for the growth the price implies; against the "
                "scenario table the base case sits near $1,800." + filler)
    return ("The checklist evidence is mixed and honestly reported, with every "
            "figure traced back to the computed context." + filler)


class StubClient:
    model = "stub-chat"
    last_usage = {"prompt_tokens": 100, "completion_tokens": 200}

    def __init__(self, fail_sections=()):
        self.fail_sections = set(fail_sections)
        self.calls: list[str] = []

    def chat_json(self, system, user, *, temperature=0.3, max_tokens=2000):
        m = re.search(r"Write the '(\w+)' section", user)
        key = m.group(1) if m else "synthesis"
        self.calls.append(key)
        if key in self.fail_sections:
            raise RuntimeError(f"provider down for {key}")
        return {
            "headline": f"{key} headline",
            "body_markdown": _valid_body(key),
            "key_points": ["Evidence-first reading of the computed numbers.",
                           "Second point kept short."],
            "citations": [{"type": "scorecard", "ref": "engine checklist"}],
            "confidence": "medium",
        }


@pytest.fixture()
def ai_stubs(monkeypatch):
    _, facts = _card()
    card, facts = _card()
    monkeypatch.setattr(research_ai_client, "is_configured", lambda: True)
    monkeypatch.setattr(ras, "get_scorecard", lambda symbol: card)
    monkeypatch.setattr(rsvc, "fetch_facts", lambda symbol: facts)
    monkeypatch.setattr(rsvc, "fetch_news",
                        lambda symbol: [{"title": "Strong quarter",
                                         "sentiment": "POSITIVE",
                                         "date": "2026-08-01"}])
    refunds: list[tuple] = []

    def _record_refund(user_id, job_id, credits=None, *, reason=""):
        refunds.append((user_id, job_id, credits, reason))
    monkeypatch.setattr(ras, "refund_job", _record_refund)
    return {"card": card, "facts": facts, "refunds": refunds}


@pytest.fixture()
def clean_jobs():
    def _wipe():
        with db_connection() as conn:
            for table in ("research_jobs", "research_reports",
                          "research_ai_events", "research_scorecards"):
                conn.execute(f"DELETE FROM {table}")
            conn.execute("DELETE FROM rate_limits WHERE key LIKE 'rsr:%'")
    _wipe()
    yield
    _wipe()


def _run_to_completion(client_stub, user_id=1, symbol="STRO", timeout=15.0):
    """Poll the job to a terminal status, or fail with what it was stuck on.

    The stub resolves in milliseconds, so the deadline only ever trips when the
    job thread is blocked on a resource — a saturated section pool or a held
    SQLite write lock. The last observed stage is reported for that case; a bare
    "did not finish in time" would not say which.
    """
    job_id, created = ras.start_report_job(user_id, symbol, credits_used=4)
    assert created is True
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        job = ras.get_job(job_id, user_id)
        if job and job["status"] in {"complete", "partial", "failed"}:
            return job_id, job
        last = (job or {}).get("status"), (job or {}).get("stage")
        time.sleep(0.05)
    raise AssertionError(f"job did not finish in time (last status/stage: {last!r})")


# grounding validator

class TestGrounding:
    def test_percent_and_scale_normalization(self):
        ctx = {"yield": 0.0472, "market_cap": 2_612_000_000, "pe": 26.2}
        body = "The yield is 4.72% and the cap $2.6B at a P/E of 26.2."
        assert ras.grounding_check(body, ctx) == []

    def test_invented_number_flagged(self):
        ctx = {"yield": 0.0472}
        body = "The margin is 42% per the filings."
        assert "42%" in ras.grounding_check(body, ctx)

    def test_rounding_within_tolerance(self):
        ctx = {"value": 0.0712}
        assert ras.grounding_check("growth of 7.1%", ctx) == []

    def test_years_and_small_counts_exempt(self):
        ctx = {"value": 100}
        body = "Since 2024, 3 of the 6 checks passed over 12 months."
        assert ras.grounding_check(body, ctx) == []

    def test_directional_phrasing_matches_negative(self):
        # Direction lives in the words; grounding only proves the number exists.
        ctx = {"checklist_detail": "OI -5.9% / price -4.4% (7d)"}
        body = "Open interest declined 5.9% while price fell 4.4% over the week."
        assert ras.grounding_check(body, ctx) == []

    def test_unrelated_number_still_flagged(self):
        ctx = {"oi_change_7d_pct": -5.9}
        assert ras.grounding_check("funding sat at 7.7%", ctx) == ["7.7%"]


# core-section rules

class TestCoreSections:
    def test_equity_needs_statements_narrative(self):
        assert ras._core_sections({}) == ("business", "financials")
        assert ras._core_sections({"asset_class": "equity"}) == \
            ("business", "financials")

    def test_macro_financials_is_degradable(self):
        # macro 'financials' is a driver readout, not statements — one flaky
        # gate must degrade the job to partial, not kill five good sections
        assert ras._core_sections({"asset_class": "crypto"}) == ("business",)
        assert ras._core_sections({"asset_class": "fx"}) == ("business",)


# section validator

class TestValidateSection:
    BASE = {"headline": "h", "body_markdown": "x" * 250,
            "key_points": ["a"], "citations": [{"type": "news", "ref": "r"}]}

    def test_rejects_short_body(self):
        payload = dict(self.BASE, body_markdown="short")
        with pytest.raises(ras.ResearchAIError):
            ras.validate_section(payload)

    def test_rejects_missing_citations(self):
        payload = dict(self.BASE, citations=[])
        with pytest.raises(ras.ResearchAIError):
            ras.validate_section(payload)

    def test_rejects_bad_citation_type(self):
        payload = dict(self.BASE, citations=[{"type": "vibes", "ref": "r"}])
        with pytest.raises(ras.ResearchAIError):
            ras.validate_section(payload)

    def test_advice_lint(self):
        payload = dict(self.BASE, body_markdown="You should buy this immediately. " + "x" * 250)
        with pytest.raises(ras.ResearchAIError):
            ras.validate_section(payload)

    def test_hard_grounding_fails_on_invented(self):
        payload = dict(self.BASE,
                       body_markdown="Revenue was 999 dollars in the year. " + "y" * 250)
        with pytest.raises(ras.ResearchAIError):
            ras.validate_section(payload, hard_grounding=True,
                                 context={"revenue": 500})

    def test_soft_grounding_annotates(self):
        payload = dict(self.BASE,
                       body_markdown="Revenue was 999 dollars in the year. " + "y" * 250)
        result = ras.validate_section(payload, hard_grounding=False,
                                      context={"revenue": 500})
        assert result["unverified_numbers"]


# job pipeline

class TestReportPipeline:
    def test_complete_report(self, ai_stubs, clean_jobs, monkeypatch):
        stub = StubClient()
        monkeypatch.setattr(research_ai_client, "get_client", lambda: stub)
        job_id, job = _run_to_completion(stub)
        assert job["status"] == "complete"
        assert job["report_id"]
        sections = job["report"]["sections"]["sections"]
        for key in ("business", "financials", "valuation", "bull", "bear",
                    "red_flags", "synthesis"):
            assert key in sections, f"{key} missing"
        assert set(stub.calls) >= {"business", "financials", "valuation",
                                   "bull", "bear", "red_flags", "synthesis"}

    def test_partial_two_failures_refund_half(self, ai_stubs, clean_jobs, monkeypatch):
        stub = StubClient(fail_sections={"red_flags", "bull"})
        monkeypatch.setattr(research_ai_client, "get_client", lambda: stub)
        job_id, job = _run_to_completion(stub)
        assert job["status"] == "partial"
        assert ai_stubs["refunds"], "two failed sections must refund"
        user_id, jid, credits, reason = ai_stubs["refunds"][-1]
        assert credits == 2

    def test_core_failure_fails_and_refunds(self, ai_stubs, clean_jobs, monkeypatch):
        stub = StubClient(fail_sections={"business"})
        monkeypatch.setattr(research_ai_client, "get_client", lambda: stub)
        job_id, job = _run_to_completion(stub)
        assert job["status"] == "failed"
        assert ai_stubs["refunds"]

    def test_job_idempotency(self, ai_stubs, clean_jobs, monkeypatch):
        stub = StubClient()
        monkeypatch.setattr(research_ai_client, "get_client", lambda: stub)
        job_id, _ = _run_to_completion(stub)
        # after completion a new job starts (old one is terminal) — verify the
        # active-job guard while running instead: create and check
        j2, created = ras.start_report_job(1, "STRO", credits_used=4)
        assert created is True  # previous job terminal → new one allowed
        active = ras.active_job_for(1, "STRO")
        assert active is not None
        j3, created3 = ras.start_report_job(1, "STRO", credits_used=4)
        assert created3 is False and j3 == active["job_id"]

    def test_bear_section_is_adversarial(self, ai_stubs):
        card, facts = ai_stubs["card"], ai_stubs["facts"]
        specs = ras._section_specs(card, facts, [])
        assert "AGAINST" in specs["bear"]["system"]
        assert specs["financials"]["hard_grounding"] is True
        assert specs["valuation"]["hard_grounding"] is True
        for spec in specs.values():
            assert ras._DELIM_OPEN in spec["user"]

    def test_deterministic_synthesis(self, ai_stubs):
        card = ai_stubs["card"]
        sections = {"business": {"headline": "B", "key_points": ["bp"]}}
        out = ras.deterministic_synthesis(card, sections)
        assert "bp" in out["body_markdown"]
        assert out["citations"][0]["type"] == "trigger"


class TestReaper:
    def test_stale_job_reaped_and_refunded(self, ai_stubs, clean_jobs, monkeypatch):
        refunds: list[tuple] = []

        def _record(user_id, job_id, credits=None, *, reason=""):
            refunds.append((user_id, credits, reason))
        monkeypatch.setattr(ras, "refund_job", _record)

        with db_connection() as conn:
            conn.execute(
                """INSERT INTO research_jobs
                   (job_id, user_id, symbol, status, stage, progress, credits_used,
                    heartbeat, created_at, updated_at)
                   VALUES ('deadbeef', 1, 'STRO', 'running', 'sections', 40, 4, ?, ?, ?)""",
                (time.time() - 20 * 60, "2026-09-01T00:00:00", "2026-09-01T00:00:00"),
            )
        monkeypatch.setattr(ras, "_last_reap_ts", 0.0)
        job = ras.get_job("deadbeef", 1)
        assert job["status"] == "failed"
        assert job["stage"] == "orphaned"
        assert refunds and refunds[0][1] == 4

    def test_get_job_owner_check(self, ai_stubs, clean_jobs):
        with db_connection() as conn:
            conn.execute(
                """INSERT INTO research_jobs
                   (job_id, user_id, symbol, status, stage, progress, credits_used,
                    heartbeat, created_at, updated_at)
                   VALUES ('jobuser2', 2, 'STRO', 'complete', 'complete', 100, 4, ?, ?, ?)""",
                (time.time(), "2026-09-01T00:00:00", "2026-09-01T00:00:00"),
            )
        assert ras.get_job("jobuser2", 1) is None
        assert ras.get_job("jobuser2", 2) is not None


class TestProviderFailureHandling:
    """Provider quota/balance errors must fail fast with a clear error message."""

    def test_provider_balance_error_fails_fast_clear_message(self, ai_stubs, clean_jobs, monkeypatch):
        class BrokeClient:
            model = "stub"
            last_usage = {}

            def chat_json(self, *a, **k):
                raise RuntimeError('Model API error 402: {"message":"Insufficient Balance"}')

        monkeypatch.setattr(research_ai_client, "get_client", lambda: BrokeClient())
        job_id, job = _run_to_completion(BrokeClient())
        assert job["status"] == "failed"
        # user-facing wording is generic — no provider/account details
        assert (job["error"] or "") ==             "The system is busy. Please try again later or contact support."
        assert "provider" not in (job["error"] or "").lower()
        assert "balance" not in (job["error"] or "").lower()
        assert ai_stubs["refunds"], "fatal provider error must refund"

    def test_transport_error_gets_one_retry(self, ai_stubs, clean_jobs, monkeypatch):
        flaky = type("Flaky", (), {
            "model": "stub", "last_usage": {"prompt_tokens": 5, "completion_tokens": 5},
            "calls": 0,
            "chat_json": None,
        })()

        def chat_json(system, user, *, temperature=0.3, max_tokens=2000):
            flaky.calls += 1
            if flaky.calls == 1:
                raise RuntimeError("connection timed out badly")
            import re as _re
            key = _re.search(r"Write the '(\w+)' section", user)
            key = key.group(1) if key else "synthesis"
            return {"headline": f"{key} h",
                    "body_markdown": _valid_body(key),
                    "key_points": ["One point."],
                    "citations": [{"type": "scorecard", "ref": "engine"}],
                    "confidence": "medium"}
        flaky.chat_json = chat_json
        monkeypatch.setattr(research_ai_client, "get_client", lambda: flaky)
        job_id, job = _run_to_completion(flaky)
        assert job["status"] == "complete"
        assert job["report"]["sections"]["sections"]["business"]["key_points"]
