"""Command-line entry point: `mexcbot <command>`."""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys

import ccxt.async_support as ccxt

from mexcbot import __version__
from mexcbot.config import ConfigError, Mode, Secrets, load_config, validate_runtime
from mexcbot.exchange import MexcClient
from mexcbot.logging_setup import setup_logging
from mexcbot.runner import run_trading, state_path

log = logging.getLogger("mexcbot")

WARMUP_MONTHS = 4  # history loaded before a backtest window (100-day trend average + ATR)


async def cmd_check(config_path: str) -> int:
    """Verify config, connectivity, market rules and (if keys are set) account access."""
    config = load_config(config_path)
    secrets = Secrets()
    validate_runtime(config, secrets)
    setup_logging(config.log_dir, config.log_level)

    log.info("mexcbot %s | mode=%s | symbols=%s", __version__, config.mode.value, config.symbols)

    async with MexcClient(secrets) as client:
        markets = await client.load_markets(config.symbols)
        for symbol, m in markets.items():
            price = await client.fetch_last_price(symbol)
            log.info(
                "%s last=%s tick=%s step=%s min_cost=%s %s maker=%s%% taker=%s%%",
                symbol, price, m.tick_size, m.step_size, m.min_cost, m.quote,
                m.maker_fee * 100, m.taker_fee * 100,
            )

        if not secrets.has_exchange_keys:
            log.warning("No API keys in .env - skipped account check (fine for paper mode)")
            return 0

        try:
            balances = await client.fetch_balances()
        except ccxt.AuthenticationError as e:
            log.error("API key rejected by MEXC: %s", e)
            return 1
        except ccxt.PermissionDenied as e:
            log.error("API key lacks permission (is this server's IP whitelisted?): %s", e)
            return 1

        log.info("API key OK. Balances: %s", {k: str(v) for k, v in balances.items()} or "none")
    return 0


async def cmd_run(config_path: str, confirm_live: bool) -> int:
    config = load_config(config_path)
    secrets = Secrets()
    validate_runtime(config, secrets)
    if config.mode is Mode.LIVE and not confirm_live:
        raise ConfigError("mode is 'live' - this trades real money. Re-run with --confirm-live to proceed.")
    setup_logging(config.log_dir, config.log_level)

    log.info(
        "mexcbot %s starting | mode=%s | capital=%s USDT | reserve=%s%% | state=%s",
        __version__, config.mode.value, config.capital_usdt, config.reserve_pct, state_path(config),
    )
    if config.mode is Mode.LIVE:
        log.warning("LIVE MODE: placing real orders on MEXC")
    await run_trading(config, secrets)
    return 0


async def cmd_telegram_setup() -> int:
    """Find your chat id and send a test message."""
    from mexcbot.notify.telegram import TelegramClient, TelegramError

    secrets = Secrets()
    if not secrets.telegram_bot_token or not secrets.telegram_bot_token.get_secret_value():
        print("Set TELEGRAM_BOT_TOKEN in .env (create a bot with @BotFather), send /start to it, then run this again.")
        return 2
    client = TelegramClient(secrets.telegram_bot_token.get_secret_value())
    try:
        me = await client.call("getMe")
        print(f"Bot: @{me['username']}")
        chats = {}
        for update in await client.get_updates(None, timeout=0):
            chat = (update.get("message") or {}).get("chat") or {}
            if chat:
                chats[str(chat["id"])] = chat.get("username") or chat.get("first_name") or ""
        if not chats:
            print(f"No messages yet. Open Telegram, send /start to @{me['username']}, then run this again.")
        for chat_id, name in chats.items():
            print(f"Chat id {chat_id} ({name}) -> put TELEGRAM_CHAT_ID={chat_id} in .env")
        if secrets.telegram_chat_id:
            await client.send_message(secrets.telegram_chat_id, "mexcbot is connected. Send /help for commands.")
            print(f"Test message sent to chat {secrets.telegram_chat_id}.")
    except TelegramError as e:
        print(f"Telegram error: {e}")
        return 1
    finally:
        await client.close()
    return 0


