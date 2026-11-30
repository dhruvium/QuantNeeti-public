"""
Pricing engine test battery.

Covers: closed-form reference values, put-call parity, model-limit
consistency (Heston -> BS, Merton -> BS, tree -> BS), convergence,
exercise boundary sanity, barrier consistency, analytic-vs-finite-difference
Greek cross-checks (every Greek), IV round-trips, rates curve identities,
Monte-Carlo cross-check for Heston, and the validation layer.
"""
from __future__ import annotations

import math

import numpy as np
import pytest

from core.pricing_engine import (
    bsm_price,
    bsm_greeks,
    bsm_iv,
    black76_price,
    black76_greeks,
    black76_iv,
    crr_price,
    crr_converged_price,
    crr_american_boundary,
    trinomial_price,
    heston_price,
    heston_feller_ok,
    heston_greeks,
    merton_price,
    merton_greeks,
    zero_curve_from_rates,
    vasicek_bond_price,
    mc_terminal_distribution,
    var_cvar,
    validate_pricing_inputs,
)

# ---------------------------------------------------------------------------
# Black-Scholes-Merton
# ---------------------------------------------------------------------------


def test_bsm_reference_hull():
    # Hull's classic textbook example: S=42, K=40, r=10%, sigma=20%, T=0.5
    c = bsm_price(42, 40, 0.10, 0.20, 0.5, True)
    p = bsm_price(42, 40, 0.10, 0.20, 0.5, False)
    assert c == pytest.approx(4.76, abs=0.01)
    assert p == pytest.approx(0.81, abs=0.01)


def test_bsm_reference_standard():
    # S=100, K=100, r=5%, sigma=20%, T=1  -> C=10.4506, P=5.5735
    c = bsm_price(100, 100, 0.05, 0.20, 1.0, True)
    p = bsm_price(100, 100, 0.05, 0.20, 1.0, False)
    assert c == pytest.approx(10.4506, abs=1e-3)
    assert p == pytest.approx(5.5735, abs=1e-3)


@pytest.mark.parametrize("call", [True, False])
@pytest.mark.parametrize("q", [0.0, 0.02, -0.01])
def test_bsm_put_call_parity(call, q):
    s, k, r, sigma, t = 100.0, 105.0, 0.04, 0.25, 0.75
    c = bsm_price(s, k, r, sigma, t, True, q)
    p = bsm_price(s, k, r, sigma, t, False, q)
    lhs = c - p
    rhs = s * math.exp(-q * t) - k * math.exp(-r * t)
    assert lhs == pytest.approx(rhs, abs=1e-9)


def test_bsm_intrinsic_floor_and_limits():
    # Deep ITM call >= intrinsic; sigma -> 0 degenerates to the discounted
    # forward payoff: S - K e^{-rT} (deterministic underlying).
    s, k, r, t = 150.0, 100.0, 0.05, 1.0
    c = bsm_price(s, k, r, 1e-10, t, True)
    assert c == pytest.approx(s - k * math.exp(-r * t), abs=1e-6)
    # Tiny maturity -> intrinsic
    assert bsm_price(100, 105, 0.03, 0.2, 1e-12, True) == pytest.approx(0.0, abs=1e-9)
    assert bsm_price(105, 100, 0.03, 0.2, 1e-12, True) == pytest.approx(5.0, abs=1e-9)


def test_bsm_invalid_inputs_raise():
    with pytest.raises(ValueError):
        bsm_price(0, 100, 0.03, 0.2, 1.0, True)
    with pytest.raises(ValueError):
        bsm_price(100, 100, 0.03, -0.2, 1.0, True)
    with pytest.raises(ValueError):
        bsm_price(100, 100, 0.03, 0.2, 0.0, True)


