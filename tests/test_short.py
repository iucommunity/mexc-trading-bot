"""Short sleeve: opens while the grid waits, hands the USDT back before the grid restarts,
and recovers cleanly from interrupted transitions."""

from decimal import Decimal

import pytest

from mexcbot.broker.futures import PaperFutures
from mexcbot.config import ShortSettings
from mexcbot.grid.bot import GridState
from mexcbot.grid.short import ShortSleeve, SleeveState
from test_grid_bot import BUDGET, DAY_MIN, DOWNTREND, UPTREND, started_bot

D = Decimal
SIZE = D("0.01")  # coins per contract


async def waiting_grid_with_sleeve(size="0.5"):
    bot, broker, exchange = await started_bot(DOWNTREND, trend={"enabled": True, "sma_days": 50})
    assert bot.state is GridState.WAITING

    async def price(symbol):
        return broker.price

    futures = PaperFutures(price, {"BTC/USDT": SIZE})
    sleeve = ShortSleeve(bot, futures, ShortSettings(enabled=True, size=D(size)))
    sleeve.peers = [sleeve]
    return bot, broker, futures, sleeve


def total(bot, sleeve):
    return bot.equity(bot.broker.price) + sleeve.equity()


async def test_opens_with_half_the_grid_money_when_waiting():
    bot, broker, futures, sleeve = await waiting_grid_with_sleeve()
    await sleeve.after_grid_step()
    assert sleeve.state is SleeveState.OPEN
    assert sleeve.contracts == int(BUDGET * D("0.5") / (SIZE * D("100.5")))
    assert bot.quote == BUDGET - sleeve.margin_in  # half stays in spot
    assert BUDGET - total(bot, sleeve) < D("0.2")  # only the opening costs are gone
    assert any(kind == "short_opened" for _, kind, _ in bot.events)


async def test_falling_price_profits_and_uptrend_returns_money_before_grid_restarts():
    bot, broker, futures, sleeve = await waiting_grid_with_sleeve()
    await sleeve.after_grid_step()
    broker.move("90")  # price falls 10%
    await sleeve.before_grid_step()
    assert sleeve.state is SleeveState.OPEN and total(bot, sleeve) > BUDGET + 15

    broker.daily_closes = UPTREND
    broker.move("90", minutes=DAY_MIN)
    await sleeve.before_grid_step()  # trend is back up: close first...
    assert sleeve.state is SleeveState.FLAT and futures.free < D("0.01")  # transfers move whole cents
    assert bot.quote > BUDGET + 15 and sleeve.realized > 15 and sleeve.trades == 1
    await bot.step()  # ...so the grid restarts with all of its USDT
    assert bot.state is GridState.RUNNING
    assert bot.engine.quote_per_slot * len(bot.engine.slots) > BUDGET  # sized on the larger balance


async def test_rising_price_loses_and_is_closed_by_the_trend_rule():
    bot, broker, futures, sleeve = await waiting_grid_with_sleeve()
    await sleeve.after_grid_step()
    broker.move("105")
    broker.daily_closes = UPTREND
    broker.move("105", minutes=DAY_MIN)
    await sleeve.before_grid_step()
    assert sleeve.state is SleeveState.FLAT and sleeve.realized < 0
    assert bot.quote == pytest.approx(BUDGET + sleeve.realized, abs=D("0.01"))


async def test_no_short_after_kill_switch():
    bot, broker, futures, sleeve = await waiting_grid_with_sleeve()
    await bot.halt()
    await sleeve.after_grid_step()
    assert sleeve.state is SleeveState.FLAT


async def test_manual_close_and_disabled_setting():
    bot, broker, futures, sleeve = await waiting_grid_with_sleeve()
    await sleeve.after_grid_step()
    await sleeve.close("/stop command")
    assert sleeve.state is SleeveState.FLAT and futures.positions == {}
    sleeve.settings = ShortSettings(enabled=False)
    await sleeve.after_grid_step()
    assert sleeve.state is SleeveState.FLAT


async def test_too_little_money_for_one_contract_does_nothing():
    bot, broker, futures, sleeve = await waiting_grid_with_sleeve(size="0.001")
    await sleeve.after_grid_step()
    assert sleeve.state is SleeveState.FLAT and bot.quote == BUDGET


async def test_interrupted_open_with_position_is_adopted():
    bot, broker, futures, sleeve = await waiting_grid_with_sleeve()
    await sleeve.after_grid_step()
    sleeve.state = SleeveState.OPENING  # as if we crashed before saving OPEN
    contracts = sleeve.contracts
    sleeve.contracts = 0
    await sleeve.reconcile()
    assert sleeve.state is SleeveState.OPEN and sleeve.contracts == contracts


async def test_interrupted_open_without_position_returns_the_margin():
    bot, broker, futures, sleeve = await waiting_grid_with_sleeve()
    margin = D(300)
    bot.quote -= margin
    sleeve.margin_in, sleeve.state = margin, SleeveState.OPENING
    await futures.transfer_to_futures(margin)  # the transfer landed, the order never did
    await sleeve.reconcile()
    assert sleeve.state is SleeveState.FLAT and bot.quote == BUDGET and futures.free < D("0.01")


async def test_interrupted_close_is_finished():
    bot, broker, futures, sleeve = await waiting_grid_with_sleeve()
    await sleeve.after_grid_step()
    sleeve.state = SleeveState.CLOSING  # crashed after saving CLOSING, before the order
    await sleeve.reconcile()
    assert sleeve.state is SleeveState.FLAT and futures.positions == {} and sleeve.trades == 1


async def test_peer_sleeves_only_take_back_their_own_money():
    bot, broker, futures, sleeve = await waiting_grid_with_sleeve()
    await sleeve.after_grid_step()
    other_money = D(50)
    await futures.transfer_to_futures(other_money)  # another coin's sleeve keeps USDT here
    other = ShortSleeve(bot, futures, ShortSettings(enabled=True))
    other.state = SleeveState.OPEN
    sleeve.peers = [sleeve, other]
    await sleeve.close("test")
    assert futures.free >= other_money - D("0.01")  # the other sleeve's USDT stayed put


async def test_sleeve_state_survives_restart():
    bot, broker, futures, sleeve = await waiting_grid_with_sleeve()
    await sleeve.after_grid_step()
    fresh = ShortSleeve(bot, futures, ShortSettings(enabled=True))
    fresh.restore(sleeve.to_dict())
    assert fresh.to_dict() == sleeve.to_dict()
    assert fresh.equity() == sleeve.equity()
