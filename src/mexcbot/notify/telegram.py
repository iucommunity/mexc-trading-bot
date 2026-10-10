"""Telegram alerts and phone commands over the plain Bot API (long polling, no webhook).

Only messages from the configured chat are obeyed; everything else is ignored. Sending
never blocks or breaks trading: alerts go through a queue, and failures are logged and
retried. The bot token is masked in every log line.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Awaitable, Callable

import aiohttp

log = logging.getLogger("telegram")

API = "https://api.telegram.org/bot{token}/{method}"
MAX_MESSAGE = 4000  # Telegram's limit is 4096 characters


class TelegramError(Exception):
    pass


class TelegramClient:
    def __init__(self, token: str, session: aiohttp.ClientSession | None = None):
        self._token = token
        self._session = session

    def mask(self, text: str) -> str:
        return text.replace(self._token, "***")

    async def call(self, method: str, http_timeout: float = 15, **params) -> object:
        if self._session is None:
            self._session = aiohttp.ClientSession()
        url = API.format(token=self._token, method=method)
        try:
            async with self._session.post(url, json=params, timeout=aiohttp.ClientTimeout(total=http_timeout)) as resp:
                data = await resp.json(content_type=None)
        except (aiohttp.ClientError, asyncio.TimeoutError) as e:
            raise TelegramError(self.mask(f"{type(e).__name__}: {e}")) from None
        if not data.get("ok"):
            raise TelegramError(self.mask(str(data.get("description", data))))
        return data["result"]

    async def send_message(self, chat_id: str, text: str) -> None:
        await self.call("sendMessage", chat_id=chat_id, text=text[:MAX_MESSAGE], disable_web_page_preview=True)

    async def get_updates(self, offset: int | None, timeout: int = 25) -> list[dict]:
        params = {"timeout": timeout, "allowed_updates": ["message"]}
        if offset is not None:
            params["offset"] = offset
        return await self.call("getUpdates", http_timeout=timeout + 10, **params)

    async def close(self) -> None:
        if self._session is not None:
            await self._session.close()


CommandHandler = Callable[[str], Awaitable[str]]


class TelegramBridge:
    def __init__(self, client: TelegramClient, chat_id: str):
        self.client = client
        self.chat_id = str(chat_id)
        self.queue: asyncio.Queue[str] = asyncio.Queue()

    def notify(self, text: str) -> None:
        """Queue an alert; never blocks the trading loop."""
        self.queue.put_nowait(text)

    async def run_sender(self) -> None:
        while True:
            text = await self.queue.get()
            for attempt in range(5):
                try:
                    await self.client.send_message(self.chat_id, text)
                    break
                except TelegramError as e:
                    log.warning("telegram send failed (attempt %d): %s", attempt + 1, e)
                    await asyncio.sleep(min(60, 5 * 2**attempt))

    async def run_commands(self, handler: CommandHandler) -> None:
        offset = None
        while True:
            try:
                updates = await self.client.get_updates(offset)
            except TelegramError as e:
                log.warning("telegram polling failed: %s", e)
                await asyncio.sleep(10)
                continue
            for update in updates:
                offset = update["update_id"] + 1
                await self.handle_update(update, handler)

    async def handle_update(self, update: dict, handler: CommandHandler) -> None:
        message = update.get("message") or {}
        chat_id = str((message.get("chat") or {}).get("id", ""))
        text = (message.get("text") or "").strip()
        if chat_id != self.chat_id:
            log.warning("ignored telegram message from unauthorised chat %s", chat_id)
            return
        if not text.startswith("/"):
            return
        command = text.split()[0].split("@")[0].lower()  # "/status@MyBot" -> "/status"
        log.info("telegram command %s", command)
        try:
            reply = await handler(command)
        except Exception as e:  # a failing command must not kill the listener
            log.exception("telegram command %s failed", command)
            reply = f"{command} failed: {e}"
        self.notify(reply)
