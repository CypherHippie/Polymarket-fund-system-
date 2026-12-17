import asyncio, json, os, tomllib, copy
import pytest
from eth_account import Account
from pm import approval
from pm.exchange import FakeExchange
from pm.live import LiveSession, LiveRefused, geoblock_verdict
from pm.synth import generate
from pm.post import load

CFG = tomllib.load(open(os.path.join(os.path.dirname(__file__), "..", "config", "fund.toml"), "rb"))
CFG["live"]["cap_usd"] = 100.0
CFG["live"]["auto_redeem"] = True


def setup(tmp, ex=None, geo_info=None, closed=False, verdict="PASS"):
    os.makedirs(tmp, exist_ok=True)
    op, wallet = Account.create(), Account.create().address
    h = approval.config_hash(CFG)
    rp = os.path.join(tmp, "gates.json"); json.dump({"verdict": verdict, "config_hash": h}, open(rp, "w"))
    ap = os.path.join(tmp, "approval.json")
    import time
    json.dump(approval.sign(approval.payload(h, wallet, 100.0, time.time() + 3600, approval.file_hash(rp)), op.key), open(ap, "w"))
    ex = ex or FakeExchange(100.0, 150)
    async def geo_fn(): return geo_state["v"]
    async def cl(): return closed
    geo_state = {"v": geo_info or {"blocked": False, "country": "MX"}}
    s = LiveSession(CFG, ex, os.path.join(tmp, "live"), wallet, op.address, ap, rp, geo_fn, cl, os.path.join(tmp, "KILL"))
    return s, ex, geo_state


def run(coro):
    return asyncio.run(coro)


def test_geoblock_verdict_fails_closed():
    assert geoblock_verdict({"blocked": False})[0]
    assert not geoblock_verdict({"blocked": True})[0]
    assert not geoblock_verdict({})[0] and not geoblock_verdict(None)[0] and not geoblock_verdict({"blocked": "false"})[0]


def test_preflight_refusals(tmp_path):
    t = str(tmp_path)
    s, ex, g = setup(t + "/geo", geo_info={"blocked": True, "country": "XX"})
    with pytest.raises(LiveRefused, match="geoblock"): run(s.preflight())
    s, ex, g = setup(t + "/closed", closed=True)
    with pytest.raises(LiveRefused, match="closed-only"): run(s.preflight())
    s, ex, g = setup(t + "/cap", ex=FakeExchange(500.0, 150))
    with pytest.raises(LiveRefused, match="cap"): run(s.preflight())
    s, ex, g = setup(t + "/fail", verdict="FAIL")
    with pytest.raises(LiveRefused, match="approval"): run(s.preflight())
    s, ex, g = setup(t + "/kill"); open(t + "/kill/KILL", "w").write("x")
    with pytest.raises(LiveRefused, match="KILL"): run(s.preflight())
    s, ex, g = setup(t + "/ok")
    assert run(s.preflight()) == 100.0


def test_live_path_trades_reconciles_and_halts_on_geoblock(tmp_path):
    s, ex, g = setup(str(tmp_path))
    ev, _ = generate(seed=4, hours=3, lag_s=8)

    async def go():
        assert await s.preflight() == 100.0
        half = len(ev) // 2
        for e in ev[:half]:
            await s.on_event(e)
        n_before = len([x for x in ex.placed])
        g["v"] = {"blocked": True}                              # venue starts geoblocking us mid-run
        for e in ev[half:half + 4000]:
            await s.on_event(e)
        halted_at = len(ex.placed)
        assert s.engine.halt_reason == "geoblocked"
        for e in ev[half + 4000:]:
            await s.on_event(e)
        return n_before, halted_at, len(ex.placed)

    n_before, halted_at, final = run(go())
    assert n_before > 0
    assert final - halted_at <= 1               # at most one order already in flight when the block hit
    ent = load(os.path.join(str(tmp_path), "live", "ledger.jsonl"))
    assert any(e["type"] == "fill" for e in ent) and any(e["type"] == "reconcile" and e["ok"] for e in ent)
    assert not os.path.exists(os.path.join(str(tmp_path), "KILL"))


def test_reconcile_break_writes_kill_and_halts(tmp_path):
    s, ex, g = setup(str(tmp_path))
    ev, _ = generate(seed=4, hours=2, lag_s=8)

    async def go():
        await s.preflight()
        for i, e in enumerate(ev):
            if i == len(ev) // 2:
                ex.balance_drift = -7.0              # 7 USD vanish from the venue
            await s.on_event(e)
    run(go())
    assert os.path.exists(os.path.join(str(tmp_path), "KILL"))
    assert s.engine.halt_reason.startswith("killed:")
    ent = load(os.path.join(str(tmp_path), "live", "ledger.jsonl"))
    assert any(e["type"] == "reconcile" and not e["ok"] for e in ent)
