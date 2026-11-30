"""
Time Series Calculation & Econometrics Engine
Provides real statistical, econometric, and machine learning diagnostics.
Libraries: statsmodels, arch, scikit-learn, scipy, numpy, pandas.
"""

import math
import numpy as np
import pandas as pd
from scipy import stats
import statsmodels.api as sm
from statsmodels.tsa.stattools import adfuller, kpss, acf, pacf, coint
from statsmodels.stats.diagnostic import acorr_ljungbox, het_arch, het_breuschpagan
from statsmodels.stats.stattools import durbin_watson
from statsmodels.tsa.arima.model import ARIMA
from statsmodels.tsa.vector_ar.vecm import coint_johansen
from statsmodels.regression.rolling import RollingOLS
from sklearn.decomposition import PCA
from sklearn.linear_model import Ridge, Lasso
from sklearn.preprocessing import StandardScaler
from arch import arch_model


def sanitize_json_output(obj):
    """
    Recursively sanitize objects to ensure standard Python types compatible with json.dumps.
    Converts NumPy numbers, arrays, DataFrames, Series, Timestamps, NaNs, and Infs.
    """
    if obj is None:
        return None
    if isinstance(obj, (bool, str, int)):
        return obj
    if isinstance(obj, (float, np.floating)):
        val = float(obj)
        if math.isnan(val) or math.isinf(val):
            return None
        return val
    if isinstance(obj, (np.integer, int)):
        return int(obj)
    if isinstance(obj, (np.bool_, bool)):
        return bool(obj)
    if isinstance(obj, np.ndarray):
        return [sanitize_json_output(x) for x in obj.tolist()]
    if isinstance(obj, pd.Series):
        return sanitize_json_output(obj.to_dict())
    if isinstance(obj, pd.DataFrame):
        return sanitize_json_output(obj.to_dict(orient="records"))
    if isinstance(obj, pd.Timestamp):
        return obj.strftime("%Y-%m-%d")
    if isinstance(obj, dict):
        return {str(k): sanitize_json_output(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple, set)):
        return [sanitize_json_output(x) for x in obj]
    return str(obj)


def preprocess_series(data_dict, active_symbol, options=None):
    """
    Preprocess raw price data dictionary across symbols:
    1. Align date index via inner join.
    2. Compute overlap percentage.
    3. Perform differencing (raw, diff1, diff2, log_return, pct_change).
    4. Perform scaling (raw, standardize, normalize).
    """
    if options is None:
        options = {}

    differencing = options.get("differencing", "raw")
    scaling = options.get("scaling", "raw")

    series_map = {}
    for sym, raw_data in data_dict.items():
        if isinstance(raw_data, pd.Series):
            s = raw_data.copy()
        elif isinstance(raw_data, pd.DataFrame):
            col = "close" if "close" in raw_data.columns else raw_data.columns[0]
            s = raw_data[col].copy()
            if "date" in raw_data.columns:
                s.index = pd.to_datetime(raw_data["date"])
        elif isinstance(raw_data, list):
            df_item = pd.DataFrame(raw_data)
            col = "close" if "close" in df_item.columns else ("price" if "price" in df_item.columns else df_item.columns[-1])
            date_col = "date" if "date" in df_item.columns else "time"
            df_item[date_col] = pd.to_datetime(df_item[date_col])
            s = pd.Series(df_item[col].values, index=df_item[date_col])
        else:
            continue

        s.index = pd.to_datetime(s.index).tz_localize(None)
        s = s.sort_index()
        s = s[~s.index.duplicated(keep="last")]
        series_map[sym] = s.astype(float)

    if not series_map:
        raise ValueError("No valid numerical series found in data_dict")

    if active_symbol not in series_map:
        active_symbol = list(series_map.keys())[0]

    df_combined = pd.DataFrame(series_map)
    outer_count = len(df_combined.dropna(how="all"))
    df_aligned = df_combined.dropna(how="any")
    inner_count = len(df_aligned)

    overlap_pct = (inner_count / outer_count * 100.0) if outer_count > 0 else 100.0

    orig_active = df_aligned[active_symbol].copy()
    s_proc = orig_active.copy()

    # Differencing
    if differencing == "diff1":
        s_proc = s_proc.diff().dropna()
    elif differencing == "diff2":
        s_proc = s_proc.diff().diff().dropna()
    elif differencing == "log_return":
        s_proc = np.log(s_proc / s_proc.shift(1)).dropna()
    elif differencing == "pct_change":
        s_proc = s_proc.pct_change().dropna()

    # Scaling
    if scaling == "standardize":
        mean_val = s_proc.mean()
        std_val = s_proc.std() if s_proc.std() != 0 else 1.0
        s_proc = (s_proc - mean_val) / std_val
    elif scaling == "normalize":
        min_val = s_proc.min()
        max_val = s_proc.max()
        range_val = (max_val - min_val) if max_val != min_val else 1.0
        s_proc = (s_proc - min_val) / range_val

    common_dates = [d.strftime("%Y-%m-%d") for d in df_aligned.index]

    return {
        "aligned_df": df_aligned,
        "common_dates": common_dates,
        "processed_series": s_proc,
        "original_series": orig_active,
        "overlap_pct": round(overlap_pct, 2),
        "n_observations": len(s_proc),
        "active_symbol": active_symbol,
    }


