"""End-to-end grid scenarios against the paper exchange with scripted prices."""

from decimal import Decimal

from conftest import flat_candles, make_market
from mexcbot.models import Candle
from mexcbot.broker.paper import PaperExchange
from mexcbot.config import GridSettings
from mexcbot.grid.bot import GridBot, GridState
from mexcbot.models import Side

D = Decimal
SYMBOL = "BTC/USDT"
BUDGET = D(800)
RESERVE = D(200)


class ScriptedBroker:
    """Broker whose price we move by hand; one minute passes per move."""

    def __init__(self, exchange: PaperExchange, price: Decimal):
        self.exchange = exchange
        self.price = price
        self.t = 0
        self.daily_closes: list[float] | None = None  # None -> flat candles at 100

    def move(self, price, minutes: int = 1) -> None:
        self.price = D(price)
        self.t += minutes * 60_000

    async def place_limit(self, symbol, side, price, amount):
        return self.exchange.place_limit(symbol, side, price, amount)

    async def cancel(self, symbol, order_id):
        self.exchange.cancel(order_id)

    async def lost_orders(self, symbol):
        return []

    async def market(self, symbol, side, amount):
        return self.exchange.market(symbol, side, amount, self.price, self.t)

    async def poll_fills(self, symbol):
        return self.exchange.match(symbol, self.price, self.price, self.t)

    async def last_price(self, symbol):
        return self.price

    async def daily_candles(self, symbol, count):
        if self.daily_closes is None:
            return flat_candles(count)  # ATR 2% -> range +/-6% with the default multiplier 3
        closes = self.daily_closes[-count:]
        return [Candle(i, c, c + 1, c - 1, c) for i, c in enumerate(closes)]

    def now_ms(self):
        return self.t


async def started_bot(daily_closes=None, **settings) -> tuple[GridBot, ScriptedBroker, PaperExchange]:
    market = make_market()
    exchange = PaperExchange({SYMBOL: market}, {"USDT": BUDGET + RESERVE})
    broker = ScriptedBroker(exchange, D("100.5"))
    broker.daily_closes = daily_closes
    bot = GridBot(SYMBOL, market, GridSettings(**settings), BUDGET, broker)
    await bot.start()
    return bot, broker, exchange


UPTREND = [80 + i * 0.4 for i in range(60)]  # last close ~103.6, well above its 50-day average
DOWNTREND = UPTREND[::-1]
DAY_MIN = 24 * 60


def assert_books_match(bot: GridBot, exchange: PaperExchange) -> None:
    """The bot's own accounting must agree exactly with the exchange balances."""
    assert exchange.total("USDT") - RESERVE == bot.quote
    assert exchange.total("BTC") == bot.base


async def test_start_places_grid_and_buys_inventory():
    bot, _, exchange = await started_bot()
    assert bot.state is GridState.RUNNING
    assert bot.engine.lower == D("94.47") and bot.engine.upper <= D("106.53")
    assert len(exchange.orders) == len(bot.engine.slots)
    assert exchange.total("BTC") >= bot.engine.base_required
    assert_books_match(bot, exchange)


async def test_sideways_market_earns_grid_profit():
    bot, broker, exchange = await started_bot()
    for _ in range(10):
        for price in ("98.2", "102.9"):
            broker.move(price)
            await bot.step()

    assert bot.round_trips >= 20
    assert bot.grid_profit > 0
    assert bot.pnl(broker.price) > 0
    assert len(exchange.orders) == len(bot.engine.slots)  # every slot still has its order
    assert_books_match(bot, exchange)


async def test_crash_triggers_stop_loss():
    bot, broker, exchange = await started_bot()
    stop = bot.stop_price
    broker.move(stop - 1)
    await bot.step()

    assert bot.state is GridState.STOPPED
    assert bot.stop_losses == 1
    assert exchange.orders == {}
    assert bot.base < make_market().step_size  # only dust left
    assert bot.pnl(broker.price) < 0
    assert_books_match(bot, exchange)

    broker.move(100, minutes=60 * 24 * 7)
    await bot.step()
    assert bot.state is GridState.STOPPED  # stays stopped by default


async def test_restarts_after_cooldown_when_configured():
    bot, broker, _ = await started_bot(restart_after_stop_hours=24)
    broker.move(bot.stop_price - 1)
    await bot.step()
    assert bot.state is GridState.STOPPED

    broker.move(90, minutes=60 * 23)
    await bot.step()
    assert bot.state is GridState.STOPPED

    broker.move(90, minutes=60)
    await bot.step()
    assert bot.state is GridState.RUNNING
    assert bot.engine.lower < D(90) < bot.engine.upper


