"""
core/news_pipeline.py — Local Financial News Data Engine (6-Stage Pipeline)

Processes raw news headlines through a strict 6-stage pipeline:
  1. Text & Encoding Repair (html + ftfy)
  2. Language Guard (langdetect)
  3. Noise & Relevance Guard (keyword blacklists + optional zero-shot NLI)
  4. Financial Sentiment Analysis (ProsusAI/finbert or keyword fallback)
  5. Asset Class Categorization (regex rules + zero-shot fallback)
  6. Ticker Symbol & Entity Extraction (regex + spaCy + dictionary lookup)

All ML models are loaded ONCE into RAM via warm_models() at application startup.
If models are unavailable, high-precision keyword/regex fallbacks activate seamlessly.
"""

import os
import html
import hashlib
import logging
import re
import threading
from typing import Any, Dict, List, Tuple

logger = logging.getLogger("NewsWorker")

# OPTIONAL DEPENDENCY IMPORTS (graceful fallback if missing)

_ftfy = None
try:
    import ftfy as _ftfy
except ImportError:
    pass

_langdetect = None
try:
    import langdetect as _langdetect
    _langdetect.DetectorFactory.seed = 0  # deterministic
except ImportError:
    pass

# SINGLETON MODEL MANAGER

_models_lock = threading.Lock()
_models_ready = False
_finbert_pipeline = None
_zero_shot_pipeline = None
_spacy_nlp = None


def warm_models():
    """Load ML models into RAM once. Safe to call multiple times (idempotent).
    Should be called at application/worker startup, NOT inside request handlers.
    """
    global _models_ready, _finbert_pipeline, _zero_shot_pipeline, _spacy_nlp

    if _models_ready:
        return

    with _models_lock:
        if _models_ready:
            return

        if os.environ.get("ENABLE_LOCAL_ML", "false").lower() != "true":
            logger.info("Local ML models are disabled (ENABLE_LOCAL_ML != true). Running in high-performance keyword/regex mode.")
            _models_ready = True
            return

        # ── FinBERT Sentiment Model ──
        try:
            from transformers import pipeline as hf_pipeline
            _finbert_pipeline = hf_pipeline(
                "sentiment-analysis",
                model="ProsusAI/finbert",
                tokenizer="ProsusAI/finbert",
                device=-1,  # CPU only
                top_k=None,
            )
            logger.info("FinBERT sentiment model loaded into RAM.")
        except Exception as exc:
            logger.warning("FinBERT model unavailable, using keyword fallback: %s", exc)
            _finbert_pipeline = None

        # ── Zero-Shot NLI Classifier ──
        try:
            from transformers import pipeline as hf_pipeline
            _zero_shot_pipeline = hf_pipeline(
                "zero-shot-classification",
                model="cross-encoder/nli-distilroberta-base",
                device=-1,
            )
            logger.info("Zero-shot NLI classifier loaded into RAM.")
        except Exception as exc:
            logger.warning("Zero-shot model unavailable, using keyword fallback: %s", exc)
            _zero_shot_pipeline = None

        # ── spaCy NER Model ──
        try:
            import spacy
            _spacy_nlp = spacy.load("en_core_web_sm", disable=["parser", "lemmatizer"])
            logger.info("spaCy en_core_web_sm model loaded into RAM.")
        except Exception as exc:
            logger.warning("spaCy model unavailable, using regex fallback: %s", exc)
            _spacy_nlp = None

        _models_ready = True
        logger.info("All pipeline models initialized.")


def models_ready() -> bool:
    """Check if ML models have been loaded."""
    return _models_ready


# STAGE 1: TEXT & ENCODING REPAIR

# Common HTML entity patterns for regex fallback
_HTML_ENTITIES = {
    "&amp;": "&", "&lt;": "<", "&gt;": ">", "&quot;": '"',
    "&apos;": "'", "&#39;": "'", "&#8217;": "\u2019", "&#8216;": "\u2018",
    "&#8220;": "\u201c", "&#8221;": "\u201d", "&#8211;": "\u2013",
    "&#8212;": "\u2014", "&#160;": " ", "&nbsp;": " ",
}

