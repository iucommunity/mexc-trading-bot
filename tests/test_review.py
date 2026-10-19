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
                 "Activity:", "fees paid", "Settings check", "Growing capital: 500 USDT"):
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


def plan_config() -> BotConfig:
    return BotConfig.model_validate({
        "mode": "live", "capital_usdt": 1000,
        "pairs": {"BTC/USDT": {"weight": 50}, "ETH/USDT": {"weight": 50}, "ENA/USDT": {"budget_usdt": 500}},
        "capital_plan": {"target_split": {"ENA/USDT": 40, "BTC/USDT": 30, "ETH/USDT": 30}},
    })


def save_values(store, btc, eth, ena):
    for symbol, value in (("BTC/USDT", btc), ("ETH/USDT", eth), ("ENA/USDT", ena)):
        store.save({symbol: {"quote": str(value), "base": "0", "last_price": "1", "state": "running",
                             "retired_round_trips": 0, "engine": None, "orders": {}}})


def test_plan_phase_one_grows_only_btc_and_eth(store):
    from mexcbot.review import plan_step
    save_values(store, 250, 250, 2400)
    text = plan_step(plan_config(), store, D(500))
    assert "ENA 83%" in text and "target ENA 40% / " not in text  # order follows the config
    assert "Phase 1" in text and "BTC/ETH by about 3100 USDT" in text and "next step +500 USDT" in text


def test_plan_phase_one_last_step_is_capped_at_the_gap(store):
    from mexcbot.review import plan_step
    save_values(store, 1000, 1000, 2400)  # needs 6000 in total: gap 1600, less than a 2000 doubling
    assert "next step +1600 USDT" in plan_step(plan_config(), store, D(2000))
    save_values(store, 1700, 1700, 2400)  # gap 200: the step is only what's missing
    assert "next step +200 USDT" in plan_step(plan_config(), store, D(3400))


def test_plan_phase_two_when_target_reached(store):
    from mexcbot.review import plan_step
    save_values(store, 1800, 1800, 2400)
    text = plan_step(plan_config(), store, D(3600))
    assert "Phase 2" in text and "ENA 40%" in text


def test_plan_rejects_unknown_pairs():
    with pytest.raises(Exception, match="target_split"):
        BotConfig.model_validate({"capital_usdt": 100, "pairs": {"BTC/USDT": {"weight": 1}},
                                  "capital_plan": {"target_split": {"DOGE/USDT": 50}}})


def test_plan_steps_are_capped_by_available_money(store):
    from mexcbot.review import plan_step
    save_values(store, 250, 250, 2400)
    text = plan_step(plan_config(), store, D(500), available=D(300))
    assert "next step +300 USDT" in text and "Available for the plan: 300 USDT" in text
    assert "Fully deployed" in plan_step(plan_config(), store, D(500), available=D(10))


def test_plan_uses_its_own_step_days(store):
    config = BotConfig.model_validate({**plan_config().model_dump(mode="json"),
                                       "capital_plan": {"target_split": {"ENA/USDT": 40, "BTC/USDT": 30, "ETH/USDT": 30},
                                                        "step_days": 3, "buffer_usdt": 1000}})
    save_values(store, 250, 250, 2400)
    store.save({}, {"growth_capital_history": {"entries": [[NOW - 4 * DAY_MS, "500"]]},
                    "books_checks": {"entries": [[NOW - k * DAY_MS, []] for k in range(1, 4)]}})
    assert "MET" in capital_step(store, NOW, None, config, available=D(4000))


