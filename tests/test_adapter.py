"""PolymarketExchange against a stub client whose call signatures are BOUND against the real SDK,
so a wrong kwarg name fails here. Still not a test against the live service."""
import asyncio, datetime as dt, inspect
from decimal import Decimal
from types import SimpleNamespace as NS
from polymarket import AsyncSecureClient
from pm.live import PolymarketExchange
from pm.types import Market, FeeSchedule, OrderReq


def bind(method, **kw):
    inspect.signature(method).bind(None, **kw)      # raises TypeError on a wrong/missing kwarg


class Stub:
    def __init__(self):
        self.calls, self.trades, self.bal = [], [], 100_000_000

    async def place_market_order(self, **kw):
        bind(AsyncSecureClient.place_market_order, **kw)
        self.calls.append(kw)
        return NS(ok=True, order_id="0xorder1", status="matched")

    async def list_account_trades(self, **kw):
        bind(AsyncSecureClient.list_account_trades, **kw)
        for t in self.trades:
            yield t

    async def get_balance_allowance(self, **kw):
        bind(AsyncSecureClient.get_balance_allowance, **kw)
        return NS(balance=self.bal if kw["asset_type"] == "COLLATERAL" else 6_000_000, allowances={})

    async def cancel_all(self):
        return None

    async def redeem_positions(self, **kw):
        bind(AsyncSecureClient.redeem_positions, **kw)
        self.bal += 6_000_000


M = Market("btc-updown-5m-1", "btc", 0, 300, "0xcond", {"Up": "U1", "Down": "D1"}, FeeSchedule(0.07), 0.01, 5.0, 150)


def test_place_maps_to_fak_market_order_with_price_cap():
    s = Stub(); ex = PolymarketExchange(s); ex.register(M)
    ack = asyncio.run(ex.place(OrderReq("c1", M.slug, "U1", "BUY", 0.5149, 12.34), 10.0))
    assert ack.ok and ack.order_id == "0xorder1"
    kw = s.calls[0]
    assert kw["order_type"] == "FAK" and kw["side"] == "BUY" and kw["token_id"] == "U1"
    assert kw["max_price"] == Decimal("0.51")                    # floored to the tick, never rounded up
    assert kw["amount"] == kw["max_spend"] == Decimal("6.35")
    assert kw["amount"] <= Decimal("12.34") * Decimal("0.5149")  # spend never exceeds shares*limit


def test_rejected_order_becomes_not_ok():
    s = Stub()
    async def rej(**kw): return NS(ok=False, code="not_enough_balance", message="nope")
    s.place_market_order = rej
    ex = PolymarketExchange(s); ex.register(M)
    ack = asyncio.run(ex.place(OrderReq("c1", M.slug, "U1", "BUY", 0.5, 10), 1.0))
    assert not ack.ok and "not_enough_balance" in ack.reason


def test_poll_maps_trades_and_skips_failed_and_foreign():
    s = Stub(); ex = PolymarketExchange(s); ex.register(M)
    asyncio.run(ex.place(OrderReq("c1", M.slug, "U1", "BUY", 0.52, 12), 10.0))
    ts = dt.datetime.fromtimestamp(10.6, dt.timezone.utc)
    mk = lambda i, oid, st: NS(id=i, taker_order_id=oid, status=st, price=Decimal("0.51"), size=Decimal("6"), matched_at=ts, transaction_hash="0xtx")
    s.trades = [mk("t1", "0xorder1", "MATCHED"), mk("t2", "0xorder1", "FAILED"), mk("t3", "0xother", "MATCHED")]
    fills, done = asyncio.run(ex.poll(11.0, {}))
    assert len(fills) == 1 and fills[0].shares == 6.0 and fills[0].price == 0.51 and fills[0].client_id == "c1"
    assert abs(fills[0].fee - 6 * 0.07 * 0.51 * 0.49) < 1e-12 and done == []
    fills2, _ = asyncio.run(ex.poll(11.5, {}))
    assert fills2 == []                                           # trade ids are de-duplicated
    _, done = asyncio.run(ex.poll(14.0, {}))
    assert done == ["c1"]                                         # terminal 3 s after the last fill


def test_balance_positions_redeem():
    s = Stub(); ex = PolymarketExchange(s); ex.register(M)
    assert asyncio.run(ex.balance()) == 100.0
    assert asyncio.run(ex.positions(["U1"])) == {"U1": 6.0}
    async def fast():
        import pm.live as L
        orig = asyncio.sleep
        async def nosleep(_): return None
        asyncio.sleep = nosleep
        try:
            return await ex.redeem(M, "Up", 6.0)
        finally:
            asyncio.sleep = orig
    assert asyncio.run(fast()) == 6.0
    assert asyncio.run(ex.redeem(M, "Up", 0.0)) == 0.0            # losing side: no call
