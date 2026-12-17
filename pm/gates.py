"""Validation gates + hash-chained trial registry (journal N for the deflated Sharpe)."""
from __future__ import annotations
import hashlib, json, math, os, time
import numpy as np
from scipy import stats
from .post import trades_from_ledger, basis_rate, brier, utc_day
import datetime as dt

EULER = 0.5772156649015329


class Registry:
    """Append-only, hash-chained. N = distinct config hashes ever evaluated."""

    def __init__(self, path):
        self.path = path

    def _rows(self):
        if not os.path.exists(self.path):
            return []
        return [json.loads(l) for l in open(self.path) if l.strip()]

    def verify_chain(self):
        prev = "0" * 64
        for r in self._rows():
            body = {k: v for k, v in r.items() if k != "h"}
            h = hashlib.sha256((prev + json.dumps(body, sort_keys=True)).encode()).hexdigest()
            if r.get("prev") != prev or r["h"] != h:
                return False
            prev = h
        return True

    def append(self, cfg_hash, daily_sharpe, n_trades):
        if not self.verify_chain():
            raise RuntimeError("registry chain broken: refusing to append")
        rows = self._rows()
        prev = rows[-1]["h"] if rows else "0" * 64
        body = {"cfg": cfg_hash, "sr": daily_sharpe, "n": n_trades, "t": int(time.time()), "prev": prev}
        h = hashlib.sha256((prev + json.dumps(body, sort_keys=True)).encode()).hexdigest()
        os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
        with open(self.path, "a") as f:
            f.write(json.dumps({**body, "h": h}) + "\n")

    def trials(self):
        latest = {}
        for r in self._rows():
            latest[r["cfg"]] = r["sr"]
        return latest        # cfg_hash -> latest daily SR


def stress_pnl(t, ticks):
    return (t["shares"] if t["won"] else 0.0) - t["shares"] * (t["px"] + ticks * t["tick"]) - 2.0 * t["fee"]


def daily_series(trades, pnl_key, bankroll, d0=None, d1=None):
    byday = {}
    for t in trades:
        byday[t["day"]] = byday.get(t["day"], 0.0) + t[pnl_key]
    if not byday:
        return []
    f = lambda s: dt.date.fromisoformat(s)
    a, b = f(d0 or min(byday)), f(d1 or max(byday))
    out, d = [], a
    while d <= b:
        out.append(byday.get(d.isoformat(), 0.0) / bankroll)
        d += dt.timedelta(days=1)
    return out


def sharpe(x):
    x = np.asarray(x, float)
    if len(x) < 2 or x.std(ddof=1) == 0:
        return 0.0
    return float(x.mean() / x.std(ddof=1))


def dsr(r, n_trials, trial_srs):
    r = np.asarray(r, float)
    T = len(r)
    if T < 3 or r.std(ddof=1) == 0:
        return 0.0, 0.0
    sr = sharpe(r)
    if n_trials <= 1:
        sr0 = 0.0
    else:
        v = float(np.var(trial_srs, ddof=1)) if len(trial_srs) >= 2 else 1.0 / (T - 1)
        sr0 = math.sqrt(v) * ((1 - EULER) * stats.norm.ppf(1 - 1.0 / n_trials)
                              + EULER * stats.norm.ppf(1 - 1.0 / (n_trials * math.e)))
    sk, ku = float(stats.skew(r)), float(stats.kurtosis(r, fisher=False))
    den = 1.0 - sk * sr + (ku - 1.0) / 4.0 * sr * sr
    if den <= 0:
        return 0.0, sr0
    return float(stats.norm.cdf((sr - sr0) * math.sqrt(T - 1) / math.sqrt(den))), sr0