def stage1_text_repair(text: str) -> str:
    """Decode HTML entities, fix broken UTF-8, normalize whitespace."""
    if not text:
        return ""

    # Decode nested HTML entities, repair mojibake, normalize whitespace.
    text = html.unescape(html.unescape(text))

    if _ftfy is not None:
        text = _ftfy.fix_text(text)
    else:
        for entity, char in _HTML_ENTITIES.items():
            text = text.replace(entity, char)

    text = re.sub(r'[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]', '', text)
    text = re.sub(r'\s+', ' ', text).strip()

    return text


# STAGE 2: LANGUAGE GUARD

def stage2_language_guard(text: str) -> Tuple[bool, str]:
    """Detect language. Returns (is_english, detected_language_code).
    If langdetect is unavailable, uses a heuristic ASCII check.
    """
    if not text or len(text) < 10:
        return True, "en"  # Too short to detect, allow through

    if _langdetect is not None:
        try:
            lang = _langdetect.detect(text)
            return lang == "en", lang
        except Exception:
            return True, "unknown"

    # Heuristic fallback: check ASCII ratio
    ascii_chars = sum(1 for c in text if ord(c) < 128)
    ratio = ascii_chars / len(text) if len(text) > 0 else 1.0
    if ratio < 0.70:
        return False, "non-ascii"
    return True, "en"


# STAGE 3: NOISE & RELEVANCE GUARD

# Blacklist patterns for personal finance / lifestyle / clickbait noise
_NOISE_PATTERNS = [
    # Personal finance / career advice
    r"\b(?:inherited|inheritance|mineral rights|job[- ]hopp|career|salary|"
    r"job market|retirement|401k|ira|savings account|credit score|mortgage rate|"
    r"social security|student loan|budgeting|frugal|coupon|grocery)\b",
    # Lifestyle / entertainment / non-financial
    r"\b(?:recipe|cooking|diet|weight loss|horoscope|zodiac|celebrity|"
    r"kardashian|reality tv|movie review|book review|wedding|baby|"
    r"pet care|gardening|home decor|fashion|beauty|travel tip|doctor|patient|hospital|medical)\b",
    # Clickbait signals
    r"\b(?:you won't believe|shocking truth|this weird trick|"
    r"doctors hate|one simple|secret to|life hack)\b",
    # Local non-financial municipal / community news
    r"\b(?:school board|pothole|town hall|homecoming|prom|"
    r"high school football|little league|recycling bin|hair restoration|"
    r"hair growth|fantasy football draft)\b",
]
_NOISE_RE = re.compile("|".join(_NOISE_PATTERNS), re.IGNORECASE)

# Retail advice, personal finance advice, portfolio recommendations, and starting clickbait phrases
_RETAIL_CLICKBAIT_PATTERNS = [
    r"\bif\s+(?:i\s+were|you\s+are)\s+starting\b",
    r"\bshould\s+you\s+(?:buy|sell)\b",
    r"\bhere\s+(?:is|'s)\s+(?:the\s+)?(?:first|best|top|only)\b",
    r"\bhere\s+(?:is|'s)\s+where\s+to\s+invest\b",
    r"\bthis\s+is\s+the\s+(?:first|best|top|only)\b",
    r"\b\d+\s+(?:stocks|etfs|crypto)\s+(?:you\s+should\s+)?(?:to\s+)?buy\b",
    r"\b(?:top|best)\s+\d*\s*(?:stocks?|etfs?)\s+(?:to\s+buy|for\s+20\d\d|for\s+long\s+term|to\s+hold|for\s+retirement)\b",
    r"\bbest\s+stock\s+to\s+buy\b",
    r"\bportfolio\s+from\s+scratch\b",
    r"\bfirst\s+(?:etf|stock)\s+i'd\s+buy\b",
    r"\bforget\s+[a-z0-9\s]+,\s*buy\b",
    r"\bis\s+[a-z0-9\s]+\s+a\s+buy\b",
    r"\bwhy\s+i'm\s+buying\b",
    r"\bmy\s+top\s+stock\b",
    r"\btop\s+\d+\s+stocks\b",
]
_RETAIL_CLICKBAIT_RE = re.compile("|".join(_RETAIL_CLICKBAIT_PATTERNS), re.IGNORECASE)

