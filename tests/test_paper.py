from decimal import Decimal

import pytest

from conftest import make_market
from mexcbot.broker.base import InsufficientFunds, OrderRejected
from mexcbot.broker.paper import PaperExchange
from mexcbot.models import Side

D = Decimal


def exchange(maker="0", taker="0.0005", usdt=1000, btc=0) -> PaperExchange:
    m = make_market(maker=maker, taker=taker)
    return PaperExchange({m.symbol: m}, {"USDT": D(usdt), "BTC": D(btc)}, slippage=D("0.001"))


def test_limit_order_locks_and_cancel_unlocks():
    ex = exchange()
    oid = ex.place_limit("BTC/USDT", Side.BUY, D(95), D(2))
    assert ex.free["USDT"] == D(810) and ex.locked["USDT"] == D(190)
    ex.cancel(oid)
    assert ex.free["USDT"] == D(1000) and ex.locked["USDT"] == 0


def test_rejects_insufficient_funds_and_tiny_orders():
    ex = exchange(usdt=100)
    with pytest.raises(InsufficientFunds):
        ex.place_limit("BTC/USDT", Side.BUY, D(95), D(2))
    with pytest.raises(OrderRejected):
        ex.place_limit("BTC/USDT", Side.BUY, D(95), D("0.001"))  # 0.095 USDT < min 1


def test_fills_only_when_price_trades_through():
    ex = exchange(btc=1)
    ex.place_limit("BTC/USDT", Side.BUY, D(95), D(1))
    ex.place_limit("BTC/USDT", Side.SELL, D(105), D(1))
    assert ex.match("BTC/USDT", D(95), D(105), 0) == []  # touching is not enough
    fills = ex.match("BTC/USDT", D("94.99"), D("105.01"), 0)
    assert {f.side for f in fills} == {Side.BUY, Side.SELL}
    assert ex.orders == {}
    assert ex.total("USDT") == D(1000) - 95 + 105
    assert ex.total("BTC") == D(1)


def test_maker_fees_charged_in_received_asset():
    ex = exchange(maker="0.001", btc=1)
    ex.place_limit("BTC/USDT", Side.BUY, D(100), D(1))
    ex.place_limit("BTC/USDT", Side.SELL, D(110), D(1))
    buy, sell = sorted(ex.match("BTC/USDT", D(99), D(111), 0), key=lambda f: f.side.value)
    assert (buy.fee, buy.fee_currency) == (D("0.001"), "BTC")
    assert (sell.fee, sell.fee_currency) == (D("0.110"), "USDT")
    assert ex.total("BTC") == D(1) + D("0.999") - D(1)  # start + net bought - sold


def test_market_orders_pay_slippage_and_taker_fee():
    ex = exchange()
    buy = ex.market("BTC/USDT", Side.BUY, D(1), D(100), 0)
    assert buy.price == D("100.1")
    assert ex.free["USDT"] == D(1000) - D("100.1")
    assert ex.free["BTC"] == D(1) - D("0.0005")
    sell = ex.market("BTC/USDT", Side.SELL, D("0.5"), D(100), 0)
    assert sell.price == D("99.9")
    assert sell.fee == D("99.9") * D("0.5") * D("0.0005")
