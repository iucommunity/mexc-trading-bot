"""Books check: do the bot's records agree with what MEXC actually holds?"""

from __future__ import annotations

from decimal import Decimal

from mexcbot.broker.live import CLIENT_ID_PREFIX
from mexcbot.grid.bot import GridBot
from mexcbot.market import to_decimal


async def check_books(exchange, bots: list[GridBot]) -> list[str]:
    """Return a list of problems (empty when everything matches).

    Compares each grid's tracked orders with the bot-prefixed open orders on MEXC, and
    the coins each grid holds with the account balance. The account may hold extra coins
    of its own (bought by hand), so only a shortfall counts as a problem.
    """
    problems = []
    balance = await exchange.fetch_balance()
    totals = balance.get("total", {})
    for bot in bots:
        open_orders = await exchange.fetch_open_orders(bot.symbol)
        on_exchange = {o["id"] for o in open_orders if str(o.get("clientOrderId") or "").startswith(CLIENT_ID_PREFIX)}
        tracked = set(bot.orders)
        if missing := tracked - on_exchange:
            problems.append(f"{bot.symbol}: {len(missing)} tracked orders are not open on MEXC")
        if extra := on_exchange - tracked:
            problems.append(f"{bot.symbol}: {len(extra)} bot orders on MEXC are not tracked")
        held = to_decimal(totals.get(bot.market.base) or 0)
        if held < bot.base:
            problems.append(f"{bot.symbol}: bot expects {bot.base} {bot.market.base}, MEXC holds {held}")
    usdt = to_decimal(totals.get("USDT") or 0)
    needed = sum((b.quote for b in bots), Decimal(0))
    if usdt < needed:
        problems.append(f"bot expects {needed:.2f} USDT across grids, MEXC holds {usdt:.2f}")
    return problems