async def cmd_live_selftest(config_path: str) -> int:
    """Check the live order path with one tiny order that cannot fill, then cancel it."""
    from decimal import Decimal

    from mexcbot.broker.live import CLIENT_ID_PREFIX, LiveBroker
    from mexcbot.models import Side

    config = load_config(config_path)
    secrets = Secrets()
    if not secrets.has_exchange_keys:
        raise ConfigError("live-selftest needs MEXC_API_KEY and MEXC_API_SECRET in .env")
    setup_logging(config.log_dir, config.log_level)
    symbol = config.symbols[0]
    async with MexcClient(secrets) as client:
        markets = await client.load_markets(config.symbols)
        m = markets[symbol]
        balances = await client.fetch_balances()
        print(f"1. API key works. Free USDT: {balances.get('USDT', 0)}")
        price = await client.fetch_last_price(symbol)
        buy_price = m.round_price(price * Decimal("0.8"), "down")
        amount = m.floor_amount(Decimal("6") / buy_price)
        broker = LiveBroker(client)
        order_id = None
        try:
            order_id = await broker.place_limit(symbol, Side.BUY, buy_price, amount)
            print(f"2. Placed test buy {amount} {m.base} @ {buy_price} (20% below market {price}): order {order_id}")
            open_orders = {o["id"]: o for o in await client.exchange.fetch_open_orders(symbol)}
            ok = order_id in open_orders and str(open_orders[order_id].get("clientOrderId", "")).startswith(CLIENT_ID_PREFIX)
            print(f"3. Order visible with bot client id: {'yes' if ok else 'NO'}")
            test_id, order_id = order_id, None
            fill = await broker.cancel(symbol, test_id)
            still_open = any(o["id"] == test_id for o in await client.exchange.fetch_open_orders(symbol))
            print(f"4. Cancelled: {'yes' if not still_open and fill is None else 'NO'}")
            print("SELF-TEST PASSED" if ok and fill is None and not still_open else "SELF-TEST FAILED")
            return 0 if ok and fill is None and not still_open else 1
        finally:
            if order_id:  # something failed after placing: never leave the test order behind
                await broker.cancel(symbol, order_id)
                print("   (test order cancelled during clean-up)")


async def cmd_review(config_path: str, send: bool, days: int, settings: bool) -> int:
    """Weekly review: print it, and with --send deliver it to Telegram."""
    from mexcbot.notify.telegram import TelegramClient
    from mexcbot.notify.format import plain
    from mexcbot.notify.telegram import TelegramError
    from mexcbot.review import (available_for_plan, gather_review, now_ms, remember_review, review_html, review_text,
                                settings_check, with_auto_capital)
    from mexcbot.store import StateStore

    config = load_config(config_path)
    setup_logging(config.log_dir, config.log_level)
    path = state_path(config)
    if not path.exists():
        print(f"No saved state for mode '{config.mode.value}' yet.")
        return 0
    lines = None
    if settings:
        try:
            lines = await asyncio.to_thread(settings_check, config, config.data_dir)
        except Exception as e:  # the review still goes out without this part
            log.exception("settings check failed")
            lines = [f"settings check failed: {e}"]
    store = StateStore(path)
    config = with_auto_capital(config, store)
    try:
        try:
            available = await available_for_plan(config, store)
        except Exception as e:  # the review still goes out without the balance
            log.warning("could not read the account balance for the capital plan: %s", e)
            available = None
        review = gather_review(config, store, now_ms(), days, lines, available)
        print(review_text(review))
        if send:
            secrets = Secrets()
            if not secrets.has_telegram:
                print("Telegram is not configured; not sent.")
                return 1
            client = TelegramClient(secrets.telegram_bot_token.get_secret_value())
            html = review_html(review)
            try:
                try:
                    await client.send_message(secrets.telegram_chat_id, html, html=True)
                except TelegramError as e:  # formatting rejected: send it plain rather than not at all
                    log.warning("styled review rejected (%s) - sending plain text", e)
                    await client.send_message(secrets.telegram_chat_id, plain(html))
            finally:
                await client.close()
            remember_review(config, store, now_ms())
            print("Sent to Telegram.")
    finally:
        store.close()
    return 0


