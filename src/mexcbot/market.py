"""Exchange market rules (tick size, lot size, minimums, fees) and rounding helpers.

All money math in the bot uses Decimal to avoid float rounding errors.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import ROUND_DOWN, ROUND_HALF_EVEN, ROUND_UP, Decimal
from typing import Any, Literal


def to_decimal(value: Any) -> Decimal:
    # str() first so floats like 0.1 become Decimal("0.1"), not 0.1000000000000000055...
    return value if isinstance(value, Decimal) else Decimal(str(value))


@dataclass(frozen=True)
class MarketInfo:
    symbol: str
    base: str
    quote: str
    tick_size: Decimal  # smallest price increment
    step_size: Decimal  # smallest amount increment
    min_amount: Decimal
    min_cost: Decimal  # minimum order value in quote currency
    maker_fee: Decimal
    taker_fee: Decimal

    @classmethod
    def from_ccxt(cls, market: dict[str, Any]) -> MarketInfo:
        precision = market["precision"]
        limits = market["limits"]
        return cls(
            symbol=market["symbol"],
            base=market["base"],
            quote=market["quote"],
            tick_size=to_decimal(precision["price"]),
            step_size=to_decimal(precision["amount"]),
            min_amount=to_decimal(limits["amount"]["min"] or 0),
            min_cost=to_decimal(limits["cost"]["min"] or 0),
            maker_fee=to_decimal(market.get("maker") or 0),
            taker_fee=to_decimal(market.get("taker") or 0),
        )

    def round_price(
        self, price: Decimal | float, direction: Literal["nearest", "down", "up"] = "nearest"
    ) -> Decimal:
        rounding = {"nearest": ROUND_HALF_EVEN, "down": ROUND_DOWN, "up": ROUND_UP}[direction]
        ticks = (to_decimal(price) / self.tick_size).to_integral_value(rounding=rounding)
        return (ticks * self.tick_size).normalize()

    def floor_amount(self, amount: Decimal | float) -> Decimal:
        """Round an amount down to the lot step, so we never order more than we can afford."""
        steps = (to_decimal(amount) / self.step_size).to_integral_value(rounding=ROUND_DOWN)
        return (steps * self.step_size).normalize()

    def meets_minimums(self, price: Decimal, amount: Decimal) -> bool:
        return amount >= self.min_amount and price * amount >= self.min_cost
