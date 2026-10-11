"""Short side for one coin.

While the coin's grid waits in USDT (price below its 50-day average), part of that USDT
moves to the futures account and backs a short on the coin's USDT perpetual (isolated
margin). When the trend turns up - or on /pause or /stop - the short is closed and the USDT
goes back to the grid *before* the grid restarts.

Each transition is saved before it touches the exchange (OPENING, CLOSING), and
`reconcile()` resolves an interrupted transition from the exchange's actual position, so a
crash or reboot never leaves money or a position unaccounted for. Positions the bot did
not open are never touched.
"""

from __future__ import annotations

import logging
from decimal import Decimal
from enum import Enum
from typing import Callable

from mexcbot.broker.futures import FuturesBroker, ShortFill, cents
from mexcbot.config import ShortSettings
from mexcbot.grid.bot import GridBot, GridState

MARGIN_BUFFER = Decimal("0.003")  # covers the taker fee and slippage on opening


class SleeveState(str, Enum):
    FLAT = "flat"
    OPENING = "opening"  # USDT moved (or moving) to futures; short not confirmed yet
    OPEN = "open"
    CLOSING = "closing"  # close sent; USDT not back in the grid yet


class ShortSleeve:
    def __init__(self, grid: GridBot, broker: FuturesBroker, settings: ShortSettings):
        self.grid = grid
        self.broker = broker
        self.settings = settings
        self.symbol = grid.symbol
        self.log = logging.getLogger(f"short.{self.symbol}")
        self.state = SleeveState.FLAT
        self.contracts = 0
        self.entry = Decimal(0)
        self.contract_size = Decimal(0)
        self.margin_in = Decimal(0)  # USDT moved from the grid to back the current short
        self.open_fee = Decimal(0)
        self.realized = Decimal(0)  # total result of closed shorts
        self.trades = 0
        self.last_mark: Decimal | None = None
        self.stopped_this_wait = False  # short stop hit: no new short until the next waiting period
        self.peers: list[ShortSleeve] = []  # sleeves sharing the futures account
        self.on_change: Callable[[], None] | None = None  # saves state before exchange actions

    # ----- each cycle --------------------------------------------------------------------

    async def before_grid_step(self) -> None:
        """Close the short (and hand back the USDT) before the grid could restart."""
        if self.state in (SleeveState.OPENING, SleeveState.CLOSING):
            await self.reconcile()
            return
        if self.state is not SleeveState.OPEN:
            return
        g = self.grid
        if g.state is not GridState.WAITING or g.manual_stop:
            await self.close("the grid is no longer waiting")
        elif await g.trend_ok():
            await self.close("price is back above its average")
        else:
            self.last_mark = await self.broker.mark_price(self.symbol)
            stop = self.settings.stop_pct
            if stop and self.last_mark >= self.entry * (1 + stop / 100):
                self.stopped_this_wait = True
                await self.close(f"short stop-loss, price rose {stop}% above the entry")

    async def after_grid_step(self) -> None:
        if self.grid.state is not GridState.WAITING:
            self.stopped_this_wait = False  # a new downtrend may short again
        elif (self.settings.enabled and self.state is SleeveState.FLAT and not self.grid.manual_stop
              and not self.stopped_this_wait):
            await self.open()

    # ----- transitions ---------------------------------------------------------------------

    async def open(self) -> None:
        g = self.grid
        price = await self.broker.mark_price(self.symbol)
        self.contract_size = await self.broker.contract_size(self.symbol)
        contracts = int(g.equity(price) * self.settings.size / (self.contract_size * price))
        margin = cents(contracts * self.contract_size * price / self.settings.leverage * (1 + MARGIN_BUFFER)) + Decimal("0.01")
        if contracts < 1 or margin > g.quote:
            return
        g.quote -= margin
        self.margin_in, self.state = margin, SleeveState.OPENING
        self._save()
        try:
            await self.broker.transfer_to_futures(margin)
        except Exception:
            g.quote += margin  # nothing moved
            self.margin_in, self.state = Decimal(0), SleeveState.FLAT
            self._save()
            raise
        try:
            fill = await self.broker.open_short(self.symbol, contracts, self.settings.leverage)
        except Exception:
            self.log.exception("could not open the short - moving the USDT back")
            await self._return_to_spot("open failed", expected=self.margin_in)
            raise
        self.contracts, self.entry, self.open_fee = fill.contracts, fill.price, fill.fee
        self.last_mark, self.state = fill.price, SleeveState.OPEN
        self.grid._event("short_opened", f"short opened: {fill.contracts} contracts "
                                         f"({fill.contracts * self.contract_size} {g.market.base}) @ {fill.price}, "
                                         f"margin {margin} USDT")
        self._save()

    async def close(self, reason: str) -> None:
        if self.state is not SleeveState.OPEN:
            return
        self.state = SleeveState.CLOSING
        self._save()
        fill = await self.broker.close_short(self.symbol, self.contracts, self.settings.leverage)
        expected = self.margin_in - self.open_fee + self.contracts * self.contract_size * (self.entry - fill.price) - fill.fee
        await self._return_to_spot(reason, expected, fill)

    async def reconcile(self) -> None:
        """Resolve the saved state against the exchange (start-up, or a stuck transition)."""
        position = await self.broker.short_position(self.symbol)
        if self.state is SleeveState.FLAT:
            if position:
                self.log.warning("a %s short of %d contracts exists that the bot did not open - leaving it alone",
                                 self.symbol, position.contracts)
            return
        if position and self.state is SleeveState.OPENING:
            self.contract_size = await self.broker.contract_size(self.symbol)
            self.contracts, self.entry, self.state = position.contracts, position.entry_price, SleeveState.OPEN
            self.grid._event("short_adopted", f"short confirmed after a restart: {position.contracts} contracts @ {position.entry_price}")
            self._save()
        elif position and self.state is SleeveState.CLOSING:
            self.state = SleeveState.OPEN
            await self.close("finishing an interrupted close")
        elif position and self.state is SleeveState.OPEN:
            if position.contracts != self.contracts:
                self.log.warning("position is %d contracts, expected %d - using the exchange's", position.contracts, self.contracts)
                self.contracts = position.contracts
                self._save()
        elif not position:
            if self.state is SleeveState.OPEN:
                self.grid._event("short_gone", "the short was closed outside the bot (or liquidated) - recovering the USDT",
                                 logging.WARNING)
            # An interrupted open only ever moved its own margin; otherwise the result is unknown.
            expected = self.margin_in if self.state is SleeveState.OPENING else None
            await self._return_to_spot("no position on the exchange", expected=expected)

    async def _return_to_spot(self, reason: str, expected: Decimal | None, fill: ShortFill | None = None) -> None:
        free = await self.broker.futures_free_usdt()
        others_open = any(p is not self and p.state is not SleeveState.FLAT for p in self.peers)
        if expected is None or not others_open:
            back = cents(free)  # alone in the futures account: everything there is ours
        else:
            # Never take another sleeve's USDT. Funding we received beyond the estimate stays
            # behind and is swept back by whichever sleeve closes last.
            back = min(cents(free), cents(max(expected, Decimal(0))))
        await self.broker.transfer_to_spot(back)
        self.grid.quote += back
        result = back - self.margin_in
        if self.state in (SleeveState.OPEN, SleeveState.CLOSING) or fill:
            self.realized += result
            self.trades += 1
            self.grid._event("short_closed", f"short closed ({reason}): {result:+.2f} USDT"
                                             + (f" @ {fill.price}" if fill else ""))
        self.state, self.contracts, self.entry = SleeveState.FLAT, 0, Decimal(0)
        self.margin_in, self.open_fee, self.last_mark = Decimal(0), Decimal(0), None
        self._save()

    # ----- reporting & persistence -----------------------------------------------------------

    def equity(self) -> Decimal:
        """USDT this short would hand back now (margin + unrealised result, fees included)."""
        if self.state is SleeveState.FLAT:
            return Decimal(0)
        mark = self.last_mark or self.entry
        return self.margin_in - self.open_fee + self.contracts * self.contract_size * (self.entry - mark)

    def unrealized(self) -> Decimal:
        """Paper result of the open short at the last mark price (fees are already realized)."""
        if self.state is SleeveState.FLAT:
            return Decimal(0)
        return self.contracts * self.contract_size * (self.entry - (self.last_mark or self.entry))

    def summary(self) -> str:
        if self.state is SleeveState.FLAT:
            return f"short: none (closed shorts {self.trades}, total {self.realized:+.2f} USDT)"
        unrealized = self.equity() - self.margin_in
        return (f"short: {self.state.value} {self.contracts} contracts @ {self.entry}, "
                f"unrealised {unrealized:+.2f} USDT (closed shorts {self.trades}, total {self.realized:+.2f})")

    def to_dict(self) -> dict:
        return {"state": self.state.value, "contracts": self.contracts, "entry": str(self.entry),
                "contract_size": str(self.contract_size), "margin_in": str(self.margin_in),
                "open_fee": str(self.open_fee), "realized": str(self.realized), "trades": self.trades,
                "last_mark": str(self.last_mark) if self.last_mark is not None else None,
                "stopped_this_wait": self.stopped_this_wait}

    def restore(self, data: dict) -> None:
        self.state = SleeveState(data["state"])
        self.contracts = data["contracts"]
        self.entry = Decimal(data["entry"])
        self.contract_size = Decimal(data["contract_size"])
        self.margin_in = Decimal(data["margin_in"])
        self.open_fee = Decimal(data["open_fee"])
        self.realized = Decimal(data["realized"])
        self.trades = data["trades"]
        self.last_mark = Decimal(data["last_mark"]) if data["last_mark"] is not None else None
        self.stopped_this_wait = data.get("stopped_this_wait", False)

    def _save(self) -> None:
        if self.on_change:
            self.on_change()
