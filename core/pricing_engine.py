"""Pure-math option and fixed-income pricing engine (BSM, Black '76, CRR/Trinomial trees, Heston, Merton, Vasicek)."""

from __future__ import annotations

import math
from functools import lru_cache

import numpy as np

from core.math_helpers import normal_cdf, normal_pdf

# ---------------------------------------------------------------------------
# Small numeric helpers
# ---------------------------------------------------------------------------


def _clip_positive(x: float, name: str) -> float:
    """Guard against degenerate non-positive values (log(0), sqrt(0), division)."""
    if not math.isfinite(x) or x <= 0:
        raise ValueError(f"{name} must be a positive finite number.")
    return float(x)


def _clip_rate(x: float, name: str) -> float:
    if not math.isfinite(x):
        raise ValueError(f"{name} must be finite.")
    return float(x)


def _degenerate_price(spot: float, strike: float, rate: float, div_yield: float,
                      maturity: float, call: bool, american: bool = False) -> float:
    """Limit value as sigma -> 0 or T -> 0.

    As sigma -> 0 the underlying is deterministic: S_T = S e^{(r-q)T} and the
    option value is the (discounted) forward payoff; as T -> 0 the discount
    factors -> 1 and this collapses to the undiscounted intrinsic. For
    American options early exercise at t=0 is also admissible.
    """
    fwd = spot * math.exp((rate - div_yield) * maturity)
    hold = max(0.0, (fwd - strike) * math.exp(-rate * maturity)) if call else \
           max(0.0, (strike - fwd) * math.exp(-rate * maturity))
    if not american:
        return hold
    exercise = max(0.0, spot - strike) if call else max(0.0, strike - spot)
    return max(hold, exercise)


# ---------------------------------------------------------------------------
# Black-Scholes-Merton (with continuous dividend yield q)
# ---------------------------------------------------------------------------


def bsm_price(
    spot: float,
    strike: float,
    rate: float,
    vol: float,
    maturity: float,
    call: bool,
    div_yield: float = 0.0,
) -> float:
    """Closed-form BSM price. All inputs validated. q may be negative (carry)."""
    s = _clip_positive(spot, "Spot")
    k = _clip_positive(strike, "Strike")
    t = _clip_positive(maturity, "Maturity")
    sigma = _clip_positive(vol, "Vol")
    r = _clip_rate(rate, "Rate")
    q = _clip_rate(div_yield, "Div yield")

    if sigma <= 1e-12 or t <= 1e-12:
        return _degenerate_price(s, k, r, q, t, call)

    d1 = (math.log(s / k) + (r - q + 0.5 * sigma * sigma) * t) / (sigma * math.sqrt(t))
    d2 = d1 - sigma * math.sqrt(t)
    disc_s = math.exp(-q * t)
    disc_k = math.exp(-r * t)
    if call:
        return s * disc_s * normal_cdf(d1) - k * disc_k * normal_cdf(d2)
    return k * disc_k * normal_cdf(-d2) - s * disc_s * normal_cdf(-d1)


def bsm_intrinsic(spot: float, strike: float, call: bool) -> float:
    return max(0.0, spot - strike) if call else max(0.0, strike - spot)


def bsm_greeks(
    spot: float,
    strike: float,
    rate: float,
    vol: float,
    maturity: float,
    call: bool,
    div_yield: float = 0.0,
) -> dict:
    """Full analytic Greeks for BSM. Returns {delta, gamma, vega, theta, rho,
    vanna, volga, charm, color, speed, zomma} with engine conventions (see
    module docstring)."""
    s = _clip_positive(spot, "Spot")
    k = _clip_positive(strike, "Strike")
    t = _clip_positive(maturity, "Maturity")
    sigma = _clip_positive(vol, "Vol")
    r = _clip_rate(rate, "Rate")
    q = _clip_rate(div_yield, "Div yield")

    zero = {
        "delta": 0.0, "gamma": 0.0, "vega": 0.0, "theta": 0.0, "rho": 0.0,
        "vanna": 0.0, "volga": 0.0, "charm": 0.0, "color": 0.0, "speed": 0.0,
        "zomma": 0.0,
    }
    if sigma <= 1e-12 or t <= 1e-12:
        return zero

    sqrt_t = math.sqrt(t)
    d1 = (math.log(s / k) + (r - q + 0.5 * sigma * sigma) * t) / (sigma * sqrt_t)
    d2 = d1 - sigma * sqrt_t
    phi1 = normal_pdf(d1)
    disc_s = math.exp(-q * t)
    disc_k = math.exp(-r * t)
    n1 = normal_cdf(d1)
    n2 = normal_cdf(d2)

    # First order
    if call:
        delta = disc_s * n1
        theta = (-s * disc_s * phi1 * sigma / (2 * sqrt_t)
                 - r * k * disc_k * n2 + q * s * disc_s * n1)
        rho = k * t * disc_k * n2
    else:
        delta = disc_s * (n1 - 1.0)
        theta = (-s * disc_s * phi1 * sigma / (2 * sqrt_t)
                 + r * k * disc_k * normal_cdf(-d2) - q * s * disc_s * normal_cdf(-d1))
        rho = -k * t * disc_k * normal_cdf(-d2)

    gamma = disc_s * phi1 / (s * sigma * sqrt_t)
    vega = s * disc_s * phi1 * sqrt_t  # per 1.0 vol

    # Second / third order (per 1.0 vol units; charm/color per calendar year)
    vanna = -disc_s * phi1 * d2 / sigma
    volga = vega * d1 * d2 / sigma
    # d(d1)/dT = -d2/(2T) + (r-q)/(sigma sqrt(T))  (verified against the
    # direct derivative; the naive (sigma sqrt(T) - d2)/(2T) form is wrong)
    dt_d1_dt = -d2 / (2 * t) + (r - q) / (sigma * sqrt_t)
    charm = -(disc_s * (-q * n1 + phi1 * dt_d1_dt)) if call else -(disc_s * (-q * (n1 - 1.0) + phi1 * dt_d1_dt))
    color = gamma * (q + d1 * dt_d1_dt + 1.0 / (2 * t))
    speed = -gamma / s * (1.0 + d1 / (sigma * sqrt_t))
    zomma = gamma * (d1 * d2 - 1.0) / sigma

    return {
        "delta": delta, "gamma": gamma, "vega": vega,
        "theta": theta, "rho": rho, "vanna": vanna, "volga": volga,
        "charm": charm, "color": color, "speed": speed, "zomma": zomma,
    }


