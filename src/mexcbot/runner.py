"""Main loop: drives one GridBot per configured pair."""

from __future__ import annotations

import asyncio
import logging
import time

import ccxt.async_support as ccxt

from mexcbot.grid.bot import GridBot, GridState
from mexcbot.grid.engine import GridError

log = logging.getLogger("mexcbot.runner")


async def run_bots(bots: list[GridBot], poll_interval_sec: float, status_interval_min: float) -> None:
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

        if time.monotonic() - last_status >= status_interval_min * 60:
            log_status(bots)
            last_status = time.monotonic()
        await asyncio.sleep(poll_interval_sec)


def log_status(bots: list[GridBot]) -> None:
    for bot in bots:
        log.info("STATUS %s", bot.summary())