async def cmd_retire(config_path: str, symbols: list[str], confirm_live: bool) -> int:
    from mexcbot.runner import retire_pairs

    config = load_config(config_path)
    secrets = Secrets()
    validate_runtime(config, secrets)
    if not confirm_live:
        raise ConfigError("retire sells the pairs' coins and closes their shorts on MEXC. "
                          "Stop the bot first, then re-run with --confirm-live.")
    setup_logging(config.log_dir, config.log_level)
    log.warning("retiring %s: closing shorts, cancelling orders, selling coins to USDT", ", ".join(symbols))
    for line in await retire_pairs(config, secrets, symbols):
        log.info(line)
        print(line)
    print("Done. Now remove these pairs from config.yaml and start the bot.")
    return 0


async def cmd_futures_selftest(config_path: str) -> int:
    """Prove futures access: move 15 USDT to futures, place and cancel one unfillable short
    (20% above market), and move the USDT back."""
    from decimal import Decimal

    from mexcbot.broker.futures import LiveFuturesBroker, swap_symbol

    config = load_config(config_path)
    secrets = Secrets()
    if not secrets.has_exchange_keys:
        raise ConfigError("futures-selftest needs MEXC_API_KEY and MEXC_API_SECRET in .env")
    broker = LiveFuturesBroker(secrets.mexc_api_key.get_secret_value(), secrets.mexc_api_secret.get_secret_value())
    ex, symbol = broker.ex, swap_symbol(config.symbols[0])
    order_id, moved = None, False
    try:
        print(f"1. Hedge position mode: {'yes' if await broker.hedge_mode() else 'NO - switch it on in MEXC futures settings'}")
        await broker.transfer_to_futures(Decimal(15))
        moved = True
        print(f"2. Moved 15 USDT to futures (futures free: {await broker.futures_free_usdt()})")
        last = (await ex.fetch_ticker(symbol))["last"]
        order = await ex.create_order(symbol, "limit", "sell", 1, round(last * 1.2, 1),
                                      {"marginMode": "isolated", "leverage": 1, "hedged": True})
        order_id = order["id"]
        visible = any(o["id"] == order_id for o in await ex.fetch_open_orders(symbol))
        print(f"3. Placed 1-contract short 20% above {last}: visible {'yes' if visible else 'NO'}")
        await ex.cancel_order(order_id, symbol)
        order_id = None
        gone = not await ex.fetch_open_orders(symbol) and await broker.short_position(config.symbols[0]) is None
        print(f"4. Cancelled, no position: {'yes' if gone else 'NO'}")
        print("FUTURES SELF-TEST PASSED" if visible and gone else "FUTURES SELF-TEST FAILED")
        return 0 if visible and gone else 1
    finally:
        if order_id:
            await ex.cancel_order(order_id, symbol)
        if moved:
            back = await broker.futures_free_usdt()
            await broker.transfer_to_spot(back)
            print(f"5. Moved {back:.2f} USDT back to spot")
        await broker.close()


