"""Live execution on Polymarket (official `polymarket-client` SDK) + the gated LiveSession.

SAFETY MODEL
  * Keys come from the environment only (POLY_PRIVATE_KEY). Nothing here prints or stores them.
  * The model is never in the order path: Engine -> deterministic risk check -> SDK.
  * Entries are FAK (fill-and-kill) market orders with max_price, so nothing rests on the book
    and the SDK's irreversible dead-man heartbeat is deliberately NOT used.
  * Geoblock / close-only are checked and honoured (fail closed). Nothing here tries to evade them.
  * The adapter is UNTESTED against the real service (build sandbox has no route to it). The
    LiveSession logic is tested with FakeExchange; the SDK mapping is only checked against the SDK's
    own signatures. First run: tiny cap, watch every order.
"""
from __future__ import annotations
import json, logging, os, time
from decimal import Decimal, ROUND_DOWN
from .approval import verify, config_hash
from .engine import Engine
from .exchange import Exchange
from .fees import fee_total
from .post import load, reconcile, demotion_reasons, expected_state, Ledger
from .risk import Limits
from .types import Ack, Fill

log = logging.getLogger("pm.live")


class LiveRefused(RuntimeError):
    pass


def geoblock_verdict(info):
    """Fail closed: anything but an explicit blocked == False is a refusal."""
    if not isinstance(info, dict) or info.get("blocked") is not False:
        return False, f"blocked or unreadable geoblock response: {str(info)[:120]}"
    return True, "ok"


async def fetch_geoblock(url):
    import aiohttp
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=8)) as s:
        async with s.get(url) as r:
            return await r.json()


def _dq(x, places):
    return Decimal(str(x)).quantize(Decimal(1).scaleb(-places), rounding=ROUND_DOWN)


class PolymarketExchange(Exchange):
    ORDER_TTL_S = 20.0

    def __init__(self, client):
        self.c = client
        self.markets = {}
        self.open = {}          # order_id -> dict(cid, token, market, t0, seen)

    @classmethod
    async def connect(cls):
        from polymarket import AsyncSecureClient
        key = os.environ.get("POLY_PRIVATE_KEY")
        if not key:
            raise LiveRefused("POLY_PRIVATE_KEY not set")
        wallet = os.environ.get("POLY_WALLET") or None
        return cls(await AsyncSecureClient.create(private_key=key, wallet=wallet))

    def register(self, m):
        for tok in m.tokens.values():
            self.markets[tok] = m

    async def place(self, req, now):
        m = self.markets[req.token]
        spend = _dq(req.shares * req.price, 2)
        price = _dq(req.price, 4 if m.tick < 0.01 else 2)
        res = await self.c.place_market_order(token_id=req.token, side="BUY", amount=spend,
                                              max_spend=spend, max_price=price, order_type="FAK")
        if not getattr(res, "ok", False):
            return Ack(req.client_id, "", False, f"{res.code}: {res.message}")
        self.open[res.order_id] = {"cid": req.client_id, "token": req.token, "market": req.market,
                                   "t0": now, "seen": set(), "got": False}
        return Ack(req.client_id, str(res.order_id), True)

    async def poll(self, now, books):
        fills, done = [], []
        for oid, o in list(self.open.items()):
            age = now - o["t0"]
            if age < 0.4:
                continue
            m = self.markets[o["token"]]
            async for tr in self.c.list_account_trades(token_id=o["token"]):
                if tr.taker_order_id != oid or tr.id in o["seen"] or tr.status == "FAILED":
                    continue
                o["seen"].add(tr.id); o["got"] = True
                px, sh = float(tr.price), float(tr.size)
                fills.append(Fill(oid, o["cid"], o["market"], o["token"], "BUY", px, sh,
                                  fee_total(sh, px, m.fee), tr.matched_at.timestamp(), tr.transaction_hash or ""))
            if age > (3.0 if o["got"] else self.ORDER_TTL_S):
                done.append(o["cid"]); self.open.pop(oid)
        return fills, done

    async def cancel_all(self):
        await self.c.cancel_all()

    async def balance(self):
        b = await self.c.get_balance_allowance(asset_type="COLLATERAL")
        return b.balance / 1e6          # pUSD has 6 decimals (assumption; verify on first run)

    async def positions(self, tokens=None):
        out = {}
        for tok in (tokens if tokens is not None else list(self.markets)):
            b = await self.c.get_balance_allowance(asset_type="CONDITIONAL", asset_id=tok)
            if b.balance:
                out[tok] = b.balance / 1e6
        return out

    async def redeem(self, m, outcome, won_shares):
        """Redeem a resolved market; returns the measured pUSD credit. Losing positions need no call.
        UNTESTED against the live service: the SDK returns a transaction handle whose confirmation
        semantics were not verified, so the credit is measured from the balance instead."""
        import asyncio
        if won_shares <= 0:
            return 0.0
        before = await self.balance()
        await self.c.redeem_positions(condition_id=m.condition_id)
        for _ in range(45):
            await asyncio.sleep(2.0)
            gain = await self.balance() - before
            if gain >= won_shares * 0.98:
                return gain
        raise LiveRefused(f"redeem of {m.slug} not credited after 90 s; reconcile will flag it")

    async def closed_only(self):
        return await self.c.get_closed_only_mode()


