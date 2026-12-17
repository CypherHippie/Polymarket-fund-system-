"""Shared datatypes. Money/shares are floats in paper; the live adapter rounds with Decimal."""
from __future__ import annotations
from dataclasses import dataclass, field, asdict


@dataclass(frozen=True)
class FeeSchedule:
    rate: float = 0.07          # overridden by the recorded per-market schedule
    exponent: float = 1.0
    taker_only: bool = True
    enabled: bool = True

    def to_dict(self):
        return asdict(self)

    @staticmethod
    def from_dict(d):
        return FeeSchedule(float(d["rate"]), float(d.get("exponent", 1.0)),
                           bool(d.get("taker_only", True)), bool(d.get("enabled", True)))


@dataclass
class Market:
    slug: str
    asset: str                  # "btc" | "eth"
    start: float                # unix seconds, window open
    end: float                  # unix seconds, window close
    condition_id: str
    tokens: dict                # {"Up": token_id, "Down": token_id}
    fee: FeeSchedule
    tick: float = 0.01
    min_size: float = 5.0
    delay_ms: int = 150         # taker delay reported by the venue

    def token_label(self, token_id):
        for k, v in self.tokens.items():
            if v == token_id:
                return k
        raise KeyError(token_id)

    def to_event(self, t):
        return {"k": "market", "t": t, "slug": self.slug, "asset": self.asset,
                "start": self.start, "end": self.end, "cond": self.condition_id,
                "tokens": self.tokens, "fee": self.fee.to_dict(), "tick": self.tick,
                "min_size": self.min_size, "delay_ms": self.delay_ms}

    @staticmethod
    def from_event(e):
        return Market(e["slug"], e["asset"], float(e["start"]), float(e["end"]), e["cond"],
                      dict(e["tokens"]), FeeSchedule.from_dict(e["fee"]),
                      float(e.get("tick", 0.01)), float(e.get("min_size", 5.0)),
                      int(e.get("delay_ms", 150)))


@dataclass
class OrderReq:
    client_id: str
    market: str                 # slug
    token: str
    side: str                   # "BUY" (entries only; positions are held to resolution)
    price: float                # limit
    shares: float
    tif: str = "FAK"


@dataclass
class Ack:
    client_id: str
    order_id: str
    ok: bool
    reason: str = ""


@dataclass
class Fill:
    order_id: str
    client_id: str
    market: str
    token: str
    side: str
    price: float
    shares: float
    fee: float
    t: float
    tx: str = ""