def bsm_iv(
    price: float,
    spot: float,
    strike: float,
    rate: float,
    maturity: float,
    call: bool,
    div_yield: float = 0.0,
    lo: float = 1e-4,
    hi: float = 5.0,
) -> float:
    """Invert implied volatility via Brent's method (scipy)."""
    from scipy.optimize import brentq

    def f(sigma: float) -> float:
        return bsm_price(spot, strike, rate, sigma, maturity, call, div_yield) - price

    try:
        f_lo, f_hi = f(lo), f(hi)
    except ValueError:
        raise ValueError("Implied volatility inversion failed: invalid inputs.")
    if f_lo * f_hi > 0:
        # Price outside the attainable range for [lo, hi].
        raise ValueError("Implied volatility inversion failed: price out of range.")
    return float(brentq(f, lo, hi, xtol=1e-10, rtol=1e-9, maxiter=200))


# ---------------------------------------------------------------------------
# Black '76 (forwards / futures)
# ---------------------------------------------------------------------------


def black76_price(
    forward: float,
    strike: float,
    rate: float,
    vol: float,
    maturity: float,
    call: bool,
) -> float:
    """Black-76: c = e^{-rT}[F N(d1) - K N(d2)]. The forward leg is DISCOUNTED
    (this corrects the legacy api/quant.py implementation which omitted it)."""
    f = _clip_positive(forward, "Forward")
    k = _clip_positive(strike, "Strike")
    t = _clip_positive(maturity, "Maturity")
    sigma = _clip_positive(vol, "Vol")
    r = _clip_rate(rate, "Rate")

    if sigma <= 1e-12 or t <= 1e-12:
        intrinsic = max(0.0, f - k) if call else max(0.0, k - f)
        return math.exp(-r * t) * intrinsic

    d1 = (math.log(f / k) + 0.5 * sigma * sigma * t) / (sigma * math.sqrt(t))
    d2 = d1 - sigma * math.sqrt(t)
    disc = math.exp(-r * t)
    if call:
        return disc * (f * normal_cdf(d1) - k * normal_cdf(d2))
    return disc * (k * normal_cdf(-d2) - f * normal_cdf(-d1))


def black76_greeks(
    forward: float,
    strike: float,
    rate: float,
    vol: float,
    maturity: float,
    call: bool,
) -> dict:
    """Analytic Black-76 Greeks (same conventions as BSM)."""
    f = _clip_positive(forward, "Forward")
    k = _clip_positive(strike, "Strike")
    t = _clip_positive(maturity, "Maturity")
    sigma = _clip_positive(vol, "Vol")
    r = _clip_rate(rate, "Rate")

    zero = {
        "delta": 0.0, "gamma": 0.0, "vega": 0.0, "theta": 0.0, "rho": 0.0,
        "vanna": 0.0, "volga": 0.0, "charm": 0.0, "color": 0.0, "speed": 0.0,
        "zomma": 0.0,
    }
    if sigma <= 1e-12 or t <= 1e-12:
        return zero

    sqrt_t = math.sqrt(t)
    d1 = (math.log(f / k) + 0.5 * sigma * sigma * t) / (sigma * sqrt_t)
    d2 = d1 - sigma * sqrt_t
    phi1 = normal_pdf(d1)
    disc = math.exp(-r * t)
    n1 = normal_cdf(d1)
    n2 = normal_cdf(d2)

    if call:
        delta = disc * n1
        rho = -t * disc * (f * n1 - k * n2)
        # theta = -dC/dT = +r*C - e^{-rT}*F*phi*sigma/(2*sqrt(T))
        theta = -disc * f * phi1 * sigma / (2 * sqrt_t) + r * disc * (f * n1 - k * n2)
    else:
        delta = -disc * normal_cdf(-d1)
        rho = -t * disc * (k * normal_cdf(-d2) - f * normal_cdf(-d1))
        theta = -disc * f * phi1 * sigma / (2 * sqrt_t) + r * disc * (k * normal_cdf(-d2) - f * normal_cdf(-d1))

    gamma = disc * phi1 / (f * sigma * sqrt_t)
    vega = f * disc * phi1 * sqrt_t
    vanna = -disc * phi1 * d2 / sigma
    volga = vega * d1 * d2 / sigma
    # d(d1)/dT for Black-76 = -d2/(2T) (the forward is fixed; no rate term)
    dt_d1_dt = -d2 / (2 * t)
    charm = -disc * phi1 * dt_d1_dt
    color = gamma * (d1 * dt_d1_dt + 1.0 / (2 * t))
    speed = -gamma / f * (1.0 + d1 / (sigma * sqrt_t))
    zomma = gamma * (d1 * d2 - 1.0) / sigma

    return {
        "delta": delta, "gamma": gamma, "vega": vega,
        "theta": theta, "rho": rho, "vanna": vanna, "volga": volga,
        "charm": charm, "color": color, "speed": speed, "zomma": zomma,
    }


