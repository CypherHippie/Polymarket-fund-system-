from __future__ import annotations
import argparse, asyncio, json, logging, os, sys, time, tomllib
from . import approval, gates, post
from .engine import Engine
from .exchange import SimExchange
from .recorder import DayWriter, iter_events


def load_cfg(path):
    with open(path, "rb") as f:
        return tomllib.load(f)


def _print_report(r):
    print(json.dumps(r, indent=1, default=str))


async def _replay(cfg, data, out, bankroll=None):
    ex = SimExchange(bankroll or cfg["sim"]["bankroll_usd"], cfg["sim"]["latency_ms"])
    eng = Engine(cfg, ex, out, mode="replay", bankroll=bankroll)
    for ev in iter_events(data):
        await eng.on_event(ev)
    return await eng.finish()


async def _pump(q, cfg, consumers, minutes):
    from collections import Counter
    log = logging.getLogger("pm.rate")
    deadline = time.time() + minutes * 60 if minutes else None
    cnt, t_rep = Counter(), time.time()
    while deadline is None or time.time() < deadline:
        try:
            ev = await asyncio.wait_for(q.get(), timeout=1.0)
        except asyncio.TimeoutError:
            ev = None
        if ev is not None:
            cnt[ev["k"] + (":" + ev["src"] if ev["k"] == "spot" else "")] += 1
            for c in consumers:
                await c(ev)
        if time.time() - t_rep >= 60:
            dt_ = time.time() - t_rep
            log.info("events/s %s | queue %d", {k: round(v / dt_, 1) for k, v in sorted(cnt.items())}, q.qsize())
            cnt, t_rep = Counter(), time.time()


def _feeds(cfg, q, tokens):
    from . import feeds
    rec = cfg.get("record", {})
    thr = feeds.Throttle(rec.get("spot_ms", 0))
    return [asyncio.create_task(x) for x in (
        feeds.run_coinbase(q, thr), feeds.run_binance(q, thr),
        feeds.run_discovery(q, cfg["live"]["gamma_url"], cfg["assets"]["list"], tokens),
        feeds.run_pm_ws(q, tokens, span=rec.get("book_span") or None))]


async def _run_stream(cfg, consumers, minutes):
    q, tokens = asyncio.Queue(), set()
    tasks = _feeds(cfg, q, tokens)
    try:
        await _pump(q, cfg, consumers, minutes)
    finally:
        for t in tasks:
            t.cancel()


