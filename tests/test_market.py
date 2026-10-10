from decimal import Decimal

from mexcbot.market import MarketInfo

# Shape matches what ccxt returns for MEXC BTC/USDT
BTC_USDT = {
    "symbol": "BTC/USDT",
    "base": "BTC",
    "quote": "USDT",
    "precision": {"amount": 1e-08, "price": 0.01},
    "limits": {"amount": {"min": 1e-06}, "cost": {"min": 1.0}},
    "maker": 0.0,
    "taker": 0.0005,
}


def market() -> MarketInfo:
    return MarketInfo.from_ccxt(BTC_USDT)


def test_from_ccxt_parses_floats_exactly():
    m = market()
    assert m.tick_size == Decimal("0.01")
    assert m.step_size == Decimal("1E-8")
    assert m.min_cost == Decimal("1")
    assert m.taker_fee == Decimal("0.0005")


def test_round_price_directions():
    m = market()
    assert m.round_price(Decimal("82574.235")) == Decimal("82574.24")
    assert m.round_price(Decimal("82574.239"), "down") == Decimal("82574.23")
    assert m.round_price(Decimal("82574.231"), "up") == Decimal("82574.24")


def test_floor_amount_never_rounds_up():
    assert market().floor_amount(Decimal("0.123456789")) == Decimal("0.12345678")


def test_meets_minimums():
    m = market()
    assert m.meets_minimums(Decimal("80000"), Decimal("0.0001"))  # 8 USDT
    assert not m.meets_minimums(Decimal("80000"), Decimal("0.00001"))  # 0.8 USDT < 1
    assert not m.meets_minimums(Decimal("80000"), Decimal("0.0000001"))  # below min amount