def black76_iv(
    price: float,
    forward: float,
    strike: float,
    rate: float,
    maturity: float,
    call: bool,
    lo: float = 1e-4,
    hi: float = 5.0,
) -> float:
    from scipy.optimize import brentq

    def f(sigma: float) -> float:
        return black76_price(forward, strike, rate, sigma, maturity, call) - price

    if f(lo) * f(hi) > 0:
        raise ValueError("Implied volatility inversion failed: price out of range.")
    return float(brentq(f, lo, hi, xtol=1e-10, rtol=1e-9, maxiter=200))


# ---------------------------------------------------------------------------
# Lattice models (CRR binomial, trinomial) with q, barriers, exercise boundary
# ---------------------------------------------------------------------------


def _tree_params(spot, strike, rate, vol, maturity, div_yield, steps, branches):
    """Shared validation + step size for lattice models."""
    s = _clip_positive(spot, "Spot")
    k = _clip_positive(strike, "Strike")
    t = _clip_positive(maturity, "Maturity")
    sigma = _clip_positive(vol, "Vol")
    r = _clip_rate(rate, "Rate")
    q = _clip_rate(div_yield, "Div yield")
    n = int(steps)
    if n < 1:
        raise ValueError("Steps must be at least 1.")
    return s, k, r, sigma, t, q, n


def crr_price(
    spot: float,
    strike: float,
    rate: float,
    vol: float,
    maturity: float,
    steps: int,
    call: bool,
    american: bool = True,
    div_yield: float = 0.0,
) -> float:
    """Cox-Ross-Rubinstein binomial tree with continuous dividend yield q."""
    s, k, r, sigma, t, q, n = _tree_params(spot, strike, rate, vol, maturity, div_yield, steps, 2)
    dt = t / n
    if sigma <= 1e-12 or t <= 1e-12:
        return _degenerate_price(s, k, r, q, t, call, american=american)

    u = math.exp(sigma * math.sqrt(dt))
    d = 1.0 / u
    disc = math.exp(-r * dt)
    p = (math.exp((r - q) * dt) - d) / (u - d)
    # Probabilities must lie in [0, 1] for a valid risk-neutral measure.
    if p < 0.0 or p > 1.0:
        raise ValueError("Tree parameters produce an invalid risk-neutral probability; reduce dt or volatility.")
    p = min(max(p, 0.0), 1.0)

    values = np.empty(n + 1)
    for i in range(n + 1):
        spot_i = s * (u ** (n - i)) * (d ** i)
        values[i] = bsm_intrinsic(spot_i, k, call)
    for step in range(n - 1, -1, -1):
        hold = disc * (p * values[:-1] + (1.0 - p) * values[1:])
        if american:
            for i in range(step + 1):
                spot_i = s * (u ** (step - i)) * (d ** i)
                hold[i] = max(hold[i], bsm_intrinsic(spot_i, k, call))
        values = hold
    return float(values[0])


def crr_american_boundary(
    spot: float,
    strike: float,
    rate: float,
    vol: float,
    maturity: float,
    steps: int,
    call: bool,
    div_yield: float = 0.0,
) -> list:
    """Exercise boundary S*(t): the smallest node price at each time step where
    early exercise beats holding. Returns list of (t_i, S*_i); entries where
    exercise never dominates are omitted. Only meaningful for American options."""
    s, k, r, sigma, t, q, n = _tree_params(spot, strike, rate, vol, maturity, div_yield, steps, 2)
    if sigma <= 1e-12 or t <= 1e-12:
        return []
    dt = t / n
    u = math.exp(sigma * math.sqrt(dt))
    d = 1.0 / u
    disc = math.exp(-r * dt)
    p = (math.exp((r - q) * dt) - d) / (u - d)
    p = min(max(p, 0.0), 1.0)

    values = np.empty(n + 1)
    for i in range(n + 1):
        spot_i = s * (u ** (n - i)) * (d ** i)
        values[i] = bsm_intrinsic(spot_i, k, call)

    boundary: list = []
    for step in range(n - 1, -1, -1):
        hold = disc * (p * values[:-1] + (1.0 - p) * values[1:])
        s_star = None
        for i in range(step + 1):
            spot_i = s * (u ** (step - i)) * (d ** i)
            exercise = bsm_intrinsic(spot_i, k, call)
            if exercise > hold[i]:
                hold[i] = exercise
                if call:
                    s_star = spot_i  # calls: exercise region is high spots ->
                                     # boundary is the LOWEST exercising node
                elif s_star is None:
                    s_star = spot_i  # puts: exercise region is low spots ->
                                     # boundary is the HIGHEST exercising node
        if s_star is not None:
            boundary.append((float(step * dt), float(s_star)))
        values = hold
    boundary.reverse()
    return boundary


