"""SEC EDGAR XBRL adapter (free, no API key).

Fetches ``data.sec.gov/api/xbrl/companyfacts/{cik}.json`` and distills it
into the ~50-field extract the scorecard engine consumes. The raw payload
runs multi-MB for large filers, so only the distilled extract is cached
(``edgar_company_facts``), never the blob.

SEC fair-access rules: requests MUST carry an identifying User-Agent
(``RESEARCH_EDGAR_USER_AGENT`` env, format ``"Name contact@email"``) and
stay ≤10 req/s. Our usage is one fetch per symbol per day, so a simple
retry is enough — no rate limiter needed.

All DB access funnels through ``core.utils.db_connection`` (architecture
guard: no direct sqlite3.connect outside the choke points).
"""

from __future__ import annotations

import datetime as dt_lib
import json
import logging
import os
import time

import requests

from core.utils import db_connection

logger = logging.getLogger(__name__)

EDGAR_HOST = "https://www.sec.gov"
DATA_HOST = "https://data.sec.gov"
TICKERS_URL = EDGAR_HOST + "/files/company_tickers.json"
# SEC requires the literal "CIK" prefix + 10-digit zero-padded CIK in the path.
COMPANYFACTS_URL = DATA_HOST + "/api/xbrl/companyfacts/CIK{cik:010d}.json"

# Tag map: metric -> ordered tag candidates (first match wins)
# Candidates mix us-gaap and ifrs-full names; the distiller picks the first
# tag present under whichever taxonomy the filer uses, so one map serves
# 10-K (us-gaap) and 20-F/40-F (ifrs-full) filers alike. A candidate that
# a filer doesn't use simply doesn't match — the metric reports absent
# (honest na), it never fabricates.
TAG_MAP: dict[str, list[str]] = {
    # duration facts (income / cash flow)
    "revenue": ["RevenueFromContractWithCustomerExcludingAssessedTax", "Revenues",
                "SalesRevenueNet",
                "Revenue", "RevenueFromContractsWithCustomers"],
    "cogs": ["CostOfGoodsAndServicesSold", "CostOfRevenue", "CostOfSales"],
    "gross_profit": ["GrossProfit"],
    "operating_income": ["OperatingIncomeLoss", "ProfitLossFromOperatingActivities"],
    "net_income": ["NetIncomeLoss", "ProfitLoss", "ProfitLossAttributableToOwnersOfParent"],
    "cfo": ["NetCashProvidedByUsedInOperatingActivities",
            "CashFlowsFromUsedInOperatingActivities"],
    "capex": ["PaymentsToAcquirePropertyPlantAndEquipment", "PaymentsToAcquireProductiveAssets",
              "PurchaseOfPropertyPlantAndEquipment"],
    "depreciation": ["DepreciationDepletionAndAmortization", "Depreciation",
                     "DepreciationDepletionAndAmortisation",
                     "DepreciationAmortisationAndImpairment"],
    "sga": ["SellingGeneralAndAdministrativeExpense"],
    "interest_expense": ["InterestExpense", "InterestExpenseNonoperating", "FinanceCosts"],
    "income_tax": ["IncomeTaxExpenseBenefit",
                   "IncomeTaxExpenseContinuingOperations"],
    "pretax_income": [
        "IncomeLossFromContinuingOperationsBeforeIncomeTaxesExtraordinaryItemsNoncontrollingInterest",
        "IncomeLossFromContinuingOperationsBeforeIncomeTaxesMinorityInterestAndIncomeLossFromEquityMethodInvestments",
        "ProfitLossBeforeTax",
    ],
    "sbc": ["ShareBasedCompensation", "ShareBasedPaymentExpense"],
    # duration fact (weighted average) — narrative/EPS only, not F-Score dilution
    "shares_diluted": ["WeightedAverageNumberOfDilutedSharesOutstanding"],
    # instant facts (balance sheet)
    "total_assets": ["Assets"],
    "current_assets": ["AssetsCurrent", "CurrentAssets"],
    "current_liabilities": ["LiabilitiesCurrent", "CurrentLiabilities"],
    "total_liabilities": ["Liabilities"],
    "retained_earnings": ["RetainedEarningsAccumulatedDeficit", "RetainedEarnings"],
    "equity": ["StockholdersEquity", "Equity"],
    "ppe_net": ["PropertyPlantAndEquipmentNet", "PropertyPlantAndEquipment"],
    "receivables": ["ReceivablesNetCurrent", "AccountsReceivableNetCurrent",
                    "TradeAndOtherCurrentReceivables"],
    "cash": ["CashAndCashEquivalentsAtCarryingValue", "CashAndCashEquivalents"],
    "debt_lt": ["LongTermDebtNoncurrent", "LongTermDebt", "LongTermBorrowings"],
    "debt_st": ["LongTermDebtCurrent", "ShortTermBorrowings", "CurrentBorrowings"],
    # instant preferred (period-end basic); duration WASO basic as fallback
    "shares_basic": ["CommonStockSharesOutstanding", "WeightedAverageNumberOfSharesOutstandingBasic",
                     "IssuedNumberOfShares"],
}