def main(argv=None):
    ap = argparse.ArgumentParser(prog="pm", description="claude-fund-pm: Polymarket quick-market research/paper/live")
    ap.add_argument("--config", default="config/fund.toml")
    ap.add_argument("--log", default=None, help="also write logs to this file (send it when reporting feed problems)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("discover", help="fetch current 5m markets from Gamma and print the parsed result")
    a = sub.add_parser("record", help="record spot + Polymarket events to JSONL"); a.add_argument("--data", default="data"); a.add_argument("--minutes", type=float, default=0)
    a = sub.add_parser("synth", help="write a synthetic world"); a.add_argument("--data", default="data-synth"); a.add_argument("--hours", type=float, default=6); a.add_argument("--lag", type=int, default=8); a.add_argument("--seed", type=int, default=1)
    a = sub.add_parser("stats", help="event counts by kind/source and bytes on disk"); a.add_argument("--data", default="data"); a.add_argument("--limit", type=int, default=0)
    a = sub.add_parser("compress", help="gzip existing plain events-*.jsonl files (verified before the original is removed)"); a.add_argument("--data", default="data")
    a = sub.add_parser("replay", help="deterministic replay of recorded events"); a.add_argument("--data", default="data"); a.add_argument("--out", required=True)
    a = sub.add_parser("paper", help="live feeds -> simulated fills (no keys needed)"); a.add_argument("--out", required=True); a.add_argument("--record", default=None); a.add_argument("--minutes", type=float, default=0)
    a = sub.add_parser("gates", help="evaluate the eight gates on a run"); a.add_argument("--run", required=True); a.add_argument("--registry", default="state/registry.jsonl")
    a = sub.add_parser("approval-request", help="print the payload the OPERATOR must sign"); a.add_argument("--run", required=True); a.add_argument("--wallet", required=True); a.add_argument("--cap", type=float, required=True); a.add_argument("--days", type=float, default=7)
    a = sub.add_parser("live", help="gated live trading (needs approval, env keys, allowed jurisdiction)"); a.add_argument("--run", required=True, help="run dir holding the approved gates.json"); a.add_argument("--approval", default="state/approval.json"); a.add_argument("--out", default="state/live"); a.add_argument("--record", default=None); a.add_argument("--minutes", type=float, default=0)
    a = sub.add_parser("report", help="post-trade report"); a.add_argument("--out", required=True); a.add_argument("--csv")
    a = sub.add_parser("payout", help="record a manual redemption in the ledger"); a.add_argument("--out", required=True); a.add_argument("--slug", required=True); a.add_argument("--amount", type=float, required=True)
    a = sub.add_parser("reconcile", help="one-off live reconcile against the venue"); a.add_argument("--out", default="state/live")
    sub.add_parser("kill"); sub.add_parser("unkill")
    args = ap.parse_args(argv)
    hs = [logging.StreamHandler()] + ([logging.FileHandler(args.log, encoding="utf-8")] if args.log else [])
    logging.basicConfig(level=logging.INFO, handlers=hs, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    cfg = load_cfg(args.config)
    kill_path = "state/KILL"

    if args.cmd == "discover":
        from . import feeds
        import aiohttp
        async def go():
            base = int(time.time() // 300) * 300
            async with aiohttp.ClientSession() as s:
                for asset in cfg["assets"]["list"]:
                    slug = feeds.slug_for(asset, base)
                    async with s.get(f"{cfg['live']['gamma_url']}/markets/slug/{slug}") as r:
                        print(slug, r.status)
                        if r.status == 200:
                            print(feeds.parse_gamma_market(await r.json(), asset, base))
        asyncio.run(go())
    elif args.cmd == "synth":
        from .synth import generate
        ev, _ = generate(seed=args.seed, hours=args.hours, lag_s=args.lag)
        w = DayWriter(args.data, compress=cfg.get('record', {}).get('gzip', False))
        for e in ev:
            w.write(e)
        w.close()
        print(f"wrote {len(ev)} events to {args.data}")
    elif args.cmd == "record":
        w = DayWriter(args.data, compress=cfg.get('record', {}).get('gzip', False))
        async def sink(ev): w.write(ev)
        try:
            asyncio.run(_run_stream(cfg, [sink], args.minutes))
        finally:
            w.close()
    elif args.cmd == "stats":
        from .recorder import stats
        c, size = stats(args.data, args.limit or None)
        tot = sum(c.values())
        print(f"{tot} events{' (first %d)' % args.limit if args.limit else ''}, {size/1e6:.1f} MB on disk")
        for (k, src), n in c.most_common():
            print(f"  {k + (':' + src if src else ''):12s} {n:>10d}  {100*n/max(tot,1):5.1f}%")
    elif args.cmd == "compress":
        from .recorder import compress_dir
        for name, n, before, after in compress_dir(args.data):
            print(f"{name}: {n} lines {before/1e6:.1f} MB -> {after/1e6:.1f} MB")
    elif args.cmd == "replay":
        _print_report(asyncio.run(_replay(cfg, args.data, args.out)))
    elif args.cmd == "paper":
        ex = SimExchange(cfg["sim"]["bankroll_usd"], cfg["sim"]["latency_ms"])
        eng = Engine(cfg, ex, args.out, mode="paper", kill_path=kill_path)
        cons = [eng.on_event]
        if args.record:
            w = DayWriter(args.record, compress=cfg.get('record', {}).get('gzip', False))
            async def rec(ev): w.write(ev)
            cons.insert(0, rec)
        try:
            asyncio.run(_run_stream(cfg, cons, args.minutes))
        finally:
            asyncio.run(eng.finish())
    elif args.cmd == "gates":
        entries = post.load(os.path.join(args.run, "ledger.jsonl"))
        rep = gates.evaluate(entries, cfg, approval.config_hash(cfg), gates.Registry(args.registry))
        path = os.path.join(args.run, "gates.json")
        with open(path, "w") as f:
            json.dump(rep, f, indent=1, sort_keys=True)
        for g in rep["gates"]:
            print(("PASS " if g["pass"] else "FAIL ") + f"{g['name']:16s} {g['detail']}")
        print("VERDICT", rep["verdict"], "->", path)
        sys.exit(0 if rep["verdict"] == "PASS" else 2)
    elif args.cmd == "approval-request":
        gp = os.path.join(args.run, "gates.json")
        rep = json.load(open(gp))
        h = approval.config_hash(cfg)
        if rep.get("verdict") != "PASS" or rep.get("config_hash") != h:
            sys.exit("refusing to build an approval request: gate report is not a PASS for the current config")
        pl = approval.payload(h, args.wallet, args.cap, time.time() + args.days * 86400, approval.file_hash(gp))
        print(json.dumps(pl, indent=1, sort_keys=True))
    elif args.cmd == "live":
        from .live import LiveSession, PolymarketExchange, LiveRefused, fetch_geoblock
        op, wallet = os.environ.get("FUND_OPERATOR_ADDRESS"), os.environ.get("POLY_WALLET")
        if not op or not wallet:
            sys.exit("set FUND_OPERATOR_ADDRESS and POLY_WALLET (and POLY_PRIVATE_KEY) in the environment")
        async def go():
            ex = await PolymarketExchange.connect()
            s = LiveSession(cfg, ex, args.out, wallet, op, args.approval, os.path.join(args.run, "gates.json"),
                            lambda: fetch_geoblock(cfg["live"]["geoblock_url"]), ex.closed_only, kill_path)
            try:
                bal = await s.preflight()
            except LiveRefused as e:
                sys.exit(f"REFUSED: {e}")
            print(f"preflight ok, pUSD {bal:.2f}, cap {cfg['live']['cap_usd']}")
            cons = [s.on_event]
            if args.record:
                w = DayWriter(args.record, compress=cfg.get('record', {}).get('gzip', False))
                async def rec(ev): w.write(ev)
                cons.insert(0, rec)
            try:
                await _run_stream(cfg, cons, args.minutes)
            finally:
                await ex.cancel_all()
                await s.finish()
        asyncio.run(go())
    elif args.cmd == "report":
        ent = post.load(os.path.join(args.out, "ledger.jsonl"))
        _print_report(post.report(ent))
        if args.csv:
            post.write_csv(ent, args.csv)
    elif args.cmd == "payout":
        L = post.Ledger(os.path.join(args.out, "ledger.jsonl"))
        L.write(type="payout", t=time.time(), slug=args.slug, amount=args.amount, manual=True)
        L.close()
    elif args.cmd == "reconcile":
        from .live import LiveSession, PolymarketExchange, fetch_geoblock
        async def go():
            ex = await PolymarketExchange.connect()
            s = LiveSession(cfg, ex, args.out, os.environ["POLY_WALLET"], os.environ["FUND_OPERATOR_ADDRESS"], "", "",
                            None, None, kill_path)
            s.deposit = json.load(open(os.path.join(args.out, "deposit.json")))["deposit"]
            s.engine = Engine(cfg, ex, args.out, mode="live")
            print(json.dumps(await s.reconcile_now(), indent=1))
            s.engine.ledger.close()
        asyncio.run(go())
    elif args.cmd == "kill":
        os.makedirs("state", exist_ok=True); open(kill_path, "w").write("manual"); print("KILL set")
    elif args.cmd == "unkill":
        if os.path.exists(kill_path): os.remove(kill_path)
        print("KILL cleared")


if __name__ == "__main__":
    main()