def crr_converged_price(
    spot: float,
    strike: float,
    rate: float,
    vol: float,
    maturity: float,
    steps: int,
    call: bool,
    american: bool,
    div_yield: float = 0.0,
) -> float:
    """CRR with Richardson extrapolation to damp the O(1/N) oscillation."""
    n = int(steps)
    n = max(2, min(n, 2000))
    half = n // 2
    v_n = crr_price(spot, strike, rate, vol, maturity, n, call, american, div_yield)
    v_half = crr_price(spot, strike, rate, vol, maturity, half, call, american, div_yield)
    return float(2.0 * v_n - v_half)


def trinomial_price(
    spot: float,
    strike: float,
    rate: float,
    vol: float,
    maturity: float,
    steps: int,
    call: bool,
    american: bool = True,
    div_yield: float = 0.0,
    barrier: float | None = None,
    barrier_up: bool = False,
) -> float:
    """Kamrad-Ritchken-style trinomial tree with q, discrete barrier support.

    barrier is the discrete barrier level checked at every node; barrier_up=True
    means knock-out above the barrier (up-and-out), False means below (down-and-out).
    """
    s, k, r, sigma, t, q, n = _tree_params(spot, strike, rate, vol, maturity, div_yield, steps, 3)
    dt = t / n
    if sigma <= 1e-12 or t <= 1e-12:
        return _degenerate_price(s, k, r, q, t, call, american=american)

    u = math.exp(sigma * math.sqrt(2.0 * dt))
    1.0 / u
    disc = math.exp(-r * dt)
    a = math.exp((r - q) * dt / 2.0)
    b = math.exp(sigma * math.sqrt(dt / 2.0))
    pu = ((a - 1.0 / b) / (b - 1.0 / b)) ** 2
    pd = ((b - a) / (b - 1.0 / b)) ** 2
    pm = 1.0 - pu - pd
    if pm < 0.0 or pu < 0.0 or pd < 0.0:
        raise ValueError("Trinomial probabilities out of range; reduce dt or volatility.")
    total = pu + pm + pd
    pu, pm, pd = pu / total, pm / total, pd / total

    def knocked(spot_i: float) -> bool:
        if barrier is None:
            return False
        return spot_i >= barrier if barrier_up else spot_i <= barrier

    width = 2 * n + 1
    values = np.empty(width)
    for idx, j in enumerate(range(-n, n + 1)):
        spot_i = s * (u ** j)
        values[idx] = 0.0 if knocked(spot_i) else bsm_intrinsic(spot_i, k, call)

    for step in range(n - 1, -1, -1):
        nxt = np.empty(2 * step + 1)
        for idx, j in enumerate(range(-step, step + 1)):
            spot_i = s * (u ** j)
            # Knock-out barrier: probability mass that hits the barrier dies
            # at EVERY time layer (European and American alike).
            if knocked(spot_i):
                nxt[idx] = 0.0
                continue
            hold = disc * (pd * values[idx] + pm * values[idx + 1] + pu * values[idx + 2])
            if american:
                hold = max(hold, bsm_intrinsic(spot_i, k, call))
            nxt[idx] = hold
        values = nxt
    return float(values[0])


# ---------------------------------------------------------------------------
# Heston stochastic volatility (characteristic function + adaptive quadrature)
# ---------------------------------------------------------------------------

# Albrecher et al. (2007) "Little Trap" Heston log-return characteristic function.
def _heston_cf(u: complex, kappa: float, theta: float, xi: float, rho: float,
               rate: float, div_yield: float, maturity: float, v0: float) -> complex:
    i = 1j
    d = np.sqrt((kappa - i * rho * xi * u) ** 2 + xi * xi * (u * u + i * u))
    g = (kappa - i * rho * xi * u - d) / (kappa - i * rho * xi * u + d)
    exp_dt = np.exp(-d * maturity)
    d_coef = (kappa - i * rho * xi * u - d) / (xi * xi) * (1.0 - exp_dt) / (1.0 - g * exp_dt)
    c_coef = (kappa * theta / (xi * xi)) * (
        (kappa - i * rho * xi * u - d) * maturity
        - 2.0 * np.log((1.0 - g * exp_dt) / (1.0 - g))
    )
    return np.exp(c_coef + d_coef * v0 + i * u * (rate - div_yield) * maturity)


