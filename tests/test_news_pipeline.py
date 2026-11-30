"""
tests/test_news_pipeline.py — Permanent Standalone Unit Tests for 6-Stage News Pipeline

Tests all 6 pipeline stages in core/news_pipeline.py and verifies all 5 acceptance criteria:
  1. Retail advice/clickbait headline rejection in Stage 3.
  2. High-impact market signal override acceptance in Stage 3 ("Iran", "energy", "Treasury", etc.).
  3. Disambiguation of verb "lead" from Commodities asset class rules.
  4. Equities classification prioritization for corporate entities and tickers in Stage 5.
  5. Bearish classification with high confidence (>= 0.85) for legal/fraud risk events in Stage 4.
"""

from __future__ import annotations

import os
import sys

# Ensure repository root is on sys.path
ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)
os.chdir(ROOT)

from core.news_pipeline import (
    stage1_text_repair,
    stage2_language_guard,
    stage3_relevance_guard,
    stage4_sentiment,
    stage5_asset_class,
    stage6_ticker_extraction,
    process_headline,
    process_batch,
    compute_link_hash,
)


def test_stage1_text_repair():
    """Stage 1: Text & Encoding Repair test."""
    raw_text = "Capital Economics Warns Foreign Buying Boom Could Signal Risks for the S&amp;P 500 &#8217;s Surge"
    repaired = stage1_text_repair(raw_text)
    assert "&amp;" not in repaired, f"Failed to unescape &amp;: {repaired}"
    assert "&#8217;" not in repaired, f"Failed to unescape numeric entity: {repaired}"
    assert "S&P 500" in repaired, f"Expected 'S&P 500' in repaired text: {repaired}"
    assert "’" in repaired or "'" in repaired, f"Expected apostrophe in repaired text: {repaired}"


def test_stage2_language_guard():
    """Stage 2: Language Guard test."""
    german_text = "Börse Frankfurt schließt im Plus nach Zinsentscheid der EZB"
    english_text = "Federal Reserve signals potential rate cut at next FOMC meeting"
    is_eng_de, lang_de = stage2_language_guard(german_text)
    is_eng_en, lang_en = stage2_language_guard(english_text)

    assert not is_eng_de, f"German text should not pass language guard: {lang_de}"
    assert is_eng_en, f"English text should pass language guard: {lang_en}"


def test_stage3_relevance_guard():
    """Stage 3: Noise & Relevance Guard test."""
    lifestyle_text = "In HelloNation, Hair Restoration Expert Dr. Sharon Keene Explains Healthy Hair Growth"
    market_text = "SpaceX vs. Nvidia: Which Trillion-Dollar AI Stock Is the Better Buy After Pullback?"

    rel_life, reason_life, conf_life = stage3_relevance_guard(lifestyle_text)
    rel_mkt, reason_mkt, conf_mkt = stage3_relevance_guard(market_text)

    assert not rel_life, f"Lifestyle headline should be rejected: {reason_life}"
    assert rel_mkt, f"Market headline should be accepted: {reason_mkt}"


def test_stage4_sentiment():
    """Stage 4: Financial Sentiment Analysis test."""
    bull_headline = "Bitcoin surges past $100K amid record spot ETF inflows and market optimism"
    bear_headline = "Tesla stock plummets 8% as revenue misses estimates and layoffs loom"

    bull_s, bull_c = stage4_sentiment(bull_headline)
    bear_s, bear_c = stage4_sentiment(bear_headline)

    assert bull_s == "bullish", f"Expected bullish, got {bull_s} ({bull_c})"
    assert bear_s == "bearish", f"Expected bearish, got {bear_s} ({bear_c})"


