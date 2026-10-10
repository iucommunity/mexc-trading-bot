"""Daily portfolio backtester and multi-coin strategies (trend following, momentum rotation).

Strategies are pure functions from a price panel to target weights per day. A weight row
decided from day t's close is traded at that close: crypto trades 24/7, so a bot can act
seconds after the daily candle closes. Every unit of turnover pays `cost` (taker fee +
slippage). Weights never sum above 1 - this is spot trading, no leverage.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import numpy as np

from mexcbot.backtest.data import CLOSE, TS, load_daily

DEFAULT_COST = 0.001  # 0.05% taker fee + 0.05% slippage per unit traded


@dataclass
class Panel:
    symbols: list[str]
    ts: np.ndarray  # daily timestamps (ms)
    close: np.ndarray  # (days, symbols); NaN while a coin is not listed

    def index(self, symbol: str) -> int:
        return self.symbols.index(symbol)


def load_panel(symbols: list[str], months: list[str], data_dir: Path) -> Panel:
    arrays = [load_daily(s, months, data_dir) for s in symbols]
    ts = np.unique(np.concatenate([a[:, TS] for a in arrays if len(a)])).astype(np.int64)
    close = np.full((len(ts), len(symbols)), np.nan)
    for j, a in enumerate(arrays):
        if len(a):
            close[np.searchsorted(ts, a[:, TS]), j] = a[:, CLOSE]
    return Panel(symbols, ts, close)


# ----- indicators on panels --------------------------------------------------------------


def rolling_mean(x: np.ndarray, n: int) -> np.ndarray:
    """Trailing n-day mean per column; NaN until n valid values exist."""
    out = np.full_like(x, np.nan)
    valid = ~np.isnan(x)
    csum = np.cumsum(np.where(valid, x, 0.0), axis=0)
    ccount = np.cumsum(valid, axis=0)
    csum = np.vstack([np.zeros((1, x.shape[1])), csum])
    ccount = np.vstack([np.zeros((1, x.shape[1])), ccount])
    window_sum = csum[n:] - csum[:-n]
    window_count = ccount[n:] - ccount[:-n]
    out[n - 1:] = np.where(window_count == n, window_sum / n, np.nan)
    return out


def trend_state(close: np.ndarray, sma_days: int, band: float) -> np.ndarray:
    """True while in an uptrend. Enter above SMA x (1 + band), leave below SMA x (1 - band)."""
    sma = rolling_mean(close, sma_days)
    state = np.zeros(close.shape, dtype=bool)
    on = np.zeros(close.shape[1], dtype=bool)
    for t in range(len(close)):
        c, m = close[t], sma[t]
        ok = ~np.isnan(c) & ~np.isnan(m)
        on = np.where(ok & (c > m * (1 + band)), True, np.where(~ok | (c < m * (1 - band)), False, on))
        state[t] = on
    return state


def realized_vol(close: np.ndarray, days: int) -> np.ndarray:
    """Annualised volatility of daily log returns over the trailing window."""
    logret = np.vstack([np.full((1, close.shape[1]), np.nan), np.diff(np.log(close), axis=0)])
    mean = rolling_mean(logret, days)
    mean_sq = rolling_mean(logret**2, days)
    var = np.maximum(mean_sq - mean**2, 0) * days / max(days - 1, 1)
    return np.sqrt(var * 365)


# ----- strategies ------------------------------------------------------------------------


def trend_following(
    panel: Panel,
    sma_days: int = 50,
    band: float = 0.0,
    spread_idle: bool = False,
    max_weight: float = 1.0,
    vol_target: float | None = None,
    vol_days: int = 30,
    btc_filter: bool = False,
) -> np.ndarray:
    """Hold each coin while it trends up, cash otherwise.

    Budget per coin is 1/N of the listed universe; with `spread_idle` the budget of coins in
    a downtrend is shared among those in an uptrend (capped at `max_weight` each). With
    `vol_target` each position is scaled by target / realised volatility (never above 1x).
    With `btc_filter`, altcoins are only held while BTC itself is in an uptrend.
    """
    close = panel.close
    on = trend_state(close, sma_days, band)
    if btc_filter and "BTC/USDT" in panel.symbols:
        b = panel.index("BTC/USDT")
        alt = np.ones(len(panel.symbols), dtype=bool)
        alt[b] = False
        on[:, alt] &= on[:, [b]]
    listed = ~np.isnan(close)
    n_listed = np.maximum(listed.sum(axis=1, keepdims=True), 1)
    if spread_idle:
        n_on = np.maximum(on.sum(axis=1, keepdims=True), 1)
        budget = np.minimum(1.0 / n_on, max_weight)
    else:
        budget = np.minimum(1.0 / n_listed, max_weight)
    w = np.where(on, budget, 0.0)
    if vol_target is not None:
        vol = realized_vol(close, vol_days)
        scale = np.where(np.isnan(vol) | (vol <= 0), 0.0, np.minimum(vol_target / np.where(vol > 0, vol, 1), 1.0))
        w = w * scale
    return np.nan_to_num(w)


def momentum_rotation(
    panel: Panel,
    lookback: int = 30,
    top_k: int = 3,
    sma_days: int = 50,
    band: float = 0.0,
    rebalance_days: int = 7,
    btc_filter: bool = True,
) -> np.ndarray:
    """Every `rebalance_days`, hold the `top_k` coins with the best `lookback`-day return
    among those in an uptrend. A coin whose trend breaks is sold immediately; with
    `btc_filter` everything goes to cash while BTC is in a downtrend."""
    close = panel.close
    on = trend_state(close, sma_days, band)
    past = np.vstack([np.full((lookback, close.shape[1]), np.nan), close[:-lookback]])
    ret = close / past - 1
    b = panel.index("BTC/USDT") if "BTC/USDT" in panel.symbols else None
    w = np.zeros(close.shape)
    current = np.zeros(close.shape[1])
    for t in range(len(close)):
        if t % rebalance_days == 0:
            score = np.where(on[t] & (ret[t] > 0), ret[t], -np.inf)
            picks = [j for j in np.argsort(-score)[:top_k] if np.isfinite(score[j])]
            current = np.zeros(close.shape[1])
            current[picks] = 1.0 / top_k
        else:
            current = np.where(on[t], current, 0.0)
        if btc_filter and b is not None and not on[t, b]:
            current = np.zeros(close.shape[1])
        w[t] = current
    return w


# ----- simulation ------------------------------------------------------------------------


def simulate(
    panel: Panel, weights: np.ndarray, start: int, end: int, cost: float = DEFAULT_COST, min_trade: float = 0.01
) -> tuple[np.ndarray, float]:
    """Equity curve (starting at 1.0) over days [start, end), and total turnover.

    Positions drift with prices between rebalances; a coin is only traded when its target
    weight differs from its drifted weight by more than `min_trade` (or the target is 0).
    """
    close = panel.close
    n = close.shape[1]
    pos = np.zeros(n)  # value held per coin
    cash = 1.0
    equity = np.empty(end - start)
    turnover = 0.0
    for k, t in enumerate(range(start, end)):
        if k > 0:
            r = close[t] / close[t - 1] - 1
            r = np.where(np.isnan(r), 0.0, r)
            pos = pos * (1 + r)
        value = cash + pos.sum()
        diff = weights[t] * value - pos
        trade = (np.abs(diff) > min_trade * value) | ((weights[t] == 0) & (pos != 0))
        traded = np.abs(diff[trade]).sum()
        if traded:
            value -= traded * cost  # costs come out of the portfolio before sizing positions
            pos = np.where(trade, weights[t] * value, pos)
            cash = value - pos.sum()
            turnover += traded / (value + traded * cost)
        equity[k] = cash + pos.sum()
    return equity, turnover


# ----- walk-forward ----------------------------------------------------------------------


def daily_walk_forward(
    panel: Panel,
    strategy,
    grid: dict[str, list],
    ordered_axes: tuple[str, ...],
    months: list[str],
    train_months: int = 12,
    test_months: int = 6,
    cost: float = DEFAULT_COST,
) -> dict:
    """Walk-forward a daily strategy: plateau-pick on each training window, trade the next
    test window blind, and stitch the test windows into one out-of-sample curve."""
    from mexcbot.backtest.metrics import compute_metrics
    from mexcbot.backtest.walkforward import make_folds, objective, param_combos, plateau_scores

    combos = param_combos(grid)
    weights = [strategy(panel, **p) for p in combos]
    folds = make_folds(months, train_months, test_months)

    def span(window) -> tuple[int, int]:
        return int(np.searchsorted(panel.ts, window.start_ms)), int(np.searchsorted(panel.ts, window.end_ms))

    def run(w, window) -> tuple[np.ndarray, np.ndarray, dict]:
        a, b = span(window)
        eq, turnover = simulate(panel, w, a, b, cost)
        m = compute_metrics(panel.ts[a:b], eq, samples_per_day=1)
        m["turnover"] = turnover
        return panel.ts[a:b], eq, m

    picks, ts_parts, eq_parts, scale = [], [], [], 1.0
    for train, test in folds:
        rows = [(p, run(w, train)[2]) for p, w in zip(combos, weights)]
        plateau = plateau_scores(rows, grid, ordered_axes)
        i = max(range(len(rows)), key=lambda k: (plateau[k], objective(rows[k][1])))
        pick = {"train": train.name, "params": combos[i], "train_metrics": rows[i][1], "plateau": plateau[i]}
        if test is not None:
            ts, eq, m = run(weights[i], test)
            pick["test"], pick["test_metrics"] = test.name, m
            ts_parts.append(ts)
            eq_parts.append(eq * scale)
            scale *= eq[-1]
        picks.append(pick)
    ts, eq = np.concatenate(ts_parts), np.concatenate(eq_parts)
    return {"picks": picks, "ts": ts, "equity": eq, "metrics": compute_metrics(ts, eq, samples_per_day=1)}


# ----- trend core with risk overlays -----------------------------------------------------


def trend_core(
    panel: Panel,
    sma_in: int = 50,
    sma_out: int | None = None,
    vol_target: float | None = None,
    vol_days: int = 30,
    crash_pct: float | None = None,
    crash_days: int = 20,
    cooldown_days: int = 10,
    budget: list[float] | None = None,
) -> np.ndarray:
    """Hold each asset (its `budget` share, default 1/N) in an uptrend, with optional risk overlays:

    - sma_out: "slow in, fast out" - enter above the sma_in average, exit below the
      (shorter) sma_out average.
    - vol_target: scale each position by target / realised volatility (max 1x).
    - crash_pct: circuit breaker - exit when the close falls this far below its highest
      close of the last `crash_days`, then stay out for `cooldown_days`.
    """
    close = panel.close
    ma_in = rolling_mean(close, sma_in)
    ma_out = rolling_mean(close, sma_out) if sma_out else ma_in
    roll_max = np.full_like(close, np.nan)
    if crash_pct is not None:
        for t in range(len(close)):
            roll_max[t] = np.nanmax(close[max(0, t - crash_days + 1):t + 1], axis=0)
    n = close.shape[1]
    on = np.zeros(n, dtype=bool)
    blocked_until = np.full(n, -1)
    state = np.zeros(close.shape, dtype=bool)
    for t in range(len(close)):
        c = close[t]
        ok = ~np.isnan(c) & ~np.isnan(ma_in[t]) & ~np.isnan(ma_out[t])
        enter = ok & (c > ma_in[t]) & (t > blocked_until)
        leave = ~ok | (c < ma_out[t])
        if crash_pct is not None:
            crash = ok & (c < roll_max[t] * (1 - crash_pct))
            blocked_until = np.where(crash & on, t + cooldown_days, blocked_until)
            leave = leave | crash
        on = np.where(on, ~leave, enter & ~leave)
        state[t] = on
    if budget is None:
        listed = ~np.isnan(close)
        share = 1.0 / np.maximum(listed.sum(axis=1, keepdims=True), 1)
    else:
        share = np.asarray(budget, dtype=float)[None, :]
    w = np.where(state, share, 0.0)
    if vol_target is not None:
        vol = realized_vol(close, vol_days)
        w = w * np.where(np.isnan(vol) | (vol <= 0), 0.0, np.minimum(vol_target / np.where(vol > 0, vol, 1), 1.0))
    return np.nan_to_num(w)


def apply_drawdown_brake(
    panel: Panel, weights: np.ndarray, start: int, end: int, brake_pct: float, cost: float = DEFAULT_COST
) -> np.ndarray:
    """Account-level brake: if the strategy falls `brake_pct` below its high-water mark, go to
    cash; re-enter only after the underlying signal has gone fully to cash and back in, and
    restart the high-water mark from there, so the brake never fights a fresh trend."""
    out = weights.copy()
    braked = False
    signal_was_flat = False
    value, peak = 1.0, 1.0
    prev_w = np.zeros(weights.shape[1])
    for t in range(start, end):
        if t > start:
            r = np.nan_to_num(panel.close[t] / panel.close[t - 1] - 1)
            value *= 1 + float(prev_w @ r)
        peak = max(peak, value)
        flat = weights[t].sum() == 0
        if braked:
            signal_was_flat |= flat
            if signal_was_flat and not flat:
                braked, peak = False, value  # fresh entry: reset the high-water mark
        elif value < peak * (1 - brake_pct):
            braked, signal_was_flat = True, flat
        if braked:
            out[t] = 0.0
        prev_w = out[t]
    return out