@lru_cache(maxsize=256)
def heston_price(
    spot: float,
    strike: float,
    rate: float,
    maturity: float,
    v0: float,
    kappa: float,
    theta: float,
    xi: float,
    rho: float,
    call: bool = True,
    div_yield: float = 0.0,
) -> float:
    """Heston price via P1/P2 decomposition and adaptive Gauss quadrature.

    P_j = 1/2 + (1/pi) * Integral_0^inf Re[ e^{-iu ln(K/S)} phi_j(u) / (iu) ] du
    with phi_2 = Little-Trap CF and phi_1 = CF(u - i) (complex shift).
    """
    s = _clip_positive(spot, "Spot")
    k = _clip_positive(strike, "Strike")
    t = _clip_positive(maturity, "Maturity")
    r = _clip_rate(rate, "Rate")
    q = _clip_rate(div_yield, "Div yield")
    if xi < 0 or rho <= -1 or rho >= 1 or v0 <= 0 or theta <= 0 or kappa <= 0:
        raise ValueError("Invalid Heston parameters (v0, kappa, theta must be > 0; xi >= 0; -1 < rho < 1).")

    from scipy.integrate import quad

    log_k_over_s = math.log(k / s)
    eps = 1e-8
    u_max = 400.0

    def integrand_p2(u: float) -> float:
        cf = _heston_cf(u, kappa, theta, xi, rho, r, q, t, v0)
        return float(np.real(np.exp(-1j * u * log_k_over_s) * cf / (1j * u)))

    # P1 lives under the S-forward measure: the complex-shifted CF must be
    # normalized by phi(-i) = E[S_T/S0] = e^{(r-q)T} (equals 1 only when r == q).
    phi_neg_i = complex(_heston_cf(-1j, kappa, theta, xi, rho, r, q, t, v0))

    def integrand_p1(u: float) -> float:
        cf = _heston_cf(u - 1j, kappa, theta, xi, rho, r, q, t, v0)
        return float(np.real(np.exp(-1j * u * log_k_over_s) * cf / (1j * u * phi_neg_i)))

    try:
        p2 = 0.5 + (1.0 / math.pi) * quad(integrand_p2, eps, u_max, limit=250, epsabs=1e-9, epsrel=1e-8)[0]
        p1 = 0.5 + (1.0 / math.pi) * quad(integrand_p1, eps, u_max, limit=250, epsabs=1e-9, epsrel=1e-8)[0]
    except Exception:
        raise ValueError("Heston integration failed; parameters may be extreme.")
    # Probability clamping (numerical safety).
    p1 = min(max(p1, 0.0), 1.0)
    p2 = min(max(p2, 0.0), 1.0)

    if call:
        return s * math.exp(-q * t) * p1 - k * math.exp(-r * t) * p2
    # Put via put-call parity on the model price.
    return s * math.exp(-q * t) * p1 - k * math.exp(-r * t) * p2 - s * math.exp(-q * t) + k * math.exp(-r * t)


def heston_feller_ok(v0: float, kappa: float, theta: float, xi: float) -> bool:
    """Feller condition 2*kappa*theta > xi^2 keeps variance strictly positive."""
    return 2.0 * kappa * theta > xi * xi


def _bump_greeks(
    price_fn,
    spot: float,
    strike: float,
    rate: float,
    vol: float,
    maturity: float,
    call: bool,
    div_yield: float,
    bump_s: float = 0.005,
    bump_vol: float = 0.005,
    bump_rate: float = 0.0005,
    bump_t: float = 0.001,
    gamma_bump: float | None = None,
) -> dict:
    """Central-difference Greeks for models without closed forms (lattice,
    Heston, Merton). Second-order accurate.

    gamma_bump: for lattice models the O(1/N) spot oscillation pollutes the
    second difference at tiny bumps (gamma can be 5-11x too large). Pass a
    larger relative bump (e.g. 0.04 = 4% of spot, ~1-2 node spacings) so the
    difference averages over the oscillation; the smooth gamma is recovered.
    """
    h_s = max(spot * bump_s, 1e-6)
    h_g = max(spot * (gamma_bump or bump_s), 1e-6)
    h_v = max(vol * bump_vol, 1e-6)
    h_r = max(abs(rate) * bump_rate, 1e-6)
    h_t = max(maturity * bump_t, 1e-6)

    v = price_fn(spot, strike, rate, vol, maturity, call, div_yield)
    v_up = price_fn(spot + h_s, strike, rate, vol, maturity, call, div_yield)
    v_dn = price_fn(max(1e-6, spot - h_s), strike, rate, vol, maturity, call, div_yield)
    v_gup = price_fn(spot + h_g, strike, rate, vol, maturity, call, div_yield)
    v_gdn = price_fn(max(1e-6, spot - h_g), strike, rate, vol, maturity, call, div_yield)
    v_vu = price_fn(spot, strike, rate, vol + h_v, maturity, call, div_yield)
    v_vd = price_fn(spot, strike, rate, max(1e-6, vol - h_v), maturity, call, div_yield)
    v_ru = price_fn(spot, strike, rate + h_r, vol, maturity, call, div_yield)
    v_rd = price_fn(spot, strike, rate - h_r, vol, maturity, call, div_yield)
    v_tm = price_fn(spot, strike, rate, vol, max(1e-6, maturity - h_t), call, div_yield)
    v_tp = price_fn(spot, strike, rate, vol, maturity + h_t, call, div_yield)

    delta = (v_up - v_dn) / (2 * h_s)
    gamma = (v_gup - 2 * v + v_gdn) / (h_g * h_g)
    vega = (v_vu - v_vd) / (2 * h_v)
    rho = (v_ru - v_rd) / (2 * h_r)
    theta = (v_tm - v_tp) / (2 * h_t)  # -dV/dT, central difference, per year
    return {
        "delta": delta, "gamma": gamma, "vega": vega,
        "theta": theta, "rho": rho,
        "vanna": None, "volga": None, "charm": None, "color": None,
        "speed": None, "zomma": None,
    }


