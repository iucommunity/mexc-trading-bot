"""Command-line entry point: `mexcbot <command>`."""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys

import ccxt.async_support as ccxt

from mexcbot import __version__
from mexcbot.config import ConfigError, Secrets, load_config, validate_runtime
from mexcbot.exchange import MexcClient
from mexcbot.logging_setup import setup_logging

log = logging.getLogger("mexcbot")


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


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="mexcbot", description="MEXC spot trading bot")
    parser.add_argument("-c", "--config", default="config.yaml", help="path to config YAML")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("check", help="verify config, connectivity and API key")
    args = parser.parse_args(argv)

    try:
        if args.command == "check":
            # aiodns (used by ccxt/aiohttp) needs a selector loop on Windows.
            return asyncio.run(cmd_check(args.config), loop_factory=asyncio.SelectorEventLoop)
    except ConfigError as e:
        print(f"Config error: {e}", file=sys.stderr)
        return 2
    return 1


if __name__ == "__main__":
    sys.exit(main())
