"""Main loop: builds the broker and one GridBot per pair, resumes saved state, saves
everything after every cycle, and (optionally) talks to Telegram for alerts and commands.

A single lock serialises trading steps and phone commands, so a command never runs in
the middle of a grid's step.
"""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime, timezone
from decimal import Decimal
from typing import Callable

import ccxt.async_support as ccxt

from mexcbot.broker.live import LiveBroker
from mexcbot.broker.paper import PaperBroker, PaperExchange
from mexcbot.config import BotConfig, ConfigError, Mode, Secrets
from mexcbot.exchange import MexcClient
from mexcbot.grid.bot import GridBot, GridState
from mexcbot.grid.engine import GridError
from mexcbot.notify.telegram import TelegramBridge, TelegramClient
from mexcbot.reconcile import check_books
from mexcbot.store import StateStore

log = logging.getLogger("mexcbot.runner")

HELP = (
    "Commands:\n"
    "/status - equity, profit and each pair's state\n"
    "/pause - cancel all orders, keep the coins\n"
    "/resume - rebuild the grids (after /pause or /stop)\n"
    "/stop - KILL SWITCH: cancel all orders and sell the bot's coins to USDT"
)


TWIN_KEY = "twin:"  # state key prefix of the simulated twin grids


def state_path(config: BotConfig):
    return config.data_dir / f"state-{config.mode.value}.db"


def status_text(bots: list[GridBot], reserve: Decimal, mode: Mode, twins: list[GridBot] = ()) -> str:
    start = sum(b.initial_budget for b in bots) + reserve
    total = sum(b.equity(b.last_price or Decimal(0)) for b in bots) + reserve
    lines = [f"{mode.value.upper()} | equity {total:.2f} USDT | {total - start:+.2f} ({(total / start - 1) * 100:+.2f}%)"]
    if twins:
        twin_total = sum(t.equity(t.last_price or Decimal(0)) for t in twins) + reserve
        lines.append(f"Simulated twin: {twin_total:.2f} USDT ({twin_total - start:+.2f})")
    for b in bots:
        eq = b.equity(b.last_price or Decimal(0))
        state = b.state.value + (" (buys paused)" if b.buys_paused else "") + (" (manual)" if b.manual_stop else "")
        lines.append(
            f"{b.symbol} {state}: {eq:.2f} USDT ({(eq / b.initial_budget - 1) * 100:+.2f}%), "
            f"price {b.last_price}, round trips {b.round_trips}, open orders {len(b.orders)}"
        )
    return "\n".join(lines)