# High-impact market news keyword / signal override logic
_HIGH_IMPACT_PATTERNS = [
    r"\bIran\b",
    r"\bmilitary operations?\b",
    r"\b(?:battery energy|energy sector|energy market|energy department|energy prices|energy stocks|renewable energy|clean energy|energy storage|energy grid|energy crisis|energy supply)\b",
    r"\bTreasury\b",
    r"\bCommerce\b",
    r"\bSam Altman\b",
    r"\bElon Musk\b",
    r"\bJensen Huang\b",
    r"\bSatya Nadella\b",
    r"\bTim Cook\b",
    r"\bSundar Pichai\b",
    r"\bJeff Bezos\b",
    r"\bMark Zuckerberg\b",
    r"\bWarren Buffett\b",
    r"\bFederal Reserve\b",
    r"\bPentagon\b",
    r"\bWhite House\b",
    r"\bsanctions?\b",
    r"\btariffs?\b",
]
_HIGH_IMPACT_SIGNALS_RE = re.compile("|".join(_HIGH_IMPACT_PATTERNS), re.IGNORECASE)

# Positive financial market signal keywords (boost relevance)
_FINANCIAL_SIGNALS = re.compile(
    r"\b(?:stock|shares|equity|equities|market|trading|investor|"
    r"earnings|revenue|profit|loss|ipo|etf|bond|treasury|yield|"
    r"inflation|gdp|cpi|fed|fomc|rate hike|rate cut|monetary|"
    r"bitcoin|ethereum|crypto|btc|eth|defi|blockchain|"
    r"forex|fx|currency|eur/usd|gbp/usd|usd/jpy|"
    r"crude oil|gold|silver|brent|wti|opec|commodity|"
    r"s&p|nasdaq|dow jones|nifty|sensex|ftse|dax|"
    r"merger|acquisition|buyout|takeover|spinoff|"
    r"ceo|cfo|analyst|upgrade|downgrade|target price|"
    r"hedge fund|mutual fund|portfolio|allocation|"
    r"bull|bear|rally|crash|surge|plunge|volatility|"
    r"regulation|sec|finra|central bank|ecb|boe|rbi)\b",
    re.IGNORECASE
)


def stage3_relevance_guard(headline: str) -> Tuple[bool, str, float]:
    """Filter noise. Returns (is_relevant, reason, confidence).
    Uses clickbait/retail advice filtering, noise keyword blacklists, high-impact overrides,
    and optional zero-shot NLI classifier.
    """
    if not headline:
        return False, "Empty headline", 0.0

    if _RETAIL_CLICKBAIT_RE.search(headline):
        return False, "Irrelevant content: retail advice or clickbait pattern", 0.95

    noise_match = _NOISE_RE.search(headline)
    if noise_match:
        matched_term = noise_match.group(0).lower()
        # Allow through when strong financial signals are also present
        financial_signals = len(_FINANCIAL_SIGNALS.findall(headline))
        if financial_signals < 2:
            return False, f"Irrelevant content: noise keyword '{matched_term}'", 0.95

    high_impact_match = _HIGH_IMPACT_SIGNALS_RE.search(headline)
    if high_impact_match:
        matched_signal = high_impact_match.group(0)
        return True, f"Relevant: high-impact market signal detected ('{matched_signal}')", 0.95

    extracted_tickers = stage6_ticker_extraction(headline)
    if extracted_tickers:
        return True, f"Relevant: explicit tickers/entities detected ({', '.join(extracted_tickers)})", 0.95

    if _zero_shot_pipeline is not None:
        try:
            candidate_labels = [
                "financial market news",
                "personal finance or career story",
                "lifestyle or general news",
            ]
            result = _zero_shot_pipeline(headline, candidate_labels)
            scores = dict(zip(result["labels"], result["scores"]))
            market_score = scores.get("financial market news", 0.0)

            if market_score < 0.50:
                top_label = result["labels"][0]
                return False, f"Irrelevant content: {top_label} (confidence {market_score:.2f})", market_score

            return True, "Relevant: financial market news", market_score
        except Exception:
            pass

    financial_hits = len(_FINANCIAL_SIGNALS.findall(headline))
    if financial_hits >= 1:
        confidence = min(0.50 + (financial_hits * 0.10), 0.95)
        return True, "Relevant: financial keywords detected", confidence

    # No financial signal and no noise — allow through with low confidence
    return True, "Allowed: no clear signal", 0.40


