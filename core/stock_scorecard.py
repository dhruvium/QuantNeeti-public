"""Deterministic equity underwriting scorecard and reverse-DCF valuation engine."""

from __future__ import annotations

import hashlib
import json
import math
from pathlib import Path

from config.research_config import RESEARCH_CONFIG as CFG

SCORE_VERSION = 1

_SEED_PATH = Path(__file__).resolve().parent / "research_data" / "sector_multiples.json"
_sector_seed: dict | None = None

_FINANCIAL_SECTORS = {"Financial Services", "Financials"}


# small helpers

def _seed() -> dict:
    global _sector_seed
    if _sector_seed is None:
        try:
            with open(_SEED_PATH, "r", encoding="utf-8") as fh:
                _sector_seed = json.load(fh)
        except (OSError, json.JSONDecodeError):
            _sector_seed = {}
    return _sector_seed


def _sector_quartiles(sector: str | None, metric: str) -> dict | None:
    table = _seed().get(sector or "") or _seed().get("default") or {}
    q = table.get(metric)
    return dict(q) if isinstance(q, dict) and "p50" in q else None


def _band(value: float, lo: float, hi: float, *, inverted: bool = False) -> str:
    """cheap / fair / rich vs quartile thresholds. Inverted for yields
    (higher yield = cheaper)."""
    if inverted:
        if value > hi:
            return "cheap"
        if value < lo:
            return "rich"
        return "fair"
    if value < lo:
        return "cheap"
    if value > hi:
        return "rich"
    return "fair"


def _ok(value: float | None, band: str | None, note: str = "") -> dict:
    return {"value": value, "band": band, "status": "ok", "note": note}


def _unavail(reason: str) -> dict:
    return {"value": None, "band": None, "status": "unavailable", "note": reason}


def _partial(value: float | None, band: str | None, reason: str) -> dict:
    return {"value": value, "band": band, "status": "partial", "note": reason}


# facts accessors

def _annual(facts: dict, metric: str, idx: int = 1) -> dict | None:
    """FY annual point; idx=1 latest, idx=2 prior year."""
    series = ((facts.get("metrics") or {}).get(metric) or {}).get("annual") or []
    if len(series) < idx:
        return None
    return series[-idx]


def _instant_latest(facts: dict, metric: str) -> dict | None:
    series = ((facts.get("metrics") or {}).get(metric) or {}).get("latest")
    return series if series else None


def _flow(facts: dict, metric: str, *, prefer_ttm: bool = True) -> tuple[float | None, str]:
    """Duration metric value: TTM when available, else latest FY. Returns
    (value, basis)."""
    node = (facts.get("metrics") or {}).get(metric) or {}
    if prefer_ttm and node.get("ttm") is not None:
        return float(node["ttm"]), "ttm"
    pt = _annual(facts, metric)
    if pt is not None:
        return float(pt["val"]), f"fy:{pt['end'][:4]}"
    return None, "none"


# issuer-type compatibility

def detect_issuer_type(profile: dict | None, facts: dict | None) -> str:
    """standard | financial | reit | utility | pre_revenue | ifrs."""
    profile = profile or {}
    facts = facts or {}
    sector = str(profile.get("sector") or "")
    industry = str(profile.get("industry") or "").lower()

    revenue, _ = _flow(facts, "revenue")
    if revenue is not None and revenue <= 0:
        return "pre_revenue"
    if revenue is None and sector == "Healthcare" and "biotech" in industry:
        return "pre_revenue"
    if sector in _FINANCIAL_SECTORS:
        return "financial"
    if sector == "Real Estate" or "reit" in industry:
        return "reit"
    if sector == "Utilities":
        return "utility"
    if facts.get("ifrs"):
        return "ifrs"
    return "standard"


_COMPAT_NOTES = {
    "financial": "Financial issuer — working-capital/current-ratio/leverage "
                 "constructs are not meaningful; Z, M and EV-multiples excluded.",
    "reit": "REIT — P/E, Z and M excluded (P/FFO arrives post-v1); leverage "
            "judged vs REIT norms.",
    "utility": "Utility — structurally levered: Z″ variant and utility norms apply.",
    "pre_revenue": "Pre-revenue issuer — most checks n/a; card is cash runway "
                   "and dilution only.",
    "ifrs": "IFRS filer — us-gaap tag coverage is partial; statements may be "
            "degraded with reasons.",
}


# forensic scores

