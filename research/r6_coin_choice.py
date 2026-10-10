"""Research round 6: which coins should the live G1 grid trade?

Runs the exact live settings (G1: 1% spacing, +/-3x ATR range, 5% stop-loss, 24h restart,
50-day trend filter with exit) on each coin in each period, then combines coins into
equal-capital portfolios (separate grids, as the live bot runs them). Gold (PAXG) data
starts Aug 2020, so gold portfolios are only shown from Oct 2020.

Run: .venv\\Scripts\\python research\\r6_coin_choice.py
"""

from __future__ import annotations

import json
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

import ccxt
import numpy as np

from mexcbot.backtest.data import last_complete_months
from mexcbot.backtest.metrics import compute_metrics
from mexcbot.backtest.walkforward import Job, Window, _init_worker, _run_job, month_end_ms, month_start_ms
from mexcbot.config import GridSettings
from mexcbot.market import MarketInfo

DATA = Path("data")
OUT = Path("reports/research")
G1 = {"spacing_pct": 1.0, "atr_multiplier": 3, "stop_loss_pct": 5, "restart_after_stop_hours": 24,
      "trend_sma_days": 50, "trend_mode": "exit"}
MEXC_SYMBOL = {"BTC/USDT": "BTC/USDT", "ETH/USDT": "ETH/USDT", "PAXG/USDT": "GOLD(PAXG)/USDT"}
PERIODS = [
    ("Jan 2018 - Sep 2020", "2017-08", "2018-01", "2020-09", ["BTC/USDT", "ETH/USDT"]),
    ("Oct 2020 - Sep 2023", "2020-06", "2020-10", "2023-09", ["BTC/USDT", "ETH/USDT", "PAXG/USDT"]),
    ("Oct 2023 - Sep 2026", "2023-06", "2023-10", "2026-09", ["BTC/USDT", "ETH/USDT", "PAXG/USDT"]),
]
BUDGET = 400.0
COMBOS = {
    "BTC only": {"BTC/USDT": 1.0},
    "ETH only": {"ETH/USDT": 1.0},
    "BTC + ETH (50/50)": {"BTC/USDT": 0.5, "ETH/USDT": 0.5},
    "BTC + ETH (70/30)": {"BTC/USDT": 0.7, "ETH/USDT": 0.3},
    "BTC + ETH + gold (1/3 each)": {"BTC/USDT": 1 / 3, "ETH/USDT": 1 / 3, "PAXG/USDT": 1 / 3},
    "BTC + gold (50/50)": {"BTC/USDT": 0.5, "PAXG/USDT": 0.5},
    "gold only": {"PAXG/USDT": 1.0},
}


def months_between(first: str, last: str) -> list[str]:
    all_m = last_complete_months(200)
    return all_m[all_m.index(first):all_m.index(last) + 1]


def main() -> None:
    mx = ccxt.mexc()
    mx.load_markets()
    base = GridSettings().model_dump(mode="json")
    results = {}
    print(f"{'':30s}" + "".join(f"{p[0]:>38s}" for p in PERIODS))
    rows: dict[str, list[str]] = {}
    for label, hist_first, first, last, symbols in PERIODS:
        history = months_between(hist_first, last)
        window = Window(label, month_start_ms(first), month_end_ms(last))
        markets = {s: MarketInfo.from_ccxt(mx.market(MEXC_SYMBOL[s])) for s in symbols}
        jobs = [Job(s, markets[s], base, G1, BUDGET, window, True) for s in symbols]
        with ProcessPoolExecutor(len(symbols), initializer=_init_worker, initargs=(symbols, history, str(DATA))) as pool:
            done = {j.symbol: r for j, _, r in pool.map(_run_job, jobs)}
        n = min(len(r.equity) for r in done.values())
        ts = next(iter(done.values())).sample_ts[:n]
        curves = {s: r.equity[:n] / r.equity[0] for s, r in done.items()}
        for name, weights in COMBOS.items():
            if not all(s in curves for s in weights):
                rows.setdefault(name, []).append("n/a (no gold data)")
                continue
            eq = sum(w * curves[s] for s, w in weights.items())
            m = compute_metrics(ts, eq)
            years = []
            for y in range(int(first[:4]), int(last[:4]) + 1):
                i, j = np.searchsorted(ts, [month_start_ms(f"{y}-01"), month_end_ms(f"{y}-12")])
                if j - i > 24 * 60:
                    seg = eq[max(i - 1, 0):j]
                    years.append(seg[-1] / seg[0] - 1)
            rows.setdefault(name, []).append(
                f"{m['cagr']:+6.1%}/yr dd {m['max_drawdown']:5.1%} worst yr {min(years):+5.0%}")
            results[f"{name} | {label}"] = {**m, "worst_calendar_year": float(min(years))}
        for s, r in done.items():
            results[f"{s} details | {label}"] = {"stop_losses": r.stop_losses, "trend_exits": r.trend_exits,
                                                 "round_trips": r.round_trips, "error": r.error}
    for name, cells in rows.items():
        print(f"{name:30s}" + "".join(f"{c:>38s}" for c in cells))
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "r6_coin_choice.json").write_text(json.dumps(results, default=str))


if __name__ == "__main__":
    main()
