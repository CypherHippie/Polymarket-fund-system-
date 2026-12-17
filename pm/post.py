"""Post-trade: append-only ledger, trade reconstruction, reconciliation, reports, demotion."""
from __future__ import annotations
import csv, json, math, os, datetime as dt
from collections import defaultdict


class Ledger:
    def __init__(self, path):
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        self.path = path
        self.f = open(path, "a", buffering=1)

    def write(self, **e):
        self.f.write(json.dumps(e, separators=(",", ":"), sort_keys=True) + "\n")

    def close(self):
        self.f.close()


def load(path):
    out = []
    with open(path) as f:
        for line in f:
            line = line.strip()
            if line:
                out.append(json.loads(line))
    return out


def utc_day(t):
    return dt.datetime.fromtimestamp(t, dt.timezone.utc).strftime("%Y-%m-%d")


def trades_from_ledger(entries):
    fills, settles = {}, {}
    for e in entries:
        if e["type"] == "fill":
            tr = fills.get(e["client_id"])
            if tr is None:
                tr = fills[e["client_id"]] = dict(
                    client_id=e["client_id"], slug=e["slug"], asset=e["asset"], label=e["label"],
                    token=e["token"], t_decide=e["t_decide"], t_fill=e["t"], end=e["end"], tick=e["tick"],
                    p_model=e["p_model"], mid=e["mid"], edge=e["edge"], shares=0.0, cost=0.0, fee=0.0,
                    fee_rate=e.get("fee_rate"))
            tr["shares"] += e["shares"]
            tr["cost"] += e["shares"] * e["px"]
            tr["fee"] += e["fee"]
        elif e["type"] == "settle":
            settles[e["slug"]] = (e["outcome"], e["t"])
    out = []
    for tr in sorted(fills.values(), key=lambda x: x["t_fill"]):
        tr["px"] = tr["cost"] / tr["shares"]
        tr["day"] = utc_day(tr["t_fill"])
        s = settles.get(tr["slug"])
        tr["outcome"], tr["t_settle"] = (s if s else (None, None))
        if s:
            tr["won"] = tr["label"] == s[0]
            tr["pnl"] = (tr["shares"] if tr["won"] else 0.0) - tr["cost"] - tr["fee"]
        else:
            tr["won"], tr["pnl"] = None, None
        out.append(tr)
    return out


def expected_state(entries, deposit):
    cash = float(deposit)
    pos = defaultdict(float)
    slug_tokens = defaultdict(set)
    for e in entries:
        if e["type"] == "fill":
            cash -= e["shares"] * e["px"] + e["fee"]
            pos[e["token"]] += e["shares"]
            slug_tokens[e["slug"]].add(e["token"])
        elif e["type"] == "payout":
            cash += e["amount"]
            for tok in slug_tokens.get(e["slug"], ()):
                pos.pop(tok, None)
    return cash, {k: v for k, v in pos.items() if v > 1e-9}


def reconcile(entries, deposit, balance, positions, tol_usd=0.5, tol_sh=0.01):
    cash, pos = expected_state(entries, deposit)
    diffs = []
    if abs(cash - balance) > tol_usd:
        diffs.append(f"cash expected {cash:.4f} actual {balance:.4f}")
    for tok in set(pos) | set(positions):
        a, b = pos.get(tok, 0.0), positions.get(tok, 0.0)
        if abs(a - b) > tol_sh:
            diffs.append(f"position {tok[:10]} expected {a:.4f} actual {b:.4f}")
    return {"ok": not diffs, "diffs": diffs, "expected_cash": cash}


def brier(entries):
    cal = [e for e in entries if e["type"] == "calib"]
    if not cal:
        return None
    m = sum((e["p_up"] - e["up"]) ** 2 for e in cal) / len(cal)
    mk = [e for e in cal if e.get("mid_up") is not None]
    k = sum((e["mid_up"] - e["up"]) ** 2 for e in mk) / len(mk) if mk else None
    return {"n": len(cal), "model": m, "market": k}


def basis_rate(entries):
    b = [e for e in entries if e["type"] == "basis"]
    if not b:
        return None
    return {"n": len(b), "disagree": sum(1 for e in b if e["est"] != e["official"]) / len(b)}


def report(entries):
    tr = [t for t in trades_from_ledger(entries) if t["pnl"] is not None]
    by_day, by_asset = defaultdict(float), defaultdict(float)
    for t in tr:
        by_day[t["day"]] += t["pnl"]
        by_asset[t["asset"]] += t["pnl"]
    n = len(tr)
    return {
        "settled_trades": n,
        "pnl": sum(t["pnl"] for t in tr),
        "fees": sum(t["fee"] for t in tr),
        "stake": sum(t["cost"] + t["fee"] for t in tr),
        "win_rate": (sum(1 for t in tr if t["won"]) / n) if n else None,
        "avg_edge_predicted": (sum(t["edge"] for t in tr) / n) if n else None,
        "avg_pnl_per_share": (sum(t["pnl"] for t in tr) / sum(t["shares"] for t in tr)) if n else None,
        "by_day": dict(sorted(by_day.items())), "by_asset": dict(by_asset),
        "brier": brier(entries), "basis": basis_rate(entries),
    }


def write_csv(entries, path):
    tr = trades_from_ledger(entries)
    cols = ["day", "slug", "asset", "label", "t_decide", "t_fill", "shares", "px", "fee", "p_model",
            "mid", "edge", "outcome", "won", "pnl"]
    with open(path, "w", newline="") as f:
        w = csv.DictWriter(f, cols, extrasaction="ignore")
        w.writeheader()
        for t in tr:
            w.writerow(t)


def demotion_reasons(entries, max_drawdown_usd, max_consecutive_losses):
    tr = [t for t in trades_from_ledger(entries) if t["pnl"] is not None]
    tr.sort(key=lambda t: t["t_settle"])
    peak = eq = dd = 0.0
    streak = worst = 0
    for t in tr:
        eq += t["pnl"]
        peak = max(peak, eq)
        dd = max(dd, peak - eq)
        streak = streak + 1 if t["pnl"] < 0 else 0
        worst = max(worst, streak)
    r = []
    if dd >= max_drawdown_usd: r.append(f"drawdown {dd:.2f} >= {max_drawdown_usd}")
    if worst >= max_consecutive_losses: r.append(f"loss streak {worst} >= {max_consecutive_losses}")
    return r