def piotroski_f(facts: dict, issuer: str) -> dict:
    passed = 0
    evaluated = 0
    skipped: list[str] = []

    def _y(metric: str, idx: int) -> float | None:
        pt = _annual(facts, metric, idx)
        return float(pt["val"]) if pt is not None else None

    def _check(name: str, ok: bool | None) -> None:
        nonlocal passed, evaluated
        if ok is None:
            skipped.append(name)
            return
        evaluated += 1
        if ok:
            passed += 1

    ni_t, ni_p = _y("net_income", 1), _y("net_income", 2)
    ta_t, ta_p = _y("total_assets", 1), _y("total_assets", 2)
    cfo_t = _y("cfo", 1)
    rev_t, rev_p = _y("revenue", 1), _y("revenue", 2)
    cl_t, cl_p = _y("current_liabilities", 1), _y("current_liabilities", 2)
    ca_t, ca_p = _y("current_assets", 1), _y("current_assets", 2)
    tl_t, tl_p = _y("total_liabilities", 1), _y("total_liabilities", 2)
    sh_t, sh_p = _y("shares_basic", 1), _y("shares_basic", 2)
    gp_t, gp_p = _y("gross_profit", 1), _y("gross_profit", 2)

    roa_t = (ni_t / ta_t) if ni_t is not None and ta_t else None
    roa_p = (ni_p / ta_p) if ni_p is not None and ta_p else None

    _check("roa_pos", (roa_t > 0) if roa_t is not None else None)
    _check("cfo_pos", (cfo_t > 0) if cfo_t is not None else None)
    _check("accruals", (cfo_t > ni_t) if cfo_t is not None and ni_t is not None else None)
    _check("droa_pos", (roa_t > roa_p) if roa_t is not None and roa_p is not None else None)

    if issuer == "financial":
        skipped += ["dlev", "dcr", "dshares", "dgm", "dat"]
        if evaluated == 0:
            return _unavail("no annual data available")
        return _partial(passed, _f_band(passed),
                        "financial issuer — profitability/accruals subset only")

    ltc_t = (tl_t - cl_t) if tl_t is not None and cl_t is not None else None
    ltc_p = (tl_p - cl_p) if tl_p is not None and cl_p is not None else None
    _check("dlev", ((ltc_t / ta_t) <= (ltc_p / ta_p))
           if ltc_t is not None and ta_t and ltc_p is not None and ta_p else None)
    _check("dcr", ((ca_t / cl_t) > (ca_p / cl_p))
           if ca_t and cl_t and ca_p and cl_p else None)
    _check("dshares", (sh_t <= sh_p) if sh_t is not None and sh_p is not None else None)
    gm_t = (gp_t / rev_t) if gp_t is not None and rev_t else None
    gm_p = (gp_p / rev_p) if gp_p is not None and rev_p else None
    _check("dgm", (gm_t > gm_p) if gm_t is not None and gm_p is not None else None)
    _check("dat", ((rev_t / ta_t) > (rev_p / ta_p))
           if rev_t and ta_t and rev_p and ta_p else None)

    if evaluated == 0:
        return _unavail("no annual comparatives available")
    if skipped:
        return _partial(passed, _f_band(passed),
                        f"prior-year data missing for: {', '.join(skipped)}")
    return _ok(passed, _f_band(passed))


def _f_band(v: int) -> str:
    if v >= 7:
        return "strong"
    if v >= 4:
        return "neutral"
    return "weak"


def altman_z(facts: dict, mktcap: float | None, issuer: str) -> dict:
    if issuer in {"financial", "reit", "pre_revenue"}:
        return _unavail(f"not meaningful for {issuer} issuers")

    def _v(metric: str) -> float | None:
        pt = _annual(facts, metric)
        return float(pt["val"]) if pt is not None else None

    ta = _v("total_assets")
    cl = _v("current_liabilities")
    ca = _v("current_assets")
    retained = _v("retained_earnings")
    ebit = _v("operating_income")
    tl = _v("total_liabilities")
    sales = _v("revenue")
    equity = _v("equity")
    if not ta or not tl:
        return _unavail("balance-sheet data incomplete")

    wc = (ca - cl) if ca is not None and cl is not None else None
    z = None
    if all(x is not None for x in (wc, retained, ebit, mktcap, sales)) and mktcap:
        z = (1.2 * (wc / ta) + 1.4 * (retained / ta) + 3.3 * (ebit / ta)
             + 0.6 * (mktcap / tl) + 1.0 * (sales / ta))
    z_double = None
    if all(x is not None for x in (wc, retained, ebit, equity)):
        z_double = (0.717 * (wc / ta) + 0.847 * (retained / ta)
                    + 3.107 * (ebit / ta) + 0.420 * (equity / tl))

    primary = z_double if issuer == "utility" and z_double is not None else z
    if primary is None:
        return _unavail("balance-sheet data incomplete")
    note = ""
    if issuer == "utility":
        note = "Z″ (non-manufacturer) variant, utility norms apply"
    elif z_double is not None and z is not None:
        note = f"Z″ variant {z_double:.2f} (services firms)"
    return _ok(round(primary, 2), _z_band(primary), note)


def _z_band(z: float) -> str:
    if z > 2.99:
        return "safe"
    if z >= 1.81:
        return "grey"
    return "distress"


