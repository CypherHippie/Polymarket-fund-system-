"""Deterministic pre-trade risk check. Pure function, no I/O, no model in the path."""
from __future__ import annotations
import math
from dataclasses import dataclass


@dataclass(frozen=True)
class Limits:
    max_stake_usd: float
    max_open_exposure_usd: float
    max_daily_loss_usd: float
    max_daily_stake_usd: float
    max_trades_per_market: int
    max_spread: float
    min_depth_shares: float
    max_spot_age_s: float
    max_book_age_s: float
    min_spot_sources: int
    min_edge: float
    min_secs_to_close: float
    cap_usd: float | None = None

    @staticmethod
    def from_cfg(cfg, cap_usd=None):
        r, s = cfg["risk"], cfg["strategy"]
        return Limits(float(r["max_stake_usd"]), float(r["max_open_exposure_usd"]),
                      float(r["max_daily_loss_usd"]), float(r["max_daily_stake_usd"]),
                      int(r["max_trades_per_market"]), float(r["max_spread"]),
                      float(r["min_depth_shares"]), float(r["max_spot_age_s"]),
                      float(r["max_book_age_s"]), int(r["min_spot_sources"]),
                      float(s["min_edge"]), float(s["min_secs_to_close"]), cap_usd)


@dataclass
class RiskState:
    open_exposure: float = 0.0     # cost of unsettled positions + in-flight orders
    day_pnl: float = 0.0           # realized, UTC day
    day_stake: float = 0.0
    trades_in_market: int = 0
    cash: float = 0.0
    kill: bool = False
    halted: str | None = None      # geoblock / closed-only / reconcile failure etc.
    in_flight: bool = False
    spot_age: float = 0.0
    book_age: float = 0.0
    spot_sources: int = 1
    spread: float | None = 0.0
    depth: float = 0.0
    secs_to_close: float = 0.0
    edge: float = 0.0


def check(stake: float, shares: float, lim: Limits, st: RiskState) -> list[str]:
    """Return the list of violated limits; empty list == approved."""
    nums = [stake, shares, st.open_exposure, st.day_pnl, st.day_stake, st.cash, st.spot_age,
            st.book_age, st.depth, st.secs_to_close, st.edge]
    if any(not math.isfinite(x) for x in nums) or st.spread is None or not math.isfinite(st.spread):
        return ["non_finite_or_missing_input"]
    r = []
    if st.kill: r.append("kill_switch")
    if st.halted: r.append("halted:" + st.halted)
    if st.in_flight: r.append("order_in_flight")
    if stake <= 0 or shares <= 0: r.append("bad_size")
    if stake > lim.max_stake_usd: r.append("max_stake")
    if st.open_exposure + stake > lim.max_open_exposure_usd: r.append("max_open_exposure")
    if st.day_pnl <= -lim.max_daily_loss_usd: r.append("daily_loss")
    if st.day_stake + stake > lim.max_daily_stake_usd: r.append("daily_stake")
    if st.trades_in_market >= lim.max_trades_per_market: r.append("trades_per_market")
    if st.edge < lim.min_edge: r.append("min_edge")
    if st.secs_to_close < lim.min_secs_to_close: r.append("too_close_to_expiry")
    if st.spread > lim.max_spread: r.append("spread")
    if st.depth < lim.min_depth_shares: r.append("depth")
    if st.spot_age > lim.max_spot_age_s: r.append("stale_spot")
    if st.book_age > lim.max_book_age_s: r.append("stale_book")
    if st.spot_sources < lim.min_spot_sources: r.append("spot_sources")
    if stake > st.cash: r.append("cash")
    if lim.cap_usd is not None and st.open_exposure + stake > lim.cap_usd: r.append("wallet_cap")
    return r