# =====================================================================
# 7 Hypothesis Tests
# =====================================================================

def test_adf(series, maxlag=None, regression="c"):
    """Augmented Dickey-Fuller Test for Stationarity."""
    s = pd.Series(series).dropna()
    res = adfuller(s, maxlag=maxlag, regression=regression)
    stat, pval, usedlag, nobs, crit_vals, icbest = res
    verdict = "Stationary (Reject H0)" if pval < 0.05 else "Non-Stationary (Fail to Reject H0)"
    return {
        "test_name": "Augmented Dickey-Fuller (ADF)",
        "statistic": float(stat),
        "p_value": float(pval),
        "critical_values": {str(k): float(v) for k, v in crit_vals.items()},
        "verdict": verdict,
        "h0": "Series has a unit root (Non-Stationary)",
        "lags_used": int(usedlag),
        "nobs": int(nobs),
    }


def test_kpss(series, regression="c", nlags="auto"):
    """Kwiatkowski-Phillips-Schmidt-Shin Test for Stationarity."""
    s = pd.Series(series).dropna()
    stat, pval, lags, crit_vals = kpss(s, regression=regression, nlags=nlags)
    verdict = "Non-Stationary (Reject H0)" if pval < 0.05 else "Stationary (Fail to Reject H0)"
    return {
        "test_name": "KPSS Test",
        "statistic": float(stat),
        "p_value": float(pval),
        "critical_values": {str(k): float(v) for k, v in crit_vals.items()},
        "verdict": verdict,
        "h0": "Series is level/trend stationary",
        "lags_used": int(lags),
    }


def test_ljung_box(series_or_resid, lags=10):
    """Ljung-Box Test for Autocorrelation / White Noise."""
    s = pd.Series(series_or_resid).dropna()
    res = acorr_ljungbox(s, lags=[lags], return_df=True)
    stat = float(res["lb_stat"].iloc[-1])
    pval = float(res["lb_pvalue"].iloc[-1])
    verdict = "Autocorrelation Present (Reject H0)" if pval < 0.05 else "No Autocorrelation / White Noise (Fail to Reject H0)"
    return {
        "test_name": "Ljung-Box Test",
        "statistic": stat,
        "p_value": pval,
        "lags": lags,
        "verdict": verdict,
        "h0": "No residual autocorrelation up to specified lags (White Noise)",
    }


def test_arch_lm(series_or_resid, lags=10):
    """Engle ARCH-LM Test for Conditional Heteroskedasticity."""
    s = pd.Series(series_or_resid).dropna()
    lm_stat, pval, f_stat, f_pval = het_arch(s, nlags=lags)
    verdict = "ARCH Effects Present (Reject H0)" if pval < 0.05 else "No ARCH Effects (Fail to Reject H0)"
    return {
        "test_name": "ARCH-LM Test",
        "statistic": float(lm_stat),
        "p_value": float(pval),
        "f_statistic": float(f_stat),
        "f_pvalue": float(f_pval),
        "verdict": verdict,
        "h0": "Homoskedastic conditional variance (No ARCH volatility clustering)",
    }


def test_jarque_bera(series_or_resid):
    """Jarque-Bera Test for Normality."""
    s = pd.Series(series_or_resid).dropna()
    stat, pval = stats.jarque_bera(s)
    verdict = "Non-Normal Distribution (Reject H0)" if pval < 0.05 else "Normally Distributed (Fail to Reject H0)"
    return {
        "test_name": "Jarque-Bera Test",
        "statistic": float(stat),
        "p_value": float(pval),
        "skewness": float(stats.skew(s)),
        "kurtosis": float(stats.kurtosis(s)),
        "verdict": verdict,
        "h0": "Series residuals are normally distributed",
    }


