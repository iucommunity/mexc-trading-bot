"""Thin async wrapper around ccxt's MEXC client."""

from __future__ import annotations

from decimal import Decimal

import ccxt.async_support as ccxt

from mexcbot.config import Secrets
from mexcbot.market import MarketInfo, to_decimal


class MexcClient:
    def __init__(self, secrets: Secrets | None = None) -> None:
        params: dict = {
            "enableRateLimit": True,
            # VPS clocks drift; MEXC rejects signed requests outside recvWindow.
            "options": {"defaultType": "spot", "adjustForTimeDifference": True},
        }
        if secrets and secrets.has_exchange_keys:
            params["apiKey"] = secrets.mexc_api_key.get_secret_value()
            params["secret"] = secrets.mexc_api_secret.get_secret_value()
        self._ex = ccxt.mexc(params)
        self.markets: dict[str, MarketInfo] = {}

    async def __aenter__(self) -> MexcClient:
        return self

    async def __aexit__(self, *exc) -> None:
        await self.close()

    async def close(self) -> None:
        await self._ex.close()

    async def load_markets(self, symbols: list[str]) -> dict[str, MarketInfo]:
        await self._ex.load_markets()
        missing = [s for s in symbols if s not in self._ex.markets]
        if missing:
            raise ValueError(f"Unknown MEXC symbols: {', '.join(missing)}")
        self.markets = {s: MarketInfo.from_ccxt(self._ex.market(s)) for s in symbols}
        return self.markets

    async def fetch_last_price(self, symbol: str) -> Decimal:
        ticker = await self._ex.fetch_ticker(symbol)
        return to_decimal(ticker["last"])

    async def fetch_balances(self) -> dict[str, Decimal]:
        """Total balance per asset (free + locked in orders), non-zero only."""
        balance = await self._ex.fetch_balance()
        return {
            asset: to_decimal(total)
            for asset, total in balance.get("total", {}).items()
            if total
        }
