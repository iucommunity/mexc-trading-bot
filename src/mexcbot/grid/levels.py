"""Grid price levels and automatic range selection."""

from __future__ import annotations

from decimal import Decimal

from mexcbot.indicators import atr_pct
from mexcbot.market import MarketInfo, to_decimal
from mexcbot.models import Candle


def build_levels(
    market: MarketInfo, lower: Decimal, upper: Decimal, spacing_pct: Decimal
) -> list[Decimal]:
    """Geometric levels from `lower` up to at most `upper`, each `spacing_pct` above the last.

    Geometric (equal %) spacing keeps profit per grid step the same at every price.
    """
    if not 0 < lower < upper:
        raise ValueError(f"invalid range {lower}..{upper}")
    ratio = 1 + spacing_pct / 100
    steps = int((upper / lower).ln() / ratio.ln())
    levels = sorted({market.round_price(lower * ratio**i) for i in range(steps + 1)})
    return levels


def auto_range(
    price: Decimal,
    daily_candles: list[Candle],
    atr_period: int,
    atr_multiplier: Decimal,
    min_pct: Decimal,
    max_pct: Decimal,
) -> tuple[Decimal, Decimal]:
    """Range centred on `price`, half-width = atr_multiplier x daily ATR, clamped to [min, max] %."""
    atr = to_decimal(round(atr_pct(daily_candles, atr_period), 6))
    half_width = min(max(atr * atr_multiplier, min_pct / 100), max_pct / 100)
    return price * (1 - half_width), price * (1 + half_width)