def beneish_m(facts: dict, issuer: str) -> dict:
    if issuer in {"financial", "reit", "pre_revenue"}:
        return _unavail(f"not meaningful for {issuer} issuers")

    def _v(metric: str, idx: int) -> float:
        pt = _annual(facts, metric, idx)
        if pt is None:
            raise KeyError(metric)
        return float(pt["val"])

    req = ("revenue", "receivables", "gross_profit", "ppe_net",
           "total_assets", "current_assets", "depreciation", "sga",
           "net_income", "cfo", "total_liabilities")
    try:
        vals = {m: (_v(m, 1), _v(m, 2)) for m in req}
    except KeyError:
        return _unavail("requires two consecutive annual periods")

    def g(m: str, i: int) -> float:
        return vals[m][i - 1]

    def _div(a: float, b: float) -> float:
        return a / b if b else math.nan

    sales_t, sales_p = g("revenue", 1), g("revenue", 2)
    ta_t, ta_p = g("total_assets", 1), g("total_assets", 2)

    dsri = _div(g("receivables", 1) / sales_t, g("receivables", 2) / sales_p)
    gmi = _div(_div(g("gross_profit", 2), sales_p), _div(g("gross_profit", 1), sales_t))
    soft_t = 1 - (g("ppe_net", 1) + g("current_assets", 1)) / ta_t
    soft_p = 1 - (g("ppe_net", 2) + g("current_assets", 2)) / ta_p
    aqi = _div(soft_t, soft_p)
    sgi = _div(sales_t, sales_p)
    dep_rate_t = _div(g("depreciation", 1), g("depreciation", 1) + g("ppe_net", 1))
    dep_rate_p = _div(g("depreciation", 2), g("depreciation", 2) + g("ppe_net", 2))
    depi = _div(dep_rate_p, dep_rate_t)
    sgai = _div(_div(g("sga", 2), sales_p), _div(g("sga", 1), sales_t))
    tata = (g("net_income", 1) - g("cfo", 1)) / ta_t
    lvgi = _div(_div(g("total_liabilities", 1), ta_t),
                _div(g("total_liabilities", 2), ta_p))

    indices = [dsri, gmi, aqi, sgi, depi, sgai, tata, lvgi]
    if any(math.isnan(x) for x in indices):
        return _unavail("degenerate inputs (zero denominators)")

    m = (-4.84 + 0.920 * dsri + 0.528 * gmi + 0.404 * aqi + 0.892 * sgi
         + 0.115 * depi - 0.172 * sgai + 4.679 * tata - 0.327 * lvgi)
    return _ok(round(m, 2), _m_band(m))


def _m_band(m: float) -> str:
    if m > -1.78:
        return "elevated"
    if m >= -2.22:
        return "watch"
    return "low"


# valuation

def market_cap(profile: dict | None, facts: dict, price: float | None) -> float | None:
    mc = (profile or {}).get("market_cap")
    if mc:
        return float(mc)
    shares_pt = _instant_latest(facts, "shares_basic")
    if price and shares_pt:
        return price * float(shares_pt["val"])
    return None


def engine_multiples(facts: dict, mktcap: float | None, price: float | None,
                     issuer: str, sector: str | None) -> dict:
    """Engine-computed multiples from EDGAR + last close, banded vs the
    static sector quartile benchmark. Never sourced from .info."""
    out: dict[str, dict] = {}
    keys = ("pe_ttm", "pb", "ps", "fcf_yield", "ev_ebitda")
    if mktcap is None or mktcap <= 0:
        return {k: _unavail("market cap unavailable") for k in keys}

    ni, ni_basis = _flow(facts, "net_income")
    rev, rev_basis = _flow(facts, "revenue")
    cfo, _ = _flow(facts, "cfo")
    capex, _ = _flow(facts, "capex")
    eq_pt = _instant_latest(facts, "equity") or _annual(facts, "equity")
    ebit, _ = _flow(facts, "operating_income")
    dep, _ = _flow(facts, "depreciation")

    if issuer == "reit":
        out["pe_ttm"] = _unavail("P/E not meaningful for REITs (P/FFO post-v1)")
    elif ni is not None and ni > 0:
        diluted = (facts.get("metrics") or {}).get("shares_diluted") or {}
        eps_shares = diluted.get("ttm")
        if eps_shares is None:
            sh = _instant_latest(facts, "shares_basic")
            eps_shares = float(sh["val"]) if sh else None
        pe = (price / (ni / eps_shares)) if price and eps_shares else (mktcap / ni)
        q = _sector_quartiles(sector, "pe")
        out["pe_ttm"] = (_ok(round(pe, 1), _band(pe, q["p25"], q["p75"]), f"basis {ni_basis}")
                         if q else _ok(round(pe, 1), "fair", f"basis {ni_basis}; no benchmark"))
    else:
        out["pe_ttm"] = _unavail("negative or missing earnings")

    if eq_pt and float(eq_pt["val"]) > 0:
        pb = mktcap / float(eq_pt["val"])
        q = _sector_quartiles(sector, "pb")
        out["pb"] = (_ok(round(pb, 1), _band(pb, q["p25"], q["p75"]))
                     if q else _ok(round(pb, 1), "fair", "no benchmark"))
    else:
        out["pb"] = _unavail("book equity unavailable")

    if rev is not None and rev > 0:
        ps = mktcap / rev
        q = _sector_quartiles(sector, "ps")
        out["ps"] = (_ok(round(ps, 1), _band(ps, q["p25"], q["p75"]), f"basis {rev_basis}")
                     if q else _ok(round(ps, 1), "fair", f"basis {rev_basis}; no benchmark"))
    else:
        out["ps"] = _unavail("revenue unavailable")

    if issuer in {"financial", "reit"}:
        out["fcf_yield"] = _unavail("FCF not meaningful for this issuer type")
    elif cfo is not None and capex is not None:
        fcf = cfo - capex
        fy = fcf / mktcap * 100
        q = _sector_quartiles(sector, "fcf_yield")
        out["fcf_yield"] = (_ok(round(fy, 2), _band(fy, q["p25"], q["p75"], inverted=True))
                            if q else _ok(round(fy, 2), "fair", "no benchmark"))
    else:
        out["fcf_yield"] = _unavail("cash-flow data incomplete")

    if issuer == "financial":
        out["ev_ebitda"] = _unavail("EV multiples not meaningful for banks")
    elif ebit is not None and dep is not None:
        cash_pt = _instant_latest(facts, "cash")
        dlt = _instant_latest(facts, "debt_lt")
        dst = _instant_latest(facts, "debt_st")
        cash = float(cash_pt["val"]) if cash_pt else 0.0
        debt = (float(dlt["val"]) if dlt else 0.0) + (float(dst["val"]) if dst else 0.0)
        ebitda = ebit + dep
        if ebitda > 0:
            mult = (mktcap + debt - cash) / ebitda
            q = _sector_quartiles(sector, "ev_ebitda")
            out["ev_ebitda"] = (_ok(round(mult, 1), _band(mult, q["p25"], q["p75"]))
                                if q else _ok(round(mult, 1), "fair", "no benchmark"))
        else:
            out["ev_ebitda"] = _unavail("EBITDA negative")
    else:
        out["ev_ebitda"] = _unavail("operating data incomplete")
    return out


