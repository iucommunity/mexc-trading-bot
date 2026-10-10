from decimal import Decimal

import pytest

from mexcbot.market import MarketInfo
from mexcbot.models import Candle


def make_market(maker="0", taker="0.0005") -> MarketInfo:
    """A BTC/USDT-like market at a convenient price scale (~100)."""
    return MarketInfo(
        symbol="BTC/USDT",
        base="BTC",
        quote="USDT",
        tick_size=Decimal("0.01"),
        step_size=Decimal("0.000001"),
        min_amount=Decimal("0.000001"),
        min_cost=Decimal("1"),
        maker_fee=Decimal(maker),
        taker_fee=Decimal(taker),
    )


def flat_candles(count: int, close=100.0, half_range=1.0) -> list[Candle]:
    """Daily candles with a constant true range of 2 x half_range (ATR = 2% at close 100)."""
    day = 86_400_000
    return [Candle(i * day, close, close + half_range, close - half_range, close) for i in range(count)]


@pytest.fixture
def market() -> MarketInfo:
    return make_market()
