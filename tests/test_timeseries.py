"""
Test Suite for Time Series Diagnostics Engine & API Endpoint
Verifies statsmodels, arch, scikit-learn, scipy calculations & API responses.
"""

import pytest
import numpy as np
import pandas as pd
from app import app
from core.timeseries_engine import (
    preprocess_series,
    run_arima,
    run_garch,
    run_cointegration,
    run_mean_reversion,
    run_regression,
    run_pca,
    test_adf as run_test_adf,
    test_kpss as run_test_kpss,
    test_ljung_box as run_test_ljung_box,
    test_arch_lm as run_test_arch_lm,
    test_jarque_bera as run_test_jarque_bera,
    test_breusch_pagan as run_test_breusch_pagan,
    test_durbin_watson as run_test_durbin_watson,
    run_all_hypothesis_tests,
    sanitize_json_output,
)


@pytest.fixture
def sample_timeseries_data():
    """Generates aligned sample price DataFrames for testing."""
    np.random.seed(42)
    dates = pd.date_range(start="2023-01-01", periods=200, freq="B")
    ret_a = np.random.normal(0.0005, 0.015, size=200)
    ret_b = 0.8 * ret_a + np.random.normal(0, 0.005, size=200)
    ret_c = -0.5 * ret_a + np.random.normal(0, 0.01, size=200)

    price_a = 100.0 * np.exp(np.cumsum(ret_a))
    price_b = 80.0 * np.exp(np.cumsum(ret_b))
    price_c = 120.0 * np.exp(np.cumsum(ret_c))

    df = pd.DataFrame(
        {"AAPL": price_a, "MSFT": price_b, "GOOGL": price_c}, index=dates
    )
    return df


def test_sanitize_json_output():
    raw_obj = {
        "nan": np.nan,
        "inf": float("inf"),
        "np_int": np.int64(42),
        "np_float": np.float64(3.14159),
        "array": np.array([1.0, np.nan, 3.0]),
        "timestamp": pd.Timestamp("2023-05-15"),
    }
    sanitized = sanitize_json_output(raw_obj)
    assert sanitized["nan"] is None
    assert sanitized["inf"] is None
    assert sanitized["np_int"] == 42
    assert sanitized["np_float"] == 3.14159
    assert sanitized["array"] == [1.0, None, 3.0]
    assert sanitized["timestamp"] == "2023-05-15"


def test_preprocess_series(sample_timeseries_data):
    data_dict = {
        "AAPL": sample_timeseries_data["AAPL"],
        "MSFT": sample_timeseries_data["MSFT"],
    }
    options = {"differencing": "diff1", "scaling": "standardize"}
    res = preprocess_series(data_dict, "AAPL", options)

    assert res["active_symbol"] == "AAPL"
    assert res["overlap_pct"] == 100.0
    assert len(res["processed_series"]) == 199
    assert abs(res["processed_series"].mean()) < 1e-5


def test_hypothesis_tests(sample_timeseries_data):
    s = sample_timeseries_data["AAPL"]
    ret = s.pct_change().dropna()

    adf = run_test_adf(ret)
    assert "statistic" in adf and "p_value" in adf and "verdict" in adf

    kpss = run_test_kpss(ret)
    assert "statistic" in kpss and "p_value" in kpss

    lb = run_test_ljung_box(ret)
    assert "statistic" in lb and "verdict" in lb

    arch = run_test_arch_lm(ret)
    assert "statistic" in arch and "p_value" in arch

    jb = run_test_jarque_bera(ret)
    assert "statistic" in jb and "p_value" in jb

    exog = np.column_stack([np.ones(len(ret)), sample_timeseries_data["MSFT"].pct_change().dropna()])
    bp = run_test_breusch_pagan(ret, exog)
    assert "statistic" in bp and "p_value" in bp

    dw = run_test_durbin_watson(ret)
    assert "statistic" in dw and "verdict" in dw

    all_tests = run_all_hypothesis_tests(ret, exog=exog)
    assert len(all_tests) == 7


def test_run_arima(sample_timeseries_data):
    s = sample_timeseries_data["AAPL"]
    res = run_arima(s, p=1, d=0, q=1, forecast_steps=5, mode="frequentist")
    assert res["model"] == "ARIMA(1,0,1)"
    assert "aic" in res and "bic" in res
    assert len(res["forecast"]["mean"]) == 5
    assert len(res["acf_pacf"]["acf"]) > 0

    res_bayes = run_arima(s, p=1, d=0, q=1, forecast_steps=5, mode="bayesian")
    assert res_bayes["posterior_summary"] is not None


def test_run_garch(sample_timeseries_data):
    ret = sample_timeseries_data["AAPL"].pct_change().dropna()
    res = run_garch(ret, p=1, q=1, model_type="GARCH", mode="frequentist")
    assert res["model"] == "GARCH(1,1)"
    assert "conditional_volatility" in res["series"]
    assert len(res["qq_points"]) > 0
    assert "persistence" in res


def test_run_cointegration(sample_timeseries_data):
    res = run_cointegration(sample_timeseries_data, "AAPL", ["MSFT"])
    assert res["target_symbol"] == "AAPL"
    assert "engle_granger" in res
    assert "johansen" in res
    assert "z_score" in res["series"]
    assert "trading_bands" in res


def test_run_mean_reversion(sample_timeseries_data):
    s = sample_timeseries_data["AAPL"]
    res = run_mean_reversion(s)
    assert "ornstein_uhlenbeck" in res
    assert "hurst_exponent" in res
    assert "adf_test" in res


def test_run_regression(sample_timeseries_data):
    res_ols = run_regression(sample_timeseries_data, "AAPL", ["MSFT", "GOOGL"], reg_type="ols")
    assert res_ols["reg_type"] == "OLS"
    assert "r_squared" in res_ols
    assert "coefficients" in res_ols

    res_ridge = run_regression(sample_timeseries_data, "AAPL", ["MSFT", "GOOGL"], reg_type="ridge")
    assert res_ridge["reg_type"] == "Ridge"

    res_roll = run_regression(sample_timeseries_data, "AAPL", ["MSFT", "GOOGL"], reg_type="rolling_ols")
    assert "dynamic_coefficients" in res_roll


def test_run_pca(sample_timeseries_data):
    returns_df = sample_timeseries_data.pct_change().dropna()
    res = run_pca(returns_df, n_components=2)
    assert res["n_components"] == 2
    assert len(res["eigenvalues"]) == 2
    assert "scree_data" in res
    assert "loadings_matrix" in res


def test_api_timeseries_endpoint():
    client = app.test_client()

    with client.session_transaction() as sess:
        sess["user_id"] = 1
        sess["email"] = "test@example.com"

    methods = ["arima", "garch", "cointegration", "mean_reversion", "regression", "pca"]

    for m in methods:
        payload = {
            "method": m,
            "primary_symbol": "AAPL",
            "universe": ["AAPL", "MSFT", "GOOGL"],
            "window": 100,
            "options": {"differencing": "raw", "scaling": "raw"},
            "params": {"p": 1, "d": 0, "q": 1, "n_components": 2},
        }

        resp = client.post("/api/time-series", json=payload)
        # Should be 200 OK or 402 Guarded
        assert resp.status_code in [200, 402]
        if resp.status_code == 200:
            data = resp.get_json()
            assert data["status"] == "success"
            assert "result" in data
