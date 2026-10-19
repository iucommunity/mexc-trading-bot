"""Main loop: builds the broker and one GridBot per pair, resumes saved state, saves
everything after every cycle, and (optionally) talks to Telegram for alerts and commands.

A single lock serialises trading steps and phone commands, so a command never runs in
the middle of a grid's step.
"""

from __future__ import annotations

import asyncio
import logging
import time
from html import escape as html_escape
from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace
from typing import Callable

import ccxt.async_support as ccxt

from mexcbot.broker.futures import LiveFuturesBroker, PaperFutures, swap_symbol
from mexcbot.broker.live import LiveBroker
from mexcbot.broker.paper import PaperBroker, PaperExchange
from mexcbot.config import BotConfig, ConfigError, Mode, Secrets
from mexcbot.exchange import MexcClient
from mexcbot.grid.bot import GridBot, GridState
from mexcbot.grid.engine import GridError
from mexcbot.grid.short import ShortSleeve, SleeveState
from mexcbot.notify.format import event_html, loss_alert_html, pct, signed, status_html
from mexcbot.notify.telegram import TelegramBridge, TelegramClient
from mexcbot.reconcile import check_books
from mexcbot.review import (AUTO_KEY, SWITCH_KEY, AutoStep, PeriodResult, auto_step, capital_at, daily_html,
                            daily_results, period_results, running_since, window_result, with_auto_capital)
from mexcbot.store import StateStore

log = logging.getLogger("mexcbot.runner")

COMMANDS = [  # also registered as the Telegram command menu
    ("status", "equity, profit and each pair's state"),
    ("summary", "the daily summary now (with a books check)"),
    ("daily_profit", "profit of each of the last 7 days"),
    ("autoinvest", "automatic weekly investment: on/off and the next step"),
    ("autoinvest_on", "turn automatic weekly investment on"),
    ("autoinvest_off", "turn automatic weekly investment off"),
    ("pause", "cancel all orders, keep the coins"),
    ("resume", "rebuild the grids (after /pause or /stop)"),
    ("stop", "KILL SWITCH: cancel all orders and sell the bot's coins to USDT"),
]
HELP = "Commands:\n" + "\n".join(f"/{name} - {text}" for name, text in COMMANDS)
DAILY_PROFIT = ("/daily_profit", "/daily-profit", "/daily")  # Telegram commands can't have '-'


TWIN_KEY = "twin:"  # state key prefix of the simulated twin grids
SHORT_KEY = "short:"  # state key prefix of the short sleeves
FUNDING_HOURS = (0, 8, 16)  # UTC funding settlements on MEXC perpetuals


def state_path(config: BotConfig):
    return config.data_dir / f"state-{config.mode.value}.db"


def coin_equity(bot: GridBot, sleeves: dict[str, ShortSleeve]) -> Decimal:
    """Grid equity plus whatever the coin's short would hand back now."""
    sleeve = sleeves.get(bot.symbol)
    return bot.equity(bot.last_price or Decimal(0)) + (sleeve.equity() if sleeve else 0)


def pnl_parts(bot: GridBot, sleeves: dict[str, ShortSleeve]) -> tuple[Decimal, Decimal, Decimal]:
    """(total, realized, unrealized) P/L of a coin; realized + unrealized == total by construction."""
    sleeve = sleeves.get(bot.symbol)
    total = coin_equity(bot, sleeves) - bot.initial_budget
    unrealized = bot.unrealized(bot.last_price or Decimal(0)) + (sleeve.unrealized() if sleeve else 0)
    return total, total - unrealized, unrealized