# reverse DCF

def _dcf_value(fcf_base: float, growth: float, wacc: float,
               years: int, fade_years: int, terminal: float) -> float:
    """PV of an explicit growth phase, a linear fade to terminal growth,
    and a Gordon terminal value."""
    pv = 0.0
    fcf = fcf_base
    for yr in range(1, years + fade_years + 1):
        if yr <= years:
            g = growth
        else:
            g = growth + (terminal - growth) * ((yr - years) / max(fade_years, 1))
        fcf = fcf * (1 + g)
        pv += fcf / ((1 + wacc) ** yr)
    terminal_fcf = fcf * (1 + terminal)
    pv += (terminal_fcf / (wacc - terminal)) / ((1 + wacc) ** (years + fade_years))
    return pv


def reverse_dcf(facts: dict, mktcap: float | None, beta: float | None,
                issuer: str, rf: float, price: float | None = None) -> dict:
    """Solve DCF(g) = market cap → implied growth + scenario grid.

    Scenarios are expressed the way an investor reads them: per-share value
    and % vs the last close (raw firm-level dollars are never surfaced).
    When the price is outside the solvable range, a fixed growth ladder
    replaces the grid — what each growth rate would be worth — so
    high-growth names keep the one number that matters.
    """
    if issuer in {"financial", "reit", "pre_revenue"}:
        return _unavail(f"implied growth not meaningful for {issuer} issuers "
                        "(deposit/loan or REIT flows distort the FCF base)")
    if mktcap is None or mktcap <= 0:
        return _unavail("market cap unavailable")

    annual_fcf = []
    for idx in (1, 2, 3):
        cfo_pt = _annual(facts, "cfo", idx)
        capex_pt = _annual(facts, "capex", idx)
        if cfo_pt is None or capex_pt is None:
            break
        annual_fcf.append(float(cfo_pt["val"]) - float(capex_pt["val"]))
    if not annual_fcf:
        return _unavail("cash-flow history unavailable")
    fcf_base = sum(annual_fcf) / len(annual_fcf)
    if fcf_base <= 0:
        return _unavail("negative average FCF — implied growth undefined")

    def _px(firm_value: float) -> dict:
        if price and price > 0:
            # market-implied share count: base per-share ≡ last price by
            # construction (no diluted-vs-basic denominator mismatch)
            per_share = firm_value / shares
            pct = (per_share / price - 1) * 100
            return {"per_share": round(per_share, 2),
                    "pct_vs_last": round(pct, 1)}
        return {"per_share": None, "pct_vs_last": None}

    shares = (mktcap / price) if price and price > 0 else None
    share_basis = "market-implied" if shares else ""
    beta = beta if beta and beta > 0 else CFG["beta_default"]
    wacc = min(max(rf + beta * CFG["erp"], CFG["wacc_floor"]), CFG["wacc_cap"])
    years, fade, terminal = CFG["growth_years"], CFG["fade_years"], CFG["terminal_growth"]

    def pv_at(g: float) -> float:
        return _dcf_value(fcf_base, g, wacc, years, fade, terminal)

    lo, hi = CFG["implied_growth_lo"], CFG["implied_growth_hi"]
    if not (pv_at(lo) <= mktcap <= pv_at(hi)):
        result = _unavail(
            "price outside the solvable range — the market is pricing extreme "
            "growth or decline; the growth ladder shows what each growth "
            "rate would be worth at this WACC")
        result["growth_ladder"] = [
            {"growth": g, **_px(pv_at(g))}
            for g in (0.0, 0.05, 0.10, 0.15, 0.20)
        ]
        return result

    for _ in range(60):
        mid = (lo + hi) / 2
        if pv_at(mid) < mktcap:
            lo = mid
        else:
            hi = mid
    implied = (lo + hi) / 2

    gs, ws = CFG["scenario_growth_step_pp"], CFG["scenario_wacc_step_pp"]

    def scenario(g_shift: float, w_shift: float) -> float:
        g = implied + g_shift
        w = min(max(wacc + w_shift, CFG["wacc_floor"]), CFG["wacc_cap"])
        return _dcf_value(fcf_base, g, w, years, fade, terminal)

    result = _ok(round(implied, 4), None, "solve DCF(g) = market cap")
    result["scenarios"] = {
        "bear": _px(scenario(-gs, ws)),
        "base": _px(pv_at(implied)),
        "bull": _px(scenario(gs, -ws)),
        "assumptions": {
            "fcf_base": round(fcf_base),
            "wacc": round(wacc, 4),
            "beta": round(beta, 2),
            "rf": round(rf, 4),
            "terminal_growth": terminal,
            "growth_years": years,
            "fade_years": fade,
            "last_price": price,
            "shares": shares,
            "share_basis": share_basis,
            "grid": {"bull": f"g+{gs:.0%}, wacc-{ws:.0%}",
                     "bear": f"g-{gs:.0%}, wacc+{ws:.0%}"},
        },
    }
    return result


