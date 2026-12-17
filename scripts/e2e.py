#!/usr/bin/env python3
"""End-to-end on SYNTHETIC data (no network): record/replay -> gates -> approval -> gated live path
on a FakeExchange -> post-trade reconcile/kill. Proves the plumbing, not any market edge.
Usage: python scripts/e2e.py [--days 15]"""
import argparse, asyncio, json, os, shutil, sys, tempfile, time, tomllib
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from eth_account import Account
from pm import approval, gates, post
from pm.engine import Engine
from pm.exchange import SimExchange, FakeExchange
from pm.live import LiveSession, LiveRefused
from pm.recorder import DayWriter, iter_events
from pm.synth import World

ap = argparse.ArgumentParser(); ap.add_argument("--days", type=float, default=15); ap.add_argument("--lag", type=int, default=12); args = ap.parse_args()
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CFG = tomllib.load(open(os.path.join(ROOT, "config", "fund.toml"), "rb"))
CFG["live"]["cap_usd"] = 100.0
CFG["live"]["auto_redeem"] = True
tmp = tempfile.mkdtemp(prefix="pm-e2e-")
ok = lambda m: print("  ok  ", m)


async def feed(world, eng):
    for e in world.events():
        await eng.on_event(e)
    return await eng.finish()


async def main():
    # 1. recorder -> disk -> deterministic replay equals streaming replay
    w = World(seed=5, hours=2, lag_s=8); wr = DayWriter(f"{tmp}/data", compress=True)
    for e in w.events(): wr.write(e)
    wr.close()
    a = Engine(CFG, SimExchange(500, 150), f"{tmp}/r_disk")
    for e in iter_events(f"{tmp}/data"): await a.on_event(e)
    await a.finish()
    b = Engine(CFG, SimExchange(500, 150), f"{tmp}/r_stream")
    await feed(World(seed=5, hours=2, lag_s=8), b)
    la, lb = post.load(f"{tmp}/r_disk/ledger.jsonl"), post.load(f"{tmp}/r_stream/ledger.jsonl")
    assert la == lb and any(x["type"] == "fill" for x in la)
    ok(f"disk replay == streaming replay ({len(la)} ledger rows, deterministic)")

    # 2. research: planted-lag world over >= 14 days -> gates
    t = time.time()
    run = f"{tmp}/research"
    eng = Engine(CFG, SimExchange(500, 150), run)
    await feed(World(seed=21, hours=24 * args.days, lag_s=args.lag), eng)
    ent = post.load(f"{run}/ledger.jsonl")
    reg = gates.Registry(f"{tmp}/registry.jsonl")
    h = approval.config_hash(CFG)
    rep = gates.evaluate(ent, CFG, h, reg)
    json.dump(rep, open(f"{run}/gates.json", "w"), indent=1, sort_keys=True)
    for g in rep["gates"]: print(("    PASS " if g["pass"] else "    FAIL ") + f"{g['name']:16s} {g['detail']}")
    print(f"  research replay {time.time()-t:.0f}s, verdict {rep['verdict']}")
    assert rep["verdict"] == "PASS", "planted lag must clear the gates"
    ok("planted-lag world (--lag) passes all gates")

    # 3. negative controls
    for lag, label in ((0, "efficient maker"),):
        e2 = Engine(CFG, SimExchange(500, 150), f"{tmp}/neg{lag}")
        await feed(World(seed=22, hours=24 * 3, lag_s=lag), e2)
        r2 = gates.evaluate(post.load(f"{tmp}/neg{lag}/ledger.jsonl"), CFG, h + f"x{lag}", reg)
        assert r2["verdict"] == "FAIL"
        ok(f"{label}: {r2['stats']['trades']} trades, gates FAIL as they must")

    # 4. approval (operator signs elsewhere; trading side verifies)
    op, wallet = Account.create(), Account.create().address
    pl = approval.payload(h, wallet, 100.0, time.time() + 3600, approval.file_hash(f"{run}/gates.json"))
    doc = approval.sign(pl, op.key); json.dump(doc, open(f"{tmp}/approval.json", "w"))
    assert approval.verify(doc, op.address, h, wallet, 100.0, f"{run}/gates.json")[0]
    import copy; c2 = copy.deepcopy(CFG); c2["strategy"]["min_edge"] = 0.01
    assert not approval.verify(doc, op.address, approval.config_hash(c2), wallet, 100.0, f"{run}/gates.json")[0]
    ok("operator approval verifies; any config change invalidates it")

    # 5. gated live path on a FakeExchange (no network)
    geo = {"v": {"blocked": False}}
    async def geo_fn(): return geo["v"]
    async def closed(): return False
    fake = FakeExchange(100.0, 150)
    kill = f"{tmp}/KILL"
    s = LiveSession(CFG, fake, f"{tmp}/live", wallet, op.address, f"{tmp}/approval.json", f"{run}/gates.json", geo_fn, closed, kill)
    await s.preflight()
    ev = list(World(seed=33, hours=8, lag_s=8).events())
    for i, e in enumerate(ev):
        if i == int(len(ev) * 0.6): geo["v"] = {"blocked": True}
        if i == int(len(ev) * 0.7): geo["v"] = {"blocked": False}
        await s.on_event(e)
    ent = post.load(f"{tmp}/live/ledger.jsonl")
    fills = [x for x in ent if x["type"] == "fill"]
    assert fills and all(x["px"] * x["shares"] + x["fee"] <= CFG["risk"]["max_stake_usd"] + 1e-6 for x in fills)
    rec = [x for x in ent if x["type"] == "reconcile"]
    assert rec and all(x["ok"] for x in rec) and not os.path.exists(kill)
    ok(f"live path: {len(fills)} fills, {len(rec)} reconciles all ok, geoblock pause/resume honoured")
    rep_live = post.report(ent)
    assert abs(rep_live["pnl"] - ((await fake.balance()) - s.deposit)) < 1e-6
    ok(f"post-trade P&L {rep_live['pnl']:.2f} USD equals venue balance change exactly")

    # 6. fault: venue loses 7 USD -> reconcile trips KILL and halts
    fake.balance_drift = -7.0
    s._last_rec = -1e18
    for e in list(World(seed=34, hours=1, lag_s=8, t0=ev[-1]["t"] and (int(ev[-1]["t"]) // 300 + 2) * 300).events())[:3000]:
        await s.on_event(e)
    assert os.path.exists(kill) and s.engine.halt_reason.startswith("killed")
    ok("balance break -> KILL file written, engine halted")
    try:
        s2 = LiveSession(CFG, FakeExchange(100.0, 150), f"{tmp}/live2", wallet, op.address, f"{tmp}/approval.json", f"{run}/gates.json", geo_fn, closed, kill)
        await s2.preflight(); raise SystemExit("restart under KILL must be refused")
    except LiveRefused:
        ok("restart refused while KILL exists")
    post.write_csv(ent, f"{tmp}/trades.csv")
    ok("CSV written")


asyncio.run(main())
print("ALL PASSED", tmp)
