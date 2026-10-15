"""Telegram bridge and the manual controls it drives."""

from decimal import Decimal

from mexcbot.grid.bot import GridState
from mexcbot.notify.telegram import TelegramBridge, TelegramError
from test_grid_bot import assert_books_match, started_bot

D = Decimal


class FakeClient:
    def __init__(self):
        self.sent: list[tuple[str, str]] = []
        self.fail_next = 0

    async def send_message(self, chat_id, text):
        if self.fail_next:
            self.fail_next -= 1
            raise TelegramError("boom")
        self.sent.append((chat_id, text))


def update(chat_id, text, update_id=1):
    return {"update_id": update_id, "message": {"chat": {"id": chat_id}, "text": text}}


async def echo(command):
    return f"ran {command}"


async def test_only_the_owner_chat_is_obeyed():
    bridge = TelegramBridge(FakeClient(), "42")
    await bridge.handle_update(update(999, "/stop"), echo)
    assert bridge.queue.empty()  # stranger ignored
    await bridge.handle_update(update(42, "/stop@MyMexcBot now"), echo)
    assert bridge.queue.get_nowait() == ("ran /stop", False)
    await bridge.handle_update(update(42, "hello"), echo)
    assert bridge.queue.empty()  # not a command


async def test_failing_command_reports_instead_of_crashing():
    async def broken(command):
        raise RuntimeError("exchange down")

    bridge = TelegramBridge(FakeClient(), "42")
    await bridge.handle_update(update(42, "/stop"), broken)
    assert "exchange down" in bridge.queue.get_nowait()[0]


def test_token_is_masked():
    from mexcbot.notify.telegram import TelegramClient

    client = TelegramClient("123:SECRET")
    assert client.mask("POST https://api.telegram.org/bot123:SECRET/sendMessage failed") == \
        "POST https://api.telegram.org/bot***/sendMessage failed"


async def test_pause_keeps_coins_and_resume_rebuilds():
    bot, broker, exchange = await started_bot()
    coins = bot.base
    await bot.pause()
    assert bot.state is GridState.PAUSED and exchange.orders == {} and bot.base == coins
    await bot.step()
    assert exchange.orders == {}  # nothing trades while paused
    bot.resume()
    assert bot.state is GridState.NEW
    await bot.start()
    assert bot.state is GridState.RUNNING and len(exchange.orders) == len(bot.engine.slots)
    assert_books_match(bot, exchange)


async def test_kill_switch_sells_everything_and_blocks_auto_restart():
    bot, broker, exchange = await started_bot(restart_after_stop_hours=1)
    await bot.halt()
    assert bot.state is GridState.STOPPED and bot.manual_stop
    assert exchange.orders == {} and bot.base < D("0.000001")
    broker.move("100.5", minutes=24 * 60)
    await bot.step()
    assert bot.state is GridState.STOPPED  # no automatic restart after a manual stop
    bot.resume()
    assert bot.state is GridState.NEW and not bot.manual_stop
    assert_books_match(bot, exchange)


async def test_manual_stop_survives_restart():
    bot, _, _ = await started_bot()
    await bot.halt()
    saved = bot.to_dict()
    fresh, _, _ = await started_bot()
    fresh.restore(saved)
    assert fresh.manual_stop and fresh.state is GridState.STOPPED
    del saved["manual_stop"]  # snapshot from an older version
    fresh.restore(saved)
    assert not fresh.manual_stop


class FakeResponse:
    def __init__(self, payload):
        self.payload = payload

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def json(self, content_type=None):
        return self.payload


class FakeSession:
    def __init__(self):
        self.calls = []

    def post(self, url, json, timeout):
        self.calls.append((url, json, timeout.total))
        return FakeResponse({"ok": True, "result": []})


async def test_get_updates_sends_long_poll_and_http_timeouts_separately():
    from mexcbot.notify.telegram import TelegramClient

    session = FakeSession()
    client = TelegramClient("123:SECRET", session)
    assert await client.get_updates(7, timeout=25) == []
    url, body, http_timeout = session.calls[0]
    assert url.endswith("/getUpdates")
    assert body["timeout"] == 25 and body["offset"] == 7
    assert http_timeout == 35


async def test_html_replies_and_plain_fallback():
    async def status(command):
        return "<b>ok</b>", True

    client = FakeClient()
    bridge = TelegramBridge(client, "42")
    await bridge.handle_update(update(42, "/status"), status)
    assert bridge.queue.get_nowait() == ("<b>ok</b>", True)

    class Picky(FakeClient):
        async def send_message(self, chat_id, text, html=False):
            if html:
                raise TelegramError("Bad Request: can't parse entities")
            self.sent.append((chat_id, text))

    picky = Picky()
    bridge = TelegramBridge(picky, "42")
    bridge.notify("<b>a &amp; b</b>", html=True)
    import asyncio
    task = asyncio.create_task(bridge.run_sender())
    await asyncio.sleep(0.05)
    task.cancel()
    assert picky.sent == [("42", "a & b")]  # sent as plain text instead of being lost