class LiveSession:
    GEO_EVERY_S, REC_EVERY_S, MAX_GEO_FAILS = 30.0, 300.0, 3

    def __init__(self, cfg, exchange, out_dir, wallet, operator, approval_path, gate_report,
                 geo_fn, closed_fn, kill_path, state_dir=None):
        self.cfg, self.ex, self.out = cfg, exchange, out_dir
        self.wallet, self.operator = wallet, operator
        self.approval_path, self.gate_report = approval_path, gate_report
        self.geo_fn, self.closed_fn, self.kill_path = geo_fn, closed_fn, kill_path
        self.cap = float(cfg["live"]["cap_usd"])
        self.deposit_path = os.path.join(out_dir, "deposit.json")
        self.engine = None
        self._geo_fails, self._last_geo, self._last_rec = 0, -1e18, -1e18

    async def preflight(self):
        if os.path.exists(self.kill_path):
            raise LiveRefused("KILL file present")
        try:
            doc = json.load(open(self.approval_path))
        except Exception as e:                           # noqa: BLE001
            raise LiveRefused(f"approval unreadable: {e!r}")
        ok, why = verify(doc, self.operator, config_hash(self.cfg), self.wallet, self.cap, self.gate_report)
        if not ok:
            raise LiveRefused("approval: " + why)
        ok, why = geoblock_verdict(await self.geo_fn())
        if not ok:
            raise LiveRefused("geoblock: " + why)
        if await self.closed_fn():
            raise LiveRefused("account is in closed-only mode")
        bal = await self.ex.balance()
        if bal <= 0:
            raise LiveRefused("wallet has no collateral")
        if bal > self.cap * 1.05:
            raise LiveRefused(f"wallet holds {bal:.2f} > cap {self.cap:.2f} x1.05: fund the trading wallet to the cap only")
        await self.ex.cancel_all()
        os.makedirs(self.out, exist_ok=True)
        if not os.path.exists(self.deposit_path):
            json.dump({"deposit": bal, "t": time.time()}, open(self.deposit_path, "w"))
        self.deposit = json.load(open(self.deposit_path))["deposit"]
        self.engine = Engine(self.cfg, self.ex, self.out, mode="live", bankroll=min(self.cap, bal),
                             kill_path=self.kill_path, cap_usd=self.cap)
        return bal

    def _kill(self, why):
        open(self.kill_path, "w").write(why)
        self.engine.halt_reason = "killed:" + why[:60]
        log.error("KILL: %s", why)

    async def on_event(self, ev):
        await self.engine.on_event(ev)
        t = ev["t"]
        if t - self._last_geo >= self.GEO_EVERY_S:
            self._last_geo = t
            await self._check_geo()
        if (t - self._last_rec >= self.REC_EVERY_S and not self.engine.pending
                and not str(self.engine.halt_reason or "").startswith("killed")):
            self._last_rec = t
            await self.reconcile_now()

    async def _check_geo(self):
        try:
            ok, why = geoblock_verdict(await self.geo_fn())
            closed = await self.closed_fn() if ok else False
        except Exception as e:                           # noqa: BLE001
            self._geo_fails += 1
            if self._geo_fails >= self.MAX_GEO_FAILS:
                self.engine.halt_reason = "geoblock_check_failing"
            log.warning("geoblock check failed: %r", e)
            return
        self._geo_fails = 0
        if not ok:
            self.engine.halt_reason = "geoblocked"
        elif closed:
            self.engine.halt_reason = "closed_only"
        elif self.engine.halt_reason in ("geoblocked", "closed_only", "geoblock_check_failing"):
            self.engine.halt_reason = None

    async def reconcile_now(self):
        entries = load(os.path.join(self.out, "ledger.jsonl"))
        _, pos = expected_state(entries, self.deposit)
        bal = await self.ex.balance()
        actual_pos = await self.ex.positions(list(pos)) if isinstance(self.ex, PolymarketExchange) else await self.ex.positions()
        r = reconcile(entries, self.deposit, bal, actual_pos, float(self.cfg["live"]["fee_tolerance_usd"]))
        self.engine.ledger.write(type="reconcile", t=self.engine.last_t or time.time(), ok=r["ok"], diffs=r["diffs"])
        if not r["ok"]:
            self._kill("reconcile: " + "; ".join(r["diffs"])[:200])
            return r
        d = self.cfg["demote"]
        why = demotion_reasons(entries, float(d["max_drawdown_usd"]), int(d["max_consecutive_losses"]))
        if why:
            self._kill("demotion: " + "; ".join(why))
        return r

    async def finish(self):
        return await self.engine.finish()
