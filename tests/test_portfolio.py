import numpy as np
import pytest

from mexcbot.backtest.metrics import max_underwater_days
from mexcbot.backtest.portfolio import Panel, momentum_rotation, rolling_mean, simulate, trend_following, trend_state

DAY = 86_400_000


def panel(*columns) -> Panel:
    close = np.column_stack(columns).astype(float)
    return Panel([f"C{i}/USDT" for i in range(close.shape[1] - 1)] + ["BTC/USDT"], np.arange(len(close)) * DAY, close)


def test_rolling_mean_waits_for_full_window():
    x = np.array([[1.0], [2.0], [3.0], [np.nan], [5.0]])
    out = rolling_mean(x, 2)
    assert np.isnan(out[0, 0]) and out[1, 0] == 1.5 and out[2, 0] == 2.5
    assert np.isnan(out[3, 0]) and np.isnan(out[4, 0])  # a gap invalidates the window


def test_trend_state_hysteresis():
    close = np.array([[100.0]] * 5 + [[103.0], [101.0], [97.0]])
    plain = trend_state(close, 5, 0.0)[:, 0]
    banded = trend_state(close, 5, 0.02)[:, 0]
    assert plain[5] and banded[5]  # 103 is >2% above the ~100 average
    assert banded[6]  # 101 is inside the band: stays on
    assert not banded[7]  # 97 is >2% below: off


def test_simulate_charges_costs_and_follows_prices():
    p = panel([100, 110, 121], [1, 1, 1])
    w = np.array([[1.0, 0.0]] * 3)
    eq, turnover = simulate(p, w, 0, 3, cost=0.01)
    assert turnover == pytest.approx(1.0)
    assert eq[0] == pytest.approx(0.99)  # paid 1% to buy in
    assert eq[2] == pytest.approx(0.99 * 1.21)


def test_simulate_cash_when_weights_zero():
    p = panel([100, 50, 25], [1, 1, 1])
    eq, turnover = simulate(p, np.zeros((3, 2)), 0, 3)
    assert eq.tolist() == [1.0, 1.0, 1.0] and turnover == 0


def test_trend_following_holds_only_uptrends():
    up = np.linspace(100, 200, 60)
    down = np.linspace(200, 100, 60)
    p = panel(up, down)
    w = trend_following(p, sma_days=10)
    assert w[-1, 0] == pytest.approx(0.5) and w[-1, 1] == 0  # 1/N budget, downtrend in cash
    spread = trend_following(p, sma_days=10, spread_idle=True)
    assert spread[-1, 0] == pytest.approx(1.0)  # idle budget moved to the trending coin


def test_momentum_rotation_requires_btc_uptrend():
    up = np.linspace(100, 200, 60)
    down = np.linspace(200, 100, 60)
    p = panel(up, down)  # "BTC" is the falling second column
    assert momentum_rotation(p, lookback=5, top_k=1, sma_days=10, btc_filter=True)[-1].sum() == 0
    assert momentum_rotation(p, lookback=5, top_k=1, sma_days=10, btc_filter=False)[-1, 0] == 1.0


def test_max_underwater_days():
    ts = np.arange(6) * DAY
    assert max_underwater_days(ts, np.array([1, 2, 1.5, 1.8, 2.1, 2.2])) == 3  # day 1 high, back above on day 4
    assert max_underwater_days(ts, np.array([1, 2, 1, 1, 1, 1])) == 4  # never recovered: until the end
    assert max_underwater_days(ts, np.arange(1, 7, dtype=float)) == 0


def test_drawdown_brake_counts_losses_across_trades():
    from mexcbot.backtest.portfolio import apply_drawdown_brake
    # Signal is in, out, in again; each stint loses 10%. Combined drop passes 15% in the second stint.
    close = np.array([[100, 1], [90, 1], [90, 1], [90, 1], [81, 1], [72.9, 1], [65.6, 1]], dtype=float)
    p = panel(close[:, 0], close[:, 1])
    w = np.array([[1, 0], [1, 0], [0, 0], [1, 0], [1, 0], [1, 0], [1, 0]], dtype=float)
    out = apply_drawdown_brake(p, w, 0, len(w), brake_pct=0.15)
    assert out[3].sum() == 1  # down 10% so far: still trading
    assert out[4:].sum() == 0  # down 19% at day 4's close: braked, and stays out until the signal resets


def test_trend_core_custom_budget():
    from mexcbot.backtest.portfolio import trend_core
    up = np.linspace(100, 200, 60)
    w = trend_core(panel(up, up), sma_in=10, budget=[0.7, 0.3])
    assert w[-1].tolist() == pytest.approx([0.7, 0.3])
