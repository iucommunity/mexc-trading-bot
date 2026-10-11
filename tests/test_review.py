from decimal import Decimal
from types import SimpleNamespace

import pytest

from conftest import make_market
from mexcbot.broker.live import CLIENT_ID_PREFIX
from mexcbot.broker.paper import PaperBroker, PaperExchange
from mexcbot.config import BotConfig
from mexcbot.grid.bot import GridBot
from mexcbot.reconcile import check_books
from mexcbot.review import DAY_MS, build_review, capital_at, capital_step, change_between
from mexcbot.runner import seed_twin
from mexcbot.store import StateStore
from test_grid_bot import ScriptedBroker, started_bot

D = Decimal
NOW = 100 * DAY_MS


def config(mode="live") -> BotConfig:
    return BotConfig.model_validate({"mode": mode, "capital_usdt": 500, "pairs": {"BTC/USDT": {"weight": 1}}})


@pytest.fixture
def store(tmp_path):
    s = StateStore(tmp_path / "state.db")
    yield s
    s.close()


def test_capital_at_uses_the_entry_in_force():
    entries = [[10, "200"], [20, "500"]]
    assert capital_at(entries, 5) == D(200)
    assert capital_at(entries, 15) == D(200)
    assert capital_at(entries, 25) == D(500)


def test_change_excludes_deposits(store):
    store.save({}, {"capital_history": {"entries": [[0, "200"], [NOW - 3 * DAY_MS, "500"]]}})
    store.record_equity(NOW - 6 * DAY_MS, "205", {"twin_total": "204"})
    store.record_equity(NOW, "512", {"twin_total": "509"})  # +300 deposit: live +7, twin +5
    c = change_between(store, NOW - 7 * DAY_MS, NOW)
    assert c.deposits == D(300) and c.live_pnl == D(7) and c.twin_pnl == D(5)
    assert c.live_pct == D(7) / D(500)


def test_capital_step_waits_then_reports_ready(store):
    store.save({}, {"capital_history": {"entries": [[NOW - 2 * DAY_MS, "500"]]}})
    assert "2 of 7 days" in capital_step(store, NOW, None)
    store.save({}, {"capital_history": {"entries": [[NOW - 8 * DAY_MS, "500"]]},
                    "books_checks": {"entries": [[NOW - k * DAY_MS, []] for k in range(1, 4)]}})
    assert "MET" in capital_step(store, NOW, None) and "1000 USDT" in capital_step(store, NOW, None)
    store.save({}, {"books_checks": {"entries": [[NOW - DAY_MS, ["BTC/USDT: mismatch"]]] * 3}})
    assert "mismatch" in capital_step(store, NOW, None)


def test_review_text_has_all_sections(store):
    store.save({}, {"capital_history": {"entries": [[0, "500"]]}})
    store.record_equity(NOW - 6 * DAY_MS, "500", {"twin_total": "500"})
    store.record_equity(NOW, "504", {"twin_total": "503"})
    text = build_review(config(), store, NOW, settings_lines=["BTC/USDT: current rank 5/60 (keep)"])
    for part in ("Weekly review", "Result: +4.00 USDT", "within the normal range", "simulated twin",
                 "Activity:", "fees paid", "Settings check", "BTC/ETH capital: 500 USDT"):
        assert part in text, part


class FakeExchange:
    def __init__(self, orders, totals):
        self.orders, self.totals = orders, totals

    async def fetch_balance(self):
        return {"total": self.totals}

    async def fetch_open_orders(self, symbol):
        return self.orders


def fake_bot(orders, base="0.5", quote="100"):
    return SimpleNamespace(symbol="BTC/USDT", orders=orders, base=D(base), quote=D(quote), market=make_market())


async def test_check_books_matches_and_detects_problems():
    mine = [{"id": "1", "clientOrderId": f"{CLIENT_ID_PREFIX}a"}, {"id": "2", "clientOrderId": f"{CLIENT_ID_PREFIX}b"}]
    manual = {"id": "9", "clientOrderId": "by-hand"}
    ok = await check_books(FakeExchange(mine + [manual], {"BTC": 0.6, "USDT": 150}), [fake_bot({"1": 0, "2": 1})])
    assert ok == []  # extra coins and manual orders are fine

    problems = await check_books(FakeExchange(mine[:1] + [{"id": "3", "clientOrderId": f"{CLIENT_ID_PREFIX}c"}],
                                              {"BTC": 0.4, "USDT": 50}), [fake_bot({"1": 0, "2": 1})])
    text = " ".join(problems)
    assert "not open on MEXC" in text and "not tracked" in text and "MEXC holds 0.4" in text and "USDT" in text


async def test_seeded_twin_behaves_like_the_live_grid():
    live, live_broker, _ = await started_bot()
    twin_exchange = PaperExchange({"BTC/USDT": make_market()}, {})
    twin_broker = ScriptedBroker(twin_exchange, live_broker.price)
    twin = GridBot("BTC/USDT", live.market, live.settings, live.initial_budget, twin_broker)
    await seed_twin(twin, live, twin_exchange)
    assert len(twin.orders) == len(live.orders)
    for price in ("98.2", "102.9", "97.1", "103.5"):
        live_broker.move(price)
        twin_broker.move(price)
        await live.step()
        await twin.step()
    assert twin.round_trips == live.round_trips > 0
    assert twin.quote == live.quote and twin.base == live.base
