from decimal import Decimal

import pytest

from conftest import flat_candles
from mexcbot.grid.levels import auto_range, build_levels
from mexcbot.indicators import atr_pct
from mexcbot.models import Candle


def test_atr_pct_uses_true_range_including_gaps():
    candles = [
        Candle(0, 100, 101, 99, 100),
        Candle(1, 104, 105, 103, 104),  # gap up: TR = 105 - 100 = 5
        Candle(2, 104, 106, 102, 104),  # TR = 4
    ]
    assert atr_pct(candles, 2) == pytest.approx((5 + 4) / 2 / 104)


def test_atr_needs_enough_candles():
    with pytest.raises(ValueError):
        atr_pct(flat_candles(3), 3)


def test_build_levels_are_geometric_and_on_tick(market):
    levels = build_levels(market, Decimal(90), Decimal(110), Decimal(1))
    assert levels[0] == Decimal(90)
    assert levels[-1] <= Decimal(110)
    assert len(levels) == 21  # ln(110/90)/ln(1.01) = 20.17 steps
    for lo, hi in zip(levels, levels[1:]):
        assert hi / lo == pytest.approx(Decimal("1.01"), abs=Decimal("0.0002"))
        assert lo % market.tick_size == 0


def test_build_levels_rejects_bad_range(market):
    with pytest.raises(ValueError):
        build_levels(market, Decimal(110), Decimal(90), Decimal(1))


def test_auto_range_from_atr():
    # ATR = 2%, multiplier 3 -> +/-6%
    lower, upper = auto_range(Decimal(100), flat_candles(15), 14, Decimal(3), Decimal(5), Decimal(25))
    assert (lower, upper) == (Decimal(94), Decimal(106))


def test_auto_range_is_clamped():
    candles = flat_candles(15)
    lower, upper = auto_range(Decimal(100), candles, 14, Decimal("0.5"), Decimal(5), Decimal(25))
    assert (lower, upper) == (Decimal(95), Decimal(105))  # 1% -> clamped up to min 5%
    lower, upper = auto_range(Decimal(100), candles, 14, Decimal(20), Decimal(5), Decimal(25))
    assert (lower, upper) == (Decimal(75), Decimal(125))  # 40% -> clamped down to max 25%
