"""Saving and restoring state must not change what the bot does next."""

import json
from decimal import Decimal

from conftest import make_market
from mexcbot.broker.paper import PaperExchange
from mexcbot.config import GridSettings
from mexcbot.grid.bot import GridBot, GridState
from mexcbot.models import Fill, Side
from mexcbot.store import StateStore
from test_grid_bot import BUDGET, RESERVE, SYMBOL, ScriptedBroker

D = Decimal
PRICES = ["98.2", "102.9", "97.1", "103.5", "99.0", "101.7", "96.4", "102.2"]


async def make_bot(exchange=None):
    market = make_market()
    exchange = exchange or PaperExchange({SYMBOL: market}, {"USDT": BUDGET + RESERVE})
    broker = ScriptedBroker(exchange, D("100.5"))
    return GridBot(SYMBOL, market, GridSettings(), BUDGET, broker), broker, exchange


async def test_restore_continues_identically():
    straight, b1, _ = await make_bot()
    await straight.start()
    for p in PRICES[:4]:
        b1.move(p)
        await straight.step()

    # Snapshot (through JSON, like the database) and resume in a fresh bot + exchange
    snapshot = json.loads(json.dumps(straight.to_dict()))
    exchange_copy = PaperExchange.from_dict({SYMBOL: make_market()}, json.loads(json.dumps(b1.exchange.to_dict())))
    resumed, b2, _ = await make_bot(exchange_copy)
    resumed.restore(snapshot)
    b2.t = b1.t

    for p in PRICES[4:]:
        b1.move(p)
        b2.move(p)
        await straight.step()
        await resumed.step()

    assert resumed.to_dict() == straight.to_dict()
    assert resumed.round_trips == straight.round_trips > 0
    assert b2.exchange.to_dict()["free"] == b1.exchange.to_dict()["free"]


async def test_interrupted_rebuild_restarts():
    bot, _, _ = await make_bot()
    data = bot.to_dict()
    data["state"] = "running"  # running, but no engine saved: crashed mid-rebuild
    bot.restore(data)
    assert bot.state is GridState.NEW


def test_store_roundtrip(tmp_path):
    store = StateStore(tmp_path / "state.db")
    assert store.load_bot(SYMBOL) is None
    fill = Fill("1", SYMBOL, Side.BUY, D("99"), D("0.5"), D("0"), "BTC", 1000)
    store.save({SYMBOL: {"state": "running"}}, {"paper_exchange": {"x": 1}}, [fill], [(SYMBOL, 1000, "grid_started", "hello")])
    store.save({SYMBOL: {"state": "waiting"}})
    store.close()

    store = StateStore(tmp_path / "state.db")
    assert store.load_bot(SYMBOL) == {"state": "waiting"}
    assert store.load_value("paper_exchange") == {"x": 1}
    assert store.recent_fills() == [(1000, SYMBOL, "buy", "99", "0.5")]
    assert store.recent_events() == [(1000, SYMBOL, "grid_started", "hello")]


class LosingBroker(ScriptedBroker):
    """Pretends the first resting order was cancelled by hand on the exchange."""

    def __init__(self, *a):
        super().__init__(*a)
        self.lose: list[str] = []

    async def lost_orders(self, symbol):
        lost, self.lose = self.lose, []
        for oid in lost:
            self.exchange.cancel(oid)
        return lost


async def test_lost_order_is_replaced():
    market = make_market()
    exchange = PaperExchange({SYMBOL: market}, {"USDT": BUDGET + RESERVE})
    broker = LosingBroker(exchange, D("100.5"))
    bot = GridBot(SYMBOL, market, GridSettings(), BUDGET, broker)
    await bot.start()
    victim, slot = next(iter(bot.orders.items()))
    broker.lose = [victim]
    await bot.step()
    assert victim not in bot.orders
    assert slot in bot.orders.values()  # a new order now covers the slot
    assert len(exchange.orders) == len(bot.engine.slots)
    assert any(kind == "order_lost" for _, kind, _ in bot.events)
