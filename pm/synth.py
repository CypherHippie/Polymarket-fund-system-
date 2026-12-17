"""Synthetic world for tests/e2e: GBM 'oracle' spot, noisy exchange proxies, 5-minute Up/Down markets
whose maker prices off a LAGGED spot (lag_s=0 -> efficient market, nothing to exploit).
Streaming (heap-merged) so multi-week worlds do not need to fit in memory."""
from __future__ import annotations
import heapq
import numpy as np
from .model import prob_up
from .types import FeeSchedule, Market

START_PX = {"btc": 100000.0, "eth": 4000.0}


class World:
    def __init__(self, seed=1, hours=3.0, t0=None, lag_s=6, spot_dt=2, noise_bps=0.4, sigma_s=0.0002,
                 assets=("btc", "eth"), fee_rate=0.07, W=60, book_dt=2):
        assert book_dt >= 2
        self.t0 = 1_800_000_000 - 1_800_000_000 % 300 if t0 is None else t0
        self.hours, self.lag, self.spot_dt, self.noise, self.sig = hours, lag_s, spot_dt, noise_bps, sigma_s
        self.assets, self.fee_rate, self.W, self.book_dt, self.seed = assets, fee_rate, W, book_dt, seed
        self.pre = 900
        self.base = self.t0 - self.pre
        self.n = int(hours * 3600) + self.pre + 600
        self.nwin = int(hours * 12)
        self.S, self.Sd, self.cs, self.mk, self.outcomes = {}, {}, {}, {}, {}
        for ai, a in enumerate(assets):
            r = np.random.default_rng(seed * 100 + ai)
            S = START_PX[a] * np.exp(np.cumsum(r.normal(0, sigma_s, self.n)))
            Sd = np.concatenate([np.full(lag_s, S[0]), S[:self.n - lag_s]]) if lag_s > 0 else S
            self.S[a], self.Sd[a], self.cs[a] = S, Sd, np.concatenate([[0.0], np.cumsum(Sd)])
            wins = []
            for w in range(self.nwin):
                start = self.t0 + 300 * w
                si, ei = start - self.base, start + 300 - self.base
                K = float(S[si - W:si].mean())
                slug = f"{a}-updown-5m-{start}"
                m = Market(slug, a, start, start + 300, f"0xcond{slug}", {"Up": f"{slug}-U", "Down": f"{slug}-D"},
                           FeeSchedule(fee_rate), 0.01, 5.0, 150)
                out = "Up" if float(S[ei - W:ei].mean()) >= K else "Down"
                self.outcomes[slug] = out
                wins.append((m, K, out))
            self.mk[a] = wins

    # -- per-asset sorted sub-streams -------------------------------------------------------------
    def _spot(self, a, ai):
        r = np.random.default_rng(self.seed * 1000 + ai)
        S = self.S[a]
        for i in range(0, self.n, self.spot_dt):
            t = self.base + i
            yield (t, 0), {"k": "spot", "t": t, "src": "cb", "asset": a, "px": float(S[i] * (1 + r.normal(0, self.noise / 1e4)))}

    def _markets(self, a):
        for m, _, _ in self.mk[a]:
            t = m.start - 120
            yield (t, 1), m.to_event(t)

    def _resolved(self, a):
        for m, _, out in self.mk[a]:
            t = m.end + 5
            yield (t, 3), {"k": "resolved", "t": t, "slug": m.slug, "outcome": out}

    def _books(self, a, ai):
        r = np.random.default_rng(self.seed * 2000 + ai)
        W, Sd, cs, sig = self.W, self.Sd[a], self.cs[a], self.sig
        S = self.S[a]
        first = self.t0 - 60
        last = self.t0 + 300 * self.nwin
        t = first
        while t < last:
            pcs = []
            wc = int((t - self.t0) // 300)
            for w in (wc, wc + 1):
                if not (0 <= w < self.nwin):
                    continue
                m, K, _ = self.mk[a][w]
                if not (m.start - 60 <= t < m.end):
                    continue
                i, tau = int(t) - self.base, m.end - t
                if tau >= W:
                    A = 0.0
                else:
                    a_i = int(m.end) - self.base - W
                    A = float(cs[i + 1] - cs[a_i]) if i + 1 > a_i else 0.0
                p = prob_up(float(Sd[i]), K, tau, float(S[i] * sig), A, W, 0.0)
                mid = min(max(p, 0.03), 0.97)
                bu, au = max(round(mid - 0.01, 2), 0.01), min(round(mid + 0.01, 2), 0.99)
                bd, ad = round(1 - au, 2), round(1 - bu, 2)
                for tok, b, ask in ((m.tokens["Up"], bu, au), (m.tokens["Down"], bd, ad)):
                    yield (t, 2), {"k": "book", "t": t, "token": tok, "bids": [[b, 300], [round(b - 0.01, 2), 500]],
                                   "asks": [[ask, 300], [round(ask + 0.01, 2), 500]]}
                    pcs.append(((t + 1, 2), {"k": "pc", "t": t + 1, "token": tok,
                                             "changes": [["SELL", ask, 300 + int(r.integers(0, 50))]]}))
            yield from pcs
            t += self.book_dt

    def events(self):
        subs = []
        for ai, a in enumerate(self.assets):
            subs += [self._spot(a, ai), self._markets(a), self._books(a, ai), self._resolved(a)]
        for _, ev in heapq.merge(*subs, key=lambda x: x[0]):
            yield ev


def generate(**kw):
    w = World(**kw)
    return list(w.events()), w.outcomes
