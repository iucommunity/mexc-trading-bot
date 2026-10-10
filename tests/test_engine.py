from decimal import Decimal

import pytest

from mexcbot.grid.engine import GridEngine, GridError
from mexcbot.models import Fill, Side

PRICE = Decimal("100.5")


def plan(market, budget=Decimal(800)) -> GridEngine:
    return GridEngine.plan(market, PRICE, Decimal(94), Decimal(106), Decimal(1), budget)


def fill(side, price, amount, fee=Decimal(0), fee_currency="USDT") -> Fill:
    return Fill("x", "BTC/USDT", side, Decimal(price), Decimal(amount), fee, fee_currency, 0)


def test_orders_sit_on_correct_side_of_price(market):
    engine = plan(market)
    orders = engine.open_orders()
    assert len(orders) == len(engine.levels) - 1  # one order per slot
    assert all(o.price < PRICE for o in orders if o.side is Side.BUY)
    assert all(o.price > PRICE for o in orders if o.side is Side.SELL)
    assert {o.side for o in orders} == {Side.BUY, Side.SELL}


def test_plan_fits_budget(market):
    budget = Decimal(800)
    engine = plan(market, budget)
    resting_buys = sum(s.buy_price * s.buy_amount for s in engine.slots if not s.holding_base)
    inventory_cost = engine.base_required * PRICE * (1 + market.taker_fee)
    assert resting_buys + inventory_cost <= budget
    assert resting_buys + inventory_cost > budget * Decimal("0.99")  # and uses nearly all of it


def test_budget_too_small_raises(market):
    with pytest.raises(GridError, match="minimum"):
        plan(market, budget=Decimal(5))


def test_buy_then_sell_completes_round_trip(market):
    engine = plan(market)
    engine.assign_initial_inventory(PRICE)
    slot = next(s for s in reversed(engine.slots) if not s.holding_base)  # highest buy

    nxt = engine.on_fill(slot.index, fill(Side.BUY, slot.buy_price, slot.buy_amount))
    assert nxt.side is Side.SELL and nxt.price == slot.sell_price and nxt.amount == slot.buy_amount

    nxt = engine.on_fill(slot.index, fill(Side.SELL, slot.sell_price, slot.buy_amount))
    assert nxt.side is Side.BUY and nxt.price == slot.buy_price
    assert engine.round_trips == 1
    assert engine.realized_profit == (slot.sell_price - slot.buy_price) * slot.buy_amount


def test_fees_reduce_sell_amount_and_profit(market):
    engine = plan(market)
    slot = next(s for s in reversed(engine.slots) if not s.holding_base)
    base_fee = slot.buy_amount * Decimal("0.001")
    nxt = engine.on_fill(slot.index, fill(Side.BUY, slot.buy_price, slot.buy_amount, base_fee, "BTC"))
    assert nxt.amount == market.floor_amount(slot.buy_amount - base_fee)  # sell only what we hold

    quote_fee = Decimal("0.01")
    engine.on_fill(slot.index, fill(Side.SELL, slot.sell_price, nxt.amount, quote_fee, "USDT"))
    expected = slot.sell_price * nxt.amount - quote_fee - slot.buy_price * slot.buy_amount
    assert engine.realized_profit == expected


def test_wrong_side_fill_is_rejected(market):
    engine = plan(market)
    holding = next(s for s in engine.slots if s.holding_base)
    with pytest.raises(GridError):
        engine.on_fill(holding.index, fill(Side.BUY, holding.buy_price, holding.buy_amount))