# STAGE 4: FINANCIAL SENTIMENT ANALYSIS

# High-severity legal / fraud risk event pattern
_LEGAL_FRAUD_RISK_KW = re.compile(
    r"\b(?:"
    r"securities fraud|class[- ]action|lead plaintiff|opportunity to lead|"
    r"deadline to lead|deadline to lead lawsuit|lead lawsuit|lead securities fraud lawsuit|"
    r"sec investigation|doj investigation|regulatory investigation|"
    r"fraud allegations|accounting fraud|accounting irregularities|"
    r"shareholder lawsuit|investor lawsuit|fraud lawsuit|lawsuit filed|"
    r"subpoena|indictment|criminal charges|bribe|bribery|embezzlement|"
    r"investors who lost money|shareholders who suffered losses"
    r")\b",
    re.IGNORECASE
)

# Exclusion for legal dismissal / dropped charges / cleared
_LEGAL_DISMISSAL_KW = re.compile(
    r"\b(?:"
    r"dismisses|dismissed|dismissal|case dismissed|lawsuit dismissed|"
    r"charges dropped|cleared of wrongdoing|acquitted|found not guilty"
    r")\b",
    re.IGNORECASE
)

# Keyword-based sentiment fallback dictionaries
_BULLISH_KW = re.compile(
    r"\b(?:surge|surges|surging|rally|rallies|rallying|soar|soars|soaring|gain|gains|gaining|profit|profits|boom|booming|bullish|record high|upgrade|upgrades|beat|beats|outperform|outperforms|growth|recover|recovers|recovery|optimism|breakthrough|strong|upbeat|positive|milestone|all-time high|green|inflow|inflows)\b",
    re.IGNORECASE
)
_BEARISH_KW = re.compile(
    r"\b(?:crash|crashes|crashing|slump|slumps|plunge|plunges|plummet|plummets|fall|falls|falling|loss|losses|recession|bearish|downgrade|downgrades|miss|misses|underperform|underperforms|decline|declines|declining|fear|crisis|warning|weak|cut|cuts|layoff|layoffs|default|defaults|bankruptcy|sell-off|selloff|red|dump|dumps|outflow|outflows|probe|probes|lawsuit|lawsuits|fraud|fine|fines|penalty|hack|hacks|breach)\b",
    re.IGNORECASE
)