# timing (context only, zero score weight)

def timing_from_candles(candles: list[dict]) -> dict:
    closes = [float(c.get("close") or 0.0) for c in candles if c.get("close")]
    out: dict[str, dict] = {}
    n = len(closes)
    if n >= 253 and closes[-253] > 0 and closes[-22] > 0:
        r12 = closes[-1] / closes[-253] - 1
        r1 = closes[-1] / closes[-22] - 1
        ret = r12 - r1
        out["twelve_minus_one"] = _ok(
            round(ret, 4), "strong" if ret > 0.20 else ("weak" if ret < -0.20 else "neutral"))
    else:
        out["twelve_minus_one"] = _unavail("insufficient price history (need ~13 months)")
    if n >= 200:
        sma = sum(closes[-200:]) / 200
        above = closes[-1] > sma
        out["sma200"] = _ok(round(sma, 2), "strong" if above else "weak",
                            "price above" if above else "price below")
    else:
        out["sma200"] = _unavail("insufficient price history (need 200 bars)")
    if n >= 61:
        rets = [math.log(closes[i] / closes[i - 1])
                for i in range(max(1, n - 252), n) if closes[i - 1] > 0]
        if len(rets) >= 60:
            mean = sum(rets) / len(rets)
            var = sum((r - mean) ** 2 for r in rets) / max(len(rets) - 1, 1)
            vol = math.sqrt(var) * math.sqrt(252)
            band = ("low" if vol < 0.20 else "moderate" if vol < 0.40
                    else "high" if vol < 0.60 else "very_high")
            out["vol_1y"] = _ok(round(vol, 3), band)
        else:
            out["vol_1y"] = _unavail("insufficient returns")
    else:
        out["vol_1y"] = _unavail("insufficient price history")
    return out


# decision checklist + 0–100 score

def _net_debt_ebitda(facts: dict, ebit: float | None, dep: float | None) -> float | None:
    ebitda = (ebit + dep) if ebit is not None and dep is not None else None
    if not (ebitda and ebitda > 0):
        return None
    dlt = _instant_latest(facts, "debt_lt")
    dst = _instant_latest(facts, "debt_st")
    cash_pt = _instant_latest(facts, "cash")
    debt = (float(dlt["val"]) if dlt else 0.0) + (float(dst["val"]) if dst else 0.0)
    cash = float(cash_pt["val"]) if cash_pt else 0.0
    return (debt - cash) / ebitda


def evaluate_triggers(multiples: dict, growth: dict, quality: dict,
                      facts: dict, signals: dict | None = None) -> list[dict]:
    """Evaluate the configured falsifiable triggers against LIVE values (one
    unit system: card units — fcf_yield percent, growth a fraction). Only
    metrics with a live value are emitted; each row carries the current
    value and a tripped/near/clear state."""
    current: dict[str, float] = {}
    fcy = multiples.get("fcf_yield") or {}
    if fcy.get("status") == "ok":
        current["fcf_yield"] = float(fcy["value"])
    if growth.get("status") == "ok":
        current["implied_growth"] = float(growth["value"])
    if quality.get("value") is not None:
        current["piotroski_f"] = float(quality["value"])
    ebit, _ = _flow(facts, "operating_income")
    dep, _ = _flow(facts, "depreciation")
    nd = _net_debt_ebitda(facts, ebit, dep)
    if nd is not None:
        current["net_debt_ebitda"] = nd
    signals = signals or {}
    short = signals.get("short") or {}
    if short.get("days_to_cover") is not None:
        current["short_days_to_cover"] = float(short["days_to_cover"])
    options = signals.get("options") or {}
    if options.get("pc_oi") is not None:
        current["put_call_oi"] = float(options["pc_oi"])

    out: list[dict] = []
    for trig in CFG["triggers"]:
        cur = current.get(trig["metric"])
        if cur is None:
            continue
        threshold = float(trig["threshold"])
        tripped = cur < threshold if trig["op"] == "<" else cur > threshold
        near = not tripped and abs(cur - threshold) <= 0.15 * abs(threshold)
        out.append({"metric": trig["metric"], "op": trig["op"],
                    "threshold": threshold, "current": round(cur, 4),
                    "state": "tripped" if tripped else ("near" if near else "clear")})
    return out


