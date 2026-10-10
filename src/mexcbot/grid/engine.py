"""Pure grid state machine - no I/O, so the same logic runs in backtests, paper and live.

The grid is a ladder of price levels p0 < p1 < ... < pN. Each adjacent pair forms a *slot*
that cycles forever between two states:

    waiting to BUY  `amount` at p[k]     (holding quote)
    waiting to SELL that amount at p[k+1] (holding base)

Slots below the current price wait to buy, slots above wait to sell, so every resting
order sits on the correct side of the market. Each completed buy->sell earns one grid step.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from mexcbot.grid.levels import build_levels
from mexcbot.market import MarketInfo
from mexcbot.models import Fill, Side


class GridError(Exception):
    pass


@dataclass(frozen=True)
class OrderIntent:
    slot: int
    side: Side
    price: Decimal
    amount: Decimal


@dataclass
class Slot:
    index: int
    buy_price: Decimal
    sell_price: Decimal
    buy_amount: Decimal
    holding_base: bool = False
    sell_amount: Decimal = Decimal(0)  # net base held after fees
    cost: Decimal = Decimal(0)  # quote spent acquiring sell_amount, incl. fees

    def next_order(self) -> OrderIntent:
        if self.holding_base:
            return OrderIntent(self.index, Side.SELL, self.sell_price, self.sell_amount)
        return OrderIntent(self.index, Side.BUY, self.buy_price, self.buy_amount)


class GridEngine:
    def __init__(self, market: MarketInfo, levels: list[Decimal], quote_per_slot: Decimal, price: Decimal):
        if len(levels) < 3:
            raise GridError(f"need at least 3 levels, got {len(levels)} - widen the range or reduce spacing")
        self.market = market
        self.levels = levels
        self.quote_per_slot = quote_per_slot
        self.slots: list[Slot] = []
        for k, (lo, hi) in enumerate(zip(levels, levels[1:])):
            amount = market.floor_amount(quote_per_slot / lo)
            if not (market.meets_minimums(lo, amount) and market.meets_minimums(hi, amount)):
                raise GridError(
                    f"{market.symbol}: {quote_per_slot:.2f} {market.quote} per level is below the "
                    f"exchange minimum - add capital or use wider spacing"
                )
            self.slots.append(Slot(k, lo, hi, amount, holding_base=lo >= price))
        self.realized_profit = Decimal(0)
        self.round_trips = 0

    @classmethod
    def plan(
        cls,
        market: MarketInfo,
        price: Decimal,
        lower: Decimal,
        upper: Decimal,
        spacing_pct: Decimal,
        budget: Decimal,
        cost_buffer: Decimal = Decimal("0.003"),
    ) -> GridEngine:
        """Size the grid so buying the initial inventory plus all resting buys fits in `budget`.

        `cost_buffer` covers taker fee + slippage on the initial inventory purchase.
        """
        levels = build_levels(market, lower, upper, spacing_pct)
        buy_prices = levels[:-1]
        n_buy = sum(1 for p in buy_prices if p < price)
        # Inventory for a sell slot costs (quote_per_slot / p[k]) * price at today's price.
        inventory_factor = sum(price / p for p in buy_prices if p >= price) * (1 + cost_buffer)
        quote_per_slot = budget / (n_buy + inventory_factor)
        return cls(market, levels, quote_per_slot, price)

    @property
    def lower(self) -> Decimal:
        return self.levels[0]

    @property
    def upper(self) -> Decimal:
        return self.levels[-1]

    @property
    def base_required(self) -> Decimal:
        """Base inventory needed to place all initial sell orders."""
        return sum((s.buy_amount for s in self.slots if s.holding_base), Decimal(0))

    def assign_initial_inventory(self, avg_price: Decimal) -> None:
        """Mark inventory bought at `avg_price` as owned by the sell slots."""
        for s in self.slots:
            if s.holding_base:
                s.sell_amount = s.buy_amount
                s.cost = s.buy_amount * avg_price

    def to_dict(self) -> dict:
        return {
            "levels": [str(p) for p in self.levels],
            "quote_per_slot": str(self.quote_per_slot),
            "realized_profit": str(self.realized_profit),
            "round_trips": self.round_trips,
            "slots": [
                [s.index, str(s.buy_price), str(s.sell_price), str(s.buy_amount), s.holding_base, str(s.sell_amount), str(s.cost)]
                for s in self.slots
            ],
        }

    @classmethod
    def from_dict(cls, market: MarketInfo, data: dict) -> GridEngine:
        """Restore a saved engine exactly (no re-planning or minimum checks)."""
        engine = cls.__new__(cls)
        engine.market = market
        engine.levels = [Decimal(p) for p in data["levels"]]
        engine.quote_per_slot = Decimal(data["quote_per_slot"])
        engine.realized_profit = Decimal(data["realized_profit"])
        engine.round_trips = data["round_trips"]
        engine.slots = [
            Slot(i, Decimal(bp), Decimal(sp), Decimal(ba), hb, Decimal(sa), Decimal(c))
            for i, bp, sp, ba, hb, sa, c in data["slots"]
        ]
        return engine

    def open_orders(self) -> list[OrderIntent]:
        return [s.next_order() for s in self.slots]

    def on_fill(self, slot_index: int, fill: Fill) -> OrderIntent:
        """Flip the slot after its order filled and return the order that replaces it."""
        slot = self.slots[slot_index]
        fee_in_quote = fill.fee if fill.fee_currency == self.market.quote else fill.fee * fill.price

        if fill.side is Side.BUY:
            if slot.holding_base:
                raise GridError(f"slot {slot_index} got a buy fill while holding base")
            net_base = fill.amount - (fill.fee if fill.fee_currency == self.market.base else 0)
            slot.sell_amount = self.market.floor_amount(net_base)
            slot.cost = fill.price * fill.amount + (fee_in_quote if fill.fee_currency == self.market.quote else 0)
            slot.holding_base = True
        else:
            if not slot.holding_base:
                raise GridError(f"slot {slot_index} got a sell fill while holding quote")
            proceeds = fill.price * fill.amount - fee_in_quote
            self.realized_profit += proceeds - slot.cost
            self.round_trips += 1
            slot.holding_base = False
            slot.sell_amount = Decimal(0)
            slot.cost = Decimal(0)

        return slot.next_order()