def stage4_sentiment(headline: str) -> Tuple[str, float]:
    """Compute financial sentiment. Returns (sentiment, confidence).
    Explicit high-severity legal/fraud risk events are classified as Bearish (>= 0.85),
    unless legal action was dismissed or cleared.
    Uses FinBERT if available, keyword fallback otherwise.
    """
    if not headline:
        return "neutral", 0.50

    if _LEGAL_FRAUD_RISK_KW.search(headline) and not _LEGAL_DISMISSAL_KW.search(headline):
        return "bearish", 0.90

    if _finbert_pipeline is not None:
        try:
            results = _finbert_pipeline(headline[:512])  # FinBERT max 512 tokens
            if results and isinstance(results, list):
                if isinstance(results[0], list):
                    results = results[0]
                best = max(results, key=lambda x: x["score"])
                label = best["label"].lower()
                confidence = round(best["score"], 4)

                sentiment_map = {
                    "positive": "bullish",
                    "negative": "bearish",
                    "neutral": "neutral",
                }
                return sentiment_map.get(label, "neutral"), confidence
        except Exception:
            pass

    bullish_hits = len(_BULLISH_KW.findall(headline))
    bearish_hits = len(_BEARISH_KW.findall(headline))

    if bullish_hits > bearish_hits:
        confidence = min(0.55 + (bullish_hits * 0.08), 0.90)
        return "bullish", round(confidence, 4)
    elif bearish_hits > bullish_hits:
        confidence = min(0.55 + (bearish_hits * 0.08), 0.90)
        return "bearish", round(confidence, 4)
    else:
        return "neutral", 0.50


# STAGE 5: ASSET CLASS CATEGORIZATION

_ASSET_RULES = {
    "Crypto": re.compile(
        r"\b(?:bitcoin|btc|ethereum|eth|solana|xrp|ripple|"
        r"dogecoin|doge|cardano|ada|polkadot|dot|avalanche|avax|"
        r"chainlink|link|litecoin|ltc|polygon|matic|"
        r"crypto|blockchain|defi|nft|stablecoin|binance|coinbase|"
        r"staking|mining|token|altcoin|memecoin|web3|"
        r"uniswap|aave|ondo|pepe|shib)\b",
        re.IGNORECASE
    ),
    "Forex": re.compile(
        r"\b(?:forex|fx|eur/usd|gbp/usd|usd/jpy|aud/usd|"
        r"usd/cad|nzd/usd|usd/chf|eur/gbp|"
        r"currency pair|exchange rate|dollar index|dxy|"
        r"central bank rate|interest rate decision|"
        r"ecb rate|boe rate|rbi rate|fed fund)\b",
        re.IGNORECASE
    ),
    "Commodities": re.compile(
        r"\b(?:"
        r"crude oil|crude|brent|wti|gold|silver|platinum|palladium|copper|iron ore|aluminium|aluminum|"
        r"natural gas|opec|oil price|oil prices|bullion|"
        r"commodity|commodities|wheat|corn|soybean|palm oil|cocoa|coffee|"
        r"lithium|uranium|nickel|"
        r"lead\s+(?:price|prices|market|markets|futures|metal|ore|ingot|ingots|supply|supplies|smelter|smelting|output|bullion)"
        r")\b",
        re.IGNORECASE
    ),
    "Macroeconomics": re.compile(
        r"\b(?:"
        r"gdp|cpi|cpi report|inflation|unemployment|nonfarm payroll|"
        r"pmi|consumer confidence|retail sales|"
        r"tariffs?|trade deficit|trade surplus|trade war|balance of payments|"
        r"federal reserve|fed rate|fed funds|central bank|treasury yields?|treasury department|treasury|"
        r"commerce department|energy department|defense department|pentagon|white house|"
        r"military operations?|labor market|sanctions?|"
        r"government shutdown|debt ceiling|fiscal policy|"
        r"yield curve|recession risk|global growth|economic outlook|stagflation"
        r")\b",
        re.IGNORECASE
    ),
    "Equities": re.compile(
        r"\b(?:"
        r"stock|stocks|shares|equity|equities|"
        r"earnings|revenue|eps|dividend|buyback|"
        r"ipo|spac|nasdaq|nyse|s&p 500|s&p500|"
        r"dow jones|nifty|sensex|ftse|dax|"
        r"market cap|pe ratio|price target|"
        r"merger|acquisition|takeover|buyout|spinoff|"
        r"sam altman|elon musk|jensen huang|satya nadella|tim cook|sundar pichai|jeff bezos|mark zuckerberg|warren buffett|"
        r"industry leaders"
        r")\b",
        re.IGNORECASE
    ),
}