def test_stage5_asset_class():
    """Stage 5: Asset Class Categorization test."""
    crypto_h = "Ondo Network Goes Live as Execution Layer for Open Financial Markets"
    forex_h = "EUR/USD declines as European Central Bank hints at dovish monetary policy"
    equity_h = "Microsoft Says MDASH Beats Claude Mythos and GPT-5.6 Sol in Cybersecurity Test"

    asset_c, _ = stage5_asset_class(crypto_h)
    asset_f, _ = stage5_asset_class(forex_h)
    asset_e, _ = stage5_asset_class(equity_h)

    assert asset_c == "Crypto", f"Expected Crypto, got {asset_c}"
    asset_f_str = str(asset_f)
    assert asset_f_str == "Forex", f"Expected Forex, got {asset_f_str}"
    assert asset_e == "Equities", f"Expected Equities, got {asset_e}"


def test_stage6_ticker_extraction():
    """Stage 6: Ticker Symbol & Entity Extraction test."""
    headline_tickers = "Microsoft and $NVDA partner on new AI chips for (NASDAQ: AAPL) and Bitcoin"
    extracted_tickers = stage6_ticker_extraction(headline_tickers)

    expected = {"MSFT", "NVDA", "AAPL", "BTC"}
    assert expected.issubset(set(extracted_tickers)), (
        f"Missing expected tickers {expected - set(extracted_tickers)} from {extracted_tickers}"
    )


def test_criterion1_retail_clickbait_rejection():
    """Acceptance Criterion 1:
    Headline 'If I Were Starting My Portfolio From Scratch Today, This Is the First ETF I'd Buy'
    must be REJECTED by Stage 3 (Clickbait/retail advice pattern).
    """
    clickbait_headline = (
        "If I Were Starting My Portfolio From Scratch Today, This Is the First ETF I'd Buy"
    )
    is_relevant, reason, conf = stage3_relevance_guard(clickbait_headline)
    assert not is_relevant, (
        f"Criterion 1 FAIL: Clickbait headline was ACCEPTED. Reason: {reason}"
    )
    assert "retail advice or clickbait pattern" in reason or "Irrelevant" in reason, (
        f"Criterion 1 FAIL: Unexpected rejection reason: {reason}"
    )


def test_criterion2_high_impact_market_signal_override():
    """Acceptance Criterion 2:
    Headlines 'US pauses military operations against Iran...',
    'Georgia Power cuts ribbon on new Moody battery energy...', and
    'Sam Altman heads to Washington to meet Treasury...' must be ACCEPTED by Stage 3.
    """
    h1 = "US pauses military operations against Iran amid rising geopolitical tension"
    h2 = "Georgia Power cuts ribbon on new Moody battery energy storage project"
    h3 = "Sam Altman heads to Washington to meet Treasury officials on AI infrastructure"

    for h in [h1, h2, h3]:
        is_relevant, reason, conf = stage3_relevance_guard(h)
        assert is_relevant, (
            f"Criterion 2 FAIL: High-impact headline was REJECTED: '{h}'. Reason: {reason}"
        )
        assert conf >= 0.90, (
            f"Criterion 2 FAIL: High-impact headline confidence too low ({conf}): '{h}'"
        )


def test_criterion3_lead_verb_commodities_disambiguation():
    """Acceptance Criterion 3:
    Commodity matching for 'lead' must be restricted to metal/mining contexts
    and exclude verb usage like 'Opportunity to Lead Lawsuit'.
    """
    lawsuit_headline = (
        "Insulet Corporation (PODD) Investors Who Lost Money Have Opportunity to Lead Securities Fraud Lawsuit"
    )
    asset_class, conf = stage5_asset_class(lawsuit_headline)
    assert asset_class != "Commodities", (
        f"Criterion 3 FAIL: Headline containing verb 'lead' was wrongly classified as Commodities. Got {asset_class}"
    )

    actual_commodity_headline = "Lead futures surge as smelter shutdowns constraint supply"
    com_asset, com_conf = stage5_asset_class(actual_commodity_headline)
    assert com_asset == "Commodities", (
        f"Criterion 3 FAIL: Real metal lead headline was not classified as Commodities. Got {com_asset}"
    )


