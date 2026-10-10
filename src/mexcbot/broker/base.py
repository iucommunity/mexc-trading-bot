"""Broker interface: the only way strategies touch an exchange.

Implemented by the paper broker (simulated orders, live prices), the backtest broker
(simulated orders, historical prices) and the live broker (real MEXC orders).
"""

from __future__ import annotations

from decimal import Decimal
from typing import Protocol

from mexcbot.models import Candle, Fill, Side


class BrokerError(Exception):
    pass


class InsufficientFunds(BrokerError):
    pass


class OrderRejected(BrokerError):
    pass


class Broker(Protocol):
    async def place_limit(self, symbol: str, side: Side, price: Decimal, amount: Decimal) -> str:
        """Place a resting limit order; returns the order id."""

    async def cancel(self, symbol: str, order_id: str) -> None: ...

    async def market(self, symbol: str, side: Side, amount: Decimal) -> Fill:
        """Execute immediately at market (pays taker fee)."""

    async def poll_fills(self, symbol: str) -> list[Fill]:
        """Fills of our limit orders since the last poll."""

    async def last_price(self, symbol: str) -> Decimal: ...

    async def daily_candles(self, symbol: str, count: int) -> list[Candle]:
        """The most recent `count` *completed* daily candles (no look-ahead)."""

    def now_ms(self) -> int: ...