def stage5_asset_class(headline: str) -> Tuple[str, float]:
    """Categorize into asset class. Returns (asset_class, confidence).
    Prioritizes explicit tickers / corporate entities for Equities,
    and applies disambiguated asset class rules.
    """
    if not headline:
        return "Equities", 0.40

    crypto_matches = len(_ASSET_RULES["Crypto"].findall(headline))
    forex_matches = len(_ASSET_RULES["Forex"].findall(headline))

    explicit_equity_ticker = bool(re.search(
        r"\$[A-Z]{1,5}\b|\([A-Z]{1,5}\)|(?:NASDAQ|NYSE|AMEX)\s*:\s*[A-Z]{1,5}",
        headline
    ))
    corp_entity_match = bool(re.search(
        r"\b(?:Corporation|Corp|Inc|Incorporated|Ltd|Limited|Holdings|Co\.|Company)\b",
        headline,
        re.IGNORECASE
    ))

    extracted_tickers = stage6_ticker_extraction(headline)
    has_equity_ticker = any(
        t for t in extracted_tickers
        if t not in _CRYPTO_TICKERS.values() and "/" not in t and not t.startswith("^")
    )

    if (explicit_equity_ticker or corp_entity_match or has_equity_ticker) and crypto_matches == 0 and forex_matches == 0:
        return "Equities", 0.90

    scores = {}
    for asset_class, pattern in _ASSET_RULES.items():
        matches = pattern.findall(headline)
        if matches:
            scores[asset_class] = len(matches)

    if scores:
        best = max(scores, key=scores.get)
        confidence = min(0.70 + (scores[best] * 0.05), 0.98)
        return best, round(confidence, 4)

    if _zero_shot_pipeline is not None:
        try:
            labels = ["Equities", "Crypto", "Forex", "Commodities", "Macroeconomics"]
            result = _zero_shot_pipeline(headline, labels)
            top_label = result["labels"][0]
            top_score = result["scores"][0]
            return top_label, round(top_score, 4)
        except Exception:
            pass

    return "Equities", 0.40


# STAGE 6: TICKER SYMBOL & ENTITY EXTRACTION

# Explicit ticker patterns
_TICKER_REGEX = re.compile(
    r"\$([A-Z]{1,5})\b"                  # $AAPL, $TSLA
    r"|(?:NASDAQ|NYSE|AMEX|LSE|BSE|NSE)\s*:\s*([A-Z]{1,5})"  # NASDAQ: NVDA
    r"|\(([A-Z]{1,5})\)"                 # (MSFT)
    r"|\b([A-Z]{3}/[A-Z]{3})\b",        # EUR/USD
    re.IGNORECASE
)

# Ambiguous common English words that map to tickers
_AMBIGUOUS_COMPANY_WORDS = {
    "arm": (r"\barm\b", r"\b(?:broken arm|arm in arm|arm muscle|arm's length|under arm)\b"),
    "apple": (r"\bapple\b", r"\b(?:apple pie|apple juice|apple cider|apple orchard|apple tree|adam's apple)\b"),
    "target": (r"\btarget\b", r"\b(?:target audience|target practice|on target|hit the target|target date)\b"),
    "ford": (r"\bford\b", r"\b(?:ford the river|ford a stream|wading across the ford)\b"),
    "block": (r"\bblock\b", r"\b(?:building block|cell block|block party|writer's block|road block|stumbling block)\b"),
}