def test_criterion4_equities_prioritization_and_fraud_lawsuit_asset_class():
    """Acceptance Criterion 4:
    Stage 5 prioritizes Equities classification whenever explicit tickers (e.g. PODD, (PODD), $PODD)
    or corporate entity names (e.g. Insulet Corporation) are present.
    Ensures 'Insulet Corporation (PODD) Investors Who Lost Money Have Opportunity to Lead Securities Fraud Lawsuit'
    is classified as Equities.
    """
    fraud_headline = (
        "Insulet Corporation (PODD) Investors Who Lost Money Have Opportunity to Lead Securities Fraud Lawsuit"
    )
    asset_class, conf = stage5_asset_class(fraud_headline)
    assert asset_class == "Equities", (
        f"Criterion 4 FAIL: Corporate entity/ticker headline got asset class '{asset_class}', expected 'Equities'"
    )
    assert conf >= 0.85, (
        f"Criterion 4 FAIL: Equities prioritization confidence too low ({conf})"
    )


def test_criterion5_bearish_lawsuit_fraud_sentiment():
    """Acceptance Criterion 5:
    Stage 4 explicitly classifies high-severity legal/fraud risk event headlines
    (securities fraud, class-action, lead plaintiff, SEC investigation, etc.)
    as Bearish with high confidence (>= 0.85).
    Ensures 'Insulet Corporation (PODD) Investors Who Lost Money Have Opportunity to Lead Securities Fraud Lawsuit'
    is classified as Bearish.
    """
    fraud_headline = (
        "Insulet Corporation (PODD) Investors Who Lost Money Have Opportunity to Lead Securities Fraud Lawsuit"
    )
    sentiment, confidence = stage4_sentiment(fraud_headline)
    assert sentiment == "bearish", (
        f"Criterion 5 FAIL: Fraud lawsuit headline sentiment was '{sentiment}', expected 'bearish'"
    )
    assert confidence >= 0.85, (
        f"Criterion 5 FAIL: Fraud lawsuit headline confidence was {confidence}, expected >= 0.85"
    )


def test_full_pipeline_process_headline_integration():
    """Full integration test of process_headline and process_batch."""
    headline = "Insulet Corporation (PODD) Investors Who Lost Money Have Opportunity to Lead Securities Fraud Lawsuit"
    url = "https://example.com/insulet-lawsuit"
    res = process_headline(headline, url)

    assert res["status"] == "ACCEPTED"
    assert res["headline"] == headline
    assert res["source_url"] == url
    meta = res["metadata"]
    assert meta["sentiment"] == "bearish"
    assert meta["sentiment_confidence"] >= 0.85
    assert meta["asset_class"] == "Equities"
    assert "PODD" in meta["affected_tickers"]

    batch_items = [
        {"headline": headline, "link": url},
        {"headline": "If I Were Starting My Portfolio From Scratch Today, This Is the First ETF I'd Buy", "link": "https://example.com/clickbait"},
    ]
    accepted, rejected = process_batch(batch_items)
    assert len(accepted) == 1
    assert len(rejected) == 1

    link_hash = compute_link_hash(url)
    assert len(link_hash) == 64


if __name__ == "__main__":
    passed = 0
    failed = 0
    tests = [v for k, v in list(globals().items()) if k.startswith("test_") and callable(v)]
    print("=" * 60)
    print(f"RUNNING {len(tests)} STANDALONE UNIT TESTS FOR NEWS PIPELINE")
    print("=" * 60)
    for test_fn in tests:
        try:
            test_fn()
            print(f"[PASS] {test_fn.__name__}")
            passed += 1
        except Exception as exc:
            print(f"[FAIL] {test_fn.__name__}: {exc}")
            failed += 1
    print("=" * 60)
    print(f"TEST RESULTS: {passed} PASSED, {failed} FAILED")
    print("=" * 60)
    if failed > 0:
        sys.exit(1)
    else:
        sys.exit(0)