def test_breusch_pagan(resid, exog):
    """Breusch-Pagan Test for Heteroskedasticity in Regression."""
    if isinstance(resid, (pd.DataFrame, pd.Series)):
        r = pd.Series(resid).dropna()
    else:
        idx = exog.index if hasattr(exog, "index") else None
        r = pd.Series(resid, index=idx).dropna()

    if isinstance(exog, (pd.DataFrame, pd.Series)):
        if isinstance(exog.index, pd.DatetimeIndex):
            ex = pd.DataFrame(exog).loc[r.index]
        else:
            ex = pd.DataFrame(exog.values, index=r.index)
    else:
        ex = pd.DataFrame(exog, index=r.index)
    lm_stat, pval, f_stat, f_pval = het_breuschpagan(r, ex)
    verdict = "Heteroskedasticity Present (Reject H0)" if pval < 0.05 else "Homoskedastic Residuals (Fail to Reject H0)"
    return {
        "test_name": "Breusch-Pagan Test",
        "statistic": float(lm_stat),
        "p_value": float(pval),
        "f_statistic": float(f_stat),
        "f_pvalue": float(f_pval),
        "verdict": verdict,
        "h0": "Homoskedastic residual error variance",
    }


def test_durbin_watson(resid):
    """Durbin-Watson Test for First-Order Residual Autocorrelation."""
    r = pd.Series(resid).dropna()
    stat = float(durbin_watson(r))
    if stat < 1.5:
        verdict = "Positive First-Order Autocorrelation (DW < 1.5)"
    elif stat > 2.5:
        verdict = "Negative First-Order Autocorrelation (DW > 2.5)"
    else:
        verdict = "No Autocorrelation (DW ~ 2.0)"
    return {
        "test_name": "Durbin-Watson Test",
        "statistic": stat,
        "p_value": None,
        "verdict": verdict,
        "h0": "No first-order autocorrelation in residuals (DW = 2.0)",
    }


def run_all_hypothesis_tests(series, resid=None, exog=None):
    """Run all 7 hypothesis tests on a series / model residuals."""
    target_s = pd.Series(series).dropna()
    if resid is not None:
        if isinstance(resid, (pd.DataFrame, pd.Series)):
            r = pd.Series(resid).dropna()
        else:
            r = pd.Series(resid, index=target_s.index).dropna()
    else:
        r = target_s
    ex = exog if exog is not None else sm.add_constant(np.arange(len(r)))

    return {
        "adf": test_adf(target_s),
        "kpss": test_kpss(target_s),
        "ljung_box": test_ljung_box(r),
        "arch_lm": test_arch_lm(r),
        "jarque_bera": test_jarque_bera(r),
        "breusch_pagan": test_breusch_pagan(r, ex),
        "durbin_watson": test_durbin_watson(r),
    }


# =====================================================================
# Bayesian MCMC Helper
# =====================================================================

