"""Futures access for the short side: USDT transfers between Spot and Futures, and opening /
closing a short on a coin's USDT perpetual.

LiveFuturesBroker uses MEXC through ccxt (hedge position mode, isolated margin, market
orders). PaperFutures simulates the same thing for the twin and tests.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from dataclasses import dataclass
from decimal import ROUND_DOWN, Decimal
from typing import Protocol

import ccxt.async_support as ccxt

from mexcbot.broker.base import BrokerError, InsufficientFunds
from mexcbot.broker.live import CLIENT_ID_PREFIX
from mexcbot.market import to_decimal


def swap_symbol(spot_symbol: str) -> str:
    """'BTC/USDT' -> 'BTC/USDT:USDT' (the USDT-margined perpetual)."""
    return f"{spot_symbol}:USDT"


@dataclass(frozen=True)
class ShortFill:
    contracts: int
    price: Decimal
    fee: Decimal  # USDT


@dataclass(frozen=True)
class Position:
    contracts: int
    entry_price: Decimal


class FuturesBroker(Protocol):
    async def contract_size(self, symbol: str) -> Decimal: ...
    async def mark_price(self, symbol: str) -> Decimal: ...
    async def transfer_to_futures(self, amount: Decimal) -> None: ...
    async def transfer_to_spot(self, amount: Decimal) -> None: ...
    async def futures_free_usdt(self) -> Decimal: ...
    async def open_short(self, symbol: str, contracts: int, leverage: int) -> ShortFill: ...
    async def close_short(self, symbol: str, contracts: int, leverage: int) -> ShortFill: ...
    async def short_position(self, symbol: str) -> Position | None: ...
    def now_ms(self) -> int: ...


def cents(amount: Decimal) -> Decimal:
    return amount.quantize(Decimal("0.01"), rounding=ROUND_DOWN)


class LiveFuturesBroker:
    def __init__(self, api_key: str, secret: str):
        self.ex = ccxt.mexc({"apiKey": api_key, "secret": secret, "enableRateLimit": True,
                             "options": {"defaultType": "swap", "adjustForTimeDifference": True}})
        self._loaded = False

    async def _markets(self) -> None:
        """Load markets once - with adjustForTimeDifference this also measures the clock drift,
        so it must come before any signed request."""
        if not self._loaded:
            await self.ex.load_time_difference()  # market loading starts with a signed request
            await self.ex.load_markets()
            self._loaded = True

    async def close(self) -> None:
        await self.ex.close()

    async def contract_size(self, symbol: str) -> Decimal:
        await self._markets()
        return to_decimal(self.ex.market(swap_symbol(symbol))["contractSize"])

    async def mark_price(self, symbol: str) -> Decimal:
        ticker = await self.ex.fetch_ticker(swap_symbol(symbol))
        return to_decimal(ticker.get("markPrice") or ticker["last"])

    async def hedge_mode(self) -> bool:
        await self._markets()
        return bool((await self.ex.fetch_position_mode(swap_symbol("BTC/USDT")))["hedged"])

    async def transfer_to_futures(self, amount: Decimal) -> None:
        await self._transfer(amount, "spot", "swap")

    async def transfer_to_spot(self, amount: Decimal) -> None:
        await self._transfer(amount, "swap", "spot")

    async def _transfer(self, amount: Decimal, source: str, target: str) -> None:
        await self._markets()
        amount = cents(amount)
        if amount <= 0:
            return
        try:
            await self.ex.transfer("USDT", float(amount), source, target)
        except ccxt.InsufficientFunds as e:
            raise InsufficientFunds(str(e)) from e
        except ccxt.ExchangeError as e:
            raise BrokerError(f"transfer {amount} USDT {source}->{target} failed: {e}") from e

    async def futures_free_usdt(self) -> Decimal:
        await self._markets()
        balance = await self.ex.fetch_balance({"type": "swap"})
        return to_decimal((balance.get("free") or {}).get("USDT") or 0)

    async def open_short(self, symbol: str, contracts: int, leverage: int) -> ShortFill:
        return await self._market(symbol, "sell", contracts, leverage, reduce_only=False)

    async def close_short(self, symbol: str, contracts: int, leverage: int) -> ShortFill:
        # In hedge mode ccxt reads the side of a reduce-only order as the position's side:
        # "sell" + reduceOnly is MEXC's "close short" (2); "buy" would be "close long" (4).
        return await self._market(symbol, "sell", contracts, leverage, reduce_only=True)

    async def _market(self, symbol: str, side: str, contracts: int, leverage: int, reduce_only: bool) -> ShortFill:
        await self._markets()
        sym = swap_symbol(symbol)
        params = {"marginMode": "isolated", "leverage": leverage, "hedged": True,
                  "clientOrderId": f"{CLIENT_ID_PREFIX}{uuid.uuid4().hex[:20]}"}
        if reduce_only:
            params["reduceOnly"] = True
        try:
            order = await self.ex.create_order(sym, "market", side, contracts, None, params)
        except ccxt.InsufficientFunds as e:
            raise InsufficientFunds(str(e)) from e
        except ccxt.ExchangeError as e:
            raise BrokerError(f"futures {side} {contracts} {sym} failed: {e}") from e
        for _ in range(10):  # the order record can lag a moment behind the fill
            order = await self.ex.fetch_order(order["id"], sym)
            if order.get("filled"):
                break
            await asyncio.sleep(0.5)
        filled = int(to_decimal(order.get("filled") or 0))
        if filled <= 0:
            raise BrokerError(f"futures {side} {contracts} {sym} did not fill ({order.get('status')})")
        fee = order.get("fee") or {}
        fee_cost = to_decimal(fee.get("cost") or 0)
        if not fee_cost:
            size = await self.contract_size(symbol)
            fee_cost = filled * size * to_decimal(order.get("average") or order["price"]) * to_decimal(self.ex.market(sym)["taker"])
        return ShortFill(filled, to_decimal(order.get("average") or order["price"]), fee_cost)

    async def short_position(self, symbol: str) -> Position | None:
        await self._markets()
        for p in await self.ex.fetch_positions([swap_symbol(symbol)]):
            if p.get("side") == "short" and p.get("contracts"):
                return Position(int(to_decimal(p["contracts"])), to_decimal(p.get("entryPrice") or 0))
        return None

    def now_ms(self) -> int:
        return int(time.time() * 1000)


class PaperFutures:
    """Simulated futures account for the twin and tests: market fills at the given price
    with slippage and the MEXC taker fee; one isolated short per symbol."""

    def __init__(self, price_source, contract_sizes: dict[str, Decimal], taker_fee: Decimal = Decimal("0.0002"),
                 slippage: Decimal = Decimal("0.0005")):
        self.price_source = price_source  # async callable(symbol) -> Decimal
        self.sizes = contract_sizes
        self.taker_fee = taker_fee
        self.slippage = slippage
        self.free = Decimal(0)  # futures USDT not tied up in positions
        self.positions: dict[str, dict] = {}  # symbol -> {contracts, entry, margin}
        self.spot_transfers = Decimal(0)  # net USDT moved in from spot (for tests)

    def to_dict(self) -> dict:
        return {"free": str(self.free), "positions": {s: {k: str(v) for k, v in p.items()} for s, p in self.positions.items()}}

    def restore(self, data: dict) -> None:
        self.free = Decimal(data["free"])
        self.positions = {s: {k: Decimal(v) for k, v in p.items()} for s, p in data["positions"].items()}

    async def contract_size(self, symbol: str) -> Decimal:
        return self.sizes[symbol]

    async def mark_price(self, symbol: str) -> Decimal:
        return await self.price_source(symbol)

    async def transfer_to_futures(self, amount: Decimal) -> None:
        self.free += cents(amount)
        self.spot_transfers += cents(amount)

    async def transfer_to_spot(self, amount: Decimal) -> None:
        amount = cents(amount)
        if amount > self.free:
            raise InsufficientFunds(f"futures has {self.free}, asked {amount}")
        self.free -= amount
        self.spot_transfers -= amount

    async def futures_free_usdt(self) -> Decimal:
        return self.free

    async def open_short(self, symbol: str, contracts: int, leverage: int) -> ShortFill:
        price = await self.price_source(symbol) * (1 - self.slippage)
        notional = contracts * self.sizes[symbol] * price
        fee = notional * self.taker_fee
        margin = notional / leverage
        if margin + fee > self.free:
            raise InsufficientFunds(f"need {margin + fee} margin, have {self.free}")
        self.free -= margin + fee
        self.positions[symbol] = {"contracts": Decimal(contracts), "entry": price, "margin": margin}
        return ShortFill(contracts, price, fee)

    async def close_short(self, symbol: str, contracts: int, leverage: int) -> ShortFill:
        pos = self.positions.pop(symbol)
        price = await self.price_source(symbol) * (1 + self.slippage)
        size = self.sizes[symbol]
        pnl = pos["contracts"] * size * (pos["entry"] - price)
        fee = pos["contracts"] * size * price * self.taker_fee
        self.free += pos["margin"] + pnl - fee
        return ShortFill(int(pos["contracts"]), price, fee)

    def apply_funding(self, symbol: str, rate: Decimal, price: Decimal) -> None:
        """Positive rate: longs pay shorts."""
        pos = self.positions.get(symbol)
        if pos:
            self.free += pos["contracts"] * self.sizes[symbol] * price * rate

    async def short_position(self, symbol: str) -> Position | None:
        pos = self.positions.get(symbol)
        return Position(int(pos["contracts"]), pos["entry"]) if pos else None

    def now_ms(self) -> int:
        return int(time.time() * 1000)