# ---------------------------------------------------------------------------
# Merton jump-diffusion (closed form)
# ---------------------------------------------------------------------------


def merton_price(
    spot: float,
    strike: float,
    rate: float,
    vol: float,
    maturity: float,
    call: bool,
    div_yield: float = 0.0,
    jump_lambda: float = 0.0,
    jump_mu: float = 0.0,
    jump_sigma: float = 0.0,
) -> float:
    """Merton (1976): Poisson-weighted Black-Scholes sum.

    V = sum_n e^{-lambda' T} (lambda' T)^n / n! * BS(S, K, r_n, sigma_n, T)
    with lambda' = lambda(1+k), r_n = r - lambda k + n ln(1+k)/T,
    sigma_n^2 = sigma^2 + n sigma_J^2 / T, k = e^{mu_J} - 1.
    """
    s = _clip_positive(spot, "Spot")
    k = _clip_positive(strike, "Strike")
    t = _clip_positive(maturity, "Maturity")
    sigma = _clip_positive(vol, "Vol")
    r = _clip_rate(rate, "Rate")
    q = _clip_rate(div_yield, "Div yield")
    lam = _clip_rate(jump_lambda, "Jump lambda")
    if lam < 0 or jump_sigma < 0:
        raise ValueError("Jump lambda and Jump sigma must be >= 0.")
    if jump_sigma <= 1e-12 and abs(jump_mu) <= 1e-12 and lam <= 1e-12:
        return bsm_price(s, k, r, sigma, t, call, q)

    k_j = math.exp(jump_mu) - 1.0
    lam_p = lam * (1.0 + k_j)
    if t <= 1e-12:
        return bsm_intrinsic(s, k, call)

    total = 0.0
    poisson = math.exp(-lam_p * t)
    n = 0
    while True:
        if n > 0:
            poisson *= (lam_p * t) / n
        if poisson < 1e-12 and n > 0:
            break  # remaining Poisson mass is negligible (also exits fast when lam'=0)
        if n > 200:
            break
        r_n = r - lam * k_j + (n * math.log1p(k_j) / t if abs(k_j) > 1e-14 else 0.0)
        sigma_n2 = sigma * sigma + n * jump_sigma * jump_sigma / t
        sigma_n = math.sqrt(sigma_n2)
        total += poisson * bsm_price(s, k, r_n, sigma_n, t, call, q)
        n += 1
    return float(total)


def merton_greeks(
    spot: float,
    strike: float,
    rate: float,
    vol: float,
    maturity: float,
    call: bool,
    div_yield: float = 0.0,
    jump_lambda: float = 0.0,
    jump_mu: float = 0.0,
    jump_sigma: float = 0.0,
) -> dict:
    return _bump_greeks(
        lambda s, k, r, v, t, c, q: merton_price(s, k, r, v, t, c, q, jump_lambda, jump_mu, jump_sigma),
        spot, strike, rate, vol, maturity, call, div_yield,
    )


def heston_greeks(
    spot: float,
    strike: float,
    rate: float,
    maturity: float,
    v0: float,
    kappa: float,
    theta: float,
    xi: float,
    rho: float,
    call: bool,
    div_yield: float = 0.0,
) -> dict:
    vol_ref = math.sqrt(max(v0, theta))
    return _bump_greeks(
        lambda s, k, r, v, t, c, q: heston_price(s, k, r, t, max(v * v, 1e-10), kappa, theta, xi, rho, c, q),
        spot, strike, rate, vol_ref, maturity, call, div_yield,
    )


# ---------------------------------------------------------------------------
# Rates / term structure
# ---------------------------------------------------------------------------


def zero_curve_from_rates(tenors: list, rates: list):
    """Build a continuous zero curve from (tenor, zero-rate) pairs.
    Discount factors are interpolated log-linearly between knots (equivalent to
    linear interpolation in (t, r*t))."""
    if len(tenors) != len(rates) or len(tenors) < 2:
        raise ValueError("Rates curve needs equal-length tenor/rate arrays with at least 2 points.")
    tenors = [float(t) for t in tenors]
    rates = [float(r) for r in rates]
    if any(t < 0 for t in tenors) or any(r < -0.5 or r > 1.0 for r in rates):
        raise ValueError("Invalid curve inputs: tenors >= 0, rates in (-50%%, 100%%).")
    order = sorted(range(len(tenors)), key=lambda i: tenors[i])
    ts = [tenors[i] for i in order]
    log_d = [-rates[i] * tenors[i] for i in order]
    if ts[0] > 0:
        ts = [0.0] + ts
        log_d = [0.0] + log_d

    def discount(t: float) -> float:
        t = max(0.0, float(t))
        if t <= ts[0]:
            return math.exp(log_d[0])
        if t >= ts[-1]:
            return math.exp(log_d[-1])
        for i in range(len(ts) - 1):
            if ts[i] <= t <= ts[i + 1]:
                w = (t - ts[i]) / (ts[i + 1] - ts[i])
                return math.exp(log_d[i] * (1 - w) + log_d[i + 1] * w)
        return math.exp(log_d[-1])

    def zero_rate(t: float) -> float:
        t = max(1e-12, float(t))
        return -math.log(discount(t)) / t

    def forward(t1: float, t2: float) -> float:
        t1, t2 = max(0.0, float(t1)), float(t2)
        if t2 <= t1:
            raise ValueError("forward() requires t2 > t1.")
        return (math.log(discount(t1)) - math.log(discount(t2))) / (t2 - t1)

    return {"discount": discount, "zero_rate": zero_rate, "forward": forward, "tenors": ts}


