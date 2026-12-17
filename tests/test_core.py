import math, random
import numpy as np
from hypothesis import given, strategies as st
from pm.model import prob_up, twap, step_integral, Vol, ncdf
from pm.fees import fee_per_share, fee_total
from pm.book import Book
from pm.types import FeeSchedule


def test_fee_formula_and_symmetry():
    s = FeeSchedule(rate=0.07)
    assert abs(fee_per_share(0.5, s) - 0.07 * 0.25) < 1e-12
    assert abs(fee_per_share(0.3, s) - fee_per_share(0.7, s)) < 1e-12
    assert fee_per_share(0.0, s) == 0 and fee_per_share(1.0, s) == 0
    assert fee_per_share(0.5, FeeSchedule(rate=0.07, enabled=False)) == 0
    assert abs(fee_total(100, 0.5, s) - 1.75) < 1e-9


@given(st.floats(0.01, 0.99), st.floats(0.0, 0.2))
def test_fee_bounds(p, r):
    f = fee_per_share(p, FeeSchedule(rate=r))
    assert 0 <= f <= r * 0.25 + 1e-12


def test_book_walk_and_changes():
    b = Book()
    b.snapshot([(0.48, 10)], [(0.50, 5), (0.51, 10), (0.55, 100)], 1.0)
    assert b.best_ask == 0.50 and b.best_bid == 0.48 and abs(b.mid - 0.49) < 1e-12
    f, c = b.walk_buy(0.51, 12)
    assert f == 12 and abs(c - (5 * 0.50 + 7 * 0.51)) < 1e-9
    f, c = b.walk_buy(0.50, 12)
    assert f == 5
    b.change("SELL", 0.50, 0, 2.0)
    assert b.best_ask == 0.51
    assert b.depth_le(0.51) == 10


def test_step_integral_and_twap():
    ts, ps = [0.0, 10.0, 20.0], [100.0, 110.0, 90.0]
    assert step_integral(ts, ps, 0, 30) == 100 * 10 + 110 * 10 + 90 * 10
    assert twap(ts, ps, 5, 15) == (100 * 5 + 110 * 5) / 10
    assert twap(ts, ps, -5, 15) is None            # no data before the window start


def test_prob_monotone_and_limits():
    kw = dict(sigma=0.5, A=0.0)
    assert prob_up(100, 100, 120, **kw) == 0.5 or abs(prob_up(100, 100, 120, **kw) - 0.5) < 1e-9
    assert prob_up(101, 100, 120, **kw) > prob_up(100.5, 100, 120, **kw) > 0.5
    # inside the window with the integral already above K and little time left -> near 1
    W = 60.0
    assert prob_up(100, 100, 1.0, sigma=0.5, A=W * 100 - 59 * 100 + 59 * 101, W=W) > 0.99


def _mc(S0, K, tau, sigma, W, n=40000, steps_per_s=1, seed=1, t_obs=None):
    """Monte Carlo of arithmetic BM; TWAP over last W seconds via the step integral at 1s grid
    (trapezoid on a fine grid for accuracy). Returns P(TWAP >= K) conditional on path up to t_obs."""
    rng = np.random.default_rng(seed)
    dt = 1.0 / steps_per_s
    n_steps = int(round(tau * steps_per_s))
    inc = rng.normal(0, sigma * math.sqrt(dt), size=(n, n_steps))
    path = S0 + np.cumsum(inc, axis=1)
    path = np.concatenate([np.full((n, 1), S0), path], axis=1)
    t = np.arange(n_steps + 1) * dt
    mask = t >= tau - W - 1e-9
    seg = path[:, mask]
    tw = (seg[:, :-1] + seg[:, 1:]).sum(axis=1) * 0.5 * dt / W
    return float((tw >= K).mean())


def test_model_matches_monte_carlo_before_window():
    S, K, tau, sigma, W = 100.0, 100.4, 150.0, 0.12, 60.0
    mc = _mc(S, K, tau, sigma, W, steps_per_s=2)
    th = prob_up(S, K, tau, sigma, 0.0, W)
    assert abs(mc - th) < 0.01, (mc, th)


def test_model_matches_monte_carlo_inside_window():
    # at t = T-30: observed integral A over first 30 s of the window, then simulate the remaining 30 s
    W, r, sigma = 60.0, 30.0, 0.15
    S, K = 100.2, 100.0
    A = 30 * 100.1                        # observed average 100.1 over the first 30 s
    mc = _mc_inside(S, K, r, sigma, W, A)
    th = prob_up(S, K, r, sigma, A, W)
    assert abs(mc - th) < 0.01, (mc, th)


def _mc_inside(S, K, r, sigma, W, A, n=60000, seed=3):
    rng = np.random.default_rng(seed)
    steps = int(r * 4)
    dt = r / steps
    path = S + np.cumsum(rng.normal(0, sigma * math.sqrt(dt), size=(n, steps)), axis=1)
    path = np.concatenate([np.full((n, 1), S), path], axis=1)
    integ = ((path[:, :-1] + path[:, 1:]) * 0.5 * dt).sum(axis=1)
    return float(((A + integ) / W >= K).mean())


def test_basis_widens_toward_half():
    a = prob_up(101, 100, 120, 0.1, 0.0, 60.0, basis_bps=0.0)
    b = prob_up(101, 100, 120, 0.1, 0.0, 60.0, basis_bps=20.0)
    assert 0.5 < b < a


def test_vol_ewma_recovers_sigma():
    rng = random.Random(5)
    v, p, t = Vol(halflife_s=600, warmup=30), 100.0, 0.0
    sig = 0.0004          # per sqrt(s), log
    for _ in range(5000):
        t += 1.0
        p *= math.exp(rng.gauss(0, sig))
        v.update(t, p)
    assert v.ready and abs(math.sqrt(v.var) - sig) / sig < 0.15