def test_status_layout_is_aligned_and_escaped():
    from mexcbot.notify.format import price, status_html
    coins = [
        {"symbol": "BTC/USDT", "state": "running", "value": D("251.25"), "budget": D(250), "price": D("83865.33"),
         "round_trips": 0, "orders": 14, "flags": [], "pnl": D("1.25"), "realized": D("-0.05"), "unrealized": D("1.30")},
        {"symbol": "ENA/USDT", "state": "running", "value": D("2443.26"), "budget": D("2398.07"), "price": D("0.23318"),
         "round_trips": 8, "orders": 51, "flags": [], "pnl": D("45.19"), "realized": D("19.06"), "unrealized": D("26.13")},
        {"symbol": "ETH/USDT", "state": "waiting", "value": D("248.79"), "budget": D(250), "price": D("2535.71"),
         "round_trips": 0, "orders": 0, "flags": ["short open"], "pnl": D("-1.21"), "realized": D("-0.08"),
         "unrealized": D("-1.13"), "short": {"contracts": 4, "entry": D("2506.1")}},
    ]
    periods = [("Today", D("-48.11"), D("0.49")), ("Week", D("-48.11"), D("0.49")), ("Month*", D("15.18"), D("32.90")),
               ("Old", D("1.30"), None)]
    text = status_html("MEXC Bot", "live", D("2898.07"), D("2943.30"), D("2942.71"), coins, periods, "week from Monday")
    assert "Profit by period" in text and "Realized  Unreal." in text
    assert "Today     -48.11    +0.49   -48.60" in text and "Month*    +15.18   +32.90   -17.72" in text
    assert "Old        +1.30        -        -" in text  # parts unknown before realized was tracked
    assert text.index("Profit by period") < text.index("ENA/USDT")  # before the coins
    assert text.index("ENA/USDT") < text.index("BTC/USDT") < text.index("ETH/USDT")  # largest first
    assert "2,943.30" in text and "+45.23" in text and "83,865.33" in text and "0.23318" in text
    assert "🟡 ETH/USDT" in text and "waiting (downtrend) · short open" in text and "4 ctr" in text
    assert "Trips" not in text.split("ETH/USDT")[1]  # waiting coins don't list grid trades
    assert "+18.93" in text and "+26.30" in text  # realized / unrealized totals
    assert "+19.06" in text and "+26.13" in text  # and per coin
    for line in text.splitlines():
        visible = line.replace("<pre>", "").replace("</pre>", "")
        if not line.startswith("<b>") and not line.startswith("<i>"):
            assert len(visible) <= 34, visible  # fits a phone screen without wrapping
    assert price(D("0.0000123")) == "0.000012" and price(D("2.5")) == "2.5"
    assert "&lt;" in status_html("a<b", "live", D(1), D(1), None, [])


async def test_command_menu_is_registered_before_polling():
    import asyncio

    import pytest

    class MenuClient(FakeClient):
        calls = []

        async def call(self, method, **params):
            self.calls.append((method, params))

        async def get_updates(self, offset):
            raise asyncio.CancelledError

    bridge = TelegramBridge(MenuClient(), "42")
    with pytest.raises(asyncio.CancelledError):
        await bridge.run_commands(echo, [("daily_profit", "profit of each day")])
    assert MenuClient.calls == [("setMyCommands", {"commands": [{"command": "daily_profit", "description": "profit of each day"}]})]


def test_loss_alerts_fire_once_per_level_and_rearm_after_recovery():
    from mexcbot.runner import loss_alert_levels
    levels = [D(10), D(20)]
    new, sent = loss_alert_levels(D(4), levels, set())
    assert new == [] and sent == set()
    new, sent = loss_alert_levels(D("10.5"), levels, sent)
    assert new == [D(10)] and sent == {D(10)}
    new, sent = loss_alert_levels(D(12), levels, sent)
    assert new == []  # already announced
    new, sent = loss_alert_levels(D(25), levels, sent)
    assert new == [D(20)] and sent == {D(10), D(20)}
    new, sent = loss_alert_levels(D(8), levels, sent)  # recovered under half of 20, not of 10
    assert new == [] and sent == {D(10)}
    new, sent = loss_alert_levels(D(21), levels, sent)
    assert new == [D(20)]  # a new fall to 20% is announced again
    assert loss_alert_levels(D(30), levels, set())[0] == [D(10), D(20)]  # a jump past both


def test_loss_alert_message_is_phone_width():
    import re
    from mexcbot.notify.format import loss_alert_html
    html = loss_alert_html(D(10), D("2601.20"), D("2901.33"), D("40"))
    assert "more than 10% below" in html and "-300.13" in html and "-10.34%" in html and "-340.13" in html
    for block in re.findall(r"<pre>(.*?)</pre>", html, re.S):
        for line in block.split(chr(10)):
            assert len(line) <= 34, line