def status_message(title: str, bots: list[GridBot], reserve: Decimal, mode: Mode, twins: list[GridBot] = (),
                   sleeves: dict[str, ShortSleeve] | None = None,
                   twin_sleeves: dict[str, ShortSleeve] | None = None,
                   periods: list[tuple[str, PeriodResult]] | None = None, hour_utc: int = 7) -> str:
    """The organised (HTML) status for Telegram; periods adds the profit-by-period table."""
    sleeves, twin_sleeves = sleeves or {}, twin_sleeves or {}
    start = sum(b.initial_budget for b in bots) + reserve
    total = sum(coin_equity(b, sleeves) for b in bots) + reserve
    twin_total = sum(coin_equity(t, twin_sleeves) for t in twins) + reserve if twins else None
    coins = []
    for b in bots:
        flags = (["buys paused"] if b.buys_paused else []) + (["manual stop"] if b.manual_stop else [])
        pnl, realized, unrealized = pnl_parts(b, sleeves)
        coin = {"symbol": b.symbol, "state": b.state.value, "value": coin_equity(b, sleeves),
                "budget": b.initial_budget, "price": b.last_price, "round_trips": b.round_trips,
                "orders": len(b.orders), "flags": flags, "pnl": pnl, "realized": realized, "unrealized": unrealized}
        sleeve = sleeves.get(b.symbol)
        if sleeve and sleeve.state is not SleeveState.FLAT:
            coin["short"] = {"contracts": sleeve.contracts, "entry": sleeve.entry}
            coin["flags"].append("short open")
        coins.append(coin)
    periods = periods or []
    rows = [(label + ("*" if r.from_start else ""), r.pnl, r.realized) for label, r in periods]
    note = (" · ".join(f"{label} {pct(r.pct)}" for label, r in periods)
            + f"\nDay from {hour_utc:02d}:00 UTC · week from Monday · month from the 1st")
    if any(r.from_start for _, r in periods):
        note += " · * since the bot started"
    return status_html(title, mode.value, start, total, twin_total, coins, rows, note)


def status_text(bots: list[GridBot], reserve: Decimal, mode: Mode, twins: list[GridBot] = (),
                sleeves: dict[str, ShortSleeve] | None = None, twin_sleeves: dict[str, ShortSleeve] | None = None) -> str:
    sleeves, twin_sleeves = sleeves or {}, twin_sleeves or {}
    start = sum(b.initial_budget for b in bots) + reserve
    total = sum(coin_equity(b, sleeves) for b in bots) + reserve
    lines = [f"{mode.value.upper()} | equity {total:.2f} USDT | {total - start:+.2f} ({(total / start - 1) * 100:+.2f}%)"]
    if twins:
        twin_total = sum(coin_equity(t, twin_sleeves) for t in twins) + reserve
        lines.append(f"Simulated twin: {twin_total:.2f} USDT ({twin_total - start:+.2f})")
    for b in bots:
        eq = coin_equity(b, sleeves)
        state = b.state.value + (" (buys paused)" if b.buys_paused else "") + (" (manual)" if b.manual_stop else "")
        lines.append(
            f"{b.symbol} {state}: {eq:.2f} USDT ({(eq / b.initial_budget - 1) * 100:+.2f}%), "
            f"price {b.last_price}, round trips {b.round_trips}, open orders {len(b.orders)}"
        )
        if b.symbol in sleeves:
            lines.append(f"  {sleeves[b.symbol].summary()}")
    return "\n".join(lines)


