"""Simulated exchange for paper trading and backtesting.

Fill rules are deliberately conservative: a limit order only fills when price trades
*through* it (strictly below a buy / above a sell), since touching a price doesn't
guarantee our place in the queue gets filled.
"""

from __future__ import annotations

import time
from collections import defaultdict
from dataclasses import dataclass
from decimal import Decimal

from mexcbot.broker.base import InsufficientFunds, OrderRejected
from mexcbot.exchange import MexcClient
from mexcbot.market import MarketInfo
from mexcbot.models import Candle, Fill, Side


@dataclass(frozen=True)
class PaperOrder:
    id: str
    symbol: str
    side: Side
    price: Decimal
    amount: Decimal
    # Float copy for fast matching. Exchange prices have few significant digits (<15),
    # so float comparisons order them exactly like the Decimals.
    price_f: float = 0.0


class PaperExchange:
    """Synchronous order book + balance simulator. Fees mimic MEXC spot: buys pay the
    fee in the received base asset, sells pay it in quote."""

    def __init__(
        self,
        markets: dict[str, MarketInfo],
        balances: dict[str, Decimal],
        slippage: Decimal = Decimal("0.0005"),
    ):
        self.markets = markets
        self.free: defaultdict[str, Decimal] = defaultdict(Decimal, balances)
        self.locked: defaultdict[str, Decimal] = defaultdict(Decimal)
        self.orders: dict[str, PaperOrder] = {}
        self.slippage = slippage
        self._next_id = 1

    def _new_id(self) -> int:
        self._next_id += 1
        return self._next_id - 1

    def to_dict(self) -> dict:
        return {
            "free": {k: str(v) for k, v in self.free.items()},
            "locked": {k: str(v) for k, v in self.locked.items()},
            "orders": [[o.id, o.symbol, o.side.value, str(o.price), str(o.amount)] for o in self.orders.values()],
            "next_id": self._next_id,
            "slippage": str(self.slippage),
        }

    @classmethod
    def from_dict(cls, markets: dict[str, MarketInfo], data: dict) -> PaperExchange:
        ex = cls(markets, {k: Decimal(v) for k, v in data["free"].items()}, Decimal(data["slippage"]))
        ex.locked.update({k: Decimal(v) for k, v in data["locked"].items()})
        for oid, symbol, side, price, amount in data["orders"]:
            ex.orders[oid] = PaperOrder(oid, symbol, Side(side), Decimal(price), Decimal(amount), float(price))
        ex._next_id = data["next_id"]
        return ex

    def total(self, asset: str) -> Decimal:
        return self.free[asset] + self.locked[asset]

    def place_limit(self, symbol: str, side: Side, price: Decimal, amount: Decimal) -> str:
        m = self.markets[symbol]
        if not m.meets_minimums(price, amount):
            raise OrderRejected(f"{symbol} {side.value} {amount} @ {price} below exchange minimums")
        asset, needed = (m.quote, price * amount) if side is Side.BUY else (m.base, amount)
        if self.free[asset] < needed:
            raise InsufficientFunds(f"need {needed} {asset}, have {self.free[asset]}")
        self.free[asset] -= needed
        self.locked[asset] += needed
        order_id = f"paper-{self._new_id()}"
        self.orders[order_id] = PaperOrder(order_id, symbol, side, price, amount, float(price))
        return order_id

    def cancel(self, order_id: str) -> None:
        order = self.orders.pop(order_id, None)
        if order is None:
            return
        m = self.markets[order.symbol]
        asset, locked = (
            (m.quote, order.price * order.amount) if order.side is Side.BUY else (m.base, order.amount)
        )
        self.locked[asset] -= locked
        self.free[asset] += locked

    def market(self, symbol: str, side: Side, amount: Decimal, ref_price: Decimal, ts_ms: int) -> Fill:
        m = self.markets[symbol]
        if side is Side.BUY:
            price = ref_price * (1 + self.slippage)
            cost = price * amount
            if self.free[m.quote] < cost:
                raise InsufficientFunds(f"need {cost} {m.quote}, have {self.free[m.quote]}")
            fee = amount * m.taker_fee
            self.free[m.quote] -= cost
            self.free[m.base] += amount - fee
            return Fill(f"paper-mkt-{self._new_id()}", symbol, side, price, amount, fee, m.base, ts_ms)

        price = ref_price * (1 - self.slippage)
        if self.free[m.base] < amount:
            raise InsufficientFunds(f"need {amount} {m.base}, have {self.free[m.base]}")
        fee = price * amount * m.taker_fee
        self.free[m.base] -= amount
        self.free[m.quote] += price * amount - fee
        return Fill(f"paper-mkt-{self._new_id()}", symbol, side, price, amount, fee, m.quote, ts_ms)

    def match(self, symbol: str, low: Decimal, high: Decimal, ts_ms: int) -> list[Fill]:
        """Fill resting orders that price traded through between `low` and `high`."""
        lo, hi = float(low), float(high)
        hit = [
            o for o in self.orders.values()
            if o.symbol == symbol and ((o.side is Side.BUY and lo < o.price_f) or (o.side is Side.SELL and hi > o.price_f))
        ]
        return [self._fill(o, ts_ms) for o in hit]

    def _fill(self, order: PaperOrder, ts_ms: int) -> Fill:
        del self.orders[order.id]
        m = self.markets[order.symbol]
        value = order.price * order.amount
        if order.side is Side.BUY:
            fee = order.amount * m.maker_fee
            self.locked[m.quote] -= value
            self.free[m.base] += order.amount - fee
            fee_currency = m.base
        else:
            fee = value * m.maker_fee
            self.locked[m.base] -= order.amount
            self.free[m.quote] += value - fee
            fee_currency = m.quote
        return Fill(order.id, order.symbol, order.side, order.price, order.amount, fee, fee_currency, ts_ms)


class PaperBroker:
    """Broker that simulates orders against live MEXC prices."""

    def __init__(self, client: MexcClient, exchange: PaperExchange):
        self.client = client
        self.exchange = exchange

    async def place_limit(self, symbol: str, side: Side, price: Decimal, amount: Decimal) -> str:
        return self.exchange.place_limit(symbol, side, price, amount)

    async def cancel(self, symbol: str, order_id: str) -> Fill | None:
        self.exchange.cancel(order_id)
        return None  # simulated orders only fill inside match()

    async def lost_orders(self, symbol: str) -> list[str]:
        return []

    async def market(self, symbol: str, side: Side, amount: Decimal) -> Fill:
        price = await self.client.fetch_last_price(symbol)
        return self.exchange.market(symbol, side, amount, price, self.now_ms())

    async def poll_fills(self, symbol: str) -> list[Fill]:
        price = await self.client.fetch_last_price(symbol)
        return self.exchange.match(symbol, price, price, self.now_ms())

    async def last_price(self, symbol: str) -> Decimal:
        return await self.client.fetch_last_price(symbol)

    async def daily_candles(self, symbol: str, count: int) -> list[Candle]:
        return await self.client.fetch_daily_candles(symbol, count)

    def now_ms(self) -> int:
        return int(time.time() * 1000)