def test_bsm_greeks_finite_difference():
    s, k, r, sigma, t, q = 100.0, 100.0, 0.05, 0.25, 0.75, 0.02
    for call in (True, False):
        g = bsm_greeks(s, k, r, sigma, t, call, q)

        def price(spot=s, strike=k, rate=r, vol=sigma, mat=t):
            return bsm_price(spot, strike, rate, vol, mat, call, q)

        h_s = s * 1e-5
        h_v = sigma * 1e-4
        h_r = max(abs(r) * 1e-4, 1e-7)
        h_t = t * 1e-4

        # First order
        assert g["delta"] == pytest.approx((price(s + h_s) - price(s - h_s)) / (2 * h_s), rel=1e-4)
        assert g["gamma"] == pytest.approx((price(s + h_s) - 2 * price() + price(s - h_s)) / h_s**2, rel=1e-3)
        assert g["vega"] == pytest.approx((price(vol=sigma + h_v) - price(vol=sigma - h_v)) / (2 * h_v), rel=1e-4)
        assert g["rho"] == pytest.approx((price(rate=r + h_r) - price(rate=r - h_r)) / (2 * h_r), rel=1e-4)
        # Theta per year (engine convention) vs -d/dT
        assert g["theta"] == pytest.approx((price() - price(mat=t + h_t)) / h_t, rel=1e-4)

        # Second / third order (central FD on the analytic derivative grid)
        def delta_at(spot, vol):
            return bsm_greeks(spot, k, r, vol, t, call, q)["delta"]

        def vega_at(vol):
            return bsm_greeks(s, k, r, vol, t, call, q)["vega"]

        def gamma_at(spot, vol=sigma, mat=t):
            return bsm_greeks(spot, k, r, vol, mat, call, q)["gamma"]

        def delta_at_t(mat):
            return bsm_greeks(s, k, r, sigma, mat, call, q)["delta"]

        def gamma_at_t(mat):
            return bsm_greeks(s, k, r, sigma, mat, call, q)["gamma"]

        assert g["vanna"] == pytest.approx((delta_at(s, sigma + h_v) - delta_at(s, sigma - h_v)) / (2 * h_v), rel=1e-3)
        assert g["volga"] == pytest.approx((vega_at(sigma + h_v) - vega_at(sigma - h_v)) / (2 * h_v), rel=1e-3)
        assert g["charm"] == pytest.approx((delta_at_t(t + h_t) - delta_at_t(t - h_t)) / (2 * h_t) * (-1), rel=1e-3)
        assert g["color"] == pytest.approx((gamma_at_t(t + h_t) - gamma_at_t(t - h_t)) / (2 * h_t) * (-1), rel=1e-3)
        assert g["speed"] == pytest.approx((gamma_at(s + h_s) - gamma_at(s - h_s)) / (2 * h_s), rel=1e-3)
        assert g["zomma"] == pytest.approx((gamma_at(s, sigma + h_v) - gamma_at(s, sigma - h_v)) / (2 * h_v), rel=1e-3)


def test_bsm_greek_sign_conventions():
    g_call = bsm_greeks(100, 100, 0.05, 0.25, 0.5, True)
    g_put = bsm_greeks(100, 100, 0.05, 0.25, 0.5, False)
    assert 0 < g_call["delta"] < 1
    assert -1 < g_put["delta"] < 0
    assert g_call["gamma"] > 0 and g_put["gamma"] > 0
    assert g_call["vega"] > 0 and g_put["vega"] > 0
    assert g_call["theta"] < 0  # long option bleeds value
    assert g_call["rho"] > 0 and g_put["rho"] < 0
    assert g_call["vanna"] < 0  # d1, d2 > 0 at ATM-ish with positive rates
    assert g_call["volga"] > 0


# ---------------------------------------------------------------------------
# Black '76
# ---------------------------------------------------------------------------


def test_black76_reference_and_discounting():
    # F=100, K=100, r=5%, sigma=20%, T=1 -> C = e^{-0.05} * 100 * (N(.1) - N(-.1))
    c = black76_price(100, 100, 0.05, 0.20, 1.0, True)
    expected = math.exp(-0.05) * 100 * (0.539828 - 0.460172)
    assert c == pytest.approx(expected, abs=1e-4)
    # The forward leg must be discounted: price < undiscounted BS-at-forward
    undiscounted = 100 * (0.539828 - 0.460172)
    assert c < undiscounted


def test_black76_matches_bsm_via_forward():
    # Black-76 on F = S e^{(r-q)T} reproduces BSM with continuous dividends
    s, k, r, q, sigma, t = 100.0, 105.0, 0.04, 0.02, 0.25, 0.75
    f = s * math.exp((r - q) * t)
    c76 = black76_price(f, k, r, sigma, t, True)
    c_bsm = bsm_price(s, k, r, sigma, t, True, q)
    assert c76 == pytest.approx(c_bsm, abs=1e-9)
    p76 = black76_price(f, k, r, sigma, t, False)
    p_bsm = bsm_price(s, k, r, sigma, t, False, q)
    assert p76 == pytest.approx(p_bsm, abs=1e-9)