async def run_trading(config: BotConfig, secrets: Secrets) -> None:
    live = config.mode is Mode.LIVE
    store = StateStore(state_path(config))
    base_config = config
    config = with_auto_capital(config, store)  # plus the capital automatic steps have added
    if config.capital_usdt != base_config.capital_usdt:
        log.info("capital %s USDT (config %s + automatic steps %s)", config.capital_usdt,
                 base_config.capital_usdt, config.capital_usdt - base_config.capital_usdt)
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

        for symbol in unmanaged_pairs(store, config):
            log.warning("%s is no longer in the config but still holds orders, coins or a short - put it back "
                        "and run `mexcbot retire %s --confirm-live`, or close it on MEXC yourself", symbol, symbol)

        bots = []
        top_ups: dict[str, Decimal] = {}
        for symbol in config.symbols:
            bot = GridBot(symbol, markets[symbol], config.grid_for(symbol), config.budget_for(symbol), broker)
            saved = store.load_bot(symbol)
            adopt = config.pairs[symbol].adopt_coins
            if not saved and adopt:  # first start of this pair: take over the user's coins
                await adopt_coins(bot, adopt, client, paper_exchange)
            if saved:
                bot.restore(saved)
                log.info("%s: resumed saved state (%s, %d open orders)", symbol, bot.state.value, len(bot.orders))
                # Handed-over coins are part of the running budget but not of the config's USDT budget.
                extra = config.budget_for(symbol) + bot.adopted_value - bot.initial_budget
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

        # Short side: a sleeve per coin (real futures in live mode, simulated in paper mode),
        # plus simulated sleeves for the twins.
        sleeves: dict[str, ShortSleeve] = {}
        twin_sleeves: dict[str, ShortSleeve] = {}
        live_futures: LiveFuturesBroker | None = None
        twin_futures: PaperFutures | None = None
        paper_futures: PaperFutures | None = None
        if any(config.short_for(s).enabled or store.load_bot(SHORT_KEY + s) for s in config.symbols):
            keys = (secrets.mexc_api_key.get_secret_value(), secrets.mexc_api_secret.get_secret_value())                 if secrets.has_exchange_keys else ("", "")  # contract sizes are public data
            live_futures = LiveFuturesBroker(*keys)
            sizes = {s: await live_futures.contract_size(s) for s in config.symbols}
            if live:
                if not await live_futures.hedge_mode():
                    raise ConfigError("the MEXC futures account must be in hedge position mode for the short side")
                main_futures = live_futures
            else:
                paper_futures = PaperFutures(client.fetch_last_price, sizes)
                if saved_pf := store.load_value("paper_futures"):
                    paper_futures.restore(saved_pf)
                main_futures = paper_futures
            for bot in bots:
                sleeve = ShortSleeve(bot, main_futures, config.short_for(bot.symbol))
                if saved := store.load_bot(SHORT_KEY + bot.symbol):
                    sleeve.restore(saved)
                sleeves[bot.symbol] = sleeve
            if twins:
                twin_futures = PaperFutures(client.fetch_last_price, sizes)
                if saved_tf := store.load_value("twin_futures"):
                    twin_futures.restore(saved_tf)
                for twin in twins:
                    sleeve = ShortSleeve(twin, twin_futures, config.short_for(twin.symbol))
                    if saved := store.load_bot(TWIN_KEY + SHORT_KEY + twin.symbol):
                        sleeve.restore(saved)
                    twin_sleeves[twin.symbol] = sleeve
            for group in (sleeves, twin_sleeves):
                for sleeve in group.values():
                    sleeve.peers = list(group.values())

        reserve = config.capital_usdt - sum(config.budget_for(s) for s in config.symbols)
        lock = asyncio.Lock()

        def record_capital() -> None:
            capital = sum((b.initial_budget for b in bots), Decimal(0)) + reserve
            capital_history = store.load_value("capital_history") or {"entries": []}
            if not capital_history["entries"] or Decimal(capital_history["entries"][-1][1]) != capital:
                capital_history["entries"].append([int(time.time() * 1000), str(capital)])
                store.save({}, {"capital_history": capital_history})
            # The capital ladder only concerns the weighted pairs (fixed-budget pairs never grow).
            growth = store.load_value("growth_capital_history") or {"entries": []}
            if not growth["entries"] or Decimal(growth["entries"][-1][1]) != config.growth_capital:
                growth["entries"].append([int(time.time() * 1000), str(config.growth_capital)])
                store.save({}, {"growth_capital_history": growth})

        record_capital()

        def persist() -> None:
            fills = [f for b in bots for f in b.journal]
            events = [(b.symbol, ts, kind, msg) for b in bots for ts, kind, msg in b.events]
            states = {b.symbol: b.to_dict() for b in bots}
            states.update({TWIN_KEY + t.symbol: t.to_dict() for t in twins})
            states.update({SHORT_KEY + s: sl.to_dict() for s, sl in sleeves.items()})
            states.update({TWIN_KEY + SHORT_KEY + s: sl.to_dict() for s, sl in twin_sleeves.items()})
            values = {}
            if paper_exchange:
                values["paper_exchange"] = paper_exchange.to_dict()
            if twin_exchange:
                values["twin_exchange"] = twin_exchange.to_dict()
            if paper_futures:
                values["paper_futures"] = paper_futures.to_dict()
            if twin_futures:
                values["twin_futures"] = twin_futures.to_dict()
            store.save(states, values, fills, events)
            for b in bots + twins:
                b.journal.clear()
                b.events.clear()
            if bridge:
                for symbol, _, _, message in events:
                    bridge.notify(event_html(symbol, message), html=True)

        for group in (sleeves, twin_sleeves):
            for sleeve in group.values():
                sleeve.on_change = lambda: persist()  # save before every exchange action

        for sleeve in sleeves.values():  # resolve anything a crash interrupted
            await sleeve.reconcile()

        def record_equity() -> None:
            detail = {b.symbol: str(coin_equity(b, sleeves)) for b in bots}
            total = sum(Decimal(v) for v in detail.values()) + reserve
            if twins:
                detail["twin_total"] = str(sum(coin_equity(t, twin_sleeves) for t in twins) + reserve)
            parts = [pnl_parts(b, sleeves) for b in bots]
            detail["realized"] = str(sum((p[1] for p in parts), Decimal(0)))
            detail["unrealized"] = str(sum((p[2] for p in parts), Decimal(0)))
            store.record_equity(int(time.time() * 1000), str(total), detail)

        def current_values() -> tuple[Decimal, Decimal]:
            """(equity, realized so far) right now."""
            total = sum(coin_equity(b, sleeves) for b in bots) + reserve
            return total, sum((pnl_parts(b, sleeves)[1] for b in bots), Decimal(0))

        async def handle_command(command: str) -> str:
            if command in ("/start", "/help"):
                return HELP
            if command == "/summary":
                return await summary_text(scheduled=False), True
            hour = config.telegram.daily_summary_utc_hour
            if command in ("/autoinvest", "/autoinvest_on", "/autoinvest_off"):
                return await autoinvest_command(command), True
            if command in DAILY_PROFIT:
                now_ms = int(time.time() * 1000)
                current = current_values()
                days = daily_results(store, now_ms, 7, hour, current)
                window = window_result(store, now_ms, 7, hour, current)
                entries = (store.load_value("capital_history") or {}).get("entries", [])
                return daily_html(days, config.mode.value, hour, capital_at(entries, now_ms), 7, window), True
            async with lock:
                if command == "/status":
                    periods = period_results(store, int(time.time() * 1000), hour, current_values())
                    return status_message("MEXC Bot", bots, reserve, config.mode, twins, sleeves, twin_sleeves,
                                          periods, hour), True
                if command in ("/pause", "/stop"):  # a short is never left running unattended
                    for group in (sleeves, twin_sleeves):
                        for sleeve in group.values():
                            await sleeve.close(f"{command} command")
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

        async def summary_text(scheduled: bool) -> str:
            """The daily summary. Scheduled runs record the books check (it counts toward the
            capital-step criteria) and become the baseline for tomorrow's 'Today' line;
            on-demand /summary runs change neither."""
            if scheduled:
                record_equity()  # an exact value at the day boundary for /daily_profit
            last = store.load_value("last_summary") or {}
            trips = sum(b.round_trips for b in bots)
            total_now = sum(coin_equity(b, sleeves) for b in bots) + reserve
            realized_now = sum((pnl_parts(b, sleeves)[1] for b in bots), Decimal(0))
            now_ms = int(time.time() * 1000)
            title = "Daily summary" if scheduled else "Summary"
            text = status_message(title, bots, reserve, config.mode, twins, sleeves, twin_sleeves) + "\n"
            since = "Today" if scheduled else "Since the daily summary"
            if last:
                if "equity" in last:  # the result since the last summary, money added in between left out
                    entries = (store.load_value("capital_history") or {}).get("entries", [])
                    added = capital_at(entries, now_ms) - capital_at(entries, last["ts"])
                    day = total_now - Decimal(last["equity"]) - added
                    text += f"\n📆 {since}: <b>{signed(day)} USDT</b> ({pct(day / total_now)})"
                    if "realized" in last:
                        text += f" · locked in {signed(realized_now - Decimal(last['realized']))}"
                text += f"\n🔁 {trips - last['round_trips']:,} round trips since {'yesterday' if scheduled else 'the daily summary'}"
            if live:
                async with lock:  # never check in the middle of a trading step
                    try:
                        problems = await check_books(client.exchange, bots)
                        if sleeves:
                            problems += await check_shorts(live_futures, sleeves)
                    except Exception as e:
                        problems = [f"books check failed: {e}"]
                if scheduled:
                    checks = store.load_value("books_checks") or {"entries": []}
                    checks["entries"] = (checks["entries"] + [[now_ms, problems]])[-60:]
                    store.save({}, {"books_checks": checks})
                text += ("\n✅ Books match MEXC" if not problems
                         else "\n⚠️ <b>BOOKS MISMATCH - please check:</b>\n"
                         + "\n".join(html_escape(p) for p in problems))
            if scheduled and (line := await capital_check()):
                text += "\n" + line
            if scheduled:
                store.save({}, {"last_summary": {"date": datetime.now(timezone.utc).date().isoformat(),
                                                 "round_trips": trips, "equity": str(total_now), "ts": now_ms,
                                                 "realized": str(realized_now)}})
            return text

        async def capital_decision() -> tuple[AutoStep, Decimal, int]:
            """(the plan's step and why not yet, spot USDT outside the bot, now)."""
            now = int(time.time() * 1000)
            held = await client.fetch_balances()
            outside = held.get("USDT", Decimal(0)) - sum((b.quote for b in bots), Decimal(0))
            value, _ = current_values()
            invested = sum((b.initial_budget for b in bots), Decimal(0)) + reserve
            starts = [running_since(store, b.symbol, now) if b.state is GridState.RUNNING else None for b in bots]
            return auto_step(config, store, now, value, invested, outside, None if None in starts else max(starts)), outside, now

        async def autoinvest_command(command: str) -> str:
            """/autoinvest shows the automatic steps; /autoinvest_on and /autoinvest_off switch them."""
            nonlocal config
            if command != "/autoinvest":
                on = command == "/autoinvest_on"
                store.save({}, {SWITCH_KEY: {"enabled": on, "ts": int(time.time() * 1000)}})
                config = with_auto_capital(base_config, store)
                log.warning("automatic investment switched %s by Telegram command", "on" if on else "off")
            plan = config.capital_plan
            auto = store.load_value(AUTO_KEY) or {"added": "0", "entries": []}
            lines = [f"<b>🪜 Automatic investment: {'ON' if plan.auto else 'OFF'}</b>",
                     f"Added by the bot so far: {Decimal(auto['added']):,.0f} USDT"]
            if auto["entries"]:
                ts, amount = auto["entries"][-1]
                lines[-1] += f" (last: +{Decimal(amount):,.0f} on {datetime.fromtimestamp(ts / 1000, timezone.utc):%b %d})"
            if not plan.auto:
                lines.append("No capital steps until you send /autoinvest_on.")
            elif not live:
                lines.append("Automatic steps only run in live mode.")
            else:
                decision, outside, _ = await capital_decision()
                if decision.go:
                    lines.append(f"Next step +{decision.step:,.0f} USDT: due after the next daily summary.")
                else:
                    lines.append(f"Next step +{decision.step:,.0f} USDT when " + html_escape("; ".join(decision.reasons)) + ".")
                lines.append(f"Outside the bot: {outside:,.0f} USDT (always keeps {plan.buffer_usdt:,.0f})")
                lines.append("Send /autoinvest_off to stop it.")
            return "\n".join(lines)

        async def capital_check() -> str | None:
            """The automatic capital step (capital_plan.auto): the plan's step, taken once every
            check passes. Returns a line for the daily summary."""
            nonlocal config
            if not (live and config.capital_plan.auto):
                return None
            try:
                decision, outside, now = await capital_decision()
                if not decision.go:
                    return (f"🪜 Capital: next step +{decision.step:,.0f} USDT when "
                            + html_escape("; ".join(decision.reasons)))
                async with lock:  # never in the middle of a trading step
                    shares = await grow_capital(bots, twins, twin_exchange, config, decision.step)
                    auto = store.load_value(AUTO_KEY) or {"added": "0", "entries": []}
                    auto["added"] = str(Decimal(auto["added"]) + decision.step)
                    auto["entries"].append([now, str(decision.step)])
                    store.save({}, {AUTO_KEY: auto})
                    config = with_auto_capital(base_config, store)
                    record_capital()
                    persist()
                log.warning("automatic capital step: +%s USDT %s", decision.step, shares)
                pairs = ", ".join(f"{s} +{v:,.2f}" for s, v in shares.items())
                return (f"🪜 <b>Capital step: +{decision.step:,.0f} USDT</b> ({html_escape(pairs)}), no coins sold\n"
                        f"Kept outside the bot: {outside - decision.step:,.0f} USDT · next check in "
                        f"{config.capital_plan.step_days} days at the earliest")
            except Exception as e:  # a failed check must never stop trading or the summary
                log.exception("capital check failed")
                return f"🪜 Capital check failed: {html_escape(str(e))}"

        async def daily_summary() -> None:
            while True:
                try:
                    now = datetime.now(timezone.utc)
                    last = store.load_value("last_summary") or {}
                    if now.hour == config.telegram.daily_summary_utc_hour and last.get("date") != now.date().isoformat():
                        bridge.notify(await summary_text(scheduled=True), html=True)
                        log.info("daily summary sent")
                except Exception:  # a reporting problem must never stop trading
                    log.exception("daily summary failed - retrying in a minute")
                await asyncio.sleep(60)

        async def loss_watch() -> None:
            """Warn (no trading) when the bot's value falls below the money put in."""
            while True:
                try:
                    capital = sum((b.initial_budget for b in bots), Decimal(0)) + reserve
                    total, realized = current_values()
                    loss_pct = (capital - total) / capital * 100 if capital else Decimal(0)
                    saved = store.load_value("loss_alerts") or {}
                    sent = {Decimal(x) for x in saved.get("sent", [])}
                    new, now_sent = loss_alert_levels(loss_pct, config.telegram.loss_alert_pcts, sent)
                    if now_sent != sent:
                        store.save({}, {"loss_alerts": {"sent": sorted(str(x) for x in now_sent)}})
                    for level in new:
                        log.warning("loss alert: %.1f%% below the money put in", loss_pct)
                        bridge.notify(loss_alert_html(level, total, capital, realized), html=True)
                except Exception:  # a reporting problem must never stop trading
                    log.exception("loss watch failed - retrying in a minute")
                await asyncio.sleep(60)

        record_equity()  # baseline at every start, so reviews have a starting value

        try:
            async with asyncio.TaskGroup() as tasks:
                funding = {"last": None}

                async def twin_funding() -> None:
                    """Credit the twin's shorts with the real funding rate at each settlement."""
                    if not twin_futures:
                        return
                    now = datetime.now(timezone.utc)
                    slot = (now.date(), max(h for h in FUNDING_HOURS if h <= now.hour))
                    if funding["last"] is None:
                        funding["last"] = slot
                    elif slot != funding["last"]:
                        funding["last"] = slot
                        for symbol in twin_futures.positions:
                            rate = (await client.exchange.fetch_funding_rate(swap_symbol(symbol))).get("fundingRate")
                            if rate is not None:
                                twin_futures.apply_funding(symbol, Decimal(str(rate)), await client.fetch_last_price(symbol))

                tasks.create_task(run_bots(bots, config.poll_interval_sec, config.status_interval_min,
                                           persist, record_equity, lock, twins, sleeves, twin_sleeves, twin_funding))
                if bridge:
                    bridge.notify(status_message("Bot started", bots, reserve, config.mode, twins, sleeves, twin_sleeves)
                                  + "\n\nSend /help for commands.", html=True)
                    tasks.create_task(bridge.run_sender())
                    tasks.create_task(bridge.run_commands(handle_command, COMMANDS))
                    tasks.create_task(daily_summary())
                    tasks.create_task(loss_watch())
        finally:
            persist()
            log_status(bots, sleeves)
            store.close()
            if bridge:
                await bridge.client.close()
            if live_futures:
                await live_futures.close()