async def test_rally_trails_grid_up():
    bot, broker, exchange = await started_bot()
    old_upper = bot.engine.upper
    broker.move(bot.trail_trigger_price + 1)
    await bot.step()

    assert bot.state is GridState.RUNNING
    assert bot.rebuilds == 1
    assert bot.engine.lower > D(100) > old_upper * D("0.9")
    assert bot.round_trips > 0  # sells that filled on the way up were profitable
    assert any(o.side is Side.SELL for o in exchange.orders.values())
    assert_books_match(bot, exchange)


async def test_trail_up_disabled_keeps_grid():
    bot, broker, _ = await started_bot(trail_up=False)
    broker.move(bot.trail_trigger_price + 5)
    await bot.step()
    assert bot.rebuilds == 0


async def test_trend_filter_waits_for_uptrend():
    bot, broker, exchange = await started_bot(DOWNTREND, trend={"enabled": True, "sma_days": 50})
    assert bot.state is GridState.WAITING
    assert exchange.orders == {} and bot.base == 0

    broker.daily_closes = UPTREND
    await bot.step()  # same day: trend is cached, keep waiting
    assert bot.state is GridState.WAITING
    broker.move("100.5", minutes=DAY_MIN)
    await bot.step()
    assert bot.state is GridState.RUNNING
    assert len(exchange.orders) == len(bot.engine.slots)


async def test_downtrend_pauses_buys_then_rebuilds_on_recovery():
    bot, broker, exchange = await started_bot(UPTREND, trend={"enabled": True, "sma_days": 50, "on_downtrend": "pause_buys"})
    sells_before = sum(1 for o in exchange.orders.values() if o.side is Side.SELL)

    broker.daily_closes = DOWNTREND
    broker.move("100.5", minutes=DAY_MIN)
    await bot.step()
    assert bot.buys_paused
    assert all(o.side is Side.SELL for o in exchange.orders.values())
    assert len(exchange.orders) == sells_before

    broker.move("102.9")  # a sell fills; its replacement buy must not be placed while paused
    await bot.step()
    assert all(o.side is Side.SELL for o in exchange.orders.values())
    assert_books_match(bot, exchange)

    broker.daily_closes = UPTREND
    broker.move("102.9", minutes=DAY_MIN)
    await bot.step()
    assert not bot.buys_paused and bot.rebuilds == 1
    assert any(o.side is Side.BUY for o in exchange.orders.values())
    assert_books_match(bot, exchange)


async def test_downtrend_exit_goes_flat_and_waits():
    bot, broker, exchange = await started_bot(UPTREND, trend={"enabled": True, "sma_days": 50, "on_downtrend": "exit"})
    broker.daily_closes = DOWNTREND
    broker.move("100.5", minutes=DAY_MIN)
    await bot.step()
    assert bot.state is GridState.WAITING
    assert bot.trend_exits == 1
    assert exchange.orders == {}
    assert bot.base < make_market().step_size
    assert_books_match(bot, exchange)


async def test_restart_after_stop_respects_trend():
    bot, broker, _ = await started_bot(
        UPTREND, restart_after_stop_hours=24, trend={"enabled": True, "sma_days": 50, "on_downtrend": "ignore"}
    )
    broker.move(bot.stop_price - 1)
    await bot.step()
    assert bot.state is GridState.STOPPED

    broker.daily_closes = DOWNTREND
    broker.move(90, minutes=DAY_MIN + 60)
    await bot.step()
    assert bot.state is GridState.WAITING  # cooldown over, but no uptrend yet


async def test_no_stop_loss_holds_through_crash():
    bot, broker, exchange = await started_bot(stop_loss_pct=None)
    broker.move(60)  # far below the grid
    await bot.step()
    assert bot.state is GridState.RUNNING and bot.stop_losses == 0
    assert all(o.side is Side.SELL for o in exchange.orders.values())  # every buy filled; waiting to sell
    broker.move("99.5")
    await bot.step()
    assert bot.round_trips > 0  # the recovery sells the coins bought on the way down
    assert_books_match(bot, exchange)


async def test_fixed_range_mode():
    bot, _, _ = await started_bot(range={"mode": "fixed", "down_pct": 50, "up_pct": 10})
    assert bot.engine.lower == D("50.25")  # 100.5 x 0.5
    assert bot.engine.upper <= D("110.55")


async def test_trend_hysteresis_band():
    flat_above = [100.0] * 49 + [101.5]  # last close 1.5% above a ~100 average
    bot, broker, _ = await started_bot(flat_above, trend={"enabled": True, "sma_days": 50, "band_pct": 2})
    assert bot.state is GridState.WAITING  # not 2% above yet

    broker.daily_closes = [100.0] * 49 + [103.0]
    broker.move("100.5", minutes=DAY_MIN)
    await bot.step()
    assert bot.state is GridState.RUNNING

    broker.daily_closes = [100.0] * 49 + [99.0]  # 1% below: inside the band, stays on
    broker.move("100.5", minutes=DAY_MIN)
    assert await bot.trend_ok()
    broker.daily_closes = [100.0] * 49 + [97.0]  # 3% below: clearly down
    broker.move("100.5", minutes=DAY_MIN)
    assert not await bot.trend_ok()