def build_checklist(facts: dict, issuer: str, sector: str | None,
                    beta: float | None, rf: float,
                    z_score: dict, m_score: dict,
                    multiples: dict, growth: dict,
                    signals: dict | None = None) -> tuple[list[dict], dict]:
    """Returns (checklist items, score dict).

    Deduction model: every failed item loses its weight, expressed in
    points of 100 and renormalized over the APPLICABLE weight (na items
    drop out entirely, so degraded issuer types score on what remains).
    With too little applicable evidence the composite is withheld.
    """
    weights: dict[str, int] = {**CFG["checklist_weights"], **CFG["signal_weights"]}
    items: list[dict] = []
    signals = signals or {}

    def emit(item_id: str, category: str, status: str, detail: str) -> None:
        items.append({"item": item_id, "category": category,
                      "status": status, "detail": detail[:200]})

    # ── business quality ──
    ebit, _ = _flow(facts, "operating_income")
    tax_pt, pretax_pt = _annual(facts, "income_tax"), _annual(facts, "pretax_income")
    ta_pt = _annual(facts, "total_assets")
    eq_pt = _instant_latest(facts, "equity") or _annual(facts, "equity")
    dlt0, dst0 = _instant_latest(facts, "debt_lt"), _instant_latest(facts, "debt_st")
    cash0 = _instant_latest(facts, "cash")
    debt = (float(dlt0["val"]) if dlt0 else 0.0) + (float(dst0["val"]) if dst0 else 0.0)
    cash = float(cash0["val"]) if cash0 else 0.0
    if ebit is not None and ta_pt is not None:
        rate = 0.25
        if tax_pt is not None and pretax_pt is not None and abs(float(pretax_pt["val"])) > 1:
            rate = min(max(float(tax_pt["val"]) / float(pretax_pt["val"]), 0.0), 0.5)
        nopat = ebit * (1 - rate)
        # invested capital = equity + total debt − cash; total assets only as
        # a documented fallback when the components are missing
        invested = (float(eq_pt["val"]) + debt - cash) if eq_pt else None
        if invested and invested > 0:
            roic, basis = nopat / invested, ""
        else:
            roic, basis = nopat / float(ta_pt["val"]), " (total-assets basis)"
        wacc = min(max(rf + (beta or CFG["beta_default"]) * CFG["erp"],
                       CFG["wacc_floor"]), CFG["wacc_cap"])
        if issuer in {"financial", "reit"}:
            emit("roic_vs_wacc", "business_quality", "na",
                 "ROIC not meaningful for this issuer type")
        else:
            emit("roic_vs_wacc", "business_quality",
                 "pass" if roic > wacc else "fail",
                 f"ROIC {roic:.1%} vs WACC {wacc:.1%}{basis}")
    else:
        emit("roic_vs_wacc", "business_quality", "na", "operating data incomplete")

    cfo, _ = _flow(facts, "cfo")
    capex, _ = _flow(facts, "capex")
    ni, _ = _flow(facts, "net_income")
    if issuer in {"financial", "reit"}:
        emit("fcf_conversion", "business_quality", "na", "FCF not meaningful here")
    elif cfo is not None and capex is not None and ni is not None and ni > 0:
        conv = (cfo - capex) / ni
        emit("fcf_conversion", "business_quality",
             "pass" if conv >= CFG["fcf_conversion_min"] else "fail",
             f"FCF/NI {conv:.2f} (min {CFG['fcf_conversion_min']})")
    else:
        emit("fcf_conversion", "business_quality", "na", "cash-flow data incomplete")

    gp1, gp2 = _annual(facts, "gross_profit"), _annual(facts, "gross_profit", 2)
    rev1, rev2 = _annual(facts, "revenue"), _annual(facts, "revenue", 2)
    gm_t = (float(gp1["val"]) / float(rev1["val"])) if gp1 and rev1 and float(rev1["val"]) else None
    gm_p = (float(gp2["val"]) / float(rev2["val"])) if gp2 and rev2 and float(rev2["val"]) else None
    if gm_t is not None and gm_p is not None:
        emit("margin_trend", "business_quality",
             "pass" if gm_t >= gm_p else "fail",
             f"gross margin {gm_p:.1%} -> {gm_t:.1%}")
    else:
        emit("margin_trend", "business_quality", "na", "gross-margin history incomplete")

    sh1, sh2 = _annual(facts, "shares_basic"), _annual(facts, "shares_basic", 2)
    if sh1 is not None and sh2 is not None and float(sh2["val"]) > 0:
        growth_sh = (float(sh1["val"]) / float(sh2["val"]) - 1) * 100
        emit("dilution", "business_quality",
             "pass" if growth_sh <= CFG["dilution_max_pct"] else "fail",
             f"basic shares YoY {growth_sh:+.1f}% (max +{CFG['dilution_max_pct']}%)")
    else:
        emit("dilution", "business_quality", "na", "share-count history incomplete")

    # ── fragility ──
    dep, _ = _flow(facts, "depreciation")
    nd_ebitda = _net_debt_ebitda(facts, ebit, dep)
    if issuer in {"financial", "pre_revenue"}:
        emit("net_debt_ebitda", "fragility", "na", "not meaningful for this issuer type")
    elif nd_ebitda is not None:
        cap = (CFG["utility_net_debt_ebitda_max"] if issuer == "utility"
               else CFG["net_debt_ebitda_max"])
        emit("net_debt_ebitda", "fragility",
             "pass" if nd_ebitda <= cap else "fail",
             f"net debt/EBITDA {nd_ebitda:.1f}x (max {cap}x)")
    else:
        emit("net_debt_ebitda", "fragility", "na", "debt/EBITDA data incomplete")

    interest, _ = _flow(facts, "interest_expense")
    if issuer == "financial":
        emit("interest_cover", "fragility", "na", "interest is operating for banks")
    elif interest is not None and interest > 0 and ebit is not None:
        cover = ebit / interest
        emit("interest_cover", "fragility",
             "pass" if cover >= CFG["interest_cover_min"] else "fail",
             f"EBIT/interest {cover:.1f}x (min {CFG['interest_cover_min']}x)")
    else:
        emit("interest_cover", "fragility", "na", "interest data incomplete")

    if z_score.get("status") == "ok":
        emit("altman_z", "fragility",
             "pass" if z_score["band"] != "distress" else "fail",
             f"Z {z_score['value']} ({z_score['band']})")
    else:
        emit("altman_z", "fragility", "na", f"Z {z_score.get('status')}")
    if m_score.get("status") == "ok":
        band = m_score["band"]
        # "watch" (−2.22…−1.78) is caution, not a failed check — only the
        # "elevated" band costs points; watch is surfaced in the detail line
        watch = ", watch zone — monitor" if band == "watch" else ""
        emit("beneish_m", "fragility",
             "pass" if band in {"low", "watch"} else "fail",
             f"M {m_score['value']} ({band}{watch})")
    else:
        emit("beneish_m", "fragility", "na", f"M {m_score.get('status')}")

    # ── price ──
    if growth.get("status") == "ok":
        cap_g = (CFG["utility_implied_growth_max"] if issuer == "utility"
                 else CFG["mature_implied_growth_max"])
        emit("implied_growth_plausible", "price",
             "pass" if growth["value"] <= cap_g else "fail",
             f"market prices {growth['value']:.1%} growth (plausible max {cap_g:.0%})")
    else:
        emit("implied_growth_plausible", "price", "na",
             growth.get("note") or "unavailable")

    fy = multiples.get("fcf_yield") or {}
    q_fy = _sector_quartiles(sector, "fcf_yield")
    if fy.get("status") == "ok" and q_fy:
        emit("fcf_yield_vs_sector", "price",
             "pass" if fy["value"] >= q_fy["p25"] else "fail",
             f"FCF yield {fy['value']}% vs sector p25 {q_fy['p25']}%")
    else:
        emit("fcf_yield_vs_sector", "price", "na", fy.get("note") or "no sector benchmark")

    pe = multiples.get("pe_ttm") or {}
    q_pe = _sector_quartiles(sector, "pe")
    if pe.get("status") == "ok" and q_pe:
        emit("pe_vs_sector", "price",
             "pass" if pe["value"] <= q_pe["p75"] else "fail",
             f"P/E {pe['value']} vs sector p75 {q_pe['p75']}")
    else:
        emit("pe_vs_sector", "price", "na", pe.get("note") or "no sector benchmark")

    # ── positioning (Phase-1 signals; na drops out of the weight base) ──
    def _fmt_usd(v: float) -> str:
        av = abs(v)
        for unit, cut in (("B", 1e9), ("M", 1e6), ("K", 1e3)):
            if av >= cut:
                return f"{'+' if v >= 0 else '-'}${av / cut:.1f}{unit}"
        return f"{'+' if v >= 0 else '-'}${av:.0f}"

    insider = signals.get("insider")
    if insider and int(insider.get("filings") or 0) >= CFG["insider_min_filings"]:
        net = float(insider.get("net_usd") or 0.0)
        emit("insider_net_flow", "positioning",
             "pass" if net >= 0 else "fail",
             f"insiders net {_fmt_usd(net)} across {insider['filings']} "
             f"Form 4 filings ({insider.get('window_days', 90)}d)")
    else:
        emit("insider_net_flow", "positioning", "na",
             "no significant Form 4 activity in the window")

    short = signals.get("short")
    if short and short.get("pct_float") is not None:
        pct = float(short["pct_float"])
        emit("short_interest", "positioning",
             "pass" if pct <= CFG["short_interest_pct_max"] else "fail",
             f"{pct:.1f}% of float shorted"
             + (f", {short['days_to_cover']} days to cover"
                if short.get("days_to_cover") is not None else "")
             + f" (max {CFG['short_interest_pct_max']:.0f}%)")
    else:
        emit("short_interest", "positioning", "na", "no short-interest data")

    applicable = sum(weights[i["item"]] for i in items if i["status"] in {"pass", "fail"})
    total_weight = sum(weights.values())
    if applicable <= 0 or applicable < total_weight * CFG["min_applicable_weight_share"]:
        return items, {"value": None, "max": 100, "deductions": [],
                       "note": "too little evidence to score honestly"}
    failed_weight = sum(weights[i["item"]] for i in items if i["status"] == "fail")
    deductions = [
        {"item": i["item"],
         "lost": round(weights[i["item"]] * 100 / applicable),
         "why": i["detail"]}
        for i in items if i["status"] == "fail"
    ]
    score = round(100 - failed_weight * 100 / applicable)
    return items, {"value": score, "max": 100, "deductions": deductions}