def test_review_html_is_sectioned_escaped_and_phone_width(store):
    import re
    from mexcbot.review import gather_review, review_html
    store.save({}, {"capital_history": {"entries": [[0, "2898"]]},
                    "growth_capital_history": {"entries": [[NOW - 8 * DAY_MS, "500"]]},
                    "books_checks": {"entries": [[NOW - k * DAY_MS, []] for k in range(1, 4)]}})
    store.record_equity(NOW - 6 * DAY_MS, "2898", {"twin_total": "2898"})
    store.record_equity(NOW, "2950", {"twin_total": "2948"})
    save_values(store, 250, 250, 2450)
    settings = [{"symbol": "BTC/USDT", "rank": 41, "of": 60, "keep": False, "cur_cagr": 0.01, "cur_dd": 0.18,
                 "best": {"spacing_pct": 1.5, "atr_multiplier": 6.0, "stop_loss_pct": 10.0}, "best_cagr": 0.09, "best_dd": 0.07},
                "ETH<b>/USDT custom note"]
    r = gather_review(plan_config(), store, NOW, settings=settings, available=D(4306))
    html = review_html(r)
    for part in ("Weekly review", "💰 Result", "📈 Activity", "🔍 Checks", "🪜 Capital plan", "✅ Normal week",
                 "✅ Live is tracking the twin", "✅ Books matched MEXC on 3/3 days", "👀 BTC settings rank 41/60",
                 "Criteria met", "+52.00", "4,306.00"):
        assert part in html, part
    assert "ETH&lt;b&gt;/USDT" in html  # untrusted text is escaped
    for block in re.findall(r"<pre>(.*?)</pre>", html, re.S):
        for line in block.split(chr(10)):
            assert len(line) <= 34, line


def daily_store(store):
    """Bot starts mid-day 97 with 500, gets +500 on day 98; days start at 07:00 UTC."""
    h, m = 3_600_000, 60_000
    store.save({}, {"capital_history": {"entries": [[97 * DAY_MS + 12 * h, "500"], [98 * DAY_MS + 20 * h, "1000"]]}})
    store.record_equity(97 * DAY_MS + 12 * h, "500", {})  # first record: nothing locked in yet
    store.record_equity(98 * DAY_MS + 7 * h + m, "510", {"realized": "4"})  # day 97: +10, 4 locked in
    store.record_equity(98 * DAY_MS + 20 * h, "1012", {"realized": "5"})  # +500 added, +2 earned
    store.record_equity(99 * DAY_MS + 7 * h + m, "1020", {"realized": "9"})  # day 98: +10, 5 locked in
    return 100 * DAY_MS + 10 * h  # now: 3 hours into day 100


def test_daily_results_add_up_and_leave_deposits_out(store):
    from mexcbot.review import daily_results
    now = daily_store(store)
    days = daily_results(store, now, 7, 7, current=(D(1015), D(10)))
    assert [(d.pnl, d.realized, d.from_start, d.today) for d in days] == [
        (D(10), D(4), True, False),  # day 97, from the bot's start
        (D(10), D(5), False, False),  # day 98, the +500 left out
        (D(0), D(0), False, False),  # day 99, nothing recorded after its start
        (D(-5), D(1), False, True),  # today so far, from the live value
    ]
    assert days[0].pct == D("0.02") and days[1].pct == D(10) / D(1010)


def test_daily_html_is_phone_width(store):
    import re
    from mexcbot.review import daily_html, daily_results
    now = daily_store(store)
    from mexcbot.review import window_result
    window = window_result(store, now, 7, 7, current=(D(1015), D(10)))
    assert (window.pnl, window.realized) == (D(15), D(10))  # the days add up to the window
    html = daily_html(daily_results(store, now, 7, 7, current=(D(1015), D(10))), "live", 7, D(1000), 7, window)
    assert "Total     +15.00   +10.00    +5.00" in html
    for part in ("Daily profit · LIVE", "07:00 UTC", "Today", "*", "+15.00", "+1.50%", "+10.00", "1,000.00 USDT invested"):
        assert part in html, part
    for block in re.findall(r"<pre>(.*?)</pre>", html, re.S):
        for line in block.split(chr(10)):
            assert len(line) <= 34, line
    assert "Nothing recorded yet" in daily_html([], "live", 7, D(0))


def test_period_results_today_week_and_month(store):
    from datetime import datetime, timezone
    from mexcbot.review import period_results
    now = daily_store(store)  # day 100 is Saturday 11 April 1970
    assert datetime.fromtimestamp(now / 1000, timezone.utc).strftime("%a %d %b") == "Sat 11 Apr"
    periods = dict(period_results(store, now, 7, current=(D(1015), D(10))))
    assert list(periods) == ["Today", "Week", "Month"]
    assert (periods["Today"].pnl, periods["Today"].realized, periods["Today"].from_start) == (D(-5), D(1), False)
    for label in ("Week", "Month"):  # both began before the bot did: everything since its start, +500 left out
        r = periods[label]
        assert (r.pnl, r.realized, r.from_start, r.pct) == (D(15), D(10), True, D("0.015"))


