"""One engine for replay, paper and live. Only the event source and the Exchange differ."""
from __future__ import annotations
import json, os, time
from bisect import bisect_left
from collections import Counter, defaultdict
from .types import Market, OrderReq
from .model import Vol, twap, step_integral
from .book import Book
from .strategy import decide
from .risk import Limits, RiskState, check
from .post import Ledger, utc_day
from .fees import fee_per_share

MAX_ATTEMPTS = 3
RETRY_COOLDOWN_S = 2.0


class CausalityError(RuntimeError):
    pass


class AssetState:
    """Aggregated spot proxy. Sources quote different bases (Coinbase USD vs Binance USDT), so each is
    shifted onto the reference source's level by a running offset; a source dropping out then no longer
    makes the aggregate jump (which would look like a price move and inflate the vol estimate)."""
    REF = "cb"
    OFF_ALPHA = 0.02
    PAIR_WINDOW_S = 1.0

    def __init__(self, mcfg):
        self.ht, self.hp, self.src, self.off = [], [], {}, {}
        self.vol = Vol(mcfg["vol_halflife_s"], mcfg["vol_warmup"])
        self.nsrc = 0

    def _learn_offset(self, t, s):
        r = self.src.get(self.REF)
        o = self.src.get(s)
        if s == self.REF or r is None or o is None or abs(r[0] - o[0]) > self.PAIR_WINDOW_S:
            return
        d = r[1] - o[1]
        prev = self.off.get(s)
        self.off[s] = d if prev is None else prev + self.OFF_ALPHA * (d - prev)

    def update(self, t, src, px, stale):
        self.src[src] = (t, px)
        if src == self.REF:
            for s in list(self.src):
                self._learn_offset(t, s)
        else:
            self._learn_offset(t, src)
        fresh = [p + self.off.get(s, 0.0) for s, (tt, p) in self.src.items() if t - tt <= stale]
        self.nsrc = len(fresh)
        if not fresh:
            return
        agg = sum(fresh) / len(fresh)
        self.ht.append(t); self.hp.append(agg)
        self.vol.update(t, agg)
        if len(self.ht) > 64 and self.ht[0] < t - 900:
            cut = max(bisect_left(self.ht, t - 900) - 1, 0)
            del self.ht[:cut]; del self.hp[:cut]


class MarketState:
    def __init__(self, m):
        self.m = m
        self.K = None
        self.k_failed = False
        self.attempts = 0
        self.fills = 0
        self.in_flight = None
        self.cool_until = 0.0
        self.last_eval = -1e18
        self.finalized = False
        self.est = None
        self.calib = None