DURATION_METRICS = frozenset({
    "revenue", "cogs", "gross_profit", "operating_income", "net_income",
    "cfo", "capex", "depreciation", "sga", "interest_expense",
    "income_tax", "pretax_income", "sbc", "shares_diluted",
})
INSTANT_METRICS = frozenset(set(TAG_MAP) - DURATION_METRICS)

_ANNUAL_FORMS = frozenset({"10-K", "20-F", "40-F"})
_MAX_ANNUAL_POINTS = 4
_MAX_QUARTER_POINTS = 8


class EdgarUnconfigured(Exception):
    """Raised when RESEARCH_EDGAR_USER_AGENT is missing."""


class EdgarFetchError(Exception):
    """Transport/upstream failure after retries."""


class EdgarNoData(EdgarFetchError):
    """companyfacts 404 — the CIK exists but publishes no machine-readable
    statements (ETFs, unit trusts). Distinct from an outage so callers can
    answer 'unsupported asset' instead of 'upstream failed'."""


# tables

_ensured = False


def _ensure_tables() -> None:
    global _ensured
    if _ensured:
        return
    with db_connection() as conn:
        conn.execute(
            """CREATE TABLE IF NOT EXISTS edgar_company_facts (
                cik        TEXT PRIMARY KEY,
                symbol     TEXT NOT NULL,
                payload    TEXT NOT NULL,
                fetched_at TEXT NOT NULL
            )"""
        )
        conn.execute(
            """CREATE TABLE IF NOT EXISTS edgar_tickers (
                ticker       TEXT PRIMARY KEY,
                cik          INTEGER NOT NULL,
                title        TEXT NOT NULL DEFAULT '',
                refreshed_at TEXT NOT NULL
            )"""
        )
    _ensured = True
    logger.info("EDGAR cache tables ready.")


# config

def user_agent() -> str:
    ua = (os.environ.get("RESEARCH_EDGAR_USER_AGENT") or "").strip()
    if not ua:
        raise EdgarUnconfigured(
            "RESEARCH_EDGAR_USER_AGENT is not set — SEC requires an "
            "identifying User-Agent (format: \"Name contact@email\")."
        )
    return ua


def is_configured() -> bool:
    return bool((os.environ.get("RESEARCH_EDGAR_USER_AGENT") or "").strip())


# HTTP

def _get_json(url: str, timeout: float, max_retries: int = 2,
              *, no_data_ok: bool = False) -> dict:
    headers = {
        "User-Agent": user_agent(),
        "Accept-Encoding": "gzip, deflate",
        "Accept": "application/json",
    }
    last_exc: Exception | None = None
    for attempt in range(max_retries + 1):
        try:
            resp = requests.get(url, headers=headers, timeout=timeout)
            if resp.status_code == 404:
                # A 404 on companyfacts means "no XBRL statements" (ETFs,
                # trusts), not a transport failure — callers route it to the
                # unsupported-asset path instead of a 502.
                if no_data_ok:
                    raise EdgarNoData("no companyfacts for this filer")
                raise EdgarFetchError("not found (404)")
            resp.raise_for_status()
            return resp.json()
        except EdgarFetchError:
            raise
        except Exception as exc:  # transport / status / parse errors
            last_exc = exc
            if attempt < max_retries:
                time.sleep(0.6 * (attempt + 1))
                continue
            raise EdgarFetchError(f"{type(exc).__name__}: {exc}") from exc
    raise EdgarFetchError(str(last_exc))


# ticker → CIK