def test_plan_with_a_single_pair_just_grows_it(store):
    from mexcbot.review import plan_step
    config = BotConfig.model_validate({
        "mode": "live", "capital_usdt": 1000, "pairs": {"ENA/USDT": {"weight": 100}},
        "capital_plan": {"target_split": {"ENA/USDT": 100}, "buffer_usdt": 1000}})
    store.save({"ENA/USDT": {"quote": "2900", "base": "0", "last_price": "1", "state": "running",
                             "retired_round_trips": 0, "engine": None, "orders": {}}})
    text = plan_step(config, store, D(1000), available=D(2386))
    assert text.startswith("Next step +") and "for ENA" in text and "Phase" not in text and "2386" in text


async def test_check_books_allows_for_partly_filled_orders():
    # The bot holds 0.5 BTC and 100 USDT. One of its sells (0.5 @ 100) is 0.2 filled on MEXC,
    # one of its buys (0.3 @ 90) is 0.1 filled: MEXC already moved those coins and USDT.
    sell = {"id": "1", "clientOrderId": f"{CLIENT_ID_PREFIX}a", "side": "sell", "price": 100, "filled": 0.2}
    buy = {"id": "2", "clientOrderId": f"{CLIENT_ID_PREFIX}b", "side": "buy", "price": 90, "filled": 0.1}
    coins = 0.5 - 0.2 + 0.1 * 0.999  # the buy's fee was charged in BTC
    usdt = 100 + 0.2 * 100 * 0.9995 - 0.1 * 90
    assert await check_books(FakeExchange([sell, buy], {"BTC": coins, "USDT": usdt}), [fake_bot({"1": 0, "2": 1})]) == []
    short = await check_books(FakeExchange([sell, buy], {"BTC": coins - 0.05, "USDT": usdt}), [fake_bot({"1": 0, "2": 1})])
    assert len(short) == 1 and "MEXC holds" in short[0]  # a real shortfall is still reported


def auto_config(**plan):
    return BotConfig.model_validate({
        "mode": "live", "capital_usdt": 1000, "pairs": {"ENA/USDT": {"weight": 100}},
        "capital_plan": {"target_split": {"ENA/USDT": 100}, "buffer_usdt": 1000, "auto": True,
                         "max_share_pct": 67, "min_running_days": 3, "max_loss_pct": 10, **plan}})


def auto_store(store, days_at_level=8, checks_ok=True, value="2800"):
    store.save({"ENA/USDT": {"quote": value, "base": "0", "last_price": "1", "state": "running",
                             "retired_round_trips": 0, "engine": None, "orders": {}}},
               {"growth_capital_history": {"entries": [[NOW - days_at_level * DAY_MS, "1000"]]},
                "capital_history": {"entries": [[NOW - days_at_level * DAY_MS, "2900"]]},
                "books_checks": {"entries": [[NOW - k * DAY_MS, [] if checks_ok else ["mismatch"]] for k in range(1, 6)]}})
    store.record_equity(NOW - 7 * DAY_MS, "2800", {"twin_total": "2800"})
    store.record_equity(NOW, "2800", {"twin_total": "2800"})


def test_running_since_restarts_after_every_exit(store):
    from mexcbot.review import running_since
    store.save({}, {}, events=[("ENA/USDT", NOW - 9 * DAY_MS, "grid_started", ""),
                               ("ENA/USDT", NOW - 6 * DAY_MS, "grid_started", "re-centred"),
                               ("ENA/USDT", NOW - 5 * DAY_MS, "crash_exit", ""),
                               ("ENA/USDT", NOW - 2 * DAY_MS, "grid_started", ""),
                               ("BTC/USDT", NOW - 1 * DAY_MS, "trend_exit", "")])
    assert running_since(store, "ENA/USDT", NOW) == NOW - 2 * DAY_MS  # a re-centre does not reset it
    store.save({}, {}, events=[("ENA/USDT", NOW - DAY_MS, "trend_exit", "")])
    assert running_since(store, "ENA/USDT", NOW) is None


