import json, os, random, tempfile, time, tomllib
import datetime as dt
from eth_account import Account
from pm import gates, approval
from pm.post import Ledger

CFG = tomllib.load(open(os.path.join(os.path.dirname(__file__), "..", "config", "fund.toml"), "rb"))


def fake_entries(n_days=20, per_day=12, p_win=0.62, px=0.5, seed=1, causal=True, basis_n=200, basis_bad=0.01):
    rng = random.Random(seed)
    E, t0 = [], 1_800_000_000 - 1_800_000_000 % 86400
    k = 0
    for d in range(n_days):
        for j in range(per_day):
            k += 1
            end = t0 + d * 86400 + 3600 * j + 300
            td = end - 100 if causal else end + 50
            won = rng.random() < p_win
            slug = f"s{k}"
            E.append({"type": "fill", "t": td + 1, "client_id": f"c{k}", "slug": slug, "asset": "btc", "label": "Up", "token": f"t{k}",
                      "px": px, "shares": 20.0, "fee": 20 * 0.07 * px * (1 - px), "t_decide": td, "end": end, "tick": 0.01,
                      "p_model": 0.6, "mid": 0.5, "edge": 0.05})
            E.append({"type": "settle", "t": end + 5, "slug": slug, "outcome": "Up" if won else "Down"})
    for i in range(basis_n):
        E.append({"type": "basis", "t": 1, "slug": f"b{i}", "est": "Up", "official": "Up" if i >= basis_n * basis_bad else "Down"})
    return E


def reg(tmp):
    return gates.Registry(os.path.join(tmp, "reg.jsonl"))


def test_strong_edge_passes_and_noise_fails():
    with tempfile.TemporaryDirectory() as d:
        r = gates.evaluate(fake_entries(p_win=0.66, px=0.5), CFG, "h1", reg(d))
        assert r["verdict"] == "PASS", [g for g in r["gates"] if not g["pass"]]
    with tempfile.TemporaryDirectory() as d:
        r = gates.evaluate(fake_entries(p_win=0.5, px=0.5, seed=2), CFG, "h1", reg(d))
        assert r["verdict"] == "FAIL"
        names = {g["name"] for g in r["gates"] if not g["pass"]}
        assert {"stress_positive", "t_stat"} <= names


def test_each_gate_can_fail_alone():
    with tempfile.TemporaryDirectory() as d:
        r = gates.evaluate(fake_entries(p_win=0.66, causal=False), CFG, "h1", reg(d))
        assert {g["name"] for g in r["gates"] if not g["pass"]} >= {"no_lookahead"}
    with tempfile.TemporaryDirectory() as d:
        r = gates.evaluate(fake_entries(n_days=5, p_win=0.7), CFG, "h1", reg(d))
        assert not [g for g in r["gates"] if g["name"] == "sample"][0]["pass"]
    with tempfile.TemporaryDirectory() as d:
        r = gates.evaluate(fake_entries(p_win=0.66, basis_bad=0.2), CFG, "h1", reg(d))
        assert not [g for g in r["gates"] if g["name"] == "basis_risk"][0]["pass"]


def test_dsr_penalises_more_trials():
    import numpy as np
    r = np.random.default_rng(1).normal(0.001, 0.01, 60)
    a, _ = gates.dsr(r, 1, [])
    b, _ = gates.dsr(r, 50, list(np.random.default_rng(2).normal(0, 0.1, 50)))
    assert b < a


def test_registry_chain_tamper_detected():
    with tempfile.TemporaryDirectory() as d:
        g = reg(d)
        g.append("a", 0.1, 10); g.append("b", 0.2, 11)
        assert g.verify_chain() and set(g.trials()) == {"a", "b"}
        s = open(g.path).read().replace('"sr": 0.1', '"sr": 9.9')
        open(g.path, "w").write(s)
        assert not g.verify_chain()


def _doc(tmp, cap=100.0, expires=None, verdict="PASS"):
    op, wallet = Account.create(), Account.create().address
    h = approval.config_hash(CFG)
    rp = os.path.join(tmp, "gates.json")
    json.dump({"verdict": verdict, "config_hash": h}, open(rp, "w"))
    pl = approval.payload(h, wallet, cap, expires or time.time() + 3600, approval.file_hash(rp))
    return op, wallet, h, rp, approval.sign(pl, op.key)


def test_approval_roundtrip_and_refusals():
    with tempfile.TemporaryDirectory() as d:
        op, w, h, rp, doc = _doc(d)
        assert approval.verify(doc, op.address, h, w, 100, rp) == (True, "ok")
        assert not approval.verify(doc, Account.create().address, h, w, 100, rp)[0]       # wrong operator
        assert not approval.verify(doc, op.address, "x" * 64, w, 100, rp)[0]              # config changed
        assert not approval.verify(doc, op.address, h, Account.create().address, 100, rp)[0]
        assert not approval.verify(doc, op.address, h, w, 150, rp)[0]                     # cap above approved
        assert not approval.verify(doc, op.address, h, w, 100, rp, now=time.time() + 7200)[0]   # expired
        doc2 = json.loads(json.dumps(doc)); doc2["payload"]["cap_usd"] = 1e6
        assert not approval.verify(doc2, op.address, h, w, 100, rp)[0]                    # tampered payload
        json.dump({"verdict": "PASS", "config_hash": h, "extra": 1}, open(rp, "w"))
        assert not approval.verify(doc, op.address, h, w, 100, rp)[0]                     # report swapped


def test_approval_requires_pass_report():
    with tempfile.TemporaryDirectory() as d:
        op, w, h, rp, doc = _doc(d, verdict="FAIL")
        ok, why = approval.verify(doc, op.address, h, w, 100, rp)
        assert not ok and "PASS" in why


def test_config_hash_changes_with_strategy_not_with_sim():
    import copy
    c = copy.deepcopy(CFG); c["strategy"]["min_edge"] = 0.04
    assert approval.config_hash(c) != approval.config_hash(CFG)
    c = copy.deepcopy(CFG); c["sim"]["latency_ms"] = 1
    assert approval.config_hash(c) == approval.config_hash(CFG)
