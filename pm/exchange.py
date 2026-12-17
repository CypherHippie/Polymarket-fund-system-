"""Exchange interface and the paper/test implementations.

poll() is called by the engine BEFORE it applies each event, so a pending order executes against the
book exactly as it stood at its execution time (decision time + our latency + venue taker delay).
That is what makes replay causal."""
from __future__ import annotations
from .types import Ack, Fill, OrderReq
from .fees import fee_total


class Exchange:
    async def place(self, req: OrderReq, now: float) -> Ack: raise NotImplementedError
    async def poll(self, now: float, books: dict) -> tuple[list, list]:
        """-> (new fills, client_ids whose order is now terminal)"""
        return [], []
    async def cancel_all(self): return None
    async def balance(self) -> float: raise NotImplementedError
    async def positions(self) -> dict: raise NotImplementedError
    def register(self, market): return None
    async def redeem(self, market, outcome, won_shares: float):
        """Live venues pay out only on redemption. Returns USD received (None = not supported)."""
        return None

    def on_resolved(self, market, outcome, now) -> float:
        """Sim venues pay out immediately. Returns payout in USD (0 if payout is a separate redeem)."""
        return 0.0


class SimExchange(Exchange):
    def __init__(self, cash: float, latency_ms: float = 150.0):
        self.cash = float(cash)
        self.latency = latency_ms / 1000.0
        self.pos: dict[str, float] = {}
        self.pending: list = []
        self.markets: dict = {}
        self._n = 0

    def register(self, m):
        for tok in m.tokens.values():
            self.markets[tok] = m

    async def place(self, req, now):
        m = self.markets.get(req.token)
        if m is None:
            return Ack(req.client_id, "", False, "unknown_token")
        self._n += 1
        oid = f"sim-{self._n}"
        self.pending.append((now + self.latency + m.delay_ms / 1000.0, oid, req))
        return Ack(req.client_id, oid, True)

    async def poll(self, now, books):
        fills, done, keep = [], [], []
        for item in sorted(self.pending, key=lambda x: x[0]):
            et, oid, req = item
            if et > now:
                keep.append(item)
                continue
            done.append(req.client_id)
            b = books.get(req.token)
            if b is None:
                continue
            sh, cost = b.walk_buy(req.price, req.shares)
            if sh <= 1e-9:
                continue
            m = self.markets[req.token]
            avg = cost / sh
            fee = fee_total(sh, avg, m.fee)
            if cost + fee > self.cash + 1e-9:
                continue
            self.cash -= cost + fee
            self.pos[req.token] = self.pos.get(req.token, 0.0) + sh
            fills.append(Fill(oid, req.client_id, req.market, req.token, "BUY", avg, sh, fee, et))
        self.pending = keep
        return fills, done

    async def balance(self):
        return self.cash

    async def positions(self):
        return {k: v for k, v in self.pos.items() if v > 1e-9}

    def on_resolved(self, m, outcome, now):
        pay = 0.0
        for label, tok in m.tokens.items():
            sh = self.pos.pop(tok, 0.0)
            if label == outcome:
                pay += sh
        self.cash += pay
        return pay


class FakeExchange(SimExchange):
    """SimExchange plus fault injection, used to drive the LIVE code path in tests (no network)."""

    def __init__(self, cash, latency_ms=150.0):
        super().__init__(cash, latency_ms)
        self.reject_next = None
        self.balance_drift = 0.0
        self.placed = []

    async def place(self, req, now):
        self.placed.append(req)
        if self.reject_next:
            r, self.reject_next = self.reject_next, None
            return Ack(req.client_id, "", False, r)
        return await super().place(req, now)

    async def balance(self):
        return self.cash + self.balance_drift

    def on_resolved(self, m, outcome, now):
        return 0.0                      # like the real venue: payout needs an explicit redeem

    async def redeem(self, m, outcome, won_shares):
        pay = 0.0
        for label, tok in m.tokens.items():
            sh = self.pos.pop(tok, 0.0)
            if label == outcome:
                pay += sh
        self.cash += pay
        return pay