async def run_trading(config: BotConfig, secrets: Secrets) -> None:
    live = config.mode is Mode.LIVE
    store = StateStore(state_path(config))
    bridge: TelegramBridge | None = None
    if config.telegram.enabled and secrets.has_telegram:
        bridge = TelegramBridge(TelegramClient(secrets.telegram_bot_token.get_secret_value()), secrets.telegram_chat_id)
    elif config.telegram.enabled:
        log.warning("telegram enabled but TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID are not set - no alerts")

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
        top_ups: dict[str, Decimal] = {}
        for symbol in config.symbols:
            bot = GridBot(symbol, markets[symbol], config.grid_for(symbol), config.budget_for(symbol), broker)
            saved = store.load_bot(symbol)
            if saved:
                bot.restore(saved)
                log.info("%s: resumed saved state (%s, %d open orders)", symbol, bot.state.value, len(bot.orders))
                extra = config.budget_for(symbol) - bot.initial_budget
                if extra > 0:
                    top_ups[symbol] = extra
                elif extra < 0:
                    log.warning("%s: config budget %s is below the running grid's %s; lowering capital is not "
                                "automatic - keeping the running budget", symbol, config.budget_for(symbol),
                                bot.initial_budget)
            if live:
                broker.track(symbol, bot.orders)
            bots.append(bot)

        if live:
            await preflight_live(bots, broker, client, sum(top_ups.values(), Decimal(0)))
        for bot in bots:
            if bot.symbol in top_ups:
                log.info(await bot.add_capital(top_ups[bot.symbol]))

        # Live mode runs a simulated twin of every grid on the same prices, so the weekly
        # review can compare real fills with what the backtest model expects.
        twins: list[GridBot] = []
        twin_exchange: PaperExchange | None = None
        if live:
            saved_ex = store.load_value("twin_exchange")
            twin_exchange = PaperExchange.from_dict(markets, saved_ex) if saved_ex else PaperExchange(markets, {})
            twin_broker = PaperBroker(client, twin_exchange)
            logging.getLogger("twin").setLevel(logging.WARNING)
            for bot in bots:
                twin = GridBot(bot.symbol, bot.market, bot.settings, bot.initial_budget, twin_broker)
                twin.log = logging.getLogger(f"twin.{bot.symbol}")
                saved = store.load_bot(TWIN_KEY + bot.symbol)
                if saved:
                    twin.restore(saved)
                    if bot.symbol in top_ups:
                        twin_exchange.free[bot.market.quote] += top_ups[bot.symbol]
                        await twin.add_capital(top_ups[bot.symbol])
                else:
                    await seed_twin(twin, bot, twin_exchange)
                    log.info("%s: simulated twin started from the live grid's current state", bot.symbol)
                twins.append(twin)

        reserve = config.capital_usdt - sum(config.budget_for(s) for s in config.symbols)
        lock = asyncio.Lock()

        capital = sum((b.initial_budget for b in bots), Decimal(0)) + reserve
        capital_history = store.load_value("capital_history") or {"entries": []}
        if not capital_history["entries"] or Decimal(capital_history["entries"][-1][1]) != capital:
            capital_history["entries"].append([int(time.time() * 1000), str(capital)])
            store.save({}, {"capital_history": capital_history})

        def persist() -> None:
            fills = [f for b in bots for f in b.journal]
            events = [(b.symbol, ts, kind, msg) for b in bots for ts, kind, msg in b.events]
            states = {b.symbol: b.to_dict() for b in bots}
            states.update({TWIN_KEY + t.symbol: t.to_dict() for t in twins})
            values = {}
            if paper_exchange:
                values["paper_exchange"] = paper_exchange.to_dict()
            if twin_exchange:
                values["twin_exchange"] = twin_exchange.to_dict()
            store.save(states, values, fills, events)
            for b in bots + twins:
                b.journal.clear()
                b.events.clear()
            if bridge:
                for symbol, _, _, message in events:
                    bridge.notify(f"{symbol}: {message}")

        def record_equity() -> None:
            detail = {b.symbol: str(b.equity(b.last_price or Decimal(0))) for b in bots}
            total = sum(Decimal(v) for v in detail.values()) + reserve
            if twins:
                detail["twin_total"] = str(sum(t.equity(t.last_price or Decimal(0)) for t in twins) + reserve)
            store.record_equity(int(time.time() * 1000), str(total), detail)

        async def handle_command(command: str) -> str:
            if command in ("/start", "/help"):
                return HELP
            async with lock:
                if command == "/status":
                    return status_text(bots, reserve, config.mode, twins)
                if command == "/pause":
                    replies = [await b.pause() for b in bots]
                elif command == "/resume":
                    replies = [b.resume() for b in bots]
                elif command == "/stop":
                    replies = [await b.halt() for b in bots]
                else:
                    return f"Unknown command {command}.\n\n{HELP}"
                for twin in twins:  # the twin mirrors manual actions so the comparison stays fair
                    try:
                        if command == "/pause":
                            await twin.pause()
                        elif command == "/resume":
                            twin.resume()
                        else:
                            await twin.halt()
                    except Exception:
                        log.exception("twin %s: could not mirror %s", twin.symbol, command)
                persist()
                return "\n".join(replies)

        async def daily_summary() -> None:
            while True:
                now = datetime.now(timezone.utc)
                last = store.load_value("last_summary") or {}
                if now.hour == config.telegram.daily_summary_utc_hour and last.get("date") != now.date().isoformat():
                    trips = sum(b.round_trips for b in bots)
                    text = "Daily summary\n" + status_text(bots, reserve, config.mode, twins)
                    if last:
                        text += f"\nRound trips since last summary: {trips - last['round_trips']}"
                    if live:
                        async with lock:  # never check in the middle of a trading step
                            try:
                                problems = await check_books(client.exchange, bots)
                            except Exception as e:
                                problems = [f"books check failed: {e}"]
                        checks = store.load_value("books_checks") or {"entries": []}
                        checks["entries"] = (checks["entries"] + [[int(time.time() * 1000), problems]])[-60:]
                        store.save({}, {"books_checks": checks})
                        text += ("\nBooks vs MEXC: match" if not problems
                                 else "\nBOOKS MISMATCH - please check:\n" + "\n".join(problems))
                    bridge.notify(text)
                    store.save({}, {"last_summary": {"date": now.date().isoformat(), "round_trips": trips}})
                await asyncio.sleep(60)

        record_equity()  # baseline at every start, so reviews have a starting value

        try:
            async with asyncio.TaskGroup() as tasks:
                tasks.create_task(run_bots(bots, config.poll_interval_sec, config.status_interval_min,
                                           persist, record_equity, lock, twins))
                if bridge:
                    bridge.notify(f"mexcbot started ({config.mode.value} mode)\n" + status_text(bots, reserve, config.mode)
                                  + "\n\nSend /help for commands.")
                    tasks.create_task(bridge.run_sender())
                    tasks.create_task(bridge.run_commands(handle_command))
                    tasks.create_task(daily_summary())
        finally:
            persist()
            log_status(bots)
            store.close()
            if bridge:
                await bridge.client.close()


