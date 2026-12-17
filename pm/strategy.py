"""Spot-lag strategy: buy the side whose model probability exceeds ask + fee + margin by min_edge."""
from __future__ import annotations
import math
from dataclasses import dataclass
from .fees import fee_per_share
from .model import prob_up


@dataclass
class Intent:
    market: str
    token: str
    label: str
    shares: float
    limit: float
    ask: float
    p_model: float
    edge: float
    fee_ps: float
    mid: float | None
    stake: float          # cost incl. fee at the limit (worst case)


def _floor_tick(x, tick):
    return math.floor(x / tick + 1e-9) * tick


def decide(m, tau, S, K, sigma, A, books, mcfg, scfg, bankroll, max_stake=float('inf')):
    """Returns (Intent|None, info). info always has p_up, mid_up (when computable) and 'reason'."""
    p_up = prob_up(S, K, tau, sigma, A, mcfg["twap_window_s"], mcfg["basis_bps"])
    up_b, dn_b = books["Up"], books["Down"]
    info = {"p_up": p_up, "mid_up": up_b.mid, "reason": None}
    margin, min_edge, slip = scfg["margin"], scfg["min_edge"], scfg["slip_ticks"]
    best = None
    for label, p in (("Up", p_up), ("Down", 1.0 - p_up)):
        b = books[label]
        ask = b.best_ask
        if ask is None or not (scfg["min_entry_px"] <= ask <= scfg["max_entry_px"]):
            continue
        edge = lambda px: p - px - fee_per_share(px, m.fee) - margin
        if edge(ask) < min_edge:
            continue
        limit = round(_floor_tick(min(ask + slip * m.tick, 0.99), m.tick), 6)
        while limit > ask + 1e-9 and edge(limit) < min_edge:
            limit = round(limit - m.tick, 6)
        c = limit + fee_per_share(limit, m.fee)
        if c >= 1.0 or p <= c:
            continue
        f = (p - c) / (1.0 - c)
        want = min(bankroll * scfg["kelly_frac"] * f / c, max_stake / c)
        shares = math.floor(min(want, b.depth_le(limit)) * 100) / 100.0
        if shares < m.min_size:
            continue
        it = Intent(m.slug, m.tokens[label], label, shares, limit, ask, p, edge(ask),
                    fee_per_share(limit, m.fee), b.mid, shares * c)
        if best is None or it.edge > best.edge:
            best = it
    if best is None:
        info["reason"] = "no_edge"
    return best, info
