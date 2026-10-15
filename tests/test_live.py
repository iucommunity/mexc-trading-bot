"""Live broker against an in-memory fake of ccxt's MEXC client."""

from decimal import Decimal

import ccxt.async_support as ccxt
import pytest

from conftest import make_market
from mexcbot.broker.base import InsufficientFunds
from mexcbot.broker.live import CLIENT_ID_PREFIX, LiveBroker
from mexcbot.models import Side

D = Decimal
SYMBOL = "BTC/USDT"


class FakeExchange:
    def __init__(self):
        self.orders: dict[str, dict] = {}
        self.trades: list[dict] = []
        self.cancelled: list[str] = []
        self.fail_with: Exception | None = None
        self._n = 0

    def add(self, side, amount, price, status="open", filled=0.0, client_id=None, type_="limit"):
        self._n += 1
        oid = str(self._n)
        self.orders[oid] = {"id": oid, "symbol": SYMBOL, "side": side, "type": type_, "price": price,
                            "average": price if filled else None, "amount": amount, "filled": filled,
                            "status": status, "clientOrderId": client_id, "timestamp": 1000}
        return oid

    async def create_order(self, symbol, type_, side, amount, price=None, params=None):
        if self.fail_with:
            raise self.fail_with
        cid = (params or {}).get("clientOrderId")
        if type_ == "market":
            oid = self.add(side, amount, None, "closed", amount, cid, "market")
            self.orders[oid]["average"] = 100.5
            fee = {"cost": amount * 0.0005, "currency": "BTC"} if side == "buy" else {"cost": 0.05, "currency": "MX"}
            self.trades.append({"order": oid, "fee": fee})
            return dict(self.orders[oid], status="open")  # record lags behind, like the real API
        return dict(self.orders[self.add(side, amount, price, client_id=cid)])

    async def cancel_order(self, oid, symbol):
        o = self.orders.get(oid)
        if o is None or o["status"] != "open":
            raise ccxt.OrderNotFound(oid)
        o["status"] = "canceled"
        self.cancelled.append(oid)
        return dict(o)

    async def fetch_order(self, oid, symbol):
        return dict(self.orders[oid])

    async def fetch_open_orders(self, symbol):
        return [dict(o) for o in self.orders.values() if o["status"] == "open"]

    async def fetch_my_trades(self, symbol, params=None):
        return [t for t in self.trades if t["order"] == params["orderId"]]


class FakeClient:
    def __init__(self):
        self.exchange = FakeExchange()
        self.markets = {SYMBOL: make_market(maker="0", taker="0.0005")}

    async def fetch_last_price(self, symbol):
        return D("100.5")


@pytest.fixture
def broker() -> LiveBroker:
    return LiveBroker(FakeClient())


async def test_limit_order_fills_are_detected(broker):
    ex = broker.ex
    oid = await broker.place_limit(SYMBOL, Side.BUY, D("99"), D("0.5"))
    assert ex.orders[oid]["clientOrderId"].startswith(CLIENT_ID_PREFIX)
    assert await broker.poll_fills(SYMBOL) == []  # still open

    ex.orders[oid].update(status="closed", filled=0.5, average=99.0)
    [fill] = await broker.poll_fills(SYMBOL)
    assert (fill.side, fill.price, fill.amount, fill.fee, fill.fee_currency) == (Side.BUY, D("99.0"), D("0.5"), D(0), "BTC")
    assert await broker.poll_fills(SYMBOL) == []  # reported once


async def test_order_cancelled_by_hand_is_reported_lost(broker):
    oid = await broker.place_limit(SYMBOL, Side.SELL, D("101"), D("0.5"))
    broker.ex.orders[oid]["status"] = "canceled"
    assert await broker.poll_fills(SYMBOL) == []
    assert await broker.lost_orders(SYMBOL) == [oid]
    assert await broker.lost_orders(SYMBOL) == []


async def test_orphan_sweep_spares_manual_orders(broker):
    ex = broker.ex
    orphan = ex.add("buy", 0.1, 90.0, client_id=f"{CLIENT_ID_PREFIX}abc")
    manual = ex.add("buy", 0.1, 90.0, client_id="my-own-order")
    await broker.poll_fills(SYMBOL)
    assert ex.cancelled == [orphan]
    assert ex.orders[manual]["status"] == "open"


async def test_cancel_returns_fill_when_order_filled_first(broker):
    ex = broker.ex
    oid = await broker.place_limit(SYMBOL, Side.BUY, D("99"), D("0.5"))
    ex.orders[oid].update(status="closed", filled=0.5, average=99.0)  # filled just before the cancel
    fill = await broker.cancel(SYMBOL, oid)
    assert fill is not None and fill.amount == D("0.5")

    oid2 = await broker.place_limit(SYMBOL, Side.BUY, D("98"), D("0.5"))
    assert await broker.cancel(SYMBOL, oid2) is None


async def test_market_orders_use_actual_trade_fees(broker):
    buy = await broker.market(SYMBOL, Side.BUY, D("0.2"))
    assert (buy.amount, buy.price, buy.fee_currency) == (D("0.2"), D("100.5"), "BTC")
    assert buy.fee == D("0.2") * D("0.0005")
    sell = await broker.market(SYMBOL, Side.SELL, D("0.1"))
    assert (sell.fee, sell.fee_currency) == (D("0.05"), "MX")  # MX discount: not deducted from the grid


async def test_exchange_errors_are_mapped(broker):
    broker.ex.fail_with = ccxt.InsufficientFunds("no money")
    with pytest.raises(InsufficientFunds):
        await broker.place_limit(SYMBOL, Side.BUY, D("99"), D("0.5"))


async def test_restored_orders_are_tracked(broker):
    oid = broker.ex.add("sell", 0.5, 101.0)
    broker.track(SYMBOL, [oid])
    broker.ex.orders[oid].update(status="closed", filled=0.5, average=101.0)
    [fill] = await broker.poll_fills(SYMBOL)
    assert fill.order_id == oid


async def test_short_close_is_sent_as_close_short_in_hedge_mode():
    """ccxt maps a hedge-mode reduce-only "sell" to MEXC's close-short (2); a "buy" would be
    close-long (4), which MEXC rejects with "Position is nonexistent or closed"."""
    from mexcbot.broker.futures import LiveFuturesBroker

    class FakeSwap:
        def __init__(self):
            self.sent = []

        async def create_order(self, symbol, type, side, amount, price, params):
            self.sent.append((side, dict(params)))
            return {"id": "1"}

        async def fetch_order(self, order_id, symbol):
            return {"id": order_id, "filled": 4, "average": 2450.0, "fee": {"cost": 0.5}}

        async def close(self):
            pass

    broker = LiveFuturesBroker("key", "secret")
    await broker.ex.close()
    broker.ex, broker._loaded = FakeSwap(), True
    await broker.open_short("ETH/USDT", 4, 1)
    fill = await broker.close_short("ETH/USDT", 4, 1)
    (open_side, open_params), (close_side, close_params) = broker.ex.sent
    assert open_side == "sell" and "reduceOnly" not in open_params and open_params["hedged"]
    assert close_side == "sell" and close_params["reduceOnly"] and close_params["hedged"]
    assert fill.contracts == 4 and fill.price == Decimal("2450")