async def test_add_capital_rebuilds_running_grid_with_bigger_orders():
    bot, broker, exchange = await started_bot()
    old_per_level = bot.engine.quote_per_slot
    pnl_before = bot.pnl(broker.price)
    exchange.free["USDT"] += D(1200)  # the user's new money arrives in the account
    await bot.add_capital(D(1200))
    assert bot.initial_budget == BUDGET + 1200
    assert bot.engine.quote_per_slot > old_per_level * D("2.4")  # 2.5x capital, minus rebuild costs
    assert bot.rebuilds == 1
    assert len(exchange.orders) == len(bot.engine.slots)
    assert abs(bot.pnl(broker.price) - pnl_before) < D("2")  # new money is not profit (only rebuild costs)
    assert_books_match(bot, exchange)  # the new 1200 is now part of the bot's own USDT


async def test_add_capital_while_waiting_only_raises_budget():
    bot, broker, exchange = await started_bot(DOWNTREND, trend={"enabled": True, "sma_days": 50})
    assert bot.state is GridState.WAITING
    await bot.add_capital(D(100))
    assert bot.state is GridState.WAITING and bot.quote == BUDGET + 100 and exchange.orders == {}


async def test_adopted_coins_fund_the_grid_and_only_the_excess_is_sold():
    market = make_market()
    exchange = PaperExchange({SYMBOL: market}, {"USDT": D(100), "BTC": D(20)})  # user's coins: 20 BTC
    broker = ScriptedBroker(exchange, D("100.5"))
    bot = GridBot(SYMBOL, market, GridSettings(), D(100), broker)
    bot.adopt(D(20), D("100.5"))
    assert bot.initial_budget == D(100) + 20 * D("100.5")
    await bot.start()
    assert bot.state is GridState.RUNNING
    held = exchange.total("BTC")
    assert 0 < held < 20  # sold the part the grid doesn't need as inventory
    assert held >= bot.engine.base_required
    assert exchange.total("USDT") == bot.quote and exchange.total("BTC") == bot.base


async def test_adopted_value_is_remembered():
    bot, _, _ = await started_bot()
    bot.adopt(D(2), D(100))
    assert bot.adopted_value == D(200)
    data = bot.to_dict()
    fresh, _, _ = await started_bot()
    fresh.restore(data)
    assert fresh.adopted_value == D(200)
    del data["adopted_value"]  # older snapshot
    fresh.restore(data)
    assert fresh.adopted_value == 0


async def test_realized_plus_unrealized_equals_total_pnl():
    bot, broker, exchange = await started_bot()
    for price in ("98.2", "102.9", "99.1", "104.2"):
        broker.move(price)
        await bot.step()
    price = broker.price
    pnl, unrealized = bot.pnl(price), bot.unrealized(price)
    realized = pnl - unrealized
    assert bot.round_trips > 0 and realized > 0  # round trips are locked in
    held = sum(s.sell_amount for s in bot.engine.slots if s.holding_base)
    assert abs(held - bot.base) < D("0.0001")  # every coin held belongs to a slot with a known cost
    broker.move("80")  # crash through the stop-loss: everything is sold
    await bot.step()
    assert bot.unrealized(broker.price) == 0 and bot.pnl(broker.price) < realized  # the loss is now realized


async def test_crash_exit_leaves_during_the_day_and_waits_for_a_daily_close():
    # UPTREND: 50-day average 93.8, so the crash exit at 3% sits at 91.0 (stop-loss is lower, 89.7)
    trend = {"enabled": True, "sma_days": 50, "on_downtrend": "exit", "crash_exit_pct": 3}
    bot, broker, exchange = await started_bot(UPTREND, trend=trend)
    broker.move("92")  # a fall, but not 3% under the average: keep trading (buys fill)
    await bot.step()
    assert bot.state is GridState.RUNNING and bot.base > 0
    broker.move("90.5")  # 3.5% under the average, same day: no waiting for the daily close
    await bot.step()
    assert bot.state is GridState.WAITING and bot.trend_exits == 1 and bot.stop_losses == 0
    assert exchange.orders == {} and bot.base < make_market().step_size
    assert any(kind == "crash_exit" for _, kind, _ in bot.events)
    broker.move("100.5")  # bounces the same day: still waits for the daily close
    await bot.step()
    assert bot.state is GridState.WAITING
    broker.move("100.5", minutes=DAY_MIN)  # the daily close is back above the average
    await bot.step()
    assert bot.state is GridState.RUNNING
    assert_books_match(bot, exchange)


async def test_crash_exit_off_by_default_keeps_trading_until_the_daily_close():
    bot, broker, exchange = await started_bot(UPTREND, trend={"enabled": True, "sma_days": 50, "on_downtrend": "exit"})
    broker.move("90.5")
    await bot.step()
    assert bot.state is GridState.RUNNING
