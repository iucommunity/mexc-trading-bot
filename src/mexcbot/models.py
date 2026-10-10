"""Core data types shared across the bot."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from enum import Enum


class Side(str, Enum):
    BUY = "buy"
    SELL = "sell"


@dataclass(frozen=True)
class Fill:
    order_id: str
    symbol: str
    side: Side
    price: Decimal
    amount: Decimal  # gross base amount traded
    fee: Decimal
    fee_currency: str
    timestamp_ms: int


@dataclass(frozen=True)
class Candle:
    timestamp_ms: int
    open: float
    high: float
    low: float
    close: float

    @classmethod
    def from_ccxt(cls, row: list) -> Candle:
        ts, o, h, l, c = row[:5]
        return cls(int(ts), float(o), float(h), float(l), float(c))