def test_auto_step_goes_when_every_check_passes(store):
    from mexcbot.review import auto_step
    auto_store(store)
    d = auto_step(auto_config(), store, NOW, D(2800), D(2900), D(3400), NOW - 4 * DAY_MS)
    assert d.go and d.step == 700  # the plan's step: a quarter of the bot's value


def test_auto_step_waits_for_trading_level_books_and_no_deep_loss(store):
    from mexcbot.review import auto_step
    auto_store(store, days_at_level=4, checks_ok=False)
    d = auto_step(auto_config(), store, NOW, D(2550), D(2900), D(3400), None)
    text = " ".join(d.reasons)
    for part in ("4 of 7 days", "mismatch", "not trading", "12.1% below the money put in"):
        assert part in text, part
    assert not d.go
    auto_store(store)
    d = auto_step(auto_config(), store, NOW, D(2800), D(2900), D(3400), NOW - DAY_MS)
    assert d.reasons == ["grid trading 1.0 of 3 days"]


def test_auto_step_keeps_the_buffer_and_the_share_cap(store):
    from mexcbot.review import auto_step
    auto_store(store)
    d = auto_step(auto_config(max_share_pct=None), store, NOW, D(2800), D(2900), D(1400), NOW - 4 * DAY_MS)
    assert d.go and d.step == 400  # only 400 above the 1000 buffer
    d = auto_step(auto_config(), store, NOW, D(2800), D(2900), D(2000), NOW - 4 * DAY_MS)
    assert d.go and d.step == 400  # 67% of the 4800 trading money is 3216: room for 416, in steps of 50
    d = auto_step(auto_config(), store, NOW, D(2800), D(2900), D(1100), NOW - 4 * DAY_MS)
    assert not d.go and "67% share" in " ".join(d.reasons)


async def test_grow_capital_adds_to_the_running_grid_without_selling():
    from mexcbot.runner import grow_capital
    bot, broker, exchange = await started_bot()
    coins, budget = bot.base, bot.initial_budget
    exchange.free["USDT"] += D(300)
    config = BotConfig.model_validate({"mode": "live", "capital_usdt": 800, "pairs": {"BTC/USDT": {"weight": 1}}})
    shares = await grow_capital([bot], [], None, config, D(300))
    assert shares == {"BTC/USDT": D(300)} and bot.initial_budget == budget + 300 and bot.base == coins


def test_auto_capital_raises_the_configured_capital(store):
    from mexcbot.review import AUTO_KEY, with_auto_capital
    config = auto_config()
    assert with_auto_capital(config, store) is config
    store.save({}, {AUTO_KEY: {"added": "700", "entries": [[NOW, "700"]]}})
    assert with_auto_capital(config, store).capital_usdt == 1700 and config.capital_usdt == 1000


def test_telegram_switch_turns_automatic_steps_off_and_on(store):
    from mexcbot.review import SWITCH_KEY, with_auto_capital
    config = auto_config()  # auto: true in config.yaml
    store.save({}, {SWITCH_KEY: {"enabled": False, "ts": NOW}})
    assert with_auto_capital(config, store).capital_plan.auto is False
    store.save({}, {SWITCH_KEY: {"enabled": True, "ts": NOW}})
    off_in_file = auto_config(auto=False)
    assert with_auto_capital(off_in_file, store).capital_plan.auto is True  # the switch wins
    assert with_auto_capital(off_in_file, store).capital_plan.max_share_pct == 67  # the limits stay


def test_autoinvest_commands_are_in_the_menu_and_help():
    from mexcbot.runner import COMMANDS, HELP
    names = [name for name, _ in COMMANDS]
    assert {"autoinvest", "autoinvest_on", "autoinvest_off"} <= set(names)
    assert all(n.replace("_", "").isalnum() and n.islower() for n in names)  # valid Telegram command names
    assert "/autoinvest_off" in HELP
