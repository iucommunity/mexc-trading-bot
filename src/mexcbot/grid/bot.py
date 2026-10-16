"""Grid lifecycle for one trading pair: start, react to fills, stop-loss, trail up, trend filter.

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
from mexcbot.indicators import sma_close
from mexcbot.market import MarketInfo
from mexcbot.models import Fill, Side

HOUR_MS = 60 * 60 * 1000
DAY_MS = 24 * HOUR_MS


class GridState(str, Enum):
    NEW = "new"
    RUNNING = "running"
    WAITING = "waiting"  # flat in USDT until the trend filter allows a start
    STOPPED = "stopped"  # after a stop-loss, or the manual kill switch
    PAUSED = "paused"  # orders cancelled by hand, coins kept; waits for resume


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
        self.buys_paused = False

        self.initial_budget = budget
        self.quote = budget  # this grid's USDT
        self.base = Decimal(0)  # this grid's coins
        self._retired_profit = Decimal(0)  # round-trip profit of engines replaced by rebuilds
        self._retired_round_trips = 0
        # Coins kept when a grid is replaced keep what they really cost, so their open result
        # stays unrealized until they are sold (a new grid books them at today's price).
        self._coin_cost: Decimal | None = None  # cost of coins held while no grid runs (None: unknown)
        self._carry: dict[int, Decimal] = {}  # per holding slot: real cost above the grid's own cost
        self.stop_losses = 0
        self.trend_exits = 0
        self.rebuilds = 0
        self.stopped_at_ms: int | None = None
        self.manual_stop = False  # set by the kill switch: no automatic restart until resume
        self.adopted_value = Decimal(0)  # value of handed-over coins, part of initial_budget
        self.last_price: Decimal | None = None
        self._trend_cache: tuple[int, bool] | None = None  # (day number, uptrend?)
        self._uptrend: bool | None = None  # hysteresis state, None until first evaluated
        self._trend_sma: Decimal | None = None  # the average behind the last trend decision
        # Drained by the runner: fills for the trade journal, notable events for logs/alerts.
        self.journal: list[Fill] = []
        self.events: list[tuple[int, str, str]] = []

    # ----- lifecycle -------------------------------------------------------------------

    async def start(self) -> None:
        price = await self.broker.last_price(self.symbol)
        self.last_price = price
        if not await self.trend_ok():
            if self.state is not GridState.WAITING:
                self._event("waiting", f"price is below its {self.settings.trend.sma_days}-day average - "
                                       f"waiting in {self.market.quote} for an uptrend")
            if self.base > 0:
                await self._sell_all_base()
            self.state = GridState.WAITING
            return

        r = self.settings.range
        if r.mode == "fixed":
            lower, upper = price * (1 - r.down_pct / 100), price * (1 + r.up_pct / 100)
        else:
            candles = await self.broker.daily_candles(self.symbol, r.atr_period + 1)
            lower, upper = auto_range(price, candles, r.atr_period, r.atr_multiplier, r.min_pct, r.max_pct)

        engine = GridEngine.plan(
            self.market, price, lower, upper, self.settings.spacing_pct, budget=self.equity(price)
        )
        coins, cost = self.base, self._coin_cost
        await self._rebalance_inventory(engine, price)
        self.engine = engine
        self._carry_cost_over(coins, cost)
        self.state = GridState.RUNNING
        self.stopped_at_ms = None
        self.buys_paused = False

        self._event("grid_started", (
            f"grid started @ {price}: {len(engine.levels)} levels {engine.lower}..{engine.upper}, "
            f"{engine.quote_per_slot:.2f} {self.market.quote} per level, "
            f"stop-loss below {self.market.round_price(self.stop_price)}"
        ))
        for intent in engine.open_orders():
            await self._place(intent)

    async def step(self) -> None:
        """One iteration: process fills, retry failed orders, check breakouts and trend."""
        if self.state is GridState.STOPPED:
            await self._maybe_restart()
            return
        if self.state is GridState.WAITING:
            self.last_price = await self.broker.last_price(self.symbol)
            if await self.trend_ok():
                self._event("uptrend", f"price is back above its {self.settings.trend.sma_days}-day average - starting grid")
                await self.start()
            return
        if self.state is not GridState.RUNNING:
            return

        for fill in await self.broker.poll_fills(self.symbol):
            await self._on_fill(fill)

        for order_id in await self.broker.lost_orders(self.symbol):
            slot = self.orders.pop(order_id, None)
            if slot is not None:
                self._event("order_lost", f"order {order_id} for slot {slot} was cancelled outside the bot - replacing it")
                self.pending[slot] = self.engine.slots[slot].next_order()

        for intent in list(self.pending.values()):
            await self._place(intent)

        price = await self.broker.last_price(self.symbol)
        self.last_price = price
        if price < self.stop_price:
            await self._stop_loss(price)
        elif self.settings.trail_up and price > self.trail_trigger_price:
            self.log.info("price %s broke above %s - re-centring grid", price, self.engine.upper)
            await self._rebuild()
        else:
            await self._apply_trend_filter()

    # ----- events ----------------------------------------------------------------------

    async def _on_fill(self, fill: Fill, place_next: bool = True) -> None:
        slot = self.orders.pop(fill.order_id, None)
        if slot is None:
            self.log.warning("fill for unknown order %s ignored", fill.order_id)
            return
        self._apply_fill(fill)
        if fill.side is Side.SELL:
            self._carry.pop(slot, None)  # coins kept from an earlier grid are sold: their result is realized
        profit_before = self.engine.realized_profit
        next_intent = self.engine.on_fill(slot, fill)
        if fill.side is Side.SELL:
            self.log.info(
                "round trip slot %d: %+.4f %s (grid profit %.4f)",
                slot, self.engine.realized_profit - profit_before, self.market.quote, self.grid_profit,
            )
        else:
            self.log.debug("buy filled slot %d @ %s", slot, fill.price)
        if place_next:
            await self._place(next_intent)

    async def _stop_loss(self, price: Decimal) -> None:
        self._event("stop_loss", f"STOP-LOSS: price {price} fell below "
                    f"{self.market.round_price(self.stop_price)} - selling all {self.market.base}", logging.WARNING)
        await self._go_flat()
        self.stop_losses += 1
        self.state = GridState.STOPPED
        self.stopped_at_ms = self.broker.now_ms()

    async def _maybe_restart(self) -> None:
        hours = self.settings.restart_after_stop_hours
        if self.manual_stop or hours is None or self.stopped_at_ms is None:
            return
        if self.broker.now_ms() - self.stopped_at_ms >= hours * HOUR_MS:
            self.log.info("cooldown of %sh after stop-loss elapsed - restarting grid", hours)
            self.rebuilds += 1
            self.state = GridState.NEW  # if start() fails, the runner retries it
            await self.start()

    async def _apply_trend_filter(self) -> None:
        trend = self.settings.trend
        if not trend.enabled or trend.on_downtrend == "ignore":
            return
        uptrend = await self.trend_ok()
        crash = trend.crash_exit_pct
        if uptrend and crash and self._trend_sma and self.last_price < self._trend_sma * (1 - crash / 100):
            # A fast fall: don't keep buying all the way down to the stop-loss while waiting
            # for the daily close. The trend counts as down until a daily close says otherwise.
            self._event("crash_exit", f"price {self.last_price} fell {crash}% below its {trend.sma_days}-day "
                                      f"average ({self.market.round_price(self._trend_sma)}) during the day",
                        logging.WARNING)
            self._uptrend = False
            self._trend_cache = (self.broker.now_ms() // DAY_MS, False)
            uptrend = False
        if uptrend and self.buys_paused:
            self.log.info("price is back above its %d-day average - rebuilding grid", trend.sma_days)
            await self._rebuild()
        elif not uptrend and not self.buys_paused:
            if trend.on_downtrend == "exit":
                self._event("trend_exit", f"price fell below its {trend.sma_days}-day average - exiting to {self.market.quote}")
                await self._go_flat()
                self.trend_exits += 1
                self.state = GridState.WAITING
            else:
                self.log.info("price fell below its %d-day average - pausing new buys", trend.sma_days)
                await self._pause_buys()

    async def _pause_buys(self) -> None:
        for order_id, slot in list(self.orders.items()):
            if not self.engine.slots[slot].holding_base:  # this slot's resting order is a buy
                fill = await self.broker.cancel(self.symbol, order_id)
                if fill:  # it filled before the cancel landed: keep the coins, sell them later
                    await self._on_fill(fill)
                else:
                    del self.orders[order_id]
        self.pending = {k: v for k, v in self.pending.items() if v.side is Side.SELL}
        self.buys_paused = True

    async def _rebuild(self) -> None:
        await self._cancel_all()
        self._retire_engine(keep_coins=True)
        self.rebuilds += 1
        self.state = GridState.NEW  # if start() fails, the runner retries it
        await self.start()

    async def _go_flat(self) -> None:
        await self._cancel_all()
        await self._sell_all_base()
        self._retire_engine()
        self.buys_paused = False

    # ----- manual controls (Telegram commands) -------------------------------------------

    async def pause(self) -> str:
        """Cancel this grid's orders but keep its coins. Nothing trades until resume()."""
        if self.state is GridState.PAUSED:
            return f"{self.symbol}: already paused"
        await self._cancel_all()
        if self.engine:
            self._retire_engine(keep_coins=True)
        self.buys_paused = False
        self.state = GridState.PAUSED
        self._event("paused", f"paused by command: orders cancelled, holding {self.base} {self.market.base}")
        return f"{self.symbol}: paused, holding {self.base} {self.market.base} and {self.quote:.2f} {self.market.quote}"

    async def halt(self) -> str:
        """Kill switch: cancel all orders and sell this grid's coins to USDT; stay stopped."""
        if self.engine or self.orders:
            await self._cancel_all()
        if self.base > 0:
            self.last_price = await self.broker.last_price(self.symbol)
            await self._sell_all_base()
        if self.engine:
            self._retire_engine()
        self.buys_paused = False
        self.manual_stop = True
        self.state = GridState.STOPPED
        self.stopped_at_ms = self.broker.now_ms()
        self._event("halted", f"kill switch: all orders cancelled, sold to {self.market.quote}", logging.WARNING)
        return f"{self.symbol}: stopped, {self.quote:.2f} {self.market.quote} (dust {self.base} {self.market.base})"

    def adopt(self, coins: Decimal, price: Decimal) -> str:
        """Take over coins the user already holds; they count at today's price as capital."""
        self.base += coins
        self.initial_budget += coins * price
        self.adopted_value += coins * price
        self._event("coins_adopted", f"took over {coins} {self.market.base} (~{coins * price:.2f} "
                                     f"{self.market.quote}); budget now {self.initial_budget:.2f}")
        return f"{self.symbol}: took over {coins} {self.market.base}"

    async def add_capital(self, amount: Decimal) -> str:
        """Give this grid more USDT. A running grid keeps its range and its coins - nothing is
        sold - and every level grows by the same USDT: resting buys are re-placed bigger, and
        levels holding coins buy back more after their next sale. Otherwise the money is used
        at the next start."""
        if amount <= 0:
            raise ValueError("amount must be positive")
        self.initial_budget += amount
        self.quote += amount
        grown = ""
        if self.state is GridState.RUNNING and self.engine:
            per_level = await self._grow_levels(amount)
            grown = f": every level +{per_level:.2f} {self.market.quote}, no coins sold"
        self._event("capital_added", f"capital increased by {amount:.2f} {self.market.quote} "
                                     f"to {self.initial_budget:.2f}{grown}")
        return f"{self.symbol}: budget now {self.initial_budget:.2f} {self.market.quote}"

    async def _grow_levels(self, amount: Decimal) -> Decimal:
        per_level = amount / len(self.engine.slots)
        for order_id, index in list(self.orders.items()):
            if self.engine.slots[index].holding_base:
                continue  # sell orders keep their coins and price
            fill = await self.broker.cancel(self.symbol, order_id)
            self.orders.pop(order_id, None)
            if fill:  # filled before the cancel landed: it now holds coins, so place its sell
                self.orders[order_id] = index
                await self._on_fill(fill)
        self.engine.quote_per_slot += per_level
        for slot in self.engine.slots:
            slot.buy_amount = self.market.floor_amount(slot.buy_amount + per_level / slot.buy_price)
        placed = set(self.orders.values())
        for slot in self.engine.slots:
            if not slot.holding_base and slot.index not in placed:
                self.pending.pop(slot.index, None)
                await self._place(slot.next_order())
        return per_level

    def resume(self) -> str:
        """Allow trading again; the grid is rebuilt on the next cycle (if the trend allows)."""
        if self.state not in (GridState.PAUSED, GridState.STOPPED):
            return f"{self.symbol}: already {self.state.value}"
        self.manual_stop = False
        self.state = GridState.NEW
        self._event("resumed", "resumed by command: rebuilding the grid")
        return f"{self.symbol}: resuming, the grid is rebuilt on the next cycle"

    # ----- persistence -----------------------------------------------------------------

    def to_dict(self) -> dict:
        return {
            "state": self.state.value,
            "engine": self.engine.to_dict() if self.engine else None,
            "orders": self.orders,
            "pending": {str(k): [i.side.value, str(i.price), str(i.amount)] for k, i in self.pending.items()},
            "buys_paused": self.buys_paused,
            "initial_budget": str(self.initial_budget),
            "quote": str(self.quote),
            "base": str(self.base),
            "retired_profit": str(self._retired_profit),
            "retired_round_trips": self._retired_round_trips,
            "coin_cost": str(self._coin_cost) if self._coin_cost is not None else None,
            "carry": {str(k): str(v) for k, v in self._carry.items()},
            "stop_losses": self.stop_losses,
            "trend_exits": self.trend_exits,
            "rebuilds": self.rebuilds,
            "stopped_at_ms": self.stopped_at_ms,
            "manual_stop": self.manual_stop,
            "adopted_value": str(self.adopted_value),
            "last_price": str(self.last_price) if self.last_price is not None else None,
            "uptrend": self._uptrend,
        }

    def restore(self, data: dict) -> None:
        """Resume from a saved snapshot (the broker must be told about `self.orders`)."""
        self.state = GridState(data["state"])
        self.engine = GridEngine.from_dict(self.market, data["engine"]) if data["engine"] else None
        self.orders = dict(data["orders"])
        self.pending = {
            int(k): OrderIntent(int(k), Side(side), Decimal(price), Decimal(amount))
            for k, (side, price, amount) in data["pending"].items()
        }
        self.buys_paused = data["buys_paused"]
        self.initial_budget = Decimal(data["initial_budget"])
        self.quote = Decimal(data["quote"])
        self.base = Decimal(data["base"])
        self._retired_profit = Decimal(data["retired_profit"])
        self._retired_round_trips = data["retired_round_trips"]
        self._coin_cost = Decimal(data["coin_cost"]) if data.get("coin_cost") is not None else None
        self._carry = {int(k): Decimal(v) for k, v in data.get("carry", {}).items()}
        self.stop_losses = data["stop_losses"]
        self.trend_exits = data["trend_exits"]
        self.rebuilds = data["rebuilds"]
        self.stopped_at_ms = data["stopped_at_ms"]
        self.manual_stop = data.get("manual_stop", False)  # absent in snapshots from older versions
        self.adopted_value = Decimal(data.get("adopted_value", "0"))
        self.last_price = Decimal(data["last_price"]) if data["last_price"] is not None else None
        self._uptrend = data["uptrend"]
        if self.state is GridState.RUNNING and self.engine is None:
            self.state = GridState.NEW  # interrupted mid-rebuild: start again

    def _event(self, kind: str, message: str, level: int = logging.INFO) -> None:
        self.log.log(level, message)
        self.events.append((self.broker.now_ms(), kind, message))

    # ----- helpers ---------------------------------------------------------------------

    async def trend_ok(self) -> bool:
        """True when the trend filter is off, or the last daily close is above its SMA.

        Re-evaluated once per day (daily candles only change at midnight UTC).
        """
        trend = self.settings.trend
        if not trend.enabled:
            return True
        day = self.broker.now_ms() // DAY_MS
        if self._trend_cache and self._trend_cache[0] == day:
            return self._trend_cache[1]
        candles = await self.broker.daily_candles(self.symbol, trend.sma_days)
        if len(candles) < trend.sma_days:
            ok = True  # a brand-new listing: not enough history to judge, so allow trading
        else:
            close, sma = candles[-1].close, sma_close(candles, trend.sma_days)
            self._trend_sma = Decimal(str(sma))
            band = float(trend.band_pct) / 100
            if self._uptrend:
                ok = close >= sma * (1 - band)  # stay up until clearly below the average
            else:
                ok = close > sma * (1 + band)  # turn up only when clearly above it
        self._uptrend = ok
        self._trend_cache = (day, ok)
        return ok

    @property
    def stop_price(self) -> Decimal:
        if self.settings.stop_loss_pct is None:
            return Decimal(0)  # never stop out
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

    def unrealized(self, price: Decimal) -> Decimal:
        """Paper result of the coins the grid holds now: their value minus what they cost."""
        if not self.engine:
            return self.base * price - self._coin_cost if self._coin_cost is not None else Decimal(0)
        held = sum((s.sell_amount * price - s.cost for s in self.engine.slots if s.holding_base), Decimal(0))
        return held - sum(self._carry.values(), Decimal(0))

    def _slot_coins(self) -> tuple[Decimal, Decimal]:
        """(coins in the grid's holding slots, what they really cost)."""
        holding = [s for s in self.engine.slots if s.holding_base]
        return (sum((s.sell_amount for s in holding), Decimal(0)),
                sum((s.cost for s in holding), Decimal(0)) + sum(self._carry.values(), Decimal(0)))

    def _carry_cost_over(self, coins: Decimal, cost: Decimal | None) -> None:
        """A new grid books the coins it starts with at today's price. Coins kept from before
        (`coins` that cost `cost`) keep their real cost: the difference is spread over the
        holding slots and stays unrealized until those slots sell."""
        self._coin_cost = None
        self._carry = {}
        if cost is None or coins <= 0:
            return  # first start or handed-over coins: today's price is their cost
        held, booked = self._slot_coins()
        kept = min(coins, self.base, held)
        if kept <= 0:
            return
        extra = cost * kept / coins - booked * kept / held
        self._carry = {s.index: extra * s.sell_amount / held for s in self.engine.slots if s.holding_base}

    def summary(self) -> str:
        price = self.last_price or Decimal(0)
        pnl = self.pnl(price)
        state = self.state.value + (" (buys paused)" if self.buys_paused else "") + (" (manual)" if self.manual_stop else "")
        return (
            f"{self.symbol} [{state}] price={price} equity={self.equity(price):.2f} "
            f"pnl={pnl:+.2f} ({pnl / self.initial_budget * 100:+.2f}%) grid_profit={self.grid_profit:.2f} "
            f"round_trips={self.round_trips} rebuilds={self.rebuilds} stop_losses={self.stop_losses} "
            f"trend_exits={self.trend_exits} open_orders={len(self.orders)}"
        )

    async def _rebalance_inventory(self, engine: GridEngine, price: Decimal) -> None:
        """Buy or sell at market so we hold exactly the coins the new grid's sell orders need."""
        needed = engine.base_required - self.base
        if needed > 0:
            # MEXC charges the buy fee in the received coin, so buy a bit extra to cover it.
            gross = needed / (1 - self.market.taker_fee)
            amount = (gross / self.market.step_size).to_integral_value(ROUND_UP) * self.market.step_size
            fill = await self.broker.market(self.symbol, Side.BUY, amount)
            self._apply_fill(fill)
            engine.assign_initial_inventory(fill.price)
            self.log.info("bought %s %s inventory @ %s", amount, self.market.base, fill.price)
            return
        excess = self.market.floor_amount(-needed)
        if excess > 0 and self.market.meets_minimums(price, excess):
            fill = await self.broker.market(self.symbol, Side.SELL, excess)
            self._apply_fill(fill)
            self.log.info("sold %s excess %s @ %s", excess, self.market.base, fill.price)
        engine.assign_initial_inventory(price)

    async def _sell_all_base(self) -> None:
        amount = self.market.floor_amount(self.base)
        if amount <= 0 or not self.market.meets_minimums(self.last_price, amount):
            return
        fill = await self.broker.market(self.symbol, Side.SELL, amount)
        self._apply_fill(fill)
        if not self.engine:
            self._coin_cost = None  # the coins held outside a grid are sold: their result is realized
        self.log.info("sold %s %s @ %s", amount, self.market.base, fill.price)

    async def _place(self, intent: OrderIntent) -> None:
        if self.buys_paused and intent.side is Side.BUY:
            return  # rebuilt from scratch when the trend recovers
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
            fill = await self.broker.cancel(self.symbol, order_id)
            if fill:  # filled before the cancel landed: account for it before selling or rebuilding
                await self._on_fill(fill, place_next=False)
        self.orders.clear()
        self.pending.clear()

    def _retire_engine(self, keep_coins: bool = False) -> None:
        held, cost = self._slot_coins()
        # Coins kept for the next grid keep their real cost; sold ones have their result realized.
        self._coin_cost = cost * min(self.base, held) / held if keep_coins and held > 0 else None
        self._carry = {}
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
        elif fill.fee_currency == self.market.quote:
            self.quote -= fill.fee
        # Fees in another currency (e.g. MX discount) don't touch this grid's balances.
        self.journal.append(fill)