async def seed_twin(twin: GridBot, live: GridBot, exchange: PaperExchange) -> None:
    """Start a simulated twin from the live grid's exact state: same engine, coins and orders."""
    snapshot = live.to_dict()
    snapshot["orders"], snapshot["pending"] = {}, {}
    twin.restore(snapshot)
    exchange.free[live.market.quote] += live.quote
    exchange.free[live.market.base] += live.base
    if twin.state is GridState.RUNNING and twin.engine:
        for slot in sorted(set(live.orders.values()) | set(live.pending)):
            await twin._place(twin.engine.slots[slot].next_order())


async def preflight_live(bots: list[GridBot], broker: LiveBroker, client: MexcClient, top_up: Decimal) -> None:
    """Refuse to start live trading on an account that can't fund the grids.

    All USDT the grids already hold (free or locked in their orders) is part of the
    account total, so total USDT must cover it plus any new capital.
    """
    balances = await client.fetch_balances()  # totals: free + locked
    needed = sum(b.quote for b in bots) + top_up
    total_usdt = balances.get("USDT", Decimal(0))
    if needed > total_usdt:
        raise ConfigError(f"the grids need {needed:.2f} USDT (including {top_up:.2f} new capital) "
                          f"but the account holds {total_usdt:.2f}")
    free_usdt = total_usdt
    for b in bots:
        held = balances.get(b.market.base, Decimal(0))
        if b.base > held:
            log.warning("%s: bot expects %s %s but the account holds %s - sells may fail",
                        b.symbol, b.base, b.market.base, held)
        orphans = await broker.orphan_orders(b.symbol)
        if orphans:
            log.warning("%s: %d untracked bot orders on the exchange will be cancelled", b.symbol, len(orphans))
    log.info("live pre-flight OK: account holds %.2f USDT, grids need %.2f (new capital %.2f)",
             free_usdt, needed, top_up)


async def run_bots(
    bots: list[GridBot],
    poll_interval_sec: float,
    status_interval_min: float,
    after_cycle: Callable[[], None] | None = None,
    on_status: Callable[[], None] | None = None,
    lock: asyncio.Lock | None = None,
    shadow: list[GridBot] = (),
) -> None:
    lock = lock or asyncio.Lock()
    last_status = time.monotonic()
    while True:
        async with lock:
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
            for twin in shadow:  # simulated twins never affect live trading
                try:
                    if twin.state is GridState.NEW:
                        await twin.start()
                    else:
                        await twin.step()
                except Exception as e:
                    log.debug("twin %s: %s", twin.symbol, e)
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
