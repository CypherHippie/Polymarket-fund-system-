"""Taker fee model: fee = shares * rate * (p*(1-p))**exponent  (documented formula, exponent 1).
The rate is NOT hard-coded: the engine always uses the schedule recorded with the market."""
from .types import FeeSchedule


def fee_per_share(p: float, s: FeeSchedule) -> float:
    if not s.enabled or p <= 0.0 or p >= 1.0:
        return 0.0
    return s.rate * (p * (1.0 - p)) ** s.exponent


def fee_total(shares: float, p: float, s: FeeSchedule) -> float:
    return shares * fee_per_share(p, s)