async def adopt_coins(bot: GridBot, coins: Decimal, client: MexcClient, paper: PaperExchange | None) -> None:
    """Hand the user's existing coins to a new grid, after checking they are really there."""
    if paper is not None:
        paper.free[bot.market.base] += coins  # paper mode: simulate the holding
    else:
        balance = await client.exchange.fetch_balance()
        free = Decimal(str((balance.get("free") or {}).get(bot.market.base) or 0))
        if free < coins:
            raise ConfigError(f"{bot.symbol}: adopt_coins is {coins} but only {free} {bot.market.base} "
                              "is free on the account")
    price = await client.fetch_last_price(bot.symbol)
    log.info(bot.adopt(coins, price))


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


async def grow_capital(bots: list[GridBot], twins: list[GridBot], twin_exchange: PaperExchange | None,
                       config: BotConfig, step: Decimal) -> dict[str, Decimal]:
    """Split a capital step over the weighted pairs by weight (as a raised capital_usdt would)
    and add it to each grid and its twin. Nothing is sold."""
    weights = {s: p.weight for s, p in config.pairs.items() if p.weight}
    total = sum(weights.values(), Decimal(0))
    shares = {s: step * w / total for s, w in weights.items()}
    for bot in bots:
        if shares.get(bot.symbol):
            await bot.add_capital(shares[bot.symbol])
    for twin in twins:
        if shares.get(twin.symbol) and twin_exchange is not None:
            twin_exchange.free[twin.market.quote] += shares[twin.symbol]
            await twin.add_capital(shares[twin.symbol])
    return shares