def vasicek_bond_price(rate_now: float, kappa: float, theta: float, xi: float,
                       maturity: float, tenor: float) -> float:
    """Vasicek zero-coupon bond P(t, T) = A(t,T) e^{-B(t,T) r_t}."""
    if maturity < 0 or tenor <= maturity:
        raise ValueError("Vasicek bond requires tenor > maturity.")
    tau = tenor - maturity
    b = (1.0 - math.exp(-kappa * tau)) / kappa
    a = math.exp(
        (theta - xi * xi / (2 * kappa * kappa)) * (b - tau)
        - xi * xi * b * b / (4 * kappa)
    )
    return a * math.exp(-b * rate_now)


# ---------------------------------------------------------------------------
# Monte Carlo terminal distributions (for the distribution chart + VaR/CVaR)
# ---------------------------------------------------------------------------


def _rng_from_fields(fields: dict, salt: str = ""):
    import hashlib
    key = str(sorted((k, v) for k, v in fields.items() if k != "seed")) + salt
    seed = int.from_bytes(hashlib.sha256(key.encode()).digest()[:8], "big")
    return np.random.default_rng(seed)


def mc_terminal_distribution(
    model: str,
    fields: dict,
    paths: int = 50000,
    time_steps: int = 200,
) -> dict:
    """Simulate terminal underlying prices under the selected model's dynamics.
    Returns {terminal: np.ndarray, mean} (VaR/CVaR via var_cvar())."""
    rng = _rng_from_fields(fields, model)
    paths = max(2000, min(paths, 200000))
    raw_spot = fields.get("Spot")
    raw_forward = fields.get("Forward")
    s0 = float(raw_spot if raw_spot is not None else (raw_forward if raw_forward is not None else 100))
    t = max(float(fields.get("Maturity", 1.0)), 1e-6)
    r = float(fields.get("Rate", 0.03))
    q = float(fields.get("Div yield", 0.0))

    if model == "heston":
        v0 = max(float(fields.get("V0", 0.04)), 1e-6)
        kappa = max(float(fields.get("Kappa", 1.5)), 1e-6)
        theta = max(float(fields.get("Theta", 0.04)), 1e-6)
        xi = max(float(fields.get("Xi", 0.3)), 0.0)
        rho = min(max(float(fields.get("Rho", -0.7)), -0.999), 0.999)
        dt = t / time_steps
        v = np.full(paths, v0)
        log_s = np.full(paths, math.log(s0))
        sqrt_dt = math.sqrt(dt)
        for _ in range(time_steps):
            z1 = rng.standard_normal(paths)
            z2 = rng.standard_normal(paths)
            w_s = z1
            w_v = rho * z1 + math.sqrt(1 - rho * rho) * z2
            v_pos = np.maximum(v, 0)
            # Order matters: log-S must use the PRE-update variance, otherwise
            # the same z1 correlates with the updated v and biases the drift.
            log_s += (r - q - 0.5 * v_pos) * dt + np.sqrt(v_pos) * w_s * sqrt_dt
            v = np.maximum(v + kappa * (theta - v) * dt + xi * np.sqrt(v_pos) * w_v * sqrt_dt, 0)
        terminal = np.exp(log_s)
    elif model == "merton":
        sigma = max(float(fields.get("Vol", 0.22)), 1e-6)
        lam = max(float(fields.get("Jump lambda", 0.0)), 0.0)
        mu_j = float(fields.get("Jump mu", 0.0))
        sigma_j = max(float(fields.get("Jump sigma", 0.0)), 0.0)
        k_j = math.exp(mu_j) - 1.0
        z = rng.standard_normal(paths)
        terminal = s0 * np.exp((r - q - lam * k_j - 0.5 * sigma * sigma) * t + sigma * math.sqrt(t) * z)
        if lam > 0:
            n_jumps = rng.poisson(lam * t, size=paths)
            for i in range(paths):
                if n_jumps[i] > 0:
                    jumps = rng.normal(mu_j - 0.5 * sigma_j * sigma_j, sigma_j, size=n_jumps[i])
                    terminal[i] *= math.exp(np.sum(jumps))
    else:  # gaussian / black-scholes / black / lattice proxies
        sigma = max(float(fields.get("Vol", 0.25)), 1e-6)
        z = rng.standard_normal(paths)
        # Black-76's underlying IS the forward: it is a martingale under the
        # risk-neutral measure (driftless). Spot models carry the (r-q) drift.
        drift = 0.0 if model == "black" else (r - q)
        terminal = s0 * np.exp((drift - 0.5 * sigma * sigma) * t + sigma * math.sqrt(t) * z)

    mean = float(np.mean(terminal))
    return {"terminal": terminal, "mean": mean}


