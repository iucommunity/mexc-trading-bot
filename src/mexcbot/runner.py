"""Main loop: builds the broker and one GridBot per pair, resumes saved state, and saves
everything after every cycle so a crash or reboot continues where it stopped."""

from __future__ import annotations

import asyncio
import logging
import time
from decimal import Decimal
from typing import Callable

import ccxt.async_support as ccxt

from mexcbot.broker.live import LiveBroker
from mexcbot.broker.paper import PaperBroker, PaperExchange
from mexcbot.config import BotConfig, ConfigError, Mode, Secrets
from mexcbot.exchange import MexcClient
from mexcbot.grid.bot import GridBot, GridState
from mexcbot.grid.engine import GridError
from mexcbot.store import StateStore

log = logging.getLogger("mexcbot.runner")


def state_path(config: BotConfig):
    return config.data_dir / f"state-{config.mode.value}.db"


async def run_trading(config: BotConfig, secrets: Secrets) -> None:
    live = config.mode is Mode.LIVE
    store = StateStore(state_path(config))
    async with MexcClient(secrets) as client:
        markets = await client.load_markets(config.symbols)
        paper_exchange: PaperExchange | None = None
        if live:
            broker = LiveBroker(client)
        else:
            saved = store.load_value("paper_exchange")
            paper_exchange = (PaperExchange.from_dict(markets, saved) if saved
                              else PaperExchange(markets, {"USDT": config.capital_usdt}))
            broker = PaperBroker(client, paper_exchange)

        bots = []
        for symbol in config.symbols:
            bot = GridBot(symbol, markets[symbol], config.grid_for(symbol), config.budget_for(symbol), broker)
            saved = store.load_bot(symbol)
            if saved:
                bot.restore(saved)
                log.info("%s: resumed saved state (%s, %d open orders)", symbol, bot.state.value, len(bot.orders))
                if bot.initial_budget != config.budget_for(symbol):
                    log.warning("%s: config budget %s differs from the running grid's %s; keeping the running one",
                                symbol, config.budget_for(symbol), bot.initial_budget)
            if live:
                broker.track(symbol, bot.orders)
            bots.append(bot)

        if live:
            await preflight_live(bots, broker, client)

        reserve = config.capital_usdt - sum(config.budget_for(s) for s in config.symbols)

        def persist() -> None:
            fills = [f for b in bots for f in b.journal]
            events = [(b.symbol, ts, kind, msg) for b in bots for ts, kind, msg in b.events]
            values = {"paper_exchange": paper_exchange.to_dict()} if paper_exchange else None
            store.save({b.symbol: b.to_dict() for b in bots}, values, fills, events)
            for b in bots:
                b.journal.clear()
                b.events.clear()

        def record_equity() -> None:
            detail = {b.symbol: str(b.equity(b.last_price or Decimal(0))) for b in bots}
            total = sum(Decimal(v) for v in detail.values()) + reserve
            store.record_equity(int(time.time() * 1000), str(total), detail)

        try:
            await run_bots(bots, config.poll_interval_sec, config.status_interval_min, persist, record_equity)
        finally:
            persist()
            log_status(bots)
            store.close()


async def preflight_live(bots: list[GridBot], broker: LiveBroker, client: MexcClient) -> None:
    """Refuse to start live trading on an account that can't fund the grids."""
    balances = await client.fetch_balances()
    needed = sum(b.initial_budget for b in bots if b.state is GridState.NEW and b.engine is None and b.base == 0)
    free_usdt = balances.get("USDT", Decimal(0))
    if needed > free_usdt:
        raise ConfigError(f"live trading needs {needed:.2f} USDT for new grids but the account has {free_usdt:.2f}")
    for b in bots:
        held = balances.get(b.market.base, Decimal(0))
        if b.base > held:
            log.warning("%s: bot expects %s %s but the account holds %s - sells may fail",
                        b.symbol, b.base, b.market.base, held)
        orphans = await broker.orphan_orders(b.symbol)
        if orphans:
            log.warning("%s: %d untracked bot orders on the exchange will be cancelled", b.symbol, len(orphans))
    log.info("live pre-flight OK: %.2f USDT free, %.2f needed for new grids", free_usdt, needed)


async def run_bots(
    bots: list[GridBot],
    poll_interval_sec: float,
    status_interval_min: float,
    after_cycle: Callable[[], None] | None = None,
    on_status: Callable[[], None] | None = None,
) -> None:
    last_status = time.monotonic()
    while True:
        for bot in bots:
            try:
                if bot.state is GridState.NEW:
                    await bot.start()
                else:
                    await bot.step()
            except GridError:
                raise  # configuration problem - retrying won't help
            except ccxt.NetworkError as e:
                log.warning("%s: network error, retrying next poll: %s", bot.symbol, e)
            except Exception:
                log.exception("%s: unexpected error, retrying next poll", bot.symbol)
        if after_cycle:
            after_cycle()

        if time.monotonic() - last_status >= status_interval_min * 60:
            log_status(bots)
            if on_status:
                on_status()
            last_status = time.monotonic()
        await asyncio.sleep(poll_interval_sec)


def log_status(bots: list[GridBot]) -> None:
    for bot in bots:
        log.info("STATUS %s", bot.summary())
