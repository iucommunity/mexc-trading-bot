"""Technical indicators (float math - these are heuristics, not money)."""

from __future__ import annotations

from mexcbot.models import Candle


def atr_pct(candles: list[Candle], period: int) -> float:
    """Average True Range over the last `period` candles, as a fraction of the last close.

    Needs period + 1 candles (each true range uses the previous close).
    """
    if len(candles) < period + 1:
        raise ValueError(f"need {period + 1} candles for ATR({period}), got {len(candles)}")
    recent = candles[-(period + 1):]
    true_ranges = [
        max(cur.high - cur.low, abs(cur.high - prev.close), abs(cur.low - prev.close))
        for prev, cur in zip(recent, recent[1:])
    ]
    return sum(true_ranges) / period / recent[-1].close


def sma_close(candles: list[Candle], period: int) -> float:
    """Simple moving average of the last `period` closes."""
    if len(candles) < period:
        raise ValueError(f"need {period} candles for SMA({period}), got {len(candles)}")
    return sum(c.close for c in candles[-period:]) / period
