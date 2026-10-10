"""Replay 1-minute history through the real GridBot.

The bot, engine and paper exchange are exactly the ones used for paper/live trading;
only the Broker differs. For speed, the driver skips ahead to the next candle where
something can happen (an order is traded through, or the stop-loss / trail trigger is
crossed) - between those candles the bot's holdings cannot change.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

import numpy as np

from mexcbot.backtest.data import CLOSE, DAY_MS, HIGH, LOW, TS, History
from mexcbot.broker.paper import PaperExchange
from mexcbot.config import GridSettings, _deep_merge
from mexcbot.grid.bot import HOUR_MS, GridBot, GridState
from mexcbot.grid.engine import GridError
from mexcbot.market import MarketInfo, to_decimal
from mexcbot.models import Candle, Side

MINUTE_MS = 60_000
SAMPLE_EVERY = 60  # equity sampled hourly
STATE_CODES = {GridState.NEW: 0, GridState.RUNNING: 1, GridState.WAITING: 2, GridState.STOPPED: 3, GridState.PAUSED: 4}


class BacktestBroker:
    def __init__(self, history: History, exchange: PaperExchange):
        self.history = history
        self.exchange = exchange
        self.i = 0

    def _row(self) -> np.ndarray:
        return self.history.minute[self.i]

    async def place_limit(self, symbol: str, side: Side, price: Decimal, amount: Decimal) -> str:
        return self.exchange.place_limit(symbol, side, price, amount)

    async def cancel(self, symbol: str, order_id: str):
        self.exchange.cancel(order_id)
        return None

    async def lost_orders(self, symbol: str) -> list[str]:
        return []

    async def market(self, symbol: str, side: Side, amount: Decimal):
        return self.exchange.market(symbol, side, amount, to_decimal(self._row()[CLOSE]), self.now_ms())

    async def poll_fills(self, symbol: str):
        row = self._row()
        return self.exchange.match(symbol, to_decimal(row[LOW]), to_decimal(row[HIGH]), self.now_ms())

    async def last_price(self, symbol: str) -> Decimal:
        return to_decimal(self._row()[CLOSE])

    async def daily_candles(self, symbol: str, count: int) -> list[Candle]:
        daily = self.history.daily
        completed = np.searchsorted(daily[:, TS], self.now_ms() - DAY_MS, side="right")
        rows = daily[max(0, completed - count):completed]
        return [Candle(int(r[0]), r[1], r[2], r[3], r[4]) for r in rows]

    def now_ms(self) -> int:
        # The candle's close is known at the end of its minute.
        return int(self._row()[TS]) + MINUTE_MS


@dataclass
class RunResult:
    symbol: str
    params: dict[str, Any]
    budget: float
    sample_ts: np.ndarray
    equity: np.ndarray
    buy_hold: np.ndarray
    round_trips: int = 0
    grid_profit: float = 0.0
    stop_losses: int = 0
    trend_exits: int = 0
    rebuilds: int = 0
    states: np.ndarray | None = None  # bot state per equity sample (STATE_CODES)
    error: str | None = None
    extra: dict[str, Any] = field(default_factory=dict)


def apply_params(base: GridSettings, params: dict[str, Any]) -> GridSettings:
    """Apply flat sweep params (spacing_pct, atr_multiplier, ...) onto grid settings."""
    overrides: dict[str, Any] = {}
    for key, value in params.items():
        if key in ("atr_multiplier", "atr_period", "min_pct", "max_pct", "down_pct", "up_pct"):
            overrides.setdefault("range", {})[key] = value
        elif key == "range_mode":
            overrides.setdefault("range", {})["mode"] = value
        elif key == "trend_band_pct":
            overrides.setdefault("trend", {})["band_pct"] = value
        elif key == "trend_sma_days":  # None switches the trend filter off
            overrides.setdefault("trend", {}).update(
                {"enabled": False} if value is None else {"enabled": True, "sma_days": value}
            )
        elif key == "trend_mode":
            overrides.setdefault("trend", {})["on_downtrend"] = value
        else:
            overrides[key] = value
    return GridSettings.model_validate(_deep_merge(base.model_dump(), overrides))


def _next_day(minute: np.ndarray, start: int, end: int) -> int:
    """Index of the first candle at which a new daily candle has completed (trend re-check)."""
    now = minute[start - 1, TS] + MINUTE_MS
    boundary = (now // DAY_MS + 1) * DAY_MS
    return min(end, int(np.searchsorted(minute[:, TS], boundary - MINUTE_MS)))


def _next_event(bot: GridBot, exchange: PaperExchange, minute: np.ndarray, start: int, end: int) -> int:
    """First candle index in [start, end) where the bot could act."""
    if start >= end:
        return end
    if bot.state is GridState.WAITING:
        return _next_day(minute, start, end)
    if bot.state is GridState.STOPPED:
        hours = bot.settings.restart_after_stop_hours
        if hours is None:
            return end
        due = bot.stopped_at_ms + hours * HOUR_MS - MINUTE_MS
        return max(start, min(end, int(np.searchsorted(minute[:, TS], due))))
    if bot.state is not GridState.RUNNING:
        return start
    if bot.pending:
        return min(end, start + SAMPLE_EVERY)  # retry failed orders hourly

    # A close below the stop implies a low below it (and a close above the trail trigger a
    # high above it), so two thresholds cover all four conditions. They can flag a few extra
    # candles (a wick through the stop that closes above it); step() then simply does nothing.
    low_trigger = float(bot.stop_price)
    high_trigger = float(bot.trail_trigger_price) if bot.settings.trail_up else np.inf
    for o in exchange.orders.values():
        if o.side is Side.BUY:
            low_trigger = max(low_trigger, o.price_f)
        else:
            high_trigger = min(high_trigger, o.price_f)
    trend = bot.settings.trend
    if trend.enabled and trend.on_downtrend != "ignore":
        end = _next_day(minute, start, end)  # the daily trend re-check is itself an event

    k, chunk = start, 64
    while k < end:
        e = min(k + chunk, end)
        hits = (minute[k:e, LOW] < low_trigger) | (minute[k:e, HIGH] > high_trigger)
        first = int(hits.argmax())
        if hits[first]:
            return k + first
        k, chunk = e, min(chunk * 4, 1 << 18)
    return end


async def _simulate(
    history: History, market: MarketInfo, settings: GridSettings, budget: Decimal, start: int, end: int
) -> tuple[GridBot, np.ndarray, np.ndarray]:
    exchange = PaperExchange({market.symbol: market}, {market.quote: budget})
    broker = BacktestBroker(history, exchange)
    bot = GridBot(market.symbol, market, settings, budget, broker)
    minute = history.minute
    samples = np.arange(start, end, SAMPLE_EVERY)
    equity = np.full(len(samples), float(budget))
    states = np.zeros(len(samples), dtype=np.int8)

    i = start
    while i < end:
        broker.i = i
        if bot.state is GridState.NEW:
            await bot.start()
        else:
            await bot.step()
        j = _next_event(bot, exchange, minute, i + 1, end)
        # Holdings are constant on [i, j): fill the hourly samples that fall in it.
        lo, hi = -(-(i - start) // SAMPLE_EVERY), -(-(j - start) // SAMPLE_EVERY)
        if hi > lo:
            equity[lo:hi] = float(bot.quote) + float(bot.base) * minute[samples[lo:hi], CLOSE]
            states[lo:hi] = STATE_CODES[bot.state]
        i = j
    return bot, samples, equity, states


def run_backtest(
    history: History,
    market: MarketInfo,
    settings: GridSettings,
    budget: float,
    start_ms: int,
    end_ms: int,
    params: dict[str, Any] | None = None,
) -> RunResult:
    minute = history.minute
    # Wait until enough completed daily candles exist for the ATR range and trend average.
    need_days = max(settings.range.atr_period + 1, settings.trend.sma_days if settings.trend.enabled else 0)
    warmup_ms = int(history.daily[min(need_days - 1, len(history.daily) - 1), TS]) + DAY_MS
    start = int(np.searchsorted(minute[:, TS], max(start_ms, warmup_ms - MINUTE_MS)))
    end = int(np.searchsorted(minute[:, TS], end_ms))
    if end - start < SAMPLE_EVERY * 24:
        raise ValueError(f"backtest window too short: {end - start} candles")

    logging.getLogger("grid").setLevel(logging.ERROR)  # thousands of fills and stops - keep quiet
    error = None
    try:
        bot, samples, equity, states = asyncio.run(
            _simulate(history, market, settings, to_decimal(budget), start, end)
        )
    except GridError as e:
        # Settings that can't form a valid grid (e.g. spacing too wide for the range).
        error = str(e)
        samples = np.arange(start, end, SAMPLE_EVERY)
        equity = np.full(len(samples), float(budget))
        states = np.zeros(len(samples), dtype=np.int8)
        bot = None

    closes = minute[samples, CLOSE]
    return RunResult(
        symbol=history.symbol,
        params=params or {},
        budget=budget,
        sample_ts=minute[samples, TS].astype(np.int64),
        equity=equity,
        buy_hold=budget * closes / closes[0],
        round_trips=bot.round_trips if bot else 0,
        grid_profit=float(bot.grid_profit) if bot else 0.0,
        stop_losses=bot.stop_losses if bot else 0,
        trend_exits=bot.trend_exits if bot else 0,
        rebuilds=bot.rebuilds if bot else 0,
        error=error,
        states=states,
    )