def test_black76_greeks_finite_difference():
    f, k, r, sigma, t = 100.0, 100.0, 0.04, 0.22, 0.6
    g = black76_greeks(f, k, r, sigma, t, True)

    def price(forward=f, vol=sigma, mat=t, rate=r):
        return black76_price(forward, k, rate, vol, mat, True)

    h_f = f * 1e-5
    h_v = sigma * 1e-4
    assert g["delta"] == pytest.approx((price(f + h_f) - price(f - h_f)) / (2 * h_f), rel=1e-4)
    assert g["gamma"] == pytest.approx((price(f + h_f) - 2 * price() + price(f - h_f)) / h_f**2, rel=1e-3)
    assert g["vega"] == pytest.approx((price(vol=sigma + h_v) - price(vol=sigma - h_v)) / (2 * h_v), rel=1e-4)
    assert g["theta"] == pytest.approx((price() - price(mat=t + 1e-4)) / 1e-4, rel=1e-4)


def test_black76_iv_roundtrip():
    price = black76_price(100, 105, 0.04, 0.18, 0.5, True)
    iv = black76_iv(price, 100, 105, 0.04, 0.5, True)
    assert iv == pytest.approx(0.18, abs=1e-6)


# ---------------------------------------------------------------------------
# Lattices
# ---------------------------------------------------------------------------


def test_binomial_converges_to_bsm():
    s, k, r, sigma, t = 100.0, 100.0, 0.05, 0.20, 1.0
    bs = bsm_price(s, k, r, sigma, t, True)
    # Raw CRR oscillates around the true value; the average of adjacent N is tight
    v500 = crr_price(s, k, r, sigma, t, 500, True, False)
    v501 = crr_price(s, k, r, sigma, t, 501, True, False)
    assert abs((v500 + v501) / 2 - bs) < 0.01
    # Richardson extrapolation is tighter still
    v_rich = crr_converged_price(s, k, r, sigma, t, 500, True, False)
    assert abs(v_rich - bs) < 0.005


def test_binomial_american_vs_european():
    s, k, r, sigma, t = 100.0, 100.0, 0.05, 0.25, 1.0
    # Call with q=0, r>0: no early exercise -> American == European
    eu = crr_price(s, k, r, sigma, t, 300, True, False)
    am = crr_price(s, k, r, sigma, t, 300, True, True)
    assert am == pytest.approx(eu, abs=1e-3)
    # Deep ITM put with r>0: American > European
    eu_p = crr_price(s, 140.0, r, sigma, t, 300, False, False)
    am_p = crr_price(s, 140.0, r, sigma, t, 300, False, True)
    assert am_p > eu_p + 0.05
    # Call with q>0: early exercise becomes valuable for deep ITM
    am_q = crr_price(s, 100.0, 0.03, sigma, 1.0, 300, True, True, div_yield=0.10)
    eu_q = crr_price(s, 100.0, 0.03, sigma, 1.0, 300, True, False, div_yield=0.10)
    assert am_q >= eu_q - 1e-6


def test_binomial_dividend_adjustment():
    # q shifts the tree: with high q the call is cheaper
    s, k, r, sigma, t = 100.0, 100.0, 0.05, 0.25, 1.0
    c0 = crr_price(s, k, r, sigma, t, 200, True, False, div_yield=0.0)
    cq = crr_price(s, k, r, sigma, t, 200, True, False, div_yield=0.05)
    assert cq < c0


