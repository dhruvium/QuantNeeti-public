"""
Transaction-based portfolio analytics engine.

Compiles daily NAV / returns from a trade ledger, then computes
performance ratios, factor exposures, Monte Carlo VaR/CVaR,
Brinson-Fachler attribution, and target weights for rebalancing.
"""

from __future__ import annotations

import bisect
import re
from datetime import date, datetime
from typing import Any, Iterable, Optional

import numpy as np
import pandas as pd
from scipy.stats import t as student_t


# helpers

def _parse_date(value: str | date | datetime) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value).strip()
    # ISO formats first — unambiguous
    for fmt in ("%Y-%m-%d", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    compact = re.match(r"^(\d{8})(?:[ T;].*)?$", text)
    if compact:
        try:
            return datetime.strptime(compact.group(1), "%Y%m%d").date()
        except ValueError:
            pass
    # Numeric a/b/y: resolve day/month order by magnitude; genuinely
    # ambiguous cases default to US month-first (the ledger's convention).
    m = re.fullmatch(r"(\d{1,2})[/.-](\d{1,2})[/.-](\d{2,4})", text)
    if m:
        a, b, y = int(m.group(1)), int(m.group(2)), int(m.group(3))
        if y < 100:
            y += 2000
        try:
            if a > 12 >= b:
                return date(y, b, a)
            if b > 12 >= a:
                return date(y, a, b)
            return date(y, a, b)
        except ValueError:
            pass
    # ISO fallback
    return datetime.fromisoformat(text.replace("Z", "+00:00")).date()


def _normalize_action(action: str) -> str:
    a = (action or "").strip().upper()
    if a in {"BUY", "B", "BOT", "BOUGHT", "PURCHASE", "BUY TO OPEN", "BUY_TO_OPEN"}:
        return "BUY"
    if a in {"SELL", "S", "SLD", "SOLD", "SALE", "SELL TO CLOSE", "SELL_TO_CLOSE"}:
        return "SELL"
    return a


def _ann_factor(freq: int = 252) -> float:
    return float(freq)


def current_holdings(transactions: Iterable[dict]) -> dict[str, float]:
    """Net shares by ticker after applying all ledger events."""
    holdings: dict[str, float] = {}
    for tx in sorted(transactions, key=lambda t: (_parse_date(t["timestamp"]), t.get("id", 0))):
        ticker = str(tx["ticker"]).strip().upper()
        qty = float(tx["quantity"])
        action = _normalize_action(tx["action"])
        if action == "BUY":
            holdings[ticker] = holdings.get(ticker, 0.0) + qty
        elif action == "SELL":
            holdings[ticker] = holdings.get(ticker, 0.0) - qty
    return {k: v for k, v in holdings.items() if abs(v) > 1e-12}


def cash_balance(transactions: Iterable[dict], starting_capital: float) -> float:
    cash = float(starting_capital)
    for tx in sorted(transactions, key=lambda t: (_parse_date(t["timestamp"]), t.get("id", 0))):
        qty = float(tx["quantity"])
        price = float(tx["price"])
        commission = float(tx.get("commission") or 0.0)
        action = _normalize_action(tx["action"])
        notional = qty * price
        if action == "BUY":
            cash -= notional + commission
        elif action == "SELL":
            cash += notional - commission
    return cash


def cost_basis(transactions: Iterable[dict]) -> dict[str, dict[str, float]]:
    """Average-cost basis per ticker over the net-share pool.

    Returns {ticker: {"avg_cost": float, "quantity": float}} for open
    positions. Sells reduce the pool proportionally and leave the average
    cost unchanged.
    """
    pools: dict[str, dict[str, float]] = {}
    for tx in sorted(transactions, key=lambda t: (_parse_date(t["timestamp"]), t.get("id", 0))):
        ticker = str(tx["ticker"]).strip().upper()
        qty = float(tx["quantity"])
        price = float(tx["price"])
        commission = float(tx.get("commission") or 0.0)
        action = _normalize_action(tx["action"])
        pool = pools.setdefault(ticker, {"quantity": 0.0, "cost": 0.0})
        if action == "BUY":
            pool["quantity"] += qty
            pool["cost"] += qty * price + commission
        elif action == "SELL" and pool["quantity"] > 0:
            frac = min(qty / pool["quantity"], 1.0)
            pool["cost"] -= pool["cost"] * frac
            pool["quantity"] -= qty
        if pool["quantity"] <= 1e-12:
            pool["quantity"] = 0.0
            pool["cost"] = 0.0
    return {
        t: {
            "avg_cost": (p["cost"] / p["quantity"]) if p["quantity"] > 0 else 0.0,
            "quantity": p["quantity"],
        }
        for t, p in pools.items()
        if p["quantity"] > 0
    }


def _events_by_panel_date(transactions: list[dict], dates: pd.DatetimeIndex) -> dict[date, list[dict]]:
    """Group transactions by the panel date they take effect on.

    Trades executed on days the price panel does not cover (weekends,
    exchange holidays) are applied to the next available panel date — and a
    trade after the last panel date to that last date — so no ledger event
    silently disappears from the NAV history."""
    panel_dates = sorted({(ts.date() if hasattr(ts, "date") else pd.Timestamp(ts).date()) for ts in dates})
    if not panel_dates:
        return {}
    date_set = set(panel_dates)
    events: dict[date, list[dict]] = {}
    for tx in transactions:
        d = _parse_date(tx["timestamp"])
        if d not in date_set:
            i = bisect.bisect_left(panel_dates, d)
            d = panel_dates[i] if i < len(panel_dates) else panel_dates[-1]
        events.setdefault(d, []).append(tx)
    return events


def build_daily_share_matrix(
    transactions: list[dict],
    dates: pd.DatetimeIndex,
) -> pd.DataFrame:
    """Daily end-of-day share counts for every ticker that ever traded."""
    tickers = sorted({str(t["ticker"]).strip().upper() for t in transactions})
    if not tickers or len(dates) == 0:
        return pd.DataFrame(index=dates)

    shares = pd.DataFrame(0.0, index=dates, columns=tickers)
    events = _events_by_panel_date(transactions, dates)

    running = {t: 0.0 for t in tickers}
    for ts in dates:
        d = ts.date() if hasattr(ts, "date") else pd.Timestamp(ts).date()
        for tx in events.get(d, []):
            ticker = str(tx["ticker"]).strip().upper()
            qty = float(tx["quantity"])
            action = _normalize_action(tx["action"])
            if action == "BUY":
                running[ticker] += qty
            elif action == "SELL":
                running[ticker] -= qty
        for ticker in tickers:
            shares.at[ts, ticker] = running[ticker]
    return shares


def build_daily_cash_series(
    transactions: list[dict],
    starting_capital: float,
    dates: pd.DatetimeIndex,
) -> pd.Series:
    events = _events_by_panel_date(transactions, dates)

    cash = float(starting_capital)
    values = []
    for ts in dates:
        d = ts.date() if hasattr(ts, "date") else pd.Timestamp(ts).date()
        for tx in events.get(d, []):
            qty = float(tx["quantity"])
            price = float(tx["price"])
            commission = float(tx.get("commission") or 0.0)
            action = _normalize_action(tx["action"])
            notional = qty * price
            if action == "BUY":
                cash -= notional + commission
            elif action == "SELL":
                cash += notional - commission
        values.append(cash)
    return pd.Series(values, index=dates, name="cash")


def compile_nav(
    transactions: list[dict],
    starting_capital: float,
    prices: pd.DataFrame,
) -> dict[str, Any]:
    """
    Compile daily NAV from transactions and adjusted close prices.

    Parameters
    ----------
    transactions : list of trade dicts
    starting_capital : float
    prices : DataFrame of adjusted closes, columns = tickers, DatetimeIndex

    Returns
    -------
    dict with nav, cash, returns, log_returns, holdings_value, share_matrix
    """
    if prices is None or prices.empty:
        today = pd.Timestamp(date.today())
        nav = pd.Series([float(starting_capital)], index=pd.DatetimeIndex([today]), name="nav")
        cash = pd.Series([float(starting_capital)], index=nav.index, name="cash")
        zeros = pd.Series([0.0], index=nav.index)
        return {
            "nav": nav,
            "cash": cash,
            "holdings_value": zeros,
            "returns": zeros.rename("returns"),
            "log_returns": zeros.rename("log_returns"),
            "share_matrix": pd.DataFrame(index=nav.index),
            "dates": [today.strftime("%Y-%m-%d")],
        }

    price_df = prices.copy()
    price_df.index = pd.to_datetime(price_df.index).tz_localize(None)
    price_df = price_df.sort_index()
    price_df.columns = [str(c).strip().upper() for c in price_df.columns]

    if transactions:
        first_tx = min(_parse_date(t["timestamp"]) for t in transactions)
        start = pd.Timestamp(first_tx)
        price_df = price_df.loc[price_df.index >= start]

    dates = price_df.index
    share_matrix = build_daily_share_matrix(transactions, dates)
    # align columns
    for col in share_matrix.columns:
        if col not in price_df.columns:
            price_df[col] = np.nan
    price_df = price_df.reindex(columns=list(share_matrix.columns)).ffill().bfill()

    cash = build_daily_cash_series(transactions, starting_capital, dates)
    holdings_value = (share_matrix * price_df).sum(axis=1)
    nav = (cash + holdings_value).rename("nav")
    simple_rets = nav.pct_change().fillna(0.0).rename("returns")
    log_rets = np.log(nav / nav.shift(1)).replace([np.inf, -np.inf], np.nan).fillna(0.0).rename("log_returns")

    return {
        "nav": nav,
        "cash": cash,
        "holdings_value": holdings_value.rename("holdings_value"),
        "returns": simple_rets,
        "log_returns": log_rets,
        "share_matrix": share_matrix,
        "prices": price_df,
        "dates": [d.strftime("%Y-%m-%d") for d in dates],
    }


def max_drawdown(nav: pd.Series) -> float:
    if nav is None or len(nav) == 0:
        return 0.0
    peak = nav.cummax()
    dd = (nav - peak) / peak.replace(0, np.nan)
    return float(dd.min()) if len(dd) else 0.0


def performance_metrics(nav: pd.Series, risk_free: float = 0.0) -> dict[str, float]:
    """Annualized Sharpe, Sortino, Calmar, max drawdown, volatility, total return.

    The annualized return compounds over the CALENDAR span of the series.
    When the span is under one year the figure is an extrapolation of a short
    history — flagged via ``ann_return_extrapolated`` so the UI can label it
    instead of presenting annualized noise as a headline.
    """
    empty = {
        "total_return": 0.0,
        "ann_return": 0.0,
        "ann_vol": 0.0,
        "sharpe": 0.0,
        "sortino": 0.0,
        "calmar": 0.0,
        "max_drawdown": 0.0,
        "ending_nav": float(nav.iloc[-1]) if nav is not None and len(nav) else 0.0,
        "starting_nav": float(nav.iloc[0]) if nav is not None and len(nav) else 0.0,
        "period_years": 0.0,
        "ann_return_extrapolated": False,
    }
    if nav is None or len(nav) < 2:
        return empty

    rets = nav.pct_change().dropna()
    n = len(rets)
    total_return = float(nav.iloc[-1] / nav.iloc[0] - 1.0) if nav.iloc[0] else 0.0
    try:
        span_days = float((nav.index[-1] - nav.index[0]).days)
    except (TypeError, AttributeError):
        span_days = float(n)
    period_years = span_days / 365.25 if span_days > 0 else n / 252.0
    if period_years <= 0:
        period_years = n / 252.0
    ann_return = float((1.0 + total_return) ** (1.0 / period_years) - 1.0) if total_return > -1.0 else -1.0
    ann_vol = float(rets.std(ddof=1) * np.sqrt(_ann_factor())) if n > 1 else 0.0
    excess = rets - (risk_free / _ann_factor())
    sharpe = float(excess.mean() / rets.std(ddof=1) * np.sqrt(_ann_factor())) if rets.std(ddof=1) > 0 else 0.0
    downside = rets[rets < 0]
    downside_std = float(downside.std(ddof=1)) if len(downside) > 1 else 0.0
    sortino = float(excess.mean() / downside_std * np.sqrt(_ann_factor())) if downside_std > 0 else 0.0
    mdd = max_drawdown(nav)
    calmar = float(ann_return / abs(mdd)) if mdd < 0 else 0.0

    return {
        "total_return": total_return,
        "ann_return": ann_return,
        "ann_vol": ann_vol,
        "sharpe": sharpe,
        "sortino": sortino,
        "calmar": calmar,
        "max_drawdown": mdd,
        "ending_nav": float(nav.iloc[-1]),
        "starting_nav": float(nav.iloc[0]),
        "period_years": period_years,
        "ann_return_extrapolated": bool(period_years < 1.0),
    }


def drawdown_series(nav: pd.Series) -> pd.Series:
    if nav is None or len(nav) == 0:
        return pd.Series(dtype=float)
    peak = nav.cummax()
    return ((nav - peak) / peak.replace(0, np.nan)).fillna(0.0).rename("drawdown")


def _ols(y: np.ndarray, X: np.ndarray) -> dict[str, Any]:
    """Ordinary least squares via normal equations.

    X includes the intercept column. Returns beta, standard errors, t-stats,
    two-tailed p-values, residuals, R² and the observation count — loadings
    without significance tests are decoration.
    """
    xtx = X.T @ X
    try:
        beta = np.linalg.solve(xtx, X.T @ y)
    except np.linalg.LinAlgError:
        beta = np.linalg.lstsq(X, y, rcond=None)[0]
    fitted = X @ beta
    resid = y - fitted
    n_obs, k = X.shape
    dof = max(n_obs - k, 1)
    ss_res = float(np.sum(resid ** 2))
    ss_tot = float(np.sum((y - y.mean()) ** 2))
    r2 = 1.0 - ss_res / ss_tot if ss_tot > 0 else 0.0
    sigma2 = ss_res / dof
    stderr = np.sqrt(np.diag(sigma2 * np.linalg.pinv(xtx)))
    with np.errstate(divide="ignore", invalid="ignore"):
        t_stats = np.where(stderr > 0, beta / stderr, 0.0)
    p_vals = np.array([2.0 * student_t.sf(abs(t), dof) for t in t_stats])
    return {
        "beta": beta,
        "stderr": stderr,
        "t_stats": t_stats,
        "p_values": p_vals,
        "resid": resid,
        "r2": r2,
        "n_obs": n_obs,
    }


# Below this many aligned observations a factor regression is noise.
_MIN_FACTOR_OBS = 60


def factor_regression(
    portfolio_returns: pd.Series,
    factor_returns: pd.DataFrame,
) -> dict[str, Any]:
    """
    OLS regression of portfolio simple returns on factor-proxy returns.

    Both sides must be simple decimal returns (mixing log and simple returns
    distorts loadings). Reports t-stats / p-values per factor and for alpha.
    """
    empty = {
        "alpha": 0.0,
        "alpha_ann": 0.0,
        "alpha_t": 0.0,
        "alpha_p": 1.0,
        "r_squared": 0.0,
        "loadings": {},
        "t_stats": {},
        "p_values": {},
        "residuals_vol": 0.0,
        "n_obs": 0,
        "significant": [],
    }
    if portfolio_returns is None or factor_returns is None or factor_returns.empty:
        return empty

    y_s = portfolio_returns.copy()
    y_s.index = pd.to_datetime(y_s.index).tz_localize(None)
    f = factor_returns.copy()
    f.index = pd.to_datetime(f.index).tz_localize(None)
    aligned = pd.concat([y_s.rename("y"), f], axis=1, join="inner").dropna()
    if len(aligned) < _MIN_FACTOR_OBS:
        return {**empty, "n_obs": int(len(aligned))}

    y = aligned["y"].values.astype(float)
    factor_names = [c for c in aligned.columns if c != "y"]
    X = np.column_stack([np.ones(len(aligned)), aligned[factor_names].values.astype(float)])
    res = _ols(y, X)
    alpha_daily = float(res["beta"][0])
    loadings = {name: float(b) for name, b in zip(factor_names, res["beta"][1:])}
    t_stats = {name: float(t) for name, t in zip(factor_names, res["t_stats"][1:])}
    p_values = {name: float(p) for name, p in zip(factor_names, res["p_values"][1:])}
    resid = res["resid"]

    return {
        "alpha": alpha_daily,
        # geometric annualization, consistent with performance_metrics
        "alpha_ann": float((1.0 + alpha_daily) ** _ann_factor() - 1.0) if (1.0 + alpha_daily) > 0 else -1.0,
        "alpha_t": float(res["t_stats"][0]),
        "alpha_p": float(res["p_values"][0]),
        "r_squared": float(res["r2"]),
        "loadings": loadings,
        "t_stats": t_stats,
        "p_values": p_values,
        "residuals_vol": float(np.std(resid, ddof=1) * np.sqrt(_ann_factor())) if len(resid) > 1 else 0.0,
        "n_obs": int(len(aligned)),
        "significant": [k for k, p in p_values.items() if p < 0.05],
    }


def correlation_matrix(returns: pd.DataFrame) -> dict[str, Any]:
    if returns is None or returns.empty:
        return {"tickers": [], "matrix": []}
    cols = list(returns.columns)
    corr = returns.corr().fillna(0.0)
    return {
        "tickers": cols,
        "matrix": corr.values.tolist(),
    }


def monte_carlo_var(
    returns: pd.Series,
    *,
    horizon: int = 10,
    confidence: float = 0.95,
    n_paths: int = 10_000,
    dist: str = "gbm",
    portfolio_value: Optional[float] = None,
    seed: int = 42,
) -> dict[str, Any]:
    """
    Simulate terminal P&L via GBM or Student-t fat-tailed shocks.
    Returns VaR, CVaR, and a sample of terminal losses for charting.
    """
    rets = returns.dropna().astype(float)
    if len(rets) < 5:
        return {
            "var": 0.0,
            "cvar": 0.0,
            "var_pct": 0.0,
            "cvar_pct": 0.0,
            "mean_pnl": 0.0,
            "paths_sample": [],
            "terminal_losses": [],
            "dist": dist,
            "horizon": horizon,
            "confidence": confidence,
            "n_paths": n_paths,
        }

    mu = float(rets.mean())
    sigma = float(rets.std(ddof=1))
    if sigma <= 0:
        sigma = 1e-6
    pv = float(portfolio_value if portfolio_value is not None else 1.0)

    rng = np.random.default_rng(seed)
    if dist == "student_t":
        df = 5.0
        # scale so variance matches historical sigma^2
        scale = sigma * np.sqrt((df - 2) / df)
        shocks = rng.standard_t(df, size=(n_paths, horizon)) * scale + mu
    else:
        shocks = rng.normal(mu, sigma, size=(n_paths, horizon))

    # compound returns over horizon
    terminal = np.prod(1.0 + shocks, axis=1) - 1.0
    pnl = terminal * pv
    losses = -pnl  # positive = loss
    1.0 - confidence
    var_loss = float(np.quantile(losses, confidence))
    tail = losses[losses >= var_loss]
    cvar_loss = float(tail.mean()) if len(tail) else var_loss

    # sample paths for fan chart (cumulative return)
    sample_idx = rng.choice(n_paths, size=min(80, n_paths), replace=False)
    paths_sample = np.cumprod(1.0 + shocks[sample_idx], axis=1).tolist()

    # histogram bins of terminal loss
    hist_vals, hist_edges = np.histogram(losses, bins=40)
    terminal_hist = {
        "counts": hist_vals.tolist(),
        "edges": hist_edges.tolist(),
    }

    return {
        "var": var_loss,
        "cvar": cvar_loss,
        "var_pct": var_loss / pv if pv else 0.0,
        "cvar_pct": cvar_loss / pv if pv else 0.0,
        "mean_pnl": float(pnl.mean()),
        "paths_sample": paths_sample,
        "portfolio_value": pv,
        "terminal_hist": terminal_hist,
        "dist": dist,
        "horizon": int(horizon),
        "confidence": float(confidence),
        "n_paths": int(n_paths),
    }


def historical_stress(
    nav: pd.Series,
    returns: pd.Series,
    portfolio_value: float,
    shocks: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Apply macro shock scenarios to current portfolio value."""
    if shocks is None:
        shocks = [
            {"name": "Equity -8%", "type": "equity", "shock": -0.08},
            {"name": "Equity -20% (Crash)", "type": "equity", "shock": -0.20},
            {"name": "Rates +100bp", "type": "rate", "shock": 0.01, "duration_proxy": -4.0},
            {"name": "Vol Spike (2x)", "type": "vol", "multiplier": 2.0},
            {"name": "2008-style -40%", "type": "equity", "shock": -0.40},
            {"name": "COVID Crash -34%", "type": "equity", "shock": -0.34},
        ]

    sigma = float(returns.std(ddof=1)) if returns is not None and len(returns) > 1 else 0.01
    results = []
    for s in shocks:
        stype = s.get("type", "equity")
        if stype == "equity":
            shock = float(s["shock"])
            pnl = portfolio_value * shock
            assumption = f"{shock:+.1%} mark-to-market"
        elif stype == "rate":
            # crude duration proxy on whole book
            shock = float(s["shock"])
            duration = float(s.get("duration_proxy", -4.0))
            pnl = portfolio_value * duration * shock
            assumption = f"+{shock * 10000:.0f}bp × duration {duration}"
        elif stype == "vol":
            mult = float(s.get("multiplier", 2.0))
            # 1-day 95% loss under scaled vol
            z = 1.6448536269514722
            pnl = -portfolio_value * z * sigma * mult
            assumption = f"vol × {mult:.1f} (1d 95% loss)"
        else:
            shock = float(s.get("shock", 0.0))
            pnl = portfolio_value * shock
            assumption = str(s.get("assumption", shock))
        results.append({
            "scenario": s["name"],
            "assumption": assumption,
            "pnl": float(pnl),
            "pnl_pct": float(pnl / portfolio_value) if portfolio_value else 0.0,
        })
    return results


def brinson_fachler(
    asset_weights: dict[str, float],
    asset_returns: dict[str, float],
    benchmark_weights: dict[str, float] | None = None,
    benchmark_returns: dict[str, float] | None = None,
) -> dict[str, Any]:
    """
    Simplified Brinson-Fachler attribution at the asset level.

    Allocation = (w_p - w_b) * r_b
    Selection  = w_b * (r_p - r_b)
    Interaction = (w_p - w_b) * (r_p - r_b)
    """
    tickers = sorted(set(asset_weights) | set(asset_returns))
    if not tickers:
        return {"rows": [], "total_allocation": 0.0, "total_selection": 0.0, "total_interaction": 0.0, "total_active": 0.0}

    if benchmark_weights is None:
        n = len(tickers)
        benchmark_weights = {t: 1.0 / n for t in tickers}
    if benchmark_returns is None:
        benchmark_returns = {t: asset_returns.get(t, 0.0) for t in tickers}

    rows = []
    tot_a = tot_s = tot_i = 0.0
    for t in tickers:
        wp = float(asset_weights.get(t, 0.0))
        wb = float(benchmark_weights.get(t, 0.0))
        rp = float(asset_returns.get(t, 0.0))
        rb = float(benchmark_returns.get(t, 0.0))
        allocation = (wp - wb) * rb
        selection = wb * (rp - rb)
        interaction = (wp - wb) * (rp - rb)
        active = allocation + selection + interaction
        tot_a += allocation
        tot_s += selection
        tot_i += interaction
        rows.append({
            "ticker": t,
            "weight_portfolio": wp,
            "weight_benchmark": wb,
            "return_portfolio": rp,
            "return_benchmark": rb,
            "allocation": allocation,
            "selection": selection,
            "interaction": interaction,
            "active": active,
        })

    return {
        "rows": rows,
        "total_allocation": tot_a,
        "total_selection": tot_s,
        "total_interaction": tot_i,
        "total_active": tot_a + tot_s + tot_i,
    }


def _project_simplex(v: np.ndarray) -> np.ndarray:
    """Project onto probability simplex (w >= 0, sum w = 1)."""
    n = len(v)
    u = np.sort(v)[::-1]
    cssv = np.cumsum(u)
    rho = np.nonzero(u * np.arange(1, n + 1) > (cssv - 1))[0]
    if len(rho) == 0:
        return np.ones(n) / n
    theta = (cssv[rho[-1]] - 1.0) / (rho[-1] + 1)
    w = np.maximum(v - theta, 0.0)
    s = w.sum()
    return w / s if s > 0 else np.ones(n) / n


def optimize_mvo(
    returns: pd.DataFrame,
    *,
    risk_aversion: float = 1.0,
) -> dict[str, float]:
    """Mean-variance optimization with long-only full-investment constraint."""
    if returns is None or returns.empty or returns.shape[1] == 0:
        return {}
    mu = returns.mean().values.astype(float) * _ann_factor()
    cov = returns.cov().values.astype(float) * _ann_factor()
    n = len(mu)
    # unconstrained analytic then project
    try:
        inv = np.linalg.pinv(cov + np.eye(n) * 1e-8)
        raw = inv @ mu / max(risk_aversion, 1e-6)
    except Exception:
        raw = np.ones(n)
    w = _project_simplex(raw)
    return {str(col): float(w[i]) for i, col in enumerate(returns.columns)}


def optimize_risk_parity(returns: pd.DataFrame) -> dict[str, float]:
    """Equal risk contribution via iterative proportional adjustment."""
    if returns is None or returns.empty or returns.shape[1] == 0:
        return {}
    cov = returns.cov().values.astype(float)
    n = cov.shape[0]
    w = np.ones(n) / n
    for _ in range(200):
        port_var = float(w @ cov @ w)
        if port_var <= 0:
            break
        mrc = cov @ w  # marginal risk contribution
        rc = w * mrc
        target = port_var / n
        safe_rc = np.where(np.abs(rc) > 1e-12, rc, target)
        adjust = target / safe_rc
        adjust = np.clip(adjust, 0.1, 10.0)
        w = w * adjust
        w = _project_simplex(w)
    return {str(col): float(w[i]) for i, col in enumerate(returns.columns)}


def optimize_black_litterman(
    returns: pd.DataFrame,
    *,
    views: dict[str, float] | None = None,
    tau: float = 0.05,
    risk_aversion: float = 2.5,
) -> dict[str, float]:
    """
    Simplified Black-Litterman.
    views: absolute expected excess return views keyed by ticker (annualized).
    """
    if returns is None or returns.empty or returns.shape[1] == 0:
        return {}
    cov = returns.cov().values.astype(float) * _ann_factor()
    n = cov.shape[0]
    cols = list(returns.columns)
    # equilibrium returns from market (equal weight proxy)
    w_mkt = np.ones(n) / n
    pi = risk_aversion * cov @ w_mkt
    if not views:
        mu = pi
    else:
        view_idx = [i for i, c in enumerate(cols) if c in views]
        if not view_idx:
            mu = pi
        else:
            p = np.zeros((len(view_idx), n))
            q = np.zeros(len(view_idx))
            for r, i in enumerate(view_idx):
                p[r, i] = 1.0
                q[r] = float(views[cols[i]])
            omega = np.diag(np.diag(p @ (tau * cov) @ p.T)) + np.eye(len(view_idx)) * 1e-8
            middle = np.linalg.pinv(np.linalg.pinv(tau * cov) + p.T @ np.linalg.pinv(omega) @ p)
            mu = middle @ (np.linalg.pinv(tau * cov) @ pi + p.T @ np.linalg.pinv(omega) @ q)
    try:
        raw = np.linalg.pinv(risk_aversion * cov + np.eye(n) * 1e-8) @ mu
    except Exception:
        raw = w_mkt
    w = _project_simplex(raw)
    return {str(cols[i]): float(w[i]) for i in range(n)}


def optimize_weights(
    returns: pd.DataFrame,
    preset: str = "MVO",
    views: dict[str, float] | None = None,
) -> dict[str, float]:
    preset_u = (preset or "MVO").upper()
    if preset_u in {"RP", "RISK_PARITY", "RISK PARITY"}:
        return optimize_risk_parity(returns)
    if preset_u in {"BL", "BLACK_LITTERMAN", "BLACK-LITTERMAN"}:
        return optimize_black_litterman(returns, views=views)
    return optimize_mvo(returns)


def portfolio_weights_from_holdings(
    holdings: dict[str, float],
    prices: dict[str, float],
    cash: float,
) -> dict[str, float]:
    """Weight = value / NAV with cash included.

    CASH is always returned — including a negative balance, which the UI
    flags — so every module that renders these weights shares one definition
    and they sum to exactly 1.
    """
    values: dict[str, float] = {}
    total = float(cash)
    for t, q in holdings.items():
        val = q * float(prices.get(t, 0.0))
        values[t] = val
        total += val
    if total <= 0:
        return {t: 0.0 for t in holdings}
    weights = {t: v / total for t, v in values.items()}
    weights["CASH"] = float(cash) / total
    return weights


def rebalance_orders(
    holdings: dict[str, float],
    prices: dict[str, float],
    cash: float,
    target_weights: dict[str, float],
    *,
    nav: Optional[float] = None,
    slippage_bps: float = 0.0,
    commission_bps: float = 0.0,
    min_order_notional: float = 1.0,
    enforce_cash: bool = True,
) -> tuple[list[dict[str, Any]], list[str]]:
    """
    Generate BUY/SELL orders to move current allocation toward target_weights
    (weights of total NAV including cash).

    Sells are listed first so the cash they free can fund buys. Buys are
    capped at available cash — and skipped with a warning when even a
    minimum-sized order cannot be funded — so the ledger never silently
    overdraws. Each order carries its notional and estimated commission.
    Returns (orders, warnings).
    """
    px = {k.upper(): float(v) for k, v in prices.items()}
    hold = {k.upper(): float(v) for k, v in holdings.items()}
    tw = {k.upper(): float(v) for k, v in target_weights.items() if k.upper() != "CASH"}

    # normalize non-cash targets
    s = sum(max(v, 0.0) for v in tw.values())
    if s > 1.0 + 1e-9:
        tw = {k: max(v, 0.0) / s for k, v in tw.items()}
    elif s <= 0:
        return [], []

    asset_value = sum(hold.get(t, 0.0) * px.get(t, 0.0) for t in set(hold) | set(tw))
    total_nav = float(nav) if nav is not None else asset_value + float(cash)
    if total_nav <= 0:
        return [], []

    slip = float(slippage_bps) / 10_000.0
    commission_rate = float(commission_bps) / 10_000.0
    min_notional = max(float(min_order_notional), total_nav * 0.001)

    deltas: list[tuple[str, float, float]] = []
    for ticker, target_w in tw.items():
        price = px.get(ticker)
        if not price or price <= 0:
            continue
        delta_val = total_nav * target_w - hold.get(ticker, 0.0) * price
        if abs(delta_val) < min_notional:  # ignore sub-minimum orders
            continue
        deltas.append((ticker, delta_val, price))

    orders: list[dict[str, Any]] = []
    warnings: list[str] = []
    working_cash = float(cash)

    # Sells first — they fund the buys.
    for ticker, delta_val, price in sorted((d for d in deltas if d[1] < 0), key=lambda x: x[1]):
        fill_px = price * (1.0 - slip)
        qty = abs(delta_val) / fill_px
        if hold.get(ticker, 0.0) > 0:
            qty = min(qty, hold[ticker])
        if qty <= 0:
            continue
        notional = qty * fill_px
        commission = notional * commission_rate
        working_cash += notional - commission
        orders.append({
            "ticker": ticker,
            "action": "SELL",
            "quantity": float(qty),
            "price": float(fill_px),
            "notional": float(notional),
            "commission": float(commission),
            "reason": "rebalance",
        })

    for ticker, delta_val, price in sorted((d for d in deltas if d[1] > 0), key=lambda x: -x[1]):
        notional = delta_val
        if enforce_cash and notional > working_cash + 1e-9:
            if working_cash < min_notional:
                warnings.append(
                    f"BUY {ticker} skipped: needs {notional:,.2f} but only {working_cash:,.2f} cash is available"
                )
                continue
            warnings.append(
                f"BUY {ticker} capped to available cash ({working_cash:,.2f} of {notional:,.2f})"
            )
            notional = working_cash
        fill_px = price * (1.0 + slip)
        qty = notional / fill_px
        commission = notional * commission_rate
        working_cash -= notional + commission
        orders.append({
            "ticker": ticker,
            "action": "BUY",
            "quantity": float(qty),
            "price": float(fill_px),
            "notional": float(notional),
            "commission": float(commission),
            "reason": "rebalance",
        })

    return orders, warnings


def parameter_drift(
    live_slippage: float,
    execution_slippage: float,
    live_weights: dict[str, float],
    model_weights: dict[str, float],
    threshold_bps: float = 25.0,
) -> dict[str, Any]:
    """Diagnose live-to-model parameter drift. Slippage values are in bps."""
    slip_gap_bps = abs(float(live_slippage) - float(execution_slippage))
    weight_l1 = 0.0
    keys = set(live_weights) | set(model_weights)
    for k in keys:
        if k == "CASH":
            continue
        weight_l1 += abs(float(live_weights.get(k, 0.0)) - float(model_weights.get(k, 0.0)))
    weight_l1 *= 0.5  # half L1 = total variation distance

    alerts = []
    if slip_gap_bps > threshold_bps:
        alerts.append(f"Slippage assumption drift: live={live_slippage:.0f}bps vs model={execution_slippage:.0f}bps")
    if weight_l1 > 0.05:
        alerts.append(f"Weight drift (TV distance) {weight_l1:.1%} exceeds 5% tolerance")

    return {
        "slippage_live": float(live_slippage),
        "slippage_model": float(execution_slippage),
        "slippage_gap": abs(float(live_slippage) - float(execution_slippage)),
        "weight_tv_distance": float(weight_l1),
        "alerts": alerts,
        "warning": len(alerts) > 0,
    }


def liquidity_limits(
    holdings: dict[str, float],
    prices: dict[str, float],
    avg_volumes: dict[str, float] | None = None,
    max_adv_pct: float = 0.10,
) -> list[dict[str, Any]]:
    """Flag positions that exceed a fraction of average daily volume."""
    rows = []
    avg_volumes = avg_volumes or {}
    for t, qty in holdings.items():
        px = float(prices.get(t, 0.0))
        adv = float(avg_volumes.get(t, 0.0))
        notional = abs(qty) * px
        pct_adv = (abs(qty) / adv) if adv > 0 else None
        rows.append({
            "ticker": t,
            "quantity": float(qty),
            "notional": notional,
            "adv_shares": adv,
            "adv_notional": adv * px,
            "pct_adv": pct_adv,
            "limit_breach": bool(pct_adv is not None and pct_adv > max_adv_pct),
        })
    return rows


def series_to_points(series: pd.Series) -> list[dict[str, Any]]:
    if series is None or len(series) == 0:
        return []
    out = []
    for idx, val in series.items():
        ts = pd.Timestamp(idx)
        out.append({"date": ts.strftime("%Y-%m-%d"), "value": float(val) if pd.notna(val) else None})
    return out


def build_factor_proxies(price_panel: pd.DataFrame) -> pd.DataFrame:
    """
    Build style-factor PROXIES from ETF returns — not licensed Fama-French data.

    Expects columns among: SPY, IWM, IVE, IVW, QUAL, USMV, MTUM. Factor names
    carry their ETF construction so the UI can be honest about provenance.
    Rows where any factor return is missing are dropped (never zero-filled —
    fake zero days corrupt the regression).
    """
    px = price_panel.copy()
    px.index = pd.to_datetime(px.index).tz_localize(None)
    rets = px.pct_change()

    factors = pd.DataFrame(index=rets.index)
    if "SPY" in rets.columns:
        factors["Mkt (SPY)"] = rets["SPY"]
    else:
        factors["Mkt (equal-wt)"] = rets.mean(axis=1)

    if "IWM" in rets.columns and "SPY" in rets.columns:
        factors["SMB (IWM−SPY)"] = rets["IWM"] - rets["SPY"]
    if "IVE" in rets.columns and "IVW" in rets.columns:
        factors["HML (IVE−IVW)"] = rets["IVE"] - rets["IVW"]
    if "QUAL" in rets.columns and "SPY" in rets.columns:
        factors["RMW (QUAL−SPY)"] = rets["QUAL"] - rets["SPY"]
    if "USMV" in rets.columns and "SPY" in rets.columns:
        factors["CMA (USMV−SPY)"] = rets["USMV"] - rets["SPY"]
    if "MTUM" in rets.columns and "SPY" in rets.columns:
        factors["UMD (MTUM−SPY)"] = rets["MTUM"] - rets["SPY"]

    # Ensure at least market factor
    if factors.empty:
        factors["Mkt (equal-wt)"] = rets.mean(axis=1)
    return factors.dropna(how="any")
