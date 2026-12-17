from __future__ import annotations


class Book:
    """Level-2 book for one outcome token. Prices are rounded to 4 dp for dict keys."""

    def __init__(self):
        self.bids: dict[float, float] = {}
        self.asks: dict[float, float] = {}
        self.t = None  # time of last update

    @staticmethod
    def _k(p):
        return round(float(p), 4)

    def snapshot(self, bids, asks, t):
        self.bids = {self._k(p): float(s) for p, s in bids if float(s) > 0}
        self.asks = {self._k(p): float(s) for p, s in asks if float(s) > 0}
        self.t = t

    def change(self, side, price, size, t):
        d = self.bids if side.upper() in ("BUY", "BID") else self.asks
        k = self._k(price)
        if float(size) <= 0:
            d.pop(k, None)
        else:
            d[k] = float(size)
        self.t = t

    @property
    def best_bid(self):
        return max(self.bids) if self.bids else None

    @property
    def best_ask(self):
        return min(self.asks) if self.asks else None

    @property
    def spread(self):
        if self.best_bid is None or self.best_ask is None:
            return None
        return self.best_ask - self.best_bid

    @property
    def mid(self):
        if self.best_bid is None or self.best_ask is None:
            return None
        return 0.5 * (self.best_bid + self.best_ask)

    def trim(self, span):
        """Drop levels farther than `span` from the touch on each side (bounded memory; replay-deterministic)."""
        bb, ba = self.best_bid, self.best_ask
        if bb is not None:
            for p in [p for p in self.bids if p < bb - span - 1e-9]:
                del self.bids[p]
        if ba is not None:
            for p in [p for p in self.asks if p > ba + span + 1e-9]:
                del self.asks[p]

    def depth_le(self, px):
        return sum(s for p, s in self.asks.items() if p <= px + 1e-9)

    def walk_buy(self, limit, shares):
        """Take liquidity from asks priced <= limit. Returns (filled_shares, cost)."""
        left, cost = shares, 0.0
        for p in sorted(self.asks):
            if p > limit + 1e-9 or left <= 1e-12:
                break
            q = min(left, self.asks[p])
            cost += q * p
            left -= q
        return shares - left, cost