# Crypto name -> ticker mapping
_CRYPTO_TICKERS = {
    "bitcoin": "BTC", "btc": "BTC",
    "ethereum": "ETH", "eth": "ETH", "ether": "ETH",
    "solana": "SOL", "sol": "SOL",
    "ripple": "XRP", "xrp": "XRP",
    "dogecoin": "DOGE", "doge": "DOGE",
    "cardano": "ADA", "ada": "ADA",
    "polkadot": "DOT", "dot": "DOT",
    "avalanche": "AVAX", "avax": "AVAX",
    "chainlink": "LINK", "link": "LINK",
    "litecoin": "LTC", "ltc": "LTC",
    "polygon": "MATIC", "matic": "MATIC",
    "binance coin": "BNB", "bnb": "BNB",
    "tron": "TRX", "trx": "TRX",
    "shiba inu": "SHIB", "shib": "SHIB",
    "pepe": "PEPE",
}

# Company name -> ticker mapping (top 80 most referenced)
_COMPANY_TICKERS = {
    "apple": "AAPL", "microsoft": "MSFT", "nvidia": "NVDA",
    "alphabet": "GOOGL", "google": "GOOGL", "amazon": "AMZN",
    "meta": "META", "facebook": "META", "tesla": "TSLA",
    "berkshire hathaway": "BRK.B", "jpmorgan": "JPM",
    "johnson & johnson": "JNJ", "visa": "V",
    "walmart": "WMT", "unitedhealth": "UNH",
    "procter & gamble": "PG", "mastercard": "MA",
    "exxonmobil": "XOM", "exxon": "XOM",
    "chevron": "CVX", "coca-cola": "KO",
    "pfizer": "PFE", "disney": "DIS", "walt disney": "DIS",
    "intel": "INTC", "cisco": "CSCO", "ibm": "IBM",
    "oracle": "ORCL", "salesforce": "CRM",
    "netflix": "NFLX", "adobe": "ADBE",
    "advanced micro devices": "AMD", "amd": "AMD",
    "broadcom": "AVGO", "qualcomm": "QCOM",
    "texas instruments": "TXN", "paypal": "PYPL",
    "block": "SQ", "square": "SQ",
    "snowflake": "SNOW", "palantir": "PLTR",
    "coinbase": "COIN", "robinhood": "HOOD",
    "microstrategy": "MSTR", "strategy": "MSTR",
    "uber": "UBER", "lyft": "LYFT",
    "airbnb": "ABNB", "spotify": "SPOT",
    "shopify": "SHOP", "datadog": "DDOG",
    "crowdstrike": "CRWD", "palo alto networks": "PANW",
    "zoom": "ZM", "zoom video": "ZM",
    "dell": "DELL", "hp": "HPQ", "lenovo": "LNVGY",
    "boeing": "BA", "lockheed martin": "LMT",
    "raytheon": "RTX", "general electric": "GE",
    "ford": "F", "general motors": "GM",
    "paramount": "PARA", "warner bros": "WBD",
    "comcast": "CMCSA", "at&t": "T",
    "verizon": "VZ", "t-mobile": "TMUS",
    "bank of america": "BAC", "wells fargo": "WFC",
    "goldman sachs": "GS", "morgan stanley": "MS",
    "citigroup": "C", "blackrock": "BLK",
    "charles schwab": "SCHW",
    "caterpillar": "CAT", "deere": "DE", "john deere": "DE",
    "starbucks": "SBUX", "mcdonald's": "MCD", "mcdonalds": "MCD",
    "nike": "NKE", "lululemon": "LULU",
    "costco": "COST", "target": "TGT", "home depot": "HD",
    "spacex": "SPACE",  # private but commonly referenced
    "arm": "ARM", "arm holdings": "ARM",
    "gamestop": "GME", "amc": "AMC",
}

# Index/market references
_INDEX_TICKERS = {
    "s&p 500": "^GSPC", "s&p500": "^GSPC", "spy": "SPY",
    "dow jones": "^DJI", "dow": "^DJI",
    "nasdaq": "^IXIC", "nasdaq composite": "^IXIC",
    "russell 2000": "^RUT",
    "nifty": "^NSEI", "nifty 50": "^NSEI",
    "sensex": "^BSESN",
    "ftse": "^FTSE", "ftse 100": "^FTSE",
    "dax": "^GDAXI",
}