# news context

def news_context(news: list[dict] | None) -> dict:
    counts = {"pos": 0, "neg": 0, "neu": 0}
    for item in news or []:
        label = str((item or {}).get("sentiment") or "").lower()
        if label in {"positive", "pos"}:
            counts["pos"] += 1
        elif label in {"negative", "neg"}:
            counts["neg"] += 1
        else:
            counts["neu"] += 1
    return {"news_sentiment": counts, "n_items": len(news or [])}


# entry point

def verdict_from_score(score: dict | None) -> dict:
    """Deterministic score → plain-English verdict {word, tone, score}.

    Shared by every engine (equity + macro import this). Never AI-written
    and never buy/sell — the word describes the balance of checked
    evidence, withheld honestly when the score is (like the score itself).
    """
    value = (score or {}).get("value")
    if value is None:
        return {"word": "insufficient data", "tone": "na", "score": None}
    for floor, word, tone in CFG["verdict_bands"]:
        if value >= floor:
            return {"word": word, "tone": tone, "score": value}
    floor, word, tone = CFG["verdict_bands"][-1]
    return {"word": word, "tone": tone, "score": value}


def compute_scorecard(facts: dict, profile: dict | None, candles: list[dict],
                      news: list[dict] | None = None, *,
                      rf: float | None = None,
                      signals: dict | None = None) -> dict:
    """Full underwriting scorecard. Pure; every component self-describes its
    availability. ``facts`` is the distilled EDGAR extract (or {});
    ``signals`` is the Phase-1 market-signal bundle (or {} — the checklist
    then degrades to the pre-enrichment items)."""
    profile = profile or {}
    facts = facts or {}
    signals = signals or {}
    issuer = detect_issuer_type(profile, facts)
    sector = profile.get("sector")
    insufficient: list[str] = []

    price = float(candles[-1]["close"]) if candles else None
    mktcap = market_cap(profile, facts, price)
    beta = profile.get("beta")
    rf_rate = rf if rf is not None else CFG["rf_default"]

    f_score = piotroski_f(facts, issuer)
    z_score = altman_z(facts, mktcap, issuer)
    m_score = beneish_m(facts, issuer)
    multiples = engine_multiples(facts, mktcap, price, issuer, sector)
    growth = reverse_dcf(facts, mktcap, beta, issuer, rf_rate, price)
    timing = timing_from_candles(candles)

    checklist, score = build_checklist(
        facts, issuer, sector, beta, rf_rate,
        z_score, m_score, multiples, growth, signals)

    filing_vintage = facts.get("vintage") or ""
    if not filing_vintage:
        insufficient.append("no filing vintage — statements may be stale or missing")

    for name, comp in (("distress", z_score), ("manipulation", m_score),
                       ("implied_growth", growth)):
        if comp.get("status") == "unavailable":
            insufficient.append(f"{name}: {comp.get('note')}")
    if f_score.get("status") == "unavailable":
        insufficient.append(f"quality: {f_score.get('note')}")

    context = news_context(news)
    if issuer == "pre_revenue":
        cash_pt = _instant_latest(facts, "cash")
        sga_pt = _annual(facts, "sga")
        if cash_pt and sga_pt and float(sga_pt["val"]) > 0:
            context["cash_runway_years"] = round(
                float(cash_pt["val"]) / float(sga_pt["val"]), 1)

    # Phase-1 signal context (context only for analyst data; insider/short
    # additionally score through build_checklist)
    analyst = signals.get("analyst")
    if analyst:
        block = {"consensus": analyst.get("consensus"),
                 "n_analysts": analyst.get("n_analysts"),
                 "surprise_pct": analyst.get("surprise_pct")}
        if analyst.get("target_mean") and price:
            block["target_vs_price_pct"] = round(
                (float(analyst["target_mean"]) / price - 1) * 100, 1)
        context["analyst"] = block
    if signals.get("institutional"):
        context["ownership"] = signals["institutional"]
    if signals.get("options"):
        context["options"] = signals["options"]
    if signals.get("tone"):
        context["news_tone"] = signals["tone"]
    if signals.get("gdelt"):
        context["gdelt_tone"] = signals["gdelt"]

    as_of = str((candles[-1].get("date") or "")) if candles else ""
    signal_vintage = "|".join(
        f"{k}:{(v or {}).get('as_of', '')}" for k, v in sorted(signals.items()))
    data_hash = hashlib.sha256(
        f"{filing_vintage}|{as_of}|{signal_vintage}".encode("utf-8")).hexdigest()

    return {
        "score_version": SCORE_VERSION,
        "asset_class": "equity",
        "issuer_type": issuer,
        "compat_note": _COMPAT_NOTES.get(issuer, ""),
        "symbol": profile.get("symbol") or "",
        "data_hash": data_hash,
        "as_of": as_of,
        "filing_vintage": filing_vintage,
        "underwriting_score": score,
        "verdict": verdict_from_score(score),
        "checklist": checklist,
        "signals": {k: v for k, v in signals.items() if v},
        "quality": f_score,
        "distress": z_score,
        "manipulation": m_score,
        "valuation": {
            "implied_growth": {k: v for k, v in growth.items()
                               if k not in {"scenarios", "growth_ladder"}},
            "scenarios": growth.get("scenarios"),
            "growth_ladder": growth.get("growth_ladder"),
            "multiples": multiples,
        },
        "timing": timing,
        "triggers": evaluate_triggers(multiples, growth, f_score, facts, signals),
        "context": context,
        "insufficient": insufficient,
        "computed_at": None,  # service layer stamps wall-clock
    }
