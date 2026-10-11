"""Research round 9: safer short settings for ENA (most volatile pair, most of the capital).

Varies the short size and adds a short stop-loss: close the short as soon as the price
rises `stop` above the entry (checked hourly here, every poll live), instead of waiting
for a daily close above the 50-day average. After a stop, no new short until the grid's
next waiting period. Jun 2024 - Sep 2026 and both halves.

Run: .venv\\Scripts\\python research\\r9_ena_safety.py
"""

from __future__ import annotations

import sys
from pathlib import Path

import ccxt
import numpy as np

sys.path.insert(0, str(Path(__file__).parent))

from r8_short_side import COST_PER_SIDE, WAITING  # noqa: E402

from mexcbot.backtest.data import CLOSE, last_complete_months, load_funding, load_history  # noqa: E402
from mexcbot.backtest.metrics import compute_metrics  # noqa: E402
from mexcbot.backtest.simulate import run_backtest  # noqa: E402
from mexcbot.backtest.walkforward import month_end_ms, month_start_ms  # noqa: E402
from mexcbot.config import load_config  # noqa: E402
from mexcbot.market import MarketInfo  # noqa: E402


def with_short(ts, grid_eq, states, price, highs, funding, size, stop):
    """Like r8.add_short_side, plus an intrabar stop on the short (hourly highs)."""
    out = np.empty(len(grid_eq))
    e = out[0] = grid_eq[0]
    contracts, entry, stopped = 0.0, 0.0, False
    f_ts, f_rate = funding[:, 0], funding[:, 1]
    worst_trade = 0.0
    for k in range(1, len(grid_eq)):
        waiting = states[k - 1] == WAITING
        if not waiting:
            stopped = False  # a new waiting period may short again
        if waiting and not contracts and not stopped and size > 0 and e > 0:
            contracts, entry = size * e / price[k - 1], price[k - 1]
            e -= contracts * entry * COST_PER_SIDE
            trade_start = e
        if contracts and (not waiting or (stop and highs[k] >= entry * (1 + stop))):
            exit_price = entry * (1 + stop) if waiting else price[k - 1]  # stop fills at the stop price
            if waiting:  # stopped out inside the hour
                e += contracts * (price[k - 1] - exit_price)
                stopped = True
            e -= contracts * exit_price * COST_PER_SIDE
            worst_trade = min(worst_trade, e / trade_start - 1)
            contracts = 0.0
            if waiting:
                out[k] = e
                continue
        if contracts:
            e += contracts * (price[k - 1] - price[k])
            i, j = np.searchsorted(f_ts, [ts[k - 1], ts[k]], side="right")
            e += contracts * price[k] * f_rate[i:j].sum()
            if e <= 0:
                e, contracts = 0.0, 0.0
        else:
            e *= grid_eq[k] / grid_eq[k - 1]
        out[k] = e
    return out, worst_trade


def main() -> None:
    config = load_config("config.yaml")
    market = MarketInfo.from_ccxt(ccxt.mexc().load_markets()["ENA/USDT"])
    months = last_complete_months(36)
    h = load_history("ENA/USDT", [m for m in months if Path(f"data/history/ENAUSDT/{m}.npy").exists()], Path("data"))
    funding = load_funding("ENA/USDT", months, Path("data"))
    variants = [(0.0, None), (0.25, None), (0.25, 0.15), (0.25, 0.25), (0.5, None), (0.5, 0.15), (0.5, 0.25)]
    for label, a, b in [("Jun 2024 - Sep 2026", "2024-06", "2026-09"), ("first half", "2024-06", "2025-06"),
                        ("second half", "2025-07", "2026-09")]:
        r = run_backtest(h, market, config.grid, 1000.0, month_start_ms(a), month_end_ms(b))
        idx = np.searchsorted(h.minute[:, 0], r.sample_ts)
        price = h.minute[idx, CLOSE]
        # highest price within each hour (for the stop)
        highs = np.maximum.reduceat(h.minute[idx[0]:idx[-1] + 60, 2], idx - idx[0])[: len(idx)]
        print(f"\n{label}")
        for size, stop in variants:
            eq, worst = with_short(r.sample_ts, r.equity, r.states, price, highs, funding, size, stop)
            m = compute_metrics(r.sample_ts, eq)
            name = "grid only" if size == 0 else f"short {size:.2f}x" + (f", stop +{stop:.0%}" if stop else ", no stop")
            print(f"  {name:24s} total {eq[-1] / 1000 - 1:+6.0%}  per yr {m['cagr']:+6.0%}  worst drop {m['max_drawdown']:4.0%}"
                  f"  worst single short {worst:+5.0%}")


if __name__ == "__main__":
    main()
