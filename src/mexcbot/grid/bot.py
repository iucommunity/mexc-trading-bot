"""Grid lifecycle for one trading pair: start, react to fills, stop-loss, trail up.

Runs against any Broker, so the backtester, paper trader and live trader share this code.
The bot tracks its own quote/base sub-balance, because the exchange account is shared
with other pairs and the USDT reserve.
"""

from __future__ import annotations

import logging
from decimal import ROUND_UP, Decimal
from enum import Enum

from mexcbot.broker.base import Broker, BrokerError
from mexcbot.config import GridSettings
from mexcbot.grid.engine import GridEngine, OrderIntent
from mexcbot.grid.levels import auto_range
from mexcbot.market import MarketInfo
from mexcbot.models import Fill, Side

HOUR_MS = 60 * 60 * 1000


class GridState(str, Enum):
    NEW = "new"
    RUNNING = "running"
    STOPPED = "stopped"


class GridBot:
    def __init__(
        self,
        symbol: str,
        market: MarketInfo,
        settings: GridSettings,
        budget: Decimal,
        broker: Broker,
    ):
        self.symbol = symbol
        self.market = market
        self.settings = settings
        self.broker = broker
        self.log = logging.getLogger(f"grid.{symbol}")

        self.state = GridState.NEW
        self.engine: GridEngine | None = None
        self.orders: dict[str, int] = {}  # order id -> slot index
        self.pending: dict[int, OrderIntent] = {}  # orders that failed to place, retried each step

        self.initial_budget = budget
        self.quote = budget  # this grid's USDT
        self.base = Decimal(0)  # this grid's coins
        self._retired_profit = Decimal(0)  # round-trip profit of engines replaced by rebuilds
        self._retired_round_trips = 0
        self.stop_losses = 0
        self.rebuilds = 0
        self.stopped_at_ms: int | None = None
        self.last_price: Decimal | None = None

    # ----- lifecycle -------------------------------------------------------------------

    async def start(self) -> None:
        price = await self.broker.last_price(self.symbol)
        self.last_price = price
        r = self.settings.range
        candles = await self.broker.daily_candles(self.symbol, r.atr_period + 1)
        lower, upper = auto_range(price, candles, r.atr_period, r.atr_multiplier, r.min_pct, r.max_pct)

        engine = GridEngine.plan(
            self.market, price, lower, upper, self.settings.spacing_pct, budget=self.equity(price)
        )
        await self._buy_inventory(engine)
        self.engine = engine
        self.state = GridState.RUNNING
        self.stopped_at_ms = None

        self.log.info(
            "grid started @ %s: %s levels %s..%s, %.2f %s per level, stop-loss below %s",
            price, len(engine.levels), engine.lower, engine.upper,
            engine.quote_per_slot, self.market.quote, self.market.round_price(self.stop_price),
        )
        for intent in engine.open_orders():
            await self._place(intent)

    async def step(self) -> None:
        """One iteration: process fills, retry failed orders, check breakouts."""
        if self.state is GridState.STOPPED:
            await self._maybe_restart()
            return
        if self.state is not GridState.RUNNING:
            return

        for fill in await self.broker.poll_fills(self.symbol):
            await self._on_fill(fill)

        for intent in list(self.pending.values()):
            await self._place(intent)

        price = await self.broker.last_price(self.symbol)
        self.last_price = price
        if price < self.stop_price:
            await self._stop_loss(price)
        elif self.settings.trail_up and price > self.trail_trigger_price:
            await self._trail_up(price)

    # ----- events ----------------------------------------------------------------------

    async def _on_fill(self, fill: Fill) -> None:
        slot = self.orders.pop(fill.order_id, None)
        if slot is None:
            self.log.warning("fill for unknown order %s ignored", fill.order_id)
            return
        self._apply_fill(fill)
        profit_before = self.engine.realized_profit
        next_intent = self.engine.on_fill(slot, fill)
        if fill.side is Side.SELL:
            self.log.info(
                "round trip slot %d: %+.4f %s (grid profit %.4f)",
                slot, self.engine.realized_profit - profit_before, self.market.quote, self.grid_profit,
            )
        else:
            self.log.debug("buy filled slot %d @ %s", slot, fill.price)
        await self._place(next_intent)

    async def _stop_loss(self, price: Decimal) -> None:
        self.log.warning(
            "STOP-LOSS: price %s fell below %s - selling all %s",
            price, self.market.round_price(self.stop_price), self.market.base,
        )
        await self._cancel_all()
        await self._sell_all_base()
        self._retire_engine()
        self.stop_losses += 1
        self.state = GridState.STOPPED
        self.stopped_at_ms = self.broker.now_ms()

    async def _trail_up(self, price: Decimal) -> None:
        self.log.info("price %s broke above %s - re-centring grid", price, self.engine.upper)
        await self._cancel_all()
        self._retire_engine()
        self.rebuilds += 1
        self.state = GridState.NEW  # if start() fails, the runner retries it
        await self.start()

    async def _maybe_restart(self) -> None:
        hours = self.settings.restart_after_stop_hours
        if hours is None or self.stopped_at_ms is None:
            return
        if self.broker.now_ms() - self.stopped_at_ms >= hours * HOUR_MS:
            self.log.info("cooldown of %sh after stop-loss elapsed - restarting grid", hours)
            self.rebuilds += 1
            self.state = GridState.NEW
            await self.start()

    # ----- helpers ---------------------------------------------------------------------

    @property
    def stop_price(self) -> Decimal:
        return self.engine.lower * (1 - self.settings.stop_loss_pct / 100)

    @property
    def trail_trigger_price(self) -> Decimal:
        # One extra grid step above the top, so every sell order has already filled.
        return self.engine.upper * (1 + self.settings.spacing_pct / 100)

    @property
    def grid_profit(self) -> Decimal:
        """Realized profit from completed round trips, across all rebuilds."""
        return self._retired_profit + (self.engine.realized_profit if self.engine else 0)

    @property
    def round_trips(self) -> int:
        return self._retired_round_trips + (self.engine.round_trips if self.engine else 0)

    def equity(self, price: Decimal) -> Decimal:
        return self.quote + self.base * price

    def pnl(self, price: Decimal) -> Decimal:
        return self.equity(price) - self.initial_budget

    def summary(self) -> str:
        price = self.last_price or Decimal(0)
        pnl = self.pnl(price)
        return (
            f"{self.symbol} [{self.state.value}] price={price} equity={self.equity(price):.2f} "
            f"pnl={pnl:+.2f} ({pnl / self.initial_budget * 100:+.2f}%) grid_profit={self.grid_profit:.2f} "
            f"round_trips={self.round_trips} rebuilds={self.rebuilds} stop_losses={self.stop_losses} "
            f"open_orders={len(self.orders)}"
        )

    async def _buy_inventory(self, engine: GridEngine) -> None:
        needed = engine.base_required - self.base
        if needed <= 0:
            engine.assign_initial_inventory(self.last_price)
            return
        # MEXC charges the buy fee in the received coin, so buy a bit extra to cover it.
        gross = needed / (1 - self.market.taker_fee)
        amount = (gross / self.market.step_size).to_integral_value(ROUND_UP) * self.market.step_size
        fill = await self.broker.market(self.symbol, Side.BUY, amount)
        self._apply_fill(fill)
        engine.assign_initial_inventory(fill.price)
        self.log.info("bought %s %s inventory @ %s", amount, self.market.base, fill.price)

    async def _sell_all_base(self) -> None:
        amount = self.market.floor_amount(self.base)
        if amount <= 0 or not self.market.meets_minimums(self.last_price, amount):
            return
        fill = await self.broker.market(self.symbol, Side.SELL, amount)
        self._apply_fill(fill)
        self.log.info("sold %s %s @ %s", amount, self.market.base, fill.price)

    async def _place(self, intent: OrderIntent) -> None:
        try:
            order_id = await self.broker.place_limit(self.symbol, intent.side, intent.price, intent.amount)
        except BrokerError as e:
            if intent.slot not in self.pending:
                self.log.warning("order for slot %d failed, will retry: %s", intent.slot, e)
            self.pending[intent.slot] = intent
            return
        self.pending.pop(intent.slot, None)
        self.orders[order_id] = intent.slot

    async def _cancel_all(self) -> None:
        for order_id in list(self.orders):
            await self.broker.cancel(self.symbol, order_id)
        self.orders.clear()
        self.pending.clear()

    def _retire_engine(self) -> None:
        self._retired_profit += self.engine.realized_profit
        self._retired_round_trips += self.engine.round_trips
        self.engine = None

    def _apply_fill(self, fill: Fill) -> None:
        value = fill.price * fill.amount
        if fill.side is Side.BUY:
            self.quote -= value
            self.base += fill.amount
        else:
            self.quote += value
            self.base -= fill.amount
        if fill.fee_currency == self.market.base:
            self.base -= fill.fee
        else:
            self.quote -= fill.fee
