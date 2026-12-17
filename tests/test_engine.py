import asyncio, os, json, tomllib
import pytest
from pm.synth import generate
from pm.engine import Engine, CausalityError
from pm.exchange import SimExchange
from pm import post

CFG = tomllib.load(open(os.path.join(os.path.dirname(__file__), "..", "config", "fund.toml"), "rb"))


async def run(events, tmp, cfg=CFG, mode="replay", ex=None):
    ex = ex or SimExchange(cfg["sim"]["bankroll_usd"], cfg["sim"]["latency_ms"])
    eng = Engine(cfg, ex, str(tmp), mode=mode)
    for e in events:
        await eng.on_event(e)
    return eng, ex, await eng.finish()


def test_efficient_market_has_no_edge(tmp_path):
    ev, _ = generate(seed=3, hours=2, lag_s=0)
    eng, ex, s = asyncio.run(run(ev, tmp_path))
    tr = post.trades_from_ledger(post.load(tmp_path / "ledger.jsonl"))
    assert len(tr) == 0, len(tr)        # an unlagged, correctly-priced maker leaves nothing after fee+margin


def test_lagged_market_trades_and_accounting_closes(tmp_path):
    ev, outc = generate(seed=4, hours=3, lag_s=8)
    eng, ex, s = asyncio.run(run(ev, tmp_path))
    ent = post.load(tmp_path / "ledger.jsonl")
    tr = [t for t in post.trades_from_ledger(ent) if t["pnl"] is not None]
    assert len(tr) >= 10, s
    # every settled trade matches the oracle outcome of the synthetic world
    for t in tr:
        assert t["outcome"] == outc[t["slug"]]
    # ledger-derived expectations equal the simulator's own books (reconcile ok)
    bal = asyncio.run(ex.balance()); pos = asyncio.run(ex.positions())
    rec = post.reconcile(ent, CFG["sim"]["bankroll_usd"], bal, pos)
    assert rec["ok"], rec
    pnl = sum(t["pnl"] for t in tr)
    assert abs((bal - CFG["sim"]["bankroll_usd"]) - pnl) < 1e-6      # cash delta == sum of trade P&L
    assert pnl > 0                                                      # planted 8 s lag is exploitable
    # one entry per market, limits respected
    assert len({t["slug"] for t in tr}) == len(tr)
    assert all(t["cost"] + t["fee"] <= CFG["risk"]["max_stake_usd"] + 1e-6 for t in tr)
    assert s["events"] == len(ev)


def test_replay_rejects_time_travel(tmp_path):
    ev, _ = generate(seed=1, hours=0.3, lag_s=3)
    ev = ev[:50] + [dict(ev[10])] + ev[50:60]
    with pytest.raises(CausalityError):
        asyncio.run(run(ev, tmp_path))


def test_kill_file_blocks_entries(tmp_path):
    ev, _ = generate(seed=4, hours=1, lag_s=8)
    kill = tmp_path / "KILL"; kill.write_text("x")
    ex = SimExchange(500, 150)
    async def go():
        eng = Engine(CFG, ex, str(tmp_path / "o"), kill_path=str(kill))
        for e in ev:
            await eng.on_event(e)
        return await eng.finish()
    s = asyncio.run(go())
    assert not [e for e in post.load(tmp_path / "o" / "ledger.jsonl") if e["type"] == "fill"]
    assert s["risk_rejections"].get("kill_switch", 0) > 0 or s["skips"]
