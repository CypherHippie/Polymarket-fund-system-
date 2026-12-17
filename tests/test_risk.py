import math
from hypothesis import given, strategies as st, settings
from pm.risk import Limits, RiskState, check

LIM = Limits(25, 75, 50, 400, 1, 0.06, 10, 3.0, 5.0, 1, 0.03, 15, cap_usd=100)
GOOD = dict(open_exposure=0, day_pnl=0, day_stake=0, trades_in_market=0, cash=500, kill=False, halted=None,
            in_flight=False, spot_age=0.1, book_age=0.1, spot_sources=1, spread=0.02, depth=100,
            secs_to_close=120, edge=0.05)

f = st.floats(-1e4, 1e4, allow_nan=False, allow_infinity=False)
pos = st.floats(0, 1e3, allow_nan=False, allow_infinity=False)


def test_baseline_is_approved_and_each_limit_bites():
    assert check(20, 40, LIM, RiskState(**GOOD)) == []
    cases = {"kill_switch": dict(kill=True), "halted:geo": dict(halted="geo"), "order_in_flight": dict(in_flight=True),
             "max_open_exposure": dict(open_exposure=60), "daily_loss": dict(day_pnl=-50),
             "daily_stake": dict(day_stake=390), "trades_per_market": dict(trades_in_market=1),
             "min_edge": dict(edge=0.02), "too_close_to_expiry": dict(secs_to_close=10),
             "spread": dict(spread=0.08), "depth": dict(depth=5), "stale_spot": dict(spot_age=4),
             "stale_book": dict(book_age=6), "spot_sources": dict(spot_sources=0), "cash": dict(cash=10)}
    for name, kw in cases.items():
        r = check(20, 40, LIM, RiskState(**{**GOOD, **kw}))
        assert name in r, (name, r)
    assert "max_stake" in check(26, 40, LIM, RiskState(**GOOD))
    assert "wallet_cap" in check(20, 40, LIM, RiskState(**{**GOOD, "open_exposure": 85, "cash": 500}))


@settings(max_examples=400)
@given(stake=pos, shares=pos, oe=pos, dpnl=f, dstake=pos, tim=st.integers(0, 3), cash=pos, kill=st.booleans(),
       sa=pos, ba=pos, spread=st.floats(0, 1), depth=pos, secs=pos, edge=f)
def test_approved_implies_all_invariants(stake, shares, oe, dpnl, dstake, tim, cash, kill, sa, ba, spread, depth, secs, edge):
    s = RiskState(open_exposure=oe, day_pnl=dpnl, day_stake=dstake, trades_in_market=tim, cash=cash, kill=kill,
                  spot_age=sa, book_age=ba, spread=spread, depth=depth, secs_to_close=secs, edge=edge)
    if check(stake, shares, LIM, s) == []:
        assert not kill and stake > 0 and shares > 0
        assert stake <= LIM.max_stake_usd and oe + stake <= LIM.max_open_exposure_usd
        assert oe + stake <= LIM.cap_usd and dstake + stake <= LIM.max_daily_stake_usd
        assert dpnl > -LIM.max_daily_loss_usd and tim < LIM.max_trades_per_market
        assert stake <= cash and edge >= LIM.min_edge and secs >= LIM.min_secs_to_close
        assert spread <= LIM.max_spread and depth >= LIM.min_depth_shares
        assert sa <= LIM.max_spot_age_s and ba <= LIM.max_book_age_s


@given(st.sampled_from([float("nan"), float("inf"), -float("inf")]), st.integers(0, 6))
def test_non_finite_inputs_always_rejected(bad, idx):
    kw = dict(GOOD)
    key = ["cash", "edge", "spot_age", "book_age", "depth", "secs_to_close", "open_exposure"][idx]
    kw[key] = bad
    assert check(20, 40, LIM, RiskState(**kw)) == ["non_finite_or_missing_input"]
    assert check(20, 40, LIM, RiskState(**{**GOOD, "spread": None})) == ["non_finite_or_missing_input"]


def test_kill_always_rejects():
    for stake in (0.01, 1, 25):
        assert "kill_switch" in check(stake, 10, LIM, RiskState(**{**GOOD, "kill": True}))