def loss_alert_levels(loss_pct: Decimal, levels: list[Decimal], sent: set[Decimal]) -> tuple[list[Decimal], set[Decimal]]:
    """Levels the loss has newly reached (each is announced once) and the updated set of
    announced levels; a level re-arms once the loss is back under half of it."""
    new = [level for level in levels if loss_pct >= level and level not in sent]
    return new, {level for level in sent if loss_pct >= level / 2} | set(new)


def unmanaged_pairs(store: StateStore, config: BotConfig) -> list[str]:
    """Saved pairs that left the config without being retired: their orders, coins or short
    would otherwise sit on the exchange with nobody watching them."""
    out = []
    for symbol in store.saved_symbols():
        if symbol.startswith((TWIN_KEY, SHORT_KEY)) or symbol in config.pairs:
            continue
        state = store.load_bot(symbol) or {}
        short = store.load_bot(SHORT_KEY + symbol) or {}
        if state.get("state") != "stopped" or state.get("orders") or short.get("state", "flat") != "flat":
            out.append(symbol)
    return out


async def retire_pair(bot: GridBot, sleeve: ShortSleeve | None) -> str:
    """Close a pair for good: its short first (the margin goes back to the grid), then the
    grid's orders and coins (sold to USDT). The pair stays stopped."""
    if sleeve and sleeve.state is not SleeveState.FLAT:
        await sleeve.reconcile()  # settle an interrupted open or close first
        await sleeve.close("pair retired")
    return await bot.halt()