def cmd_status(config_path: str) -> int:
    """Summarise the saved state without contacting the exchange."""
    from datetime import datetime, timezone
    from decimal import Decimal

    from mexcbot.store import StateStore

    config = load_config(config_path)
    path = state_path(config)
    if not path.exists():
        print(f"No saved state yet for mode '{config.mode.value}' ({path}).")
        return 0
    store = StateStore(path)
    fmt_ts = lambda ms: datetime.fromtimestamp(ms / 1000, timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    print(f"mode: {config.mode.value}   state: {path}")
    total = Decimal(0)
    for symbol in config.symbols:
        data = store.load_bot(symbol)
        if not data:
            print(f"  {symbol}: not started")
            continue
        price = Decimal(data["last_price"] or 0)
        equity = Decimal(data["quote"]) + Decimal(data["base"]) * price
        budget = Decimal(data["initial_budget"])
        total += equity
        trips = data["retired_round_trips"] + ((data["engine"] or {}).get("round_trips") or 0)
        print(f"  {symbol}: {data['state']}{' (buys paused)' if data['buys_paused'] else ''}  "
              f"equity {equity:.2f} USDT ({(equity / budget - 1) * 100:+.2f}%)  price {price}  "
              f"round trips {trips}  open orders {len(data['orders'])}  "
              f"stop-losses {data['stop_losses']}  trend exits {data['trend_exits']}")
    print("recent events:")
    for ts, symbol, kind, message in store.recent_events(8):
        print(f"  {fmt_ts(ts)}  {symbol:9s} {message}")
    print("recent fills:")
    for ts, symbol, side, price, amount in store.recent_fills(8):
        print(f"  {fmt_ts(ts)}  {symbol:9s} {side:4s} {amount} @ {price}")
    store.close()
    return 0


def cmd_download_data(config_path: str, months: int) -> int:
    from mexcbot.backtest.data import download_history, last_complete_months

    config = load_config(config_path)
    setup_logging(config.log_dir, config.log_level)
    month_list = last_complete_months(months)
    log.info("downloading %s..%s 1m candles for %s", month_list[0], month_list[-1], config.symbols)
    download_history(config.symbols, month_list, config.data_dir)
    log.info("done - cached under %s", config.data_dir / "history")
    return 0


def cmd_backtest(config_path: str, months: int, out_dir: str, workers: int | None) -> int:
    """Walk-forward backtest of the grid on the configured pairs; writes JSON + HTML report."""
    import time
    from datetime import date
    from pathlib import Path

    import ccxt as ccxt_sync

    from mexcbot.backtest.data import (
        compare_with_mexc, download_history, fetch_mexc_minutes, last_complete_months, load_history,
    )
    from mexcbot.backtest.report import write_report
    from mexcbot.backtest.results import save_json, to_json
    from mexcbot.backtest.walkforward import walk_forward
    from mexcbot.broker.paper import PaperExchange
    from mexcbot.market import MarketInfo

    config = load_config(config_path)
    setup_logging(config.log_dir, config.log_level)
    # Extra months before the analysis window warm up the ATR range and trend average.
    history_months = last_complete_months(months + WARMUP_MONTHS)
    month_list = history_months[WARMUP_MONTHS:]
    download_history(config.symbols, history_months, config.data_dir)

    mexc = ccxt_sync.mexc()
    mexc.load_markets()
    markets = {s: MarketInfo.from_ccxt(mexc.market(s)) for s in config.symbols}
    parity = {
        s: compare_with_mexc(load_history(s, month_list[-1:], config.data_dir), fetch_mexc_minutes(s, 25))
        for s in config.symbols
    }
    for s, p in parity.items():
        log.info("%s archive vs MEXC: %s", s, {k: round(v, 5) for k, v in p.items()})

    budgets = {s: float(config.budget_for(s)) for s in config.symbols}
    started = time.monotonic()
    shown = [-10]

    def progress(n: int, total: int) -> None:
        pct = n * 100 // total
        if pct >= shown[0] + 10 or n == total:
            shown[0] = pct
            log.info("backtest %d/%d runs (%d%%), %.0fs", n, total, pct, time.monotonic() - started)

    results = walk_forward(
        config.symbols, markets, {s: config.grid_for(s) for s in config.symbols}, budgets,
        month_list, config.data_dir, workers=workers, progress=progress, history_months=history_months,
    )
    first = markets[config.symbols[0]]
    extra = {
        "generated": date.today().isoformat(),
        "defaults": {
            s: {
                "spacing_pct": float(g.spacing_pct), "atr_multiplier": float(g.range.atr_multiplier),
                "stop_loss_pct": float(g.stop_loss_pct), "restart_after_stop_hours": g.restart_after_stop_hours,
                "trend_sma_days": g.trend.sma_days if g.trend.enabled else None,
                "trend_mode": g.trend.on_downtrend,
            }
            for s, g in ((s, config.grid_for(s)) for s in config.symbols)
        },
        "assumptions": {
            "maker_fee": float(first.maker_fee), "taker_fee": float(first.taker_fee),
            "slippage": float(PaperExchange({}, {}).slippage),
        },
    }
    data = to_json(results, parity, float(config.capital_usdt) - sum(budgets.values()), extra)
    stem = Path(out_dir) / f"backtest-{date.today().isoformat()}"
    save_json(data, stem.with_suffix(".json"))
    report = write_report(data, stem.with_suffix(".html"))

    for name, curve in data["portfolio"].items():
        m = curve["metrics"]
        log.info(
            "out-of-sample %-9s return=%+.1f%% per_year=%+.1f%% max_drawdown=%.1f%%",
            name, m["total_return"] * 100, m["cagr"] * 100, m["max_drawdown"] * 100,
        )
    log.info("recommended settings: %s", data["recommended"])
    log.info("report: %s", report.resolve())
    return 0


def cmd_report(json_path: str, out: str | None) -> int:
    import json
    from pathlib import Path

    from mexcbot.backtest.report import write_report

    src = Path(json_path)
    path = write_report(json.loads(src.read_text(encoding="utf-8")), Path(out) if out else src.with_suffix(".html"))
    print(path.resolve())
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="mexcbot", description="MEXC spot trading bot")
    parser.add_argument("-c", "--config", default="config.yaml", help="path to config YAML")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("check", help="verify config, connectivity and API key")
    run = sub.add_parser("run", help="run the grid bot (resumes saved state)")
    run.add_argument("--confirm-live", action="store_true", help="required when mode is 'live'")
    sub.add_parser("status", help="show the saved bot state and recent activity")
    sub.add_parser("telegram-setup", help="find your Telegram chat id and send a test message")
    sub.add_parser("live-selftest", help="place and cancel one tiny unfillable order on MEXC")
    sub.add_parser("futures-selftest", help="check futures access with one unfillable short, then clean up")
    rt = sub.add_parser("retire", help="close pairs for good (short, orders, coins to USDT) before removing them")
    rt.add_argument("symbols", nargs="+", help="e.g. BTC/USDT ETH/USDT")
    rt.add_argument("--confirm-live", action="store_true", help="required: this trades real money")
    rv = sub.add_parser("review", help="weekly review: results, twin, books, settings, capital step")
    rv.add_argument("--send", action="store_true", help="send it to Telegram")
    rv.add_argument("--days", type=int, default=7)
    rv.add_argument("--no-settings-check", action="store_true", help="skip the 12-month settings sweep")
    dl = sub.add_parser("download-data", help="download 1-minute history for backtesting")
    dl.add_argument("--months", type=int, default=36)
    bt = sub.add_parser("backtest", help="walk-forward backtest + HTML report")
    bt.add_argument("--months", type=int, default=36)
    bt.add_argument("--out", default="reports", help="output directory")
    bt.add_argument("--workers", type=int, default=None, help="parallel processes (default: CPUs - 1)")
    rp = sub.add_parser("report", help="re-render an HTML report from a backtest JSON file")
    rp.add_argument("json_path")
    rp.add_argument("--out", default=None)
    args = parser.parse_args(argv)

    try:
        # Backtesting is CPU-bound and uses worker processes, not asyncio.
        if args.command == "download-data":
            return cmd_download_data(args.config, args.months)
        if args.command == "backtest":
            return cmd_backtest(args.config, args.months, args.out, args.workers)
        if args.command == "report":
            return cmd_report(args.json_path, args.out)
        if args.command == "status":
            return cmd_status(args.config)
    except ConfigError as e:
        print(f"Config error: {e}", file=sys.stderr)
        return 2

    coro = {
        "check": lambda: cmd_check(args.config),
        "run": lambda: cmd_run(args.config, args.confirm_live),
        "telegram-setup": cmd_telegram_setup,
        "live-selftest": lambda: cmd_live_selftest(args.config),
        "futures-selftest": lambda: cmd_futures_selftest(args.config),
        "retire": lambda: cmd_retire(args.config, args.symbols, args.confirm_live),
        "review": lambda: cmd_review(args.config, args.send, args.days, not args.no_settings_check),
    }[args.command]()
    try:
        # aiodns (used by ccxt/aiohttp) needs a selector loop on Windows.
        return asyncio.run(coro, loop_factory=asyncio.SelectorEventLoop)
    except ConfigError as e:
        print(f"Config error: {e}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("stopped", file=sys.stderr)
        return 0


if __name__ == "__main__":
    sys.exit(main())