def var_cvar(terminal: np.ndarray, level: float = 0.05) -> dict:
    """VaR and CVaR of terminal price at confidence level (default 95%)."""
    q = float(np.quantile(terminal, level))
    tail = terminal[terminal <= q]
    cvar = float(np.mean(tail)) if tail.size else q
    return {"var": q, "cvar": cvar}


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------


def validate_pricing_inputs(model: str, fields: dict) -> list:
    """Return a list of issues: {field, code, message_key, level, meta}.
    level: 'error' (block pricing) or 'warning' (price anyway, surface notice)."""
    issues: list = []

    def err(field, code, msg_key):
        issues.append({"field": field, "code": code, "message_key": msg_key, "level": "error"})

    def warn(field, code, msg_key, meta=None):
        issues.append({"field": field, "code": code, "message_key": msg_key, "level": "warning", "meta": meta or {}})

    def num(key, default=None):
        raw = fields.get(key, default)
        try:
            val = float(raw)
        except (TypeError, ValueError):
            return None
        return val if math.isfinite(val) else None

    spot = num("Spot")
    if spot is None:
        spot = num("Forward")  # explicit None check — never `or`, which masks Spot=0
    if spot is not None and spot <= 0:
        err("Spot", "spot_non_positive", "errSpotNonPositive")
    strike = num("Strike")
    if strike is not None and strike <= 0:
        err("Strike", "strike_non_positive", "errStrikeNonPositive")
    vol = num("Vol")
    if model in ("black-scholes", "black", "binomial", "trinomial", "merton"):
        if vol is not None and vol <= 0:
            err("Vol", "vol_non_positive", "errVolNonPositive")
        elif vol is not None and vol > 5.0:
            warn("Vol", "vol_extreme", "warnVolExtreme")
    maturity = num("Maturity")
    if maturity is not None and maturity <= 0:
        err("Maturity", "maturity_non_positive", "errMaturityNonPositive")
    rate = num("Rate")
    if rate is not None and (rate < -0.05 or rate > 0.20):
        warn("Rate", "rate_out_of_range", "warnRateRange")

    if model in ("black-scholes", "black", "binomial", "trinomial", "heston", "merton"):
        q = num("Div yield", 0.0)
        if q is not None and (q < -0.10 or q > 0.50):
            warn("Div yield", "div_yield_out_of_range", "warnDivYieldRange")

    if model in ("binomial", "trinomial"):
        steps = num("Steps")
        if steps is not None:
            cap = 2000 if model == "binomial" else 1000
            if steps < 1:
                err("Steps", "steps_too_small", "errStepsSmall")
            elif steps > cap:
                err("Steps", "steps_too_large", "errStepsLarge")
            elif steps > 1000:
                warn("Steps", "steps_slow", "warnStepsSlow")

    if model == "heston":
        v0 = num("V0")
        kappa = num("Kappa")
        theta = num("Theta")
        xi = num("Xi")
        rho = num("Rho")
        if v0 is not None and v0 <= 0:
            err("V0", "v0_non_positive", "errV0NonPositive")
        if kappa is not None and kappa <= 0:
            err("Kappa", "kappa_non_positive", "errKappaNonPositive")
        if theta is not None and theta <= 0:
            err("Theta", "theta_non_positive", "errThetaNonPositive")
        if xi is not None and xi < 0:
            err("Xi", "xi_negative", "errXiNegative")
        if rho is not None and (rho <= -1 or rho >= 1):
            err("Rho", "rho_out_of_range", "errRhoRange")
        if None not in (v0, kappa, theta, xi) and not heston_feller_ok(v0, kappa, theta, xi):
            suggest = xi * xi / (2 * kappa) if kappa > 0 else None
            warn("Theta", "feller_violation", "warnFeller", {"suggested_theta": suggest})

    if model == "merton":
        lam = num("Jump lambda", 0.0)
        sj = num("Jump sigma", 0.0)
        if lam is not None and lam < 0:
            err("Jump lambda", "jump_lambda_negative", "errJumpLambdaNegative")
        if sj is not None and sj < 0:
            err("Jump sigma", "jump_sigma_negative", "errJumpSigmaNegative")

    if model == "rates":
        for key in ("Short rate", "Mean rev", "Long run", "Vol"):
            val = num(key)
            if val is None:
                err(key, "missing_number", "errMissingNumber")
        tenor = num("Tenor")
        if tenor is not None and tenor <= 0:
            err("Tenor", "tenor_non_positive", "errTenorNonPositive")

    # Missing required numerics (any non-numeric field referenced by the model)
    required = {
        "black-scholes": ["Spot", "Strike", "Rate", "Vol", "Maturity"],
        "black": ["Forward", "Strike", "Rate", "Vol", "Maturity"],
        "binomial": ["Spot", "Strike", "Rate", "Vol", "Maturity", "Steps"],
        "trinomial": ["Spot", "Strike", "Rate", "Vol", "Maturity", "Steps"],
        "heston": ["Spot", "Strike", "Rate", "Maturity", "V0", "Kappa", "Theta", "Xi", "Rho"],
        "merton": ["Spot", "Strike", "Rate", "Vol", "Maturity"],
        "rates": ["Short rate", "Mean rev", "Long run", "Vol", "Tenor", "Curve pts"],
    }
    for key in required.get(model, []):
        if num(key) is None:
            err(key, "missing_number", "errMissingNumber")

    return issues