async def retire_pairs(config: BotConfig, secrets: Secrets, symbols: list[str]) -> list[str]:
    """Retire live pairs before they are taken out of the config (the bot must be stopped).
    Each pair is saved as stopped with all of its money in USDT."""
    if config.mode is not Mode.LIVE:
        raise ConfigError("retire is for live mode; in paper mode just remove the pair")
    if unknown := [s for s in symbols if s not in config.pairs]:
        raise ConfigError(f"{', '.join(unknown)}: not in the config - retire a pair before removing it")
    store = StateStore(state_path(config))
    futures: LiveFuturesBroker | None = None
    lines = []
    try:
        async with MexcClient(secrets) as client:
            markets = await client.load_markets(symbols)
            broker = LiveBroker(client)
            for symbol in symbols:
                saved = store.load_bot(symbol)
                if not saved:
                    lines.append(f"{symbol}: no saved state, nothing to close")
                    continue
                bot = GridBot(symbol, markets[symbol], config.grid_for(symbol), config.budget_for(symbol), broker)
                bot.restore(saved)
                broker.track(symbol, bot.orders)
                sleeve: ShortSleeve | None = None

                def save() -> None:
                    states = {symbol: bot.to_dict()} | ({SHORT_KEY + symbol: sleeve.to_dict()} if sleeve else {})
                    store.save(states, {}, list(bot.journal), [(symbol, ts, k, m) for ts, k, m in bot.events])
                    bot.journal.clear()
                    bot.events.clear()

                if saved_short := store.load_bot(SHORT_KEY + symbol):
                    if futures is None:
                        futures = LiveFuturesBroker(secrets.mexc_api_key.get_secret_value(),
                                                    secrets.mexc_api_secret.get_secret_value())
                    sleeve = ShortSleeve(bot, futures, config.short_for(symbol))
                    sleeve.restore(saved_short)
                    sleeve.on_change = save  # saved before every exchange action, like the bot does
                    # The other pairs' shorts share the futures account: never take their USDT.
                    sleeve.peers = [sleeve] + [
                        SimpleNamespace(state=SleeveState(state["state"])) for other in config.symbols
                        if other != symbol and (state := store.load_bot(SHORT_KEY + other))]
                lines.append(await retire_pair(bot, sleeve))
                save()
    finally:
        if futures:
            await futures.close()
        store.close()
    return lines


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
    sleeves: dict[str, ShortSleeve] | None = None,
    shadow_sleeves: dict[str, ShortSleeve] | None = None,
    extra: Callable | None = None,
) -> None:
    sleeves, shadow_sleeves = sleeves or {}, shadow_sleeves or {}
    lock = lock or asyncio.Lock()
    last_status = time.monotonic()
    while True:
        async with lock:
            for bot in bots:
                sleeve = sleeves.get(bot.symbol)
                try:
                    if sleeve:
                        await sleeve.before_grid_step()  # hand USDT back before a grid restart
                    if bot.state is GridState.NEW:
                        await bot.start()
                    else:
                        await bot.step()
                    if sleeve:
                        await sleeve.after_grid_step()
                except GridError:
                    raise  # configuration problem - retrying won't help
                except ccxt.NetworkError as e:
                    log.warning("%s: network error, retrying next poll: %s", bot.symbol, e)
                except Exception:
                    log.exception("%s: unexpected error, retrying next poll", bot.symbol)
            for twin in shadow:  # simulated twins never affect live trading
                sleeve = shadow_sleeves.get(twin.symbol)
                try:
                    if sleeve:
                        await sleeve.before_grid_step()
                    if twin.state is GridState.NEW:
                        await twin.start()
                    else:
                        await twin.step()
                    if sleeve:
                        await sleeve.after_grid_step()
                except Exception as e:
                    log.debug("twin %s: %s", twin.symbol, e)
            if extra:
                try:
                    await extra()
                except Exception as e:
                    log.debug("extra cycle task: %s", e)
            if after_cycle:
                after_cycle()

        if time.monotonic() - last_status >= status_interval_min * 60:
            log_status(bots, sleeves)
            if on_status:
                on_status()
            last_status = time.monotonic()
        await asyncio.sleep(poll_interval_sec)


def log_status(bots: list[GridBot], sleeves: dict[str, ShortSleeve] | None = None) -> None:
    for bot in bots:
        extra = ""
        if sleeves and bot.symbol in sleeves:
            total = coin_equity(bot, sleeves)
            extra = (f" | {sleeves[bot.symbol].summary()} | coin total {total:.2f} USDT "
                     f"({(total / bot.initial_budget - 1) * 100:+.2f}%)")
        log.info("STATUS %s%s", bot.summary(), extra)


async def check_shorts(futures: LiveFuturesBroker, sleeves: dict[str, ShortSleeve]) -> list[str]:
    """Each sleeve's position must match the exchange; a flat sleeve must have none."""
    problems = []
    for symbol, sleeve in sleeves.items():
        position = await futures.short_position(symbol)
        held = position.contracts if position else 0
        expected = sleeve.contracts if sleeve.state is SleeveState.OPEN else 0
        if held != expected:
            problems.append(f"{symbol} short: bot expects {expected} contracts, MEXC shows {held}")
    return problems
