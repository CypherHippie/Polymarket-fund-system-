"""P(Up) for a market whose strike K and settlement are 60s TWAPs of the underlying.

Settlement TWAP = (1/W) * integral_{T-W}^{T} S_u du.  S is modelled as driftless arithmetic
Brownian motion with abs. vol sigma (price units / sqrt(s)) over the horizon.
  t <= T-W:  TWAP ~ N(S_t, sigma^2 (tau - 2W/3)),         tau = T - t
  t in window: TWAP = (A + r*S_t)/W + noise, sd = sigma r^1.5 / (sqrt(3) W),  r = T - t, A = observed integral
A basis term (bps of price, quadrature) covers our-proxy-vs-Chainlink error in both K and the settlement.
"""
from __future__ import annotations
import math
from bisect import bisect_right


def ncdf(x: float) -> float:
    return 0.5 * math.erfc(-x / math.sqrt(2.0))


def prob_up(S, K, tau, sigma, A, W=60.0, basis_bps=0.0):
    """S spot now, K strike, tau seconds to close, sigma abs vol per sqrt(s),
    A observed integral over [T-W, now] (0 before the window), W window length."""
    basis = S * basis_bps / 1e4
    if tau >= W:
        var = sigma * sigma * max(tau - 2.0 * W / 3.0, 1e-9)
        sd = math.sqrt(var + basis * basis)
        return ncdf((S - K) / sd) if sd > 0 else (1.0 if S >= K else 0.0)
    r = max(tau, 0.0)
    mean = (A + r * S) / W
    sd_n = sigma * r ** 1.5 / (math.sqrt(3.0) * W)
    sd = math.sqrt(sd_n * sd_n + basis * basis)
    if sd <= 1e-12:
        return 1.0 if mean >= K else 0.0
    return ncdf((mean - K) / sd)


def step_integral(hist_t, hist_p, a, b):
    """Integral of the hold-last-value step function over [a,b]; None if no sample at/before a (+1s tol)."""
    if not hist_t or hist_t[0] > a + 1.0:
        return None
    i = max(bisect_right(hist_t, a) - 1, 0)
    total, t0, p = 0.0, a, hist_p[i]
    for j in range(i + 1, len(hist_t)):
        if hist_t[j] >= b:
            break
        total += p * (hist_t[j] - t0)
        t0, p = hist_t[j], hist_p[j]
    total += p * (b - t0)
    return total


def twap(hist_t, hist_p, a, b):
    I = step_integral(hist_t, hist_p, a, b)
    return None if I is None else I / (b - a)


class Vol:
    """Time-decayed EWMA of variance-per-second of log returns (abs sigma = S * sqrt(var))."""

    def __init__(self, halflife_s=300.0, warmup=60, min_dt=0.25):
        self.hl, self.warm, self.min_dt = halflife_s, warmup, min_dt
        self.var, self.n, self.last_t, self.last_p = None, 0, None, None

    def update(self, t, p):
        if self.last_t is None:
            self.last_t, self.last_p = t, p
            return
        dt = t - self.last_t
        if dt < self.min_dt:
            return
        r = math.log(p / self.last_p)
        x = r * r / dt
        w = 1.0 - 0.5 ** (dt / self.hl)
        self.var = x if self.var is None else (1 - w) * self.var + w * x
        self.n += 1
        self.last_t, self.last_p = t, p

    @property
    def ready(self):
        return self.var is not None and self.n >= self.warm

    def sigma_abs(self, S, mult=1.0):
        return S * math.sqrt(self.var) * mult
