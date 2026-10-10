"""Live MEXC broker: real orders through ccxt.

Every order carries a client order id with the bot's prefix, so after a crash or restart
the bot can tell its own orders from ones you placed by hand; it never touches the latter.

Fill detection polls the exchange: any tracked order that is no longer open is fetched
once to learn whether it filled (-> Fill) or was cancelled outside the bot (-> lost).
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from collections import defaultdict
from decimal import Decimal
from typing import Any, Iterable

import ccxt.async_support as ccxt

from mexcbot.broker.base import BrokerError, InsufficientFunds, OrderRejected
from mexcbot.exchange import MexcClient
from mexcbot.market import to_decimal
from mexcbot.models import Candle, Fill, Side

log = logging.getLogger("broker.live")

CLIENT_ID_PREFIX = "mxbot"
DONE_STATUSES = ("canceled", "cancelled", "expired", "rejected")


def new_client_id() -> str:
    return f"{CLIENT_ID_PREFIX}{uuid.uuid4().hex[:24]}"


class LiveBroker:
    def __init__(self, client: MexcClient):
        self.client = client
        self.ex = client.exchange
        self._tracked: defaultdict[str, set[str]] = defaultdict(set)
        self._lost: defaultdict[str, list[str]] = defaultdict(list)

    def track(self, symbol: str, order_ids: Iterable[str]) -> None:
        """Register orders restored from saved state."""
        self._tracked[symbol].update(order_ids)

    # ----- orders ------------------------------------------------------------------------

    async def place_limit(self, symbol: str, side: Side, price: Decimal, amount: Decimal) -> str:
        client_id = new_client_id()
        try:
            order = await self.ex.create_order(
                symbol, "limit", side.value, float(amount), float(price), {"clientOrderId": client_id}
            )
        except ccxt.InsufficientFunds as e:
            raise InsufficientFunds(str(e)) from e
        except ccxt.InvalidOrder as e:
            raise OrderRejected(str(e)) from e
        except ccxt.NetworkError as e:
            # The order may or may not exist. If it does, the orphan sweep in poll_fills
            # cancels it (it is untracked), so the retry below can never double up.
            raise BrokerError(f"network error placing order, will retry: {e}") from e
        self._tracked[symbol].add(order["id"])
        return order["id"]

    async def cancel(self, symbol: str, order_id: str) -> Fill | None:
        try:
            order = await self.ex.cancel_order(order_id, symbol)
            if order.get("filled") is None:
                order = await self.ex.fetch_order(order_id, symbol)
        except ccxt.OrderNotFound:
            order = await self.ex.fetch_order(order_id, symbol)  # already filled or gone
        self._tracked[symbol].discard(order_id)
        return await self._fill_from(order) if to_decimal(order.get("filled") or 0) > 0 else None

    async def market(self, symbol: str, side: Side, amount: Decimal) -> Fill:
        params: dict[str, Any] = {"clientOrderId": new_client_id()}
        try:
            # Without a price ccxt sends MEXC a coin `quantity` (not a USDT amount), so we
            # receive exactly `amount` minus the fee, for buys and sells alike.
            order = await self.ex.create_order(symbol, "market", side.value, float(amount), None, params)
        except ccxt.InsufficientFunds as e:
            raise InsufficientFunds(str(e)) from e
        except ccxt.InvalidOrder as e:
            raise OrderRejected(str(e)) from e
        for _ in range(10):  # market orders fill at once, but the order record can lag
            order = await self.ex.fetch_order(order["id"], symbol)
            if order["status"] == "closed" or order["status"] in DONE_STATUSES:
                break
            await asyncio.sleep(0.5)
        if to_decimal(order.get("filled") or 0) <= 0:
            raise BrokerError(f"market {side.value} {amount} {symbol} did not fill: {order['status']}")
        return await self._fill_from(order, exact_fees=True)

    async def poll_fills(self, symbol: str) -> list[Fill]:
        open_orders = await self.ex.fetch_open_orders(symbol)
        open_ids = {o["id"] for o in open_orders}
        tracked = self._tracked[symbol]

        for o in open_orders:  # our orders the bot lost track of (e.g. a placement that timed out)
            if o["id"] not in tracked and str(o.get("clientOrderId") or "").startswith(CLIENT_ID_PREFIX):
                log.warning("%s: cancelling orphaned bot order %s", symbol, o["id"])
                try:
                    await self.ex.cancel_order(o["id"], symbol)
                except ccxt.OrderNotFound:
                    pass

        fills = []
        for order_id in list(tracked - open_ids):
            order = await self.ex.fetch_order(order_id, symbol)
            status = order["status"]
            if status == "open":
                continue  # the open-orders list lagged; check again next poll
            tracked.discard(order_id)
            if to_decimal(order.get("filled") or 0) > 0:
                fills.append(await self._fill_from(order))  # filled, or partly filled then cancelled
            else:
                self._lost[symbol].append(order_id)
        return fills

    async def lost_orders(self, symbol: str) -> list[str]:
        lost, self._lost[symbol] = self._lost[symbol], []
        return lost

    async def orphan_orders(self, symbol: str) -> list[dict]:
        """Open bot-prefixed orders that are not tracked (for start-up checks)."""
        return [
            o for o in await self.ex.fetch_open_orders(symbol)
            if o["id"] not in self._tracked[symbol] and str(o.get("clientOrderId") or "").startswith(CLIENT_ID_PREFIX)
        ]

    # ----- market data -------------------------------------------------------------------

    async def last_price(self, symbol: str) -> Decimal:
        return await self.client.fetch_last_price(symbol)

    async def daily_candles(self, symbol: str, count: int) -> list[Candle]:
        return await self.client.fetch_daily_candles(symbol, count)

    def now_ms(self) -> int:
        return int(time.time() * 1000)

    # ----- helpers -----------------------------------------------------------------------

    async def _fill_from(self, order: dict, exact_fees: bool = False) -> Fill:
        symbol = order["symbol"]
        market = self.client.markets[symbol]
        side = Side(order["side"])
        amount = to_decimal(order["filled"])
        price = to_decimal(order.get("average") or order["price"])
        fee, fee_currency = None, None
        if exact_fees:
            fee, fee_currency = await self._order_fees(symbol, order["id"], market.base, market.quote)
        if fee is None:
            # MEXC charges the fee in the received asset; maker orders use the maker rate.
            rate = market.maker_fee if order.get("type") == "limit" else market.taker_fee
            if side is Side.BUY:
                fee, fee_currency = amount * rate, market.base
            else:
                fee, fee_currency = amount * price * rate, market.quote
        ts = int(order.get("lastTradeTimestamp") or order.get("timestamp") or self.now_ms())
        return Fill(order["id"], symbol, side, price, amount, fee, fee_currency, ts)

    async def _order_fees(self, symbol: str, order_id: str, base: str, quote: str) -> tuple[Decimal | None, str | None]:
        """Actual commission from the order's trades (e.g. paid in MX with the fee discount)."""
        try:
            trades = await self.ex.fetch_my_trades(symbol, params={"orderId": order_id})
        except ccxt.BaseError as e:
            log.warning("%s: could not fetch fees for order %s: %s", symbol, order_id, e)
            return None, None
        totals: defaultdict[str, Decimal] = defaultdict(Decimal)
        for t in trades:
            if str(t.get("order")) == str(order_id) and t.get("fee") and t["fee"].get("cost") is not None:
                totals[t["fee"]["currency"]] += to_decimal(t["fee"]["cost"])
        if not totals:
            return None, None
        for currency in (base, quote):
            if currency in totals:
                return totals[currency], currency
        currency, cost = next(iter(totals.items()))
        return cost, currency