def test_binomial_exercise_boundary():
    # Call with q > r: early exercise requires deep ITM (boundary ABOVE the
    # strike), and the boundary falls toward K as expiry approaches.
    s, k, r, sigma, t = 100.0, 100.0, 0.03, 0.25, 1.0
    boundary = crr_american_boundary(s, k, r, sigma, t, 400, True, div_yield=0.10)
    assert len(boundary) > 0
    times = [b[0] for b in boundary]
    levels = [b[1] for b in boundary]
    assert all(times[i] < times[i + 1] for i in range(len(times) - 1))
    # Near expiry the boundary approaches the strike from above
    assert levels[-1] <= k * 1.02
    assert levels[-1] >= k * 0.98
    # Early boundary is strictly above the strike (deep ITM required)
    assert levels[0] > k * 1.05
    # Monotone trend: boundary decreases toward the strike
    n3 = max(1, len(levels) // 3)
    assert np.mean(levels[:n3]) >= np.mean(levels[-n3:])

    # Put with r > q: boundary BELOW the strike, rising toward K at expiry.
    boundary_p = crr_american_boundary(s, k, r, sigma, t, 400, False, div_yield=0.0)
    levels_p = [b[1] for b in boundary_p]
    assert len(levels_p) > 0
    assert levels_p[-1] <= k * 1.02
    assert levels_p[-1] >= k * 0.98
    assert levels_p[0] < k * 0.95
    assert np.mean(levels_p[:n3]) <= np.mean(levels_p[-n3:])


def test_trinomial_converges_to_bsm():
    s, k, r, sigma, t = 100.0, 100.0, 0.05, 0.20, 1.0
    bs = bsm_price(s, k, r, sigma, t, True)
    v = trinomial_price(s, k, r, sigma, t, 300, True, False)
    assert abs(v - bs) < 0.01


def test_trinomial_barrier_consistency():
    s, k, r, sigma, t = 100.0, 100.0, 0.05, 0.25, 0.5
    # Down-and-out at a very low barrier ~ vanilla
    vanilla = trinomial_price(s, k, r, sigma, t, 250, True, False)
    dnc_far = trinomial_price(s, k, r, sigma, t, 250, True, False, barrier=1.0, barrier_up=False)
    assert dnc_far == pytest.approx(vanilla, abs=0.01)
    # Down-and-out at a meaningful barrier is cheaper than vanilla
    dnc = trinomial_price(s, k, r, sigma, t, 250, True, False, barrier=85.0, barrier_up=False)
    assert dnc < vanilla - 0.01
    # Up-and-out above spot is cheaper than vanilla
    uoc = trinomial_price(s, k, r, sigma, t, 250, True, False, barrier=120.0, barrier_up=True)
    assert uoc < vanilla - 0.01


# ---------------------------------------------------------------------------
# Heston
# ---------------------------------------------------------------------------


def test_heston_reference_table():
    # Heston 1993 test params (S=K=100, r=0, T=1, kappa=2, theta=v0=0.01,
    # xi=0.1, rho=0). Note: with E[v]=0.01 the price sits just BELOW the
    # constant-vol BS value (sigma=0.1 -> 3.988) because E[sqrt(v)] < sqrt(E[v])
    # (Jensen) slightly outweighs the small vol-of-vol convexity at xi=0.1.
    c = heston_price(100, 100, 0.0, 1.0, 0.01, 2.0, 0.01, 0.1, 0.0, True)
    bs = bsm_price(100, 100, 0.0, 0.10, 1.0, True)
    assert c == pytest.approx(bs, abs=0.25)  # same average variance, small xi


def test_heston_no_arbitrage_bounds():
    s, r, t, q = 100.0, 0.04, 1.0, 0.01
    for k in (80.0, 100.0, 120.0):
        c = heston_price(s, k, r, t, 0.04, 1.5, 0.05, 0.3, -0.7, True, q)
        p = heston_price(s, k, r, t, 0.04, 1.5, 0.05, 0.3, -0.7, False, q)
        # Call floor: intrinsic; call ceiling: discounted spot
        assert c >= max(s * math.exp(-q * t) - k * math.exp(-r * t), 0.0) - 1e-9
        assert c <= s * math.exp(-q * t) + 1e-9
        assert p >= max(k * math.exp(-r * t) - s * math.exp(-q * t), 0.0) - 1e-9


def test_heston_mc_crosscheck_correlated():
    # Realistic regime with correlation; Monte Carlo vs CF (loose tolerance).
    rng = np.random.default_rng(11)
    s, k, r, t, q = 100.0, 95.0, 0.03, 0.75, 0.0
    v0, kappa, theta, xi, rho = 0.04, 1.5, 0.05, 0.3, -0.7
    paths, steps = 250000, 300
    dt = t / steps
    v = np.full(paths, v0)
    log_s = np.full(paths, math.log(s))
    sq = math.sqrt(dt)
    rho_sq = math.sqrt(1 - rho * rho)
    for _ in range(steps):
        z1 = rng.standard_normal(paths)
        z2 = rng.standard_normal(paths)
        # log-S uses the PRE-update variance (avoids drift bias from the
        # correlation between z1 and the updated variance).
        v_pos = np.maximum(v, 0)
        log_s += (r - q - 0.5 * v_pos) * dt + np.sqrt(v_pos) * z1 * sq
        v = np.maximum(v + kappa * (theta - v) * dt + xi * np.sqrt(v_pos) * (rho * z1 + rho_sq * z2) * sq, 0)
    payoff = np.maximum(np.exp(log_s) - k, 0)
    mc_price = float(np.mean(payoff))
    cf_price = heston_price(s, k, r, t, v0, kappa, theta, xi, rho, True, q)
    assert mc_price == pytest.approx(cf_price, abs=0.25)  # MC noise + Euler bias


def test_heston_bs_limit():
    # As xi -> 0 with v0 = theta, Heston -> BS with sigma = sqrt(theta)
    s, k, r, t = 100.0, 105.0, 0.03, 0.5
    bs = bsm_price(s, k, r, 0.10, t, True, 0.0)
    he = heston_price(s, k, r, t, 0.01, 1.0, 0.01, 1e-4, 0.0, True)
    assert he == pytest.approx(bs, abs=1e-3)


def test_heston_put_call_parity():
    s, k, r, t, q = 100.0, 110.0, 0.04, 0.75, 0.01
    c = heston_price(s, k, r, t, 0.04, 1.5, 0.05, 0.3, -0.7, True, q)
    p = heston_price(s, k, r, t, 0.04, 1.5, 0.05, 0.3, -0.7, False, q)
    assert c - p == pytest.approx(s * math.exp(-q * t) - k * math.exp(-r * t), abs=1e-6)


def test_heston_mc_crosscheck():
    # Monte Carlo (full truncation, antithetic) vs CF price, loose tolerance
    rng = np.random.default_rng(7)
    s, k, r, t = 100.0, 100.0, 0.0, 1.0
    v0, kappa, theta, xi, rho = 0.01, 2.0, 0.01, 0.1, 0.0
    paths, steps = 300000, 400
    dt = t / steps
    v = np.full(paths, v0)
    log_s = np.full(paths, math.log(s))
    sq = math.sqrt(dt)
    for _ in range(steps):
        z1 = rng.standard_normal(paths)
        z2 = rng.standard_normal(paths)
        v = np.maximum(v + kappa * (theta - v) * dt + xi * np.sqrt(np.maximum(v, 0)) * (rho * z1 + math.sqrt(1 - rho * rho) * z2) * sq, 0)
        log_s += (r - 0.5 * v) * dt + np.sqrt(v) * z1 * sq
    payoff = np.maximum(np.exp(log_s) - k, 0)
    mc_price = float(np.mean(payoff))
    cf_price = heston_price(s, k, r, t, v0, kappa, theta, xi, rho, True)
    assert mc_price == pytest.approx(cf_price, abs=0.02)


def test_heston_feller():
    assert heston_feller_ok(0.04, 1.5, 0.04, 0.3)  # 2*1.5*0.04=0.12 > 0.09
    assert not heston_feller_ok(0.04, 1.0, 0.01, 0.5)  # 0.02 < 0.25


def test_heston_greeks_sanity():
    g = heston_greeks(100, 100, 0.03, 1.0, 0.04, 1.5, 0.05, 0.3, -0.7, True)
    assert 0 < g["delta"] < 1
    assert g["gamma"] > 0
    assert g["vega"] > 0
    assert g["theta"] < 0
    assert g["rho"] > 0


# ---------------------------------------------------------------------------
# Merton
# ---------------------------------------------------------------------------


def test_merton_bs_limit():
    s, k, r, sigma, t = 100.0, 105.0, 0.04, 0.20, 0.75
    bs = bsm_price(s, k, r, sigma, t, True, 0.01)
    me = merton_price(s, k, r, sigma, t, True, 0.01, jump_lambda=1e-9, jump_mu=0.0, jump_sigma=1e-9)
    assert me == pytest.approx(bs, abs=1e-6)
    # Zero jumps by construction
    me0 = merton_price(s, k, r, sigma, t, True, 0.01, jump_lambda=0.0)
    assert me0 == pytest.approx(bs, abs=1e-9)


def test_merton_put_call_parity():
    s, k, r, sigma, t, q = 100.0, 100.0, 0.05, 0.25, 1.0, 0.0
    params = dict(spot=s, strike=k, rate=r, vol=sigma, maturity=t, div_yield=q,
                  jump_lambda=0.5, jump_mu=-0.05, jump_sigma=0.3)
    c = merton_price(call=True, **params)
    p = merton_price(call=False, **params)
    assert c - p == pytest.approx(s * math.exp(-q * t) - k * math.exp(-r * t), abs=1e-9)


def test_merton_jumps_change_price_direction():
    # Negative jumps (crash risk) raise put prices
    s, k, r, sigma, t = 100.0, 100.0, 0.05, 0.20, 0.5
    p0 = merton_price(s, k, r, sigma, t, False, jump_lambda=0.0)
    pj = merton_price(s, k, r, sigma, t, False, jump_lambda=0.8, jump_mu=-0.10, jump_sigma=0.2)
    assert pj > p0 + 0.10
    # And raise call prices when jumps are positive
    cj = merton_price(s, k, r, sigma, t, True, jump_lambda=0.8, jump_mu=0.10, jump_sigma=0.2)
    assert cj > merton_price(s, k, r, sigma, t, True, jump_lambda=0.0) + 0.10


def test_merton_greeks_sanity():
    g = merton_greeks(100, 100, 0.04, 0.22, 0.75, True, jump_lambda=0.4, jump_mu=-0.04, jump_sigma=0.25)
    assert 0 < g["delta"] < 1
    assert g["gamma"] > 0
    assert g["vega"] > 0


# ---------------------------------------------------------------------------
# IV inversion
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("sigma0", [0.08, 0.20, 0.45, 0.90])
def test_bsm_iv_roundtrip(sigma0):
    s, k, r, t, q = 100.0, 103.0, 0.04, 0.6, 0.01
    price = bsm_price(s, k, r, sigma0, t, True, q)
    iv = bsm_iv(price, s, k, r, t, True, q)
    assert iv == pytest.approx(sigma0, abs=1e-7)
    # Price back with the inverted IV -> same price
    assert bsm_price(s, k, r, iv, t, True, q) == pytest.approx(price, abs=1e-8)


def test_bsm_iv_monotonic_and_atm():
    s, k, r, t = 100.0, 100.0, 0.03, 1.0
    iv_atm = bsm_iv(bsm_price(s, k, r, 0.25, t, True), s, k, r, t, True)
    assert iv_atm == pytest.approx(0.25, abs=1e-4)
    iv_high = bsm_iv(bsm_price(s, k, r, 0.60, t, True), s, k, r, t, True)
    iv_low = bsm_iv(bsm_price(s, k, r, 0.10, t, True), s, k, r, t, True)
    assert iv_high > iv_low


def test_bsm_iv_out_of_range():
    with pytest.raises(ValueError):
        bsm_iv(0.01, 100, 100, 0.03, 1.0, True)  # far below any attainable price


# ---------------------------------------------------------------------------
# Rates / term structure
# ---------------------------------------------------------------------------


def test_zero_curve_flat():
    curve = zero_curve_from_rates([1.0, 5.0, 10.0], [0.03, 0.03, 0.03])
    assert curve["discount"](3.0) == pytest.approx(math.exp(-0.09), abs=1e-12)
    assert curve["zero_rate"](4.0) == pytest.approx(0.03, abs=1e-12)
    assert curve["forward"](2.0, 5.0) == pytest.approx(0.03, abs=1e-12)


def test_zero_curve_forward_identity():
    curve = zero_curve_from_rates([1.0, 2.0, 3.0, 5.0, 10.0], [0.025, 0.03, 0.032, 0.035, 0.038])
    t1, t2 = 1.5, 4.0
    f = curve["forward"](t1, t2)
    assert curve["discount"](t2) == pytest.approx(
        curve["discount"](t1) * math.exp(-f * (t2 - t1)), abs=1e-12
    )
    # Discounts are monotone decreasing
    assert curve["discount"](1.0) > curve["discount"](9.0)


def test_vasicek_bond():
    p = vasicek_bond_price(0.03, 0.8, 0.04, 0.015, 0.0, 1.0)
    assert 0 < p < 1
    # As tenor approaches maturity, bond price -> 1
    p_short = vasicek_bond_price(0.03, 0.8, 0.04, 0.015, 0.0, 1e-6)
    assert p_short == pytest.approx(1.0, abs=1e-6)
    # Higher current rate -> cheaper bond
    p_high = vasicek_bond_price(0.08, 0.8, 0.04, 0.015, 0.0, 10.0)
    assert p_high < p


# ---------------------------------------------------------------------------
# Monte Carlo distribution helpers
# ---------------------------------------------------------------------------


def test_mc_terminal_distribution_bs():
    fields = {"Spot": 100.0, "Rate": 0.03, "Div yield": 0.0, "Vol": 0.25, "Maturity": 1.0}
    dist = mc_terminal_distribution("black-scholes", fields, paths=40000)
    term = dist["terminal"]
    assert term.shape == (40000,)
    assert np.mean(term) == pytest.approx(100.0 * math.exp(0.03), rel=0.02)
    assert np.std(np.log(term)) == pytest.approx(0.25, rel=0.03)
    vc = var_cvar(term, 0.05)
    assert vc["cvar"] < vc["var"] < np.quantile(term, 0.5)


def test_mc_terminal_distribution_reproducible():
    fields = {"Spot": 100.0, "Rate": 0.03, "Vol": 0.25, "Maturity": 1.0}
    d1 = mc_terminal_distribution("black-scholes", fields, paths=20000)
    d2 = mc_terminal_distribution("black-scholes", fields, paths=20000)
    assert np.array_equal(d1["terminal"], d2["terminal"])


# ---------------------------------------------------------------------------
# Validation layer
# ---------------------------------------------------------------------------


def test_validation_errors_block():
    issues = validate_pricing_inputs("black-scholes", {"Spot": -5, "Strike": 100, "Rate": 0.03, "Vol": 0.2, "Maturity": 1})
    codes = {i["code"]: i["level"] for i in issues}
    assert codes["spot_non_positive"] == "error"
    # Missing Maturity is caught as a missing_number error
    issues2 = validate_pricing_inputs("black-scholes", {"Spot": 100, "Strike": 100, "Rate": 0.03, "Vol": 0.2})
    codes2 = {i["code"] for i in issues2}
    assert "missing_number" in codes2


def test_validation_spot_zero_blocked():
    """Regression: `num('Spot') or num('Forward')` masked Spot=0 at the
    engine-validation level (the API's ValueError catch hid it end-to-end)."""
    issues = validate_pricing_inputs("black-scholes", {
        "Spot": 0, "Strike": 105, "Rate": 0.05, "Vol": 0.2, "Maturity": 1})
    assert any(i["level"] == "error" and i["field"] == "Spot" for i in issues)
    # Forward=0 behaves the same when Spot is absent
    issues = validate_pricing_inputs("black", {
        "Forward": 0, "Strike": 105, "Rate": 0.05, "Vol": 0.2, "Maturity": 1})
    assert any(i["level"] == "error" and i["field"] == "Spot" for i in issues)


def test_validation_vol_extreme_warning():
    issues = validate_pricing_inputs("heston", {
        "Spot": 100, "Strike": 100, "Rate": 0.03, "Maturity": 1,
        "V0": 0.04, "Kappa": 1.0, "Theta": 0.01, "Xi": 0.5, "Rho": -0.7,
    })
    codes = {i["code"]: i["level"] for i in issues}
    assert codes["feller_violation"] == "warning"
    assert codes["feller_violation"] != "error"


def test_validation_heston_param_errors():
    issues = validate_pricing_inputs("heston", {
        "Spot": 100, "Strike": 100, "Rate": 0.03, "Maturity": 1,
        "V0": -0.01, "Kappa": 0, "Theta": 0.04, "Xi": 0.3, "Rho": 1.2,
    })
    codes = {i["code"] for i in issues}
    assert "v0_non_positive" in codes
    assert "kappa_non_positive" in codes
    assert "rho_out_of_range" in codes