def resolve_cik(symbol: str, *, ttl_hours: float = 24 * 7) -> int | None:
    """Ticker → CIK via the cached ``company_tickers.json`` map (daily-ish)."""
    _ensure_tables()
    sym = (symbol or "").strip().upper()
    if not sym:
        return None

    cutoff = (dt_lib.datetime.now(dt_lib.timezone.utc)
              - dt_lib.timedelta(hours=ttl_hours)).strftime("%Y-%m-%d %H:%M:%S")
    with db_connection() as conn:
        row = conn.execute(
            "SELECT cik FROM edgar_tickers WHERE ticker = ? AND refreshed_at >= ?",
            (sym, cutoff),
        ).fetchone()
    if row is not None:
        return int(row["cik"])

    try:
        raw = _get_json(TICKERS_URL, timeout=20.0)
    except EdgarUnconfigured:
        # Missing UA is a config error, not an upstream hiccup — surface it
        # (503 with the setup message) instead of silently serving empty
        # scorecards.
        raise
    except Exception as exc:
        logger.warning("EDGAR ticker map refresh failed: %s", exc)
        # stale row is better than nothing (fail-open like the profile store)
        with db_connection() as conn:
            stale = conn.execute(
                "SELECT cik FROM edgar_tickers WHERE ticker = ?", (sym,)
            ).fetchone()
        return int(stale["cik"]) if stale else None

    now = dt_lib.datetime.now(dt_lib.timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    rows = []
    for entry in (raw or {}).values():
        try:
            ticker = str(entry.get("ticker") or "").strip().upper()
            cik = int(entry.get("cik_str") or 0)
        except (TypeError, ValueError):
            continue
        if ticker and cik > 0:
            rows.append((ticker, cik, str(entry.get("title") or "")[:200], now))
    if rows:
        with db_connection() as conn:
            conn.executemany(
                """INSERT INTO edgar_tickers (ticker, cik, title, refreshed_at)
                   VALUES (?, ?, ?, ?)
                   ON CONFLICT(ticker) DO UPDATE SET cik=excluded.cik,
                     title=excluded.title, refreshed_at=excluded.refreshed_at""",
                rows,
            )
    hit = next((r for r in rows if r[0] == sym), None)
    return hit[1] if hit else None


# distillation

def _entry_end(entry: dict) -> str:
    return str(entry.get("end") or "")


def _period_days(entry: dict) -> int | None:
    start = str(entry.get("start") or "")
    end = _entry_end(entry)
    if not start or not end:
        return None
    try:
        s = dt_lib.date.fromisoformat(start[:10])
        e = dt_lib.date.fromisoformat(end[:10])
    except ValueError:
        return None
    return (e - s).days


def _dedupe_by_end(entries: list[dict]) -> list[dict]:
    """One entry per period end — latest `filed` wins (restatements)."""
    best: dict[str, dict] = {}
    for e in entries:
        end = _entry_end(e)
        if not end:
            continue
        prev = best.get(end)
        if prev is None or str(e.get("filed") or "") >= str(prev.get("filed") or ""):
            best[end] = e
    return sorted(best.values(), key=_entry_end)


def _points(entries: list[dict]) -> list[dict]:
    """Compact (end, val, accn, filed) tuples, ascending by end."""
    out = []
    for e in entries:
        try:
            val = float(e.get("val"))
        except (TypeError, ValueError):
            continue
        out.append({
            "end": _entry_end(e)[:10],
            "val": val,
            "accn": str(e.get("accn") or ""),
            "filed": str(e.get("filed") or ""),
        })
    return out


def _distill_duration(entries: list[dict]) -> dict:
    """Annual (full-year 10-K/20-F durations) + recent quarters + TTM.

    TTM is the sum of the last 4 distinct quarter-length periods when their
    ends are ~consecutive; otherwise None (engine falls back to annual with
    an honest basis note — never fabricate a wrong TTM).
    """
    annual_raw = [
        e for e in entries
        if str(e.get("form") or "") in _ANNUAL_FORMS
        and _period_days(e) is not None and 300 <= _period_days(e) <= 380
    ]
    annual = _points(_dedupe_by_end(annual_raw))[-_MAX_ANNUAL_POINTS:]

    q_raw = []
    for e in entries:
        days = _period_days(e)
        if days is not None and 70 <= days <= 100:
            q_raw.append(e)
    quarters = _points(_dedupe_by_end(q_raw))[-_MAX_QUARTER_POINTS:]

    ttm = None
    if len(quarters) >= 4:
        last4 = quarters[-4:]
        ends = [dt_lib.date.fromisoformat(q["end"]) for q in last4]
        gaps_ok = all(
            60 <= (ends[i + 1] - ends[i]).days <= 120 for i in range(3)
        )
        if gaps_ok:
            ttm = round(sum(q["val"] for q in last4), 2)

    return {"annual": annual, "quarters": quarters, "ttm": ttm}


def _distill_instant(entries: list[dict]) -> dict:
    """Annual = FY-end values from annual forms; latest = most recent end."""
    annual_raw = [
        e for e in entries
        if str(e.get("form") or "") in _ANNUAL_FORMS
    ]
    annual = _points(_dedupe_by_end(annual_raw))[-_MAX_ANNUAL_POINTS:]
    latest_all = _points(_dedupe_by_end(entries))
    latest = latest_all[-1] if latest_all else None
    return {"annual": annual, "latest": latest}


def distill_facts(raw: dict) -> dict:
    """companyfacts JSON → distilled extract for the scorecard engine."""
    facts = (raw or {}).get("facts") or {}
    ifrs = "ifrs-full" in facts
    if "us-gaap" in facts:
        taxonomy = "us-gaap"
    elif facts:
        taxonomy = next(iter(facts))
    else:
        taxonomy = "unknown"
    tx: dict = facts.get(taxonomy) or {}

    metrics: dict[str, dict] = {}
    for metric, tags in TAG_MAP.items():
        node = None
        used_tag = None
        for tag in tags:
            node = tx.get(tag)
            if node:
                used_tag = tag
                break
        if not node:
            continue
        units = node.get("units") or {}
        entries = units.get("USD") or units.get("USD/shares") or units.get("shares") or []
        if not entries and units:
            entries = next(iter(units.values()), [])
        if not entries:
            continue
        distilled = (_distill_duration(entries) if metric in DURATION_METRICS
                     else _distill_instant(entries))
        if distilled.get("annual") or distilled.get("latest") or distilled.get("quarters"):
            distilled["tag"] = used_tag
            metrics[metric] = distilled

    # "Payments to acquire" tags are outflow-positive by us-gaap definition,
    # but a minority of filers tag signed negatives — normalize so FCF math
    # never inverts (cheap insurance, docs v2 plan P1.6).
    capex = metrics.get("capex")
    if capex:
        for bucket in ("annual", "quarters"):
            for point in capex.get(bucket) or []:
                point["val"] = abs(point["val"])
        if capex.get("ttm") is not None:
            capex["ttm"] = abs(capex["ttm"])

    filed_dates = [
        p.get("filed") for m in metrics.values()
        for p in (m.get("annual") or []) + (m.get("quarters") or [])
        if p.get("filed")
    ]

    return {
        "taxonomy": taxonomy or "unknown",
        "ifrs": ifrs,
        "entity_name": str(raw.get("entityName") or ""),
        "vintage": max(filed_dates) if filed_dates else "",
        "metrics": metrics,
    }


# public orchestration

def get_distilled_facts(symbol: str, *, ttl_hours: float = 24) -> dict | None:
    """Distilled companyfacts for ``symbol`` (cached). None when the symbol
    has no CIK (ETFs, non-US listings, crypto). Raises EdgarUnconfigured /
    EdgarFetchError so callers can surface honest errors."""
    _ensure_tables()
    cik = resolve_cik(symbol)
    if not cik:
        return None

    cik_key = str(cik)
    cutoff = (dt_lib.datetime.now(dt_lib.timezone.utc)
              - dt_lib.timedelta(hours=ttl_hours)).strftime("%Y-%m-%d %H:%M:%S")
    with db_connection() as conn:
        row = conn.execute(
            "SELECT payload FROM edgar_company_facts WHERE cik = ? AND fetched_at >= ?",
            (cik_key, cutoff),
        ).fetchone()
    if row is not None:
        try:
            return json.loads(row["payload"])
        except (TypeError, ValueError):
            pass  # corrupt row — refetch below

    raw = _get_json(
        COMPANYFACTS_URL.format(cik=cik),
        timeout=float(os.environ.get("RESEARCH_EDGAR_TIMEOUT", "20")),
        no_data_ok=True,
    )
    distilled = distill_facts(raw)
    distilled["cik"] = cik_key
    payload = json.dumps(distilled, ensure_ascii=False)
    now = dt_lib.datetime.now(dt_lib.timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    with db_connection() as conn:
        conn.execute(
            """INSERT INTO edgar_company_facts (cik, symbol, payload, fetched_at)
               VALUES (?, ?, ?, ?)
               ON CONFLICT(cik) DO UPDATE SET symbol=excluded.symbol,
                 payload=excluded.payload, fetched_at=excluded.fetched_at""",
            (cik_key, (symbol or "").strip().upper(), payload, now),
        )
    return distilled