def stage6_ticker_extraction(headline: str) -> List[str]:
    """Extract stock tickers, crypto symbols, and index references.
    Returns deduplicated list of ticker strings.
    """
    if not headline:
        return []

    tickers = set()
    text_lower = headline.lower()

    for match in _TICKER_REGEX.finditer(headline):
        groups = match.groups()
        for g in groups:
            if g:
                tickers.add(g.upper())

    for name, ticker in _CRYPTO_TICKERS.items():
        if re.search(r'\b' + re.escape(name) + r'\b', text_lower):
            tickers.add(ticker)

    for name, ticker in _COMPANY_TICKERS.items():
        if re.search(r'\b' + re.escape(name) + r'\b', text_lower):
            if name in _AMBIGUOUS_COMPANY_WORDS:
                _, neg_pattern = _AMBIGUOUS_COMPANY_WORDS[name]
                if re.search(neg_pattern, text_lower):
                    continue
            tickers.add(ticker)

    for name, ticker in _INDEX_TICKERS.items():
        if name in text_lower:
            tickers.add(ticker)

    if _spacy_nlp is not None:
        try:
            doc = _spacy_nlp(headline)
            for ent in doc.ents:
                if ent.label_ == "ORG":
                    org_lower = ent.text.lower().strip()
                    if org_lower in _COMPANY_TICKERS:
                        tickers.add(_COMPANY_TICKERS[org_lower])
        except Exception:
            pass

    return sorted(tickers)


# LINK HASH DEDUPLICATION

def compute_link_hash(url: str) -> str:
    """SHA-256 hash of a URL for deduplication."""
    return hashlib.sha256(url.strip().lower().encode("utf-8")).hexdigest()


# MASTER PIPELINE PROCESSOR

def process_headline(headline: str, source_url: str = "") -> Dict[str, Any]:
    """Run a single headline through the full 6-stage pipeline.

    Returns structured JSON dict with either:
      {"status": "ACCEPTED", "headline": ..., "metadata": {...}}
    or:
      {"status": "REJECTED", "reason": "..."}
    """

    # -- Stage 1: Text & Encoding Repair --
    clean_headline = stage1_text_repair(headline)
    if not clean_headline:
        return {"status": "REJECTED", "reason": "Empty headline after text repair"}

    # -- Stage 2: Language Guard --
    is_english, detected_lang = stage2_language_guard(clean_headline)
    if not is_english:
        return {"status": "REJECTED", "reason": f"Non-English content (detected: {detected_lang})"}

    # -- Stage 3: Noise & Relevance Guard --
    is_relevant, relevance_reason, relevance_conf = stage3_relevance_guard(clean_headline)
    if not is_relevant:
        return {"status": "REJECTED", "reason": relevance_reason}

    # -- Stage 4: Financial Sentiment --
    sentiment, sentiment_confidence = stage4_sentiment(clean_headline)

    # -- Stage 5: Asset Class --
    asset_class, asset_confidence = stage5_asset_class(clean_headline)

    # -- Stage 6: Ticker Extraction --
    affected_tickers = stage6_ticker_extraction(clean_headline)

    return {
        "status": "ACCEPTED",
        "headline": clean_headline,
        "source_url": source_url,
        "metadata": {
            "sentiment": sentiment,
            "sentiment_confidence": sentiment_confidence,
            "asset_class": asset_class,
            "asset_confidence": asset_confidence,
            "affected_tickers": affected_tickers,
        }
    }


def process_batch(items: list) -> tuple:
    """Process a batch of raw items through the pipeline.
    Each item should have 'headline' and 'link' keys.

    Returns (accepted_items, rejected_items).
    """
    accepted = []
    rejected = []

    for item in items:
        headline = item.get("headline") or item.get("title") or ""
        link = item.get("link") or item.get("url") or ""

        result = process_headline(headline, link)

        if result["status"] == "ACCEPTED":
            accepted.append(result)
        else:
            rejected.append(result)

    return accepted, rejected