class Engine:
    def __init__(self, cfg, exchange, out_dir, mode="replay", bankroll=None, kill_path=None,
                 cap_usd=None, deposit=None):
        self.cfg, self.ex, self.mode = cfg, exchange, mode
        self.mc, self.sc = cfg["model"], cfg["strategy"]
        self.W = float(self.mc["twap_window_s"])
        self.lim = Limits.from_cfg(cfg, cap_usd)
        self.bankroll = float(bankroll if bankroll is not None else cfg["sim"]["bankroll_usd"])
        self.deposit = deposit
        self.kill_path = kill_path
        self._kill_t, self._kill = -1e18, False
        os.makedirs(out_dir, exist_ok=True)
        self.out = out_dir
        self.ledger = Ledger(os.path.join(out_dir, "ledger.jsonl"))
        rec = cfg.get("record", {})
        self.spot_gap = 0.8 * float(rec.get("spot_ms", 0)) / 1000.0     # also thins legacy (unthrottled) recordings
        self.book_span = float(rec.get("book_span", 0.0))
        self._last_spot: dict = {}
        self.assets = {a: AssetState(self.mc) for a in cfg["assets"]["list"]}
        self.mkts: dict[str, MarketState] = {}
        self.books: dict[str, Book] = {}
        self.tok2slug: dict[str, str] = {}
        self.last_t = None
        self.halt_reason = None            # set by the live runner (geoblock etc.)
        self.skips = Counter()
        self.risk_rej = Counter()
        self.pending: dict[str, dict] = {}  # client_id -> info
        self.day_pnl = defaultdict(float)
        self.day_stake = defaultdict(float)
        self.open_cost: dict[str, float] = {}   # slug -> cost of settled-pending positions
        self._n = 0
        self._filled = set()
        self.slug_shares = defaultdict(float)
        self.auto_redeem = bool(cfg.get("live", {}).get("auto_redeem", False))
        self.n_events = 0

    # ---------------------------------------------------------------- events
    async def on_event(self, ev):
        t = float(ev["t"])
        if self.last_t is not None and t < self.last_t - 1e-9:
            if self.mode == "replay":
                raise CausalityError(f"non-monotonic event time {t} < {self.last_t}")
            t = self.last_t
        self.last_t = t
        self.n_events += 1
        fills, done = await self.ex.poll(t, self.books)
        for f in fills:
            self._on_fill(f)
        for cid in done:
            p = self.pending.pop(cid, None)
            if p:
                ms = self.mkts.get(p["slug"])
                if ms and ms.in_flight == cid:
                    ms.in_flight = None
                    ms.cool_until = t + RETRY_COOLDOWN_S
        k = ev["k"]
        if k == "spot":
            a = self.assets.get(ev["asset"])
            key = (ev["asset"], ev["src"])
            if a is not None and t - self._last_spot.get(key, -1e18) < self.spot_gap:
                a = None
            elif a is not None:
                self._last_spot[key] = t
            if a is not None:
                a.update(t, ev["src"], float(ev["px"]), float(self.lim.max_spot_age_s))
                for ms in list(self.mkts.values()):
                    if ms.m.asset == ev["asset"]:
                        await self._evaluate(ms, t)
        elif k == "market":
            if ev["slug"] not in self.mkts and ev["asset"] in self.assets:
                m = Market.from_event(ev)
                self.mkts[m.slug] = MarketState(m)
                for tok in m.tokens.values():
                    self.books.setdefault(tok, Book())
                    self.tok2slug[tok] = m.slug
                self.ex.register(m)
        elif k == "book":
            b = self.books.setdefault(ev["token"], Book())
            b.snapshot(ev["bids"], ev["asks"], t)
            if self.book_span:
                b.trim(self.book_span)
            await self._eval_token(ev["token"], t)
        elif k == "pc":
            b = self.books.setdefault(ev["token"], Book())
            for side, px, sz in ev["changes"]:
                b.change(side, px, sz, t)
            if self.book_span:
                b.trim(self.book_span)
            await self._eval_token(ev["token"], t)
        elif k == "strike":
            ms = self.mkts.get(ev["slug"])
            if ms:
                ms.K = float(ev["K"])
        elif k == "resolved":
            await self._on_resolved(ev["slug"], ev["outcome"], t)
        self._housekeeping(t)

    # ------------------------------------------------------------ evaluation
    async def _eval_token(self, tok, t):
        ms = self.mkts.get(self.tok2slug.get(tok, ""))
        if ms is not None:
            await self._evaluate(ms, t)

    def _skip(self, why):
        self.skips[why] += 1

    def _killed(self, t):
        if self.kill_path and t - self._kill_t > 1.0:
            self._kill_t, self._kill = t, os.path.exists(self.kill_path)
        return self._kill

    async def _evaluate(self, ms, t):
        m = ms.m
        if ms.finalized or t < m.start or t >= m.end:
            return
        if t - ms.last_eval < float(self.sc["eval_interval_ms"]) / 1000.0:
            return
        ms.last_eval = t
        a = self.assets[m.asset]
        if not a.ht:
            return self._skip("no_spot")
        if ms.K is None and not ms.k_failed:
            ms.K = twap(a.ht, a.hp, m.start - self.W, m.start)
            if ms.K is None:
                ms.k_failed = True
        if ms.K is None:
            return self._skip("no_strike")
        if not a.vol.ready:
            return self._skip("vol_warmup")
        tau = m.end - t
        if t - m.start < float(self.sc["skip_open_s"]):
            return self._skip("early")
        if tau < self.lim.min_secs_to_close:
            return self._skip("late")
        if ms.in_flight or t < ms.cool_until or ms.attempts >= MAX_ATTEMPTS or ms.fills >= self.lim.max_trades_per_market:
            return self._skip("busy_or_done")
        books = {lab: self.books.get(tok) for lab, tok in m.tokens.items()}
        if any(b is None or b.best_bid is None or b.best_ask is None for b in books.values()):
            return self._skip("no_book")
        S = a.hp[-1]
        A = 0.0
        if tau < self.W:
            A = step_integral(a.ht, a.hp, m.end - self.W, t)
            if A is None:
                return self._skip("no_window_data")
        sigma = a.vol.sigma_abs(S, float(self.mc["vol_mult"]))
        intent, info = decide(m, tau, S, ms.K, sigma, A, books, self.mc, self.sc, self.bankroll,
                                self.lim.max_stake_usd * 0.999)
        if ms.calib is None:
            ms.calib = {"p_up": info["p_up"], "mid_up": info["mid_up"], "t": t}
        if intent is None:
            return self._skip(info["reason"])
        b = books[intent.label]
        st = RiskState(
            open_exposure=self._exposure(), day_pnl=self.day_pnl[utc_day(t)],
            day_stake=self.day_stake[utc_day(t)], trades_in_market=ms.fills,
            cash=await self.ex.balance(), kill=self._killed(t), halted=self.halt_reason,
            in_flight=False, spot_age=t - a.ht[-1], book_age=t - (b.t or -1e18),
            spot_sources=a.nsrc, spread=b.spread, depth=b.depth_le(intent.limit),
            secs_to_close=tau, edge=intent.edge)
        why = check(intent.stake, intent.shares, self.lim, st)
        if why:
            for w in why:
                self.risk_rej[w.split(":")[0]] += 1
            return
        self._n += 1
        cid = f"{self.mode[:1]}{int(t)}-{self._n}"
        ack = await self.ex.place(OrderReq(cid, m.slug, intent.token, "BUY", intent.limit, intent.shares), t)
        ms.attempts += 1
        if not ack.ok:
            self.risk_rej["venue_reject:" + ack.reason[:40]] += 1
            ms.cool_until = t + RETRY_COOLDOWN_S
            return
        ms.in_flight = cid
        self.pending[cid] = {"slug": m.slug, "intent": intent, "t_decide": t, "stake": intent.stake}
        self.ledger.write(type="order", t=t, client_id=cid, slug=m.slug, token=intent.token,
                          label=intent.label, limit=intent.limit, shares=intent.shares,
                          p_model=intent.p_model, edge=intent.edge, order_id=ack.order_id)

    def _exposure(self):
        inflight = sum(p["stake"] for p in self.pending.values())
        return inflight + sum(self.open_cost.values())

    # ----------------------------------------------------------- fills/settle
    def _on_fill(self, f):
        ms = self.mkts.get(f.market)
        p = self.pending.get(f.client_id)
        if ms is None or p is None:
            self.ledger.write(type="orphan_fill", t=f.t, client_id=f.client_id, slug=f.market)
            return
        it, m = p["intent"], ms.m
        if f.client_id not in self._filled:
            self._filled.add(f.client_id)
            ms.fills += 1
        cost = f.shares * f.price + f.fee
        self.open_cost[m.slug] = self.open_cost.get(m.slug, 0.0) + cost
        self.slug_shares[(m.slug, it.label)] += f.shares
        self.day_stake[utc_day(f.t)] += cost
        self.ledger.write(type="fill", t=f.t, client_id=f.client_id, slug=m.slug, asset=m.asset,
                          label=it.label, token=f.token, px=f.price, shares=f.shares, fee=f.fee,
                          t_decide=p["t_decide"], end=m.end, tick=m.tick, p_model=it.p_model,
                          mid=it.mid, edge=it.edge, fee_rate=m.fee.rate, order_id=f.order_id, tx=f.tx)
        p["stake"] = 0.0   # now represented in open_cost

    def _housekeeping(self, t):
        for slug, ms in list(self.mkts.items()):
            if not ms.finalized and t >= ms.m.end:
                ms.finalized = True
                a = self.assets[ms.m.asset]
                if ms.K is not None:
                    tw = twap(a.ht, a.hp, ms.m.end - self.W, ms.m.end)
                    ms.est = None if tw is None else ("Up" if tw >= ms.K else "Down")
            if t > ms.m.end + 3 * 3600:      # never resolved: drop it and say so
                self.ledger.write(type="unresolved", t=t, slug=slug)
                self._drop(slug)

    async def _on_resolved(self, slug, outcome, t):
        ms = self.mkts.get(slug)
        if ms is None:
            return
        m = ms.m
        traded = slug in self.open_cost
        if ms.est is not None:
            self.ledger.write(type="basis", t=t, slug=slug, est=ms.est, official=outcome)
        if ms.calib is not None:
            self.ledger.write(type="calib", t=t, slug=slug, asset=m.asset, up=1 if outcome == "Up" else 0,
                              p_up=ms.calib["p_up"], mid_up=ms.calib["mid_up"])
        if traded:
            self.ledger.write(type="settle", t=t, slug=slug, outcome=outcome)
            cost = self.open_cost.pop(slug)
            won = self.slug_shares.pop((slug, outcome), 0.0)
            self.day_pnl[utc_day(t)] += won - cost          # P&L is known at resolution; cash may arrive later
            if self.mode != "live":
                pay = self.ex.on_resolved(m, outcome, t)
                self.ledger.write(type="payout", t=t, slug=slug, amount=pay)
            elif self.auto_redeem:
                amt = await self.ex.redeem(m, outcome, won)
                if amt is not None:
                    self.ledger.write(type="payout", t=t, slug=slug, amount=amt)
        self._drop(slug)

    def _drop(self, slug):
        ms = self.mkts.pop(slug, None)
        if ms:
            for tok in ms.m.tokens.values():
                self.books.pop(tok, None)
                self.tok2slug.pop(tok, None)

    # --------------------------------------------------------------- finish
    async def finish(self):
        summ = {"mode": self.mode, "events": self.n_events, "skips": dict(self.skips),
                "risk_rejections": dict(self.risk_rej),
                "open_markets": len(self.mkts)}
        self.ledger.close()
        with open(os.path.join(self.out, "summary.json"), "w") as f:
            json.dump(summ, f, indent=1, sort_keys=True)
        return summ
