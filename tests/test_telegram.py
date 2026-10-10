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
    assert bridge.queue.get_nowait() == "ran /stop"
    await bridge.handle_update(update(42, "hello"), echo)
    assert bridge.queue.empty()  # not a command


async def test_failing_command_reports_instead_of_crashing():
    async def broken(command):
        raise RuntimeError("exchange down")

    bridge = TelegramBridge(FakeClient(), "42")
    await bridge.handle_update(update(42, "/stop"), broken)
    assert "exchange down" in bridge.queue.get_nowait()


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