def _mcmc_bayesian_sampler(log_lik_func, param_names, initial_params, n_samples=1000, proposal_std=0.02, priors=None):
    """
    General Metropolis-Hastings MCMC Sampler.
    Returns parameter draws, posterior summary (mean, std, 2.5%, 97.5%), and prior vs posterior diagnostics.
    """
    n_params = len(initial_params)
    samples = np.zeros((n_samples, n_params))
    current_p = np.array(initial_params, dtype=float)
    current_ll = log_lik_func(current_p)

    accepted = 0
    for i in range(n_samples):
        proposal = current_p + np.random.normal(0, proposal_std, size=n_params)
        prop_ll = log_lik_func(proposal)
        
        if np.isnan(prop_ll) or np.isinf(prop_ll):
            alpha = -np.inf
        else:
            alpha = prop_ll - current_ll

        if np.log(np.random.uniform(0, 1)) < alpha:
            current_p = proposal
            current_ll = prop_ll
            accepted += 1

        samples[i] = current_p

    burn_in = max(100, n_samples // 5)
    post_samples = samples[burn_in:]

    posterior_summary = {}
    prior_vs_posterior = {}

    for idx, name in enumerate(param_names):
        col = post_samples[:, idx]
        mean_val = float(np.mean(col))
        std_val = float(np.std(col))
        q2_5 = float(np.percentile(col, 2.5))
        q97_5 = float(np.percentile(col, 97.5))

        posterior_summary[name] = {
            "mean": mean_val,
            "std": std_val,
            "2.5%": q2_5,
            "97.5%": q97_5,
        }

        prior_info = priors.get(name, {"type": "Normal", "loc": 0.0, "scale": 1.0}) if priors else {"type": "Normal", "loc": 0.0, "scale": 1.0}
        prior_vs_posterior[name] = {
            "prior": prior_info,
            "posterior_mean": mean_val,
            "posterior_std": std_val,
            "posterior_ci_95": [q2_5, q97_5],
        }

    return {
        "samples": post_samples,
        "acceptance_rate": accepted / n_samples,
        "posterior_summary": posterior_summary,
        "prior_vs_posterior": prior_vs_posterior,
    }


# =====================================================================
# Econometric Models
# =====================================================================

def run_arima(series, p=1, d=0, q=1, forecast_steps=10, mode="frequentist", bayesian_params=None):
    """
    ARIMA(p, d, q) Model with Frequentist MLE and Bayesian MCMC estimation.
    """
    s = pd.Series(series).dropna()
    dates = [d.strftime("%Y-%m-%d") for d in s.index] if isinstance(s.index, pd.DatetimeIndex) else [str(i) for i in range(len(s))]

    model = ARIMA(s, order=(p, d, q))
    fit_res = model.fit()

    fitted_values = fit_res.fittedvalues
    residuals = fit_res.resid

    # Forecast
    fc = fit_res.get_forecast(steps=forecast_steps)
    fc_mean = fc.predicted_mean
    fc_ci = fc.conf_int(alpha=0.05)

    last_idx = s.index[-1]
    if isinstance(s.index, pd.DatetimeIndex):
        future_dates = [ (last_idx + pd.Timedelta(days=i+1)).strftime("%Y-%m-%d") for i in range(forecast_steps) ]
    else:
        future_dates = [ f"T+{i+1}" for i in range(forecast_steps) ]

    # ACF & PACF
    n_lags = min(40, len(s) // 2 - 1)
    acf_vals = acf(s, nlags=n_lags)
    pacf_vals = pacf(s, nlags=n_lags)
    conf_bound = 1.96 / np.sqrt(len(s))

    tests = run_all_hypothesis_tests(s, resid=residuals, exog=sm.add_constant(np.arange(len(residuals))))

    params_dict = {str(k): float(v) for k, v in fit_res.params.items()}

    posterior_summary = None
    if mode == "bayesian":
        # MCMC Sampling for AR and MA coefficients
        init_p = [float(fit_res.params.get(k, 0.0)) for k in fit_res.params.index]
        p_names = list(fit_res.params.index)

        def arima_log_lik(p_vec):
            # Normal log-likelihood penalty from residual SSE
            errs = s.values - p_vec[0]
            if len(p_vec) > 1:
                errs = errs - p_vec[1] * np.roll(s.values, 1)
            sigma2 = max(1e-6, np.var(errs))
            return -0.5 * len(s) * np.log(2 * np.pi * sigma2) - np.sum(errs**2) / (2 * sigma2)

        mcmc_res = _mcmc_bayesian_sampler(arima_log_lik, p_names, init_p, n_samples=1000)
        posterior_summary = mcmc_res["posterior_summary"]

    return {
        "model": f"ARIMA({p},{d},{q})",
        "mode": mode,
        "params": params_dict,
        "aic": float(fit_res.aic),
        "bic": float(fit_res.bic),
        "log_likelihood": float(fit_res.llf),
        "in_sample": {
            "dates": dates,
            "actual": s.tolist(),
            "fitted": fitted_values.tolist(),
            "residuals": residuals.tolist(),
        },
        "forecast": {
            "dates": future_dates,
            "mean": fc_mean.tolist(),
            "lower_95": fc_ci.iloc[:, 0].tolist(),
            "upper_95": fc_ci.iloc[:, 1].tolist(),
        },
        "acf_pacf": {
            "lags": list(range(len(acf_vals))),
            "acf": acf_vals.tolist(),
            "pacf": pacf_vals.tolist(),
            "confidence_bound": float(conf_bound),
        },
        "hypothesis_tests": tests,
        "posterior_summary": posterior_summary,
    }


def run_garch(series, p=1, q=1, model_type="GARCH", dist="normal", mode="frequentist", bayesian_params=None):
    """
    GARCH(p, q) Conditional Volatility Model (GARCH, EGARCH, GJR-GARCH).
    """
    s = pd.Series(series).dropna()
    dates = [d.strftime("%Y-%m-%d") for d in s.index] if isinstance(s.index, pd.DatetimeIndex) else [str(i) for i in range(len(s))]

    vol_type = model_type.upper()
    if vol_type not in ["GARCH", "EGARCH", "GJR-GARCH", "GJRGARCH"]:
        vol_type = "GARCH"
    if vol_type == "GJR-GARCH":
        vol_type = "GARCH" # arch_model uses o parameter for GJR

    am = arch_model(s, vol=vol_type, p=p, q=q, dist=dist, rescale=False)
    res = am.fit(disp="off")

    cond_vol = res.conditional_volatility
    std_resid = res.resid / cond_vol

    # Volatility forecast (10 steps)
    fc = res.forecast(horizon=10)
    fc_vol = np.sqrt(fc.variance.iloc[-1].values)

    last_idx = s.index[-1]
    if isinstance(s.index, pd.DatetimeIndex):
        future_dates = [ (last_idx + pd.Timedelta(days=i+1)).strftime("%Y-%m-%d") for i in range(10) ]
    else:
        future_dates = [ f"T+{i+1}" for i in range(10) ]

    # Q-Q plot points
    sorted_std_resid = np.sort(std_resid.dropna().values)
    n_pts = len(sorted_std_resid)
    prob_pts = (np.arange(1, n_pts + 1) - 0.5) / n_pts
    if dist == "t":
        nu = float(res.params.get("nu", 5.0))
        theoretical_quantiles = stats.t.ppf(prob_pts, df=nu)
    else:
        theoretical_quantiles = stats.norm.ppf(prob_pts)

    qq_points = [
        {"theoretical": float(t), "sample": float(s_val)}
        for t, s_val in zip(theoretical_quantiles, sorted_std_resid)
    ]

    tests = {
        "arch_lm": test_arch_lm(std_resid, lags=10),
        "jarque_bera": test_jarque_bera(std_resid),
        "ljung_box": test_ljung_box(std_resid, lags=10),
    }

    params_dict = {str(k): float(v) for k, v in res.params.items()}

    alpha_sum = sum([v for k, v in params_dict.items() if "alpha" in k])
    beta_sum = sum([v for k, v in params_dict.items() if "beta" in k])
    persistence = alpha_sum + beta_sum
    omega = params_dict.get("omega", 0.01)
    unconditional_vol = math.sqrt(omega / (1.0 - persistence)) if persistence < 1.0 and omega > 0 else None

    posterior_summary = None
    if mode == "bayesian":
        init_p = [float(res.params[k]) for k in res.params.index]
        p_names = list(res.params.index)

        def garch_log_lik(p_vec):
            om, al, be = p_vec[0], p_vec[1], p_vec[2] if len(p_vec) > 2 else 0.5
            if om <= 0 or al < 0 or be < 0 or (al + be) >= 1.0:
                return -np.inf
            h = np.zeros(len(s))
            h[0] = np.var(s)
            for t in range(1, len(s)):
                h[t] = om + al * (s.iloc[t-1]**2) + be * h[t-1]
            return -0.5 * np.sum(np.log(2 * np.pi * h) + (s.values**2) / h)

        mcmc_res = _mcmc_bayesian_sampler(garch_log_lik, p_names, init_p, n_samples=1000)
        posterior_summary = mcmc_res["posterior_summary"]

    return {
        "model": f"{model_type}({p},{q})",
        "dist": dist,
        "mode": mode,
        "params": params_dict,
        "persistence": float(persistence),
        "unconditional_volatility": unconditional_vol,
        "aic": float(res.aic),
        "bic": float(res.bic),
        "series": {
            "dates": dates,
            "actual_returns": s.tolist(),
            "conditional_volatility": cond_vol.tolist(),
            "standardized_residuals": std_resid.tolist(),
        },
        "forecast": {
            "dates": future_dates,
            "volatility_forecast": fc_vol.tolist(),
        },
        "qq_points": qq_points,
        "hypothesis_tests": tests,
        "posterior_summary": posterior_summary,
    }


def run_cointegration(df_symbols, y_col, x_cols):
    """
    Engle-Granger Two-Step & Johansen Cointegration Analysis.
    """
    if isinstance(x_cols, str):
        x_cols = [x_cols]

    df_clean = df_symbols[[y_col] + x_cols].dropna()
    dates = [d.strftime("%Y-%m-%d") for d in df_clean.index] if isinstance(df_clean.index, pd.DatetimeIndex) else [str(i) for i in range(len(df_clean))]

    y = df_clean[y_col]
    X = sm.add_constant(df_clean[x_cols])

    # OLS spread
    ols_res = sm.OLS(y, X).fit()
    intercept = float(ols_res.params["const"])
    hedge_ratios = {col: float(ols_res.params[col]) for col in x_cols}

    spread = y - ols_res.predict(X)

    # Engle-Granger cointegration test
    eg_stat, eg_pval, crit_vals = coint(df_clean[y_col], df_clean[x_cols])
    eg_verdict = "Cointegrated (Reject H0)" if eg_pval < 0.05 else "Not Cointegrated (Fail to Reject H0)"

    # Johansen Test
    try:
        joh_res = coint_johansen(df_clean[[y_col] + x_cols], det_order=0, k_ar_diff=1)
        johansen_trace = {
            "trace_stat": joh_res.lr1.tolist(),
            "crit_vals_90_95_99": joh_res.cvt.tolist(),
        }
        johansen_max_eigen = {
            "max_eigen_stat": joh_res.lr2.tolist(),
            "crit_vals_90_95_99": joh_res.cvm.tolist(),
        }
    except Exception as e:
        johansen_trace = {"trace_stat": [0.0], "crit_vals_90_95_99": [[0.0, 0.0, 0.0]], "error": str(e)}
        johansen_max_eigen = {"max_eigen_stat": [0.0], "crit_vals_90_95_99": [[0.0, 0.0, 0.0]], "error": str(e)}

    # Trading Bands & Z-score
    mu_s = float(spread.mean())
    sigma_s = float(spread.std())
    z_score = (spread - mu_s) / (sigma_s if sigma_s != 0 else 1.0)

    # Half-life of spread
    spread_lag = spread.shift(1).dropna()
    spread_diff = spread.diff().dropna()
    ols_hl = sm.OLS(spread_diff, sm.add_constant(spread_lag)).fit()
    lambda_hl = float(ols_hl.params.iloc[1])
    half_life = float(-np.log(2) / lambda_hl) if lambda_hl < 0 else None

    trading_bands = {
        "upper_stop": mu_s + 3.0 * sigma_s,
        "upper_entry": mu_s + 2.0 * sigma_s,
        "upper_exit": mu_s + 0.5 * sigma_s,
        "mean": mu_s,
        "lower_exit": mu_s - 0.5 * sigma_s,
        "lower_entry": mu_s - 2.0 * sigma_s,
        "lower_stop": mu_s - 3.0 * sigma_s,
    }

    return {
        "target_symbol": y_col,
        "regressor_symbols": x_cols,
        "engle_granger": {
            "statistic": float(eg_stat),
            "p_value": float(eg_pval),
            "critical_values": {
                "1%": float(crit_vals[0]),
                "5%": float(crit_vals[1]),
                "10%": float(crit_vals[2]),
            },
            "verdict": eg_verdict,
        },
        "johansen": {
            "trace": johansen_trace,
            "max_eigen": johansen_max_eigen,
        },
        "hedge_ratios": hedge_ratios,
        "intercept": intercept,
        "half_life_days": half_life,
        "series": {
            "dates": dates,
            "target": y.tolist(),
            "spread": spread.tolist(),
            "z_score": z_score.tolist(),
        },
        "trading_bands": trading_bands,
    }


def run_mean_reversion(series):
    """
    Ornstein-Uhlenbeck Process & Hurst Exponent Analysis.
    """
    s = pd.Series(series).dropna()
    n = len(s)

    # Ornstein-Uhlenbeck Fit: dX_t = theta * (mu - X_t) * dt + sigma * dW_t
    # Discrete AR(1): X_t = a + b * X_{t-1} + e_t
    y_dt = s.iloc[1:].values
    x_dt = sm.add_constant(s.iloc[:-1].values)
    res_ou = sm.OLS(y_dt, x_dt).fit()

    a, b = float(res_ou.params[0]), float(res_ou.params[1])
    dt = 1.0 / 252.0 # Annualized trading days

    theta = float(-np.log(b) / dt) if b > 0 and b < 1 else float(-np.log(abs(b)) / dt)
    mu = float(a / (1.0 - b)) if b != 1 else float(s.mean())

    residuals = res_ou.resid
    sigma_e = np.std(residuals)
    denom = (1.0 - b**2) * dt
    sigma = float(sigma_e * np.sqrt(-2.0 * np.log(b) / denom)) if (b > 0 and b < 1 and denom > 0) else float(sigma_e * np.sqrt(252))

    half_life = float(np.log(2) / theta) if theta > 0 else None

    # Hurst Exponent via Rescaled Range R/S analysis
    lags = range(8, max(9, n // 4))
    tau = []
    rs_vec = []

    for lag in lags:
        n_blocks = n // lag
        if n_blocks < 1:
            continue
        rs_block = []
        for i in range(n_blocks):
            block = s.values[i * lag : (i + 1) * lag]
            mean_b = np.mean(block)
            std_b = np.std(block)
            if std_b == 0:
                continue
            dev = block - mean_b
            cum_dev = np.cumsum(dev)
            r_b = np.max(cum_dev) - np.min(cum_dev)
            rs_block.append(r_b / std_b)
        if rs_block:
            tau.append(lag)
            rs_vec.append(np.mean(rs_block))

    if len(tau) >= 3:
        poly = np.polyfit(np.log(tau), np.log(rs_vec), 1)
        hurst = float(poly[0])
    else:
        hurst = 0.5

    if hurst < 0.45:
        regime = "Mean-Reverting (Anti-persistent, H < 0.45)"
    elif hurst > 0.55:
        regime = "Trending (Persistent, H > 0.55)"
    else:
        regime = "Random Walk (Geometric Brownian Motion, H ~ 0.50)"

    adf_res = test_adf(s)

    return {
        "ornstein_uhlenbeck": {
            "theta_speed": theta,
            "mu_mean": mu,
            "sigma_vol": sigma,
            "half_life_days": half_life,
        },
        "hurst_exponent": {
            "value": hurst,
            "regime": regime,
        },
        "adf_test": adf_res,
        "n_observations": n,
    }


def run_regression(df, y_col, x_cols, reg_type="ols", cov_type="HAC", mode="frequentist", bayesian_params=None):
    """
    Multiple Linear Regression (OLS, Rolling OLS, Ridge, Lasso) with HAC errors & Bayesian MCMC option.
    """
    if isinstance(x_cols, str):
        x_cols = [x_cols]

    df_clean = df[[y_col] + x_cols].dropna()
    dates = [d.strftime("%Y-%m-%d") for d in df_clean.index] if isinstance(df_clean.index, pd.DatetimeIndex) else [str(i) for i in range(len(df_clean))]

    y = df_clean[y_col]
    X = sm.add_constant(df_clean[x_cols])

    if reg_type.lower() == "ridge":
        scaler = StandardScaler()
        X_scaled = scaler.fit_transform(df_clean[x_cols])
        r_model = Ridge(alpha=1.0)
        r_model.fit(X_scaled, y)
        fitted = r_model.predict(X_scaled)
        residuals = y.values - fitted

        coef_dict = {col: float(c) for col, c in zip(x_cols, r_model.coef_)}
        coef_dict["const"] = float(r_model.intercept_)

        tests = run_all_hypothesis_tests(y, resid=residuals, exog=X)

        return {
            "reg_type": "Ridge",
            "mode": mode,
            "coefficients": coef_dict,
            "r_squared": float(r_model.score(X_scaled, y)),
            "in_sample": {"dates": dates, "actual": y.tolist(), "fitted": fitted.tolist(), "residuals": residuals.tolist()},
            "hypothesis_tests": tests,
        }

    elif reg_type.lower() == "lasso":
        scaler = StandardScaler()
        X_scaled = scaler.fit_transform(df_clean[x_cols])
        l_model = Lasso(alpha=0.1)
        l_model.fit(X_scaled, y)
        fitted = l_model.predict(X_scaled)
        residuals = y.values - fitted

        coef_dict = {col: float(c) for col, c in zip(x_cols, l_model.coef_)}
        coef_dict["const"] = float(l_model.intercept_)

        tests = run_all_hypothesis_tests(y, resid=residuals, exog=X)

        return {
            "reg_type": "Lasso",
            "mode": mode,
            "coefficients": coef_dict,
            "r_squared": float(l_model.score(X_scaled, y)),
            "in_sample": {"dates": dates, "actual": y.tolist(), "fitted": fitted.tolist(), "residuals": residuals.tolist()},
            "hypothesis_tests": tests,
        }

    elif reg_type.lower() == "rolling_ols":
        roll = RollingOLS(y, X, window=60).fit()
        params_df = roll.params.dropna()
        roll_dates = [d.strftime("%Y-%m-%d") for d in params_df.index] if isinstance(params_df.index, pd.DatetimeIndex) else [str(i) for i in range(len(params_df))]

        dynamic_coefs = {col: params_df[col].tolist() for col in params_df.columns}

        return {
            "reg_type": "Rolling OLS (Window=60)",
            "dates": roll_dates,
            "dynamic_coefficients": dynamic_coefs,
        }

    else:
        # Standard OLS with HAC covariance
        max_lags = max(1, int(4 * (len(df_clean) / 100) ** (2 / 9)))
        cov_kwds = {"maxlags": max_lags} if cov_type.upper() == "HAC" else None
        ols = sm.OLS(y, X).fit(cov_type=cov_type, cov_kwds=cov_kwds)

        coefficients = {col: float(ols.params[col]) for col in ols.params.index}
        std_errors = {col: float(ols.bse[col]) for col in ols.bse.index}
        t_stats = {col: float(ols.tvalues[col]) for col in ols.tvalues.index}
        p_values = {col: float(ols.pvalues[col]) for col in ols.pvalues.index}

        conf_int = ols.conf_int(alpha=0.05)
        conf_bounds = {col: [float(conf_int.loc[col, 0]), float(conf_int.loc[col, 1])] for col in conf_int.index}

        fitted = ols.fittedvalues
        residuals = ols.resid

        tests = run_all_hypothesis_tests(y, resid=residuals, exog=X)

        posterior_summary = None
        if mode == "bayesian":
            init_p = [float(ols.params[k]) for k in ols.params.index]
            p_names = list(ols.params.index)

            def reg_log_lik(p_vec):
                fit_v = np.dot(X.values, p_vec)
                errs = y.values - fit_v
                sigma2 = max(1e-6, np.var(errs))
                return -0.5 * len(y) * np.log(2 * np.pi * sigma2) - np.sum(errs**2) / (2 * sigma2)

            mcmc_res = _mcmc_bayesian_sampler(reg_log_lik, p_names, init_p, n_samples=1000)
            posterior_summary = mcmc_res["posterior_summary"]

        return {
            "reg_type": "OLS",
            "cov_type": cov_type,
            "mode": mode,
            "coefficients": coefficients,
            "std_errors": std_errors,
            "t_stats": t_stats,
            "p_values": p_values,
            "confidence_intervals_95": conf_bounds,
            "r_squared": float(ols.rsquared),
            "adj_r_squared": float(ols.rsquared_adj),
            "f_statistic": float(ols.fvalue) if ols.fvalue is not None else None,
            "f_pvalue": float(ols.f_pvalue) if ols.f_pvalue is not None else None,
            "in_sample": {
                "dates": dates,
                "actual": y.tolist(),
                "fitted": fitted.tolist(),
                "residuals": residuals.tolist(),
            },
            "hypothesis_tests": tests,
            "posterior_summary": posterior_summary,
        }


def run_pca(df_returns, n_components=None):
    """
    Principal Component Analysis (PCA) on asset return matrix.
    """
    df_clean = df_returns.dropna()
    dates = [d.strftime("%Y-%m-%d") for d in df_clean.index] if isinstance(df_clean.index, pd.DatetimeIndex) else [str(i) for i in range(len(df_clean))]
    symbols = list(df_clean.columns)

    if n_components is None or n_components > len(symbols):
        n_components = len(symbols)

    scaler = StandardScaler()
    scaled_returns = scaler.fit_transform(df_clean)

    pca = PCA(n_components=n_components)
    pca.fit(scaled_returns)

    eigenvalues = pca.explained_variance_.tolist()
    explained_var = pca.explained_variance_ratio_.tolist()
    cum_explained_var = np.cumsum(pca.explained_variance_ratio_).tolist()

    # Loadings matrix: components x features
    loadings = {}
    for i in range(n_components):
        pc_name = f"PC{i+1}"
        loadings[pc_name] = {sym: float(val) for sym, val in zip(symbols, pca.components_[i])}

    # Transformed component scores
    scores_matrix = pca.transform(scaled_returns)
    component_scores = {}
    for i in range(n_components):
        pc_name = f"PC{i+1}"
        component_scores[pc_name] = scores_matrix[:, i].tolist()

    scree_data = [
        {
            "component": f"PC{i+1}",
            "eigenvalue": float(eigenvalues[i]),
            "variance_explained": float(explained_var[i]),
            "cumulative_variance": float(cum_explained_var[i]),
        }
        for i in range(n_components)
    ]

    return {
        "n_components": n_components,
        "symbols": symbols,
        "eigenvalues": eigenvalues,
        "explained_variance_ratio": explained_var,
        "cumulative_variance_ratio": cum_explained_var,
        "scree_data": scree_data,
        "loadings_matrix": loadings,
        "component_scores": {
            "dates": dates,
            "scores": component_scores,
        },
    }