def evaluate(entries, cfg, cfg_hash, registry: Registry, bankroll=None):
    bankroll = float(bankroll or cfg["sim"]["bankroll_usd"])
    ticks = float(cfg["sim"]["stress_slip_ticks"])
    tr = [t for t in trades_from_ledger(entries) if t["pnl"] is not None]
    for t in tr:
        t["spnl"] = stress_pnl(t, ticks)
        t["sret"] = t["spnl"] / (t["cost"] + t["fee"])
    days = sorted({t["day"] for t in tr})
    daily = daily_series(tr, "spnl", bankroll)
    sr_daily = sharpe(daily)
    registry.append(cfg_hash, sr_daily, len(tr))
    trials = registry.trials()
    G = []

    def gate(name, ok, detail):
        G.append({"name": name, "pass": bool(ok), "detail": detail})

    # 1 causality of the trade records (the replay itself also raises on time-travel)
    bad = [t["slug"] for t in tr if not (t["t_decide"] < t["end"] <= t["t_settle"] and t["t_fill"] >= t["t_decide"])]
    gate("no_lookahead", not bad and len(tr) > 0, f"{len(bad)} causality violations in {len(tr)} trades")
    gate("sample", len(tr) >= 100 and len(days) >= 14, f"{len(tr)} trades over {len(days)} days (need >=100 / >=14)")
    tot = sum(t["spnl"] for t in tr)
    gate("stress_positive", tot > 0, f"P&L at 2x fees + {ticks:g} tick slippage = {tot:.2f} USD")
    # holdout = last 30% of the calendar span
    if days:
        d0, d1 = dt.date.fromisoformat(days[0]), dt.date.fromisoformat(days[-1])
        span = (d1 - d0).days + 1
        cut = d1 - dt.timedelta(days=max(int(span * 0.3 + 0.999) - 1, 0))
        hold = daily_series([t for t in tr if t["day"] >= cut.isoformat()], "spnl", bankroll, cut.isoformat(), d1.isoformat())
        srh = sharpe(hold) * math.sqrt(365)
        gate("holdout_sharpe", len(hold) >= 3 and srh >= 0.5, f"last 30% ({len(hold)} d): annualised Sharpe {srh:.2f} (need >= 0.5)")
        wins = 0
        for i in range(6):
            lo = d0 + dt.timedelta(days=span * i / 6.0)
            hi = d0 + dt.timedelta(days=span * (i + 1) / 6.0)
            w = sum(t["spnl"] for t in tr if lo.isoformat() <= t["day"] < hi.isoformat() or (i == 5 and t["day"] >= lo.isoformat()))
            wins += w > 0
        gate("windows", wins >= 5, f"{wins}/6 windows profitable under stress (need >= 5)")
    else:
        gate("holdout_sharpe", False, "no trades")
        gate("windows", False, "no trades")
    if len(tr) >= 3:
        x = np.array([t["sret"] for t in tr])
        tstat = float(x.mean() / (x.std(ddof=1) / math.sqrt(len(x)))) if x.std(ddof=1) > 0 else 0.0
    else:
        tstat = 0.0
    gate("t_stat", tstat > 3, f"t = {tstat:.2f} on per-trade stressed returns (need > 3)")
    p, sr0 = dsr(daily, len(trials), [v for v in trials.values()])
    gate("deflated_sharpe", p >= 0.95, f"DSR {p:.3f} (need >= 0.95) with N={len(trials)} trials, SR0={sr0:.4f}, daily SR={sr_daily:.4f}")
    br = basis_rate(entries)
    gate("basis_risk", bool(br and br["n"] >= 100 and br["disagree"] <= 0.05),
         "no basis samples" if not br else f"our TWAP outcome disagreed with the official outcome {br['disagree']:.1%} of {br['n']} markets (need <= 5%, n >= 100)")
    verdict = "PASS" if all(g["pass"] for g in G) else "FAIL"
    return {"verdict": verdict, "config_hash": cfg_hash, "n_trials": len(trials), "gates": G,
            "stats": {"trades": len(tr), "days": len(days), "stress_pnl": tot, "tstat": tstat, "daily_sharpe": sr_daily,
                      "brier": brier(entries)}, "generated": int(time.time())}
