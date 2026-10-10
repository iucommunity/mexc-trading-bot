"""End-to-end grid scenarios against the paper exchange with scripted prices."""

from decimal import Decimal

from conftest import flat_candles, make_market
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

    def move(self, price, minutes: int = 1) -> None:
        self.price = D(price)
        self.t += minutes * 60_000

    async def place_limit(self, symbol, side, price, amount):
        return self.exchange.place_limit(symbol, side, price, amount)

    async def cancel(self, symbol, order_id):
        self.exchange.cancel(order_id)

    async def market(self, symbol, side, amount):
        return self.exchange.market(symbol, side, amount, self.price, self.t)

    async def poll_fills(self, symbol):
        return self.exchange.match(symbol, self.price, self.price, self.t)

    async def last_price(self, symbol):
        return self.price

    async def daily_candles(self, symbol, count):
        return flat_candles(count)  # ATR 2% -> range +/-6% with the default multiplier 3

    def now_ms(self):
        return self.t


async def started_bot(**settings) -> tuple[GridBot, ScriptedBroker, PaperExchange]:
    market = make_market()
    exchange = PaperExchange({SYMBOL: market}, {"USDT": BUDGET + RESERVE})
    broker = ScriptedBroker(exchange, D("100.5"))
    bot = GridBot(SYMBOL, market, GridSettings(**settings), BUDGET, broker)
    await bot.start()
    return bot, broker, exchange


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
