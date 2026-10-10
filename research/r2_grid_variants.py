"""Research round 2: grid variants on the development period (1-minute simulation).

Fixed configurations (no tuning) evaluated on the out-of-sample window (Oct 2024 - Sep 2026)
and the whole development period (Oct 2023 - Sep 2026). The trend-filter design itself was
chosen with development data, so all of this is development evidence; the locked
Oct 2020 - Sep 2023 final exam decides.

Run: .venv\\Scripts\\python research\\r2_grid_variants.py [btc-eth | universe] [config names...]
"""

from __future__ import annotations

import json
import os
import sys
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
UNIVERSE = ["BTC", "ETH", "BNB", "XRP", "SOL", "ADA", "DOGE", "TRX", "LINK", "DOT", "LTC", "AVAX", "BCH"]
CAPITAL, RESERVE_PCT = float(os.environ.get("CAPITAL", 1000)), 20

BASE = {"spacing_pct": 1.0, "atr_multiplier": 3, "stop_loss_pct": 5, "restart_after_stop_hours": 24,
        "trend_sma_days": 50, "trend_mode": "exit"}
DEEP = {"spacing_pct": 1.0, "stop_loss_pct": None, "range_mode": "fixed", "up_pct": 10,
        "restart_after_stop_hours": None, "trend_sma_days": None}
CONFIGS: dict[str, dict] = {
    "fixed set": BASE,
    "band 1%": {**BASE, "trend_band_pct": 1},
    "band 2%": {**BASE, "trend_band_pct": 2},
    "band 3%": {**BASE, "trend_band_pct": 3},
    "band 5%": {**BASE, "trend_band_pct": 5},
    "band 2%, 100d": {**BASE, "trend_band_pct": 2, "trend_sma_days": 100},
    "no trend filter": {**BASE, "trend_sma_days": None},
    "trend 20d": {**BASE, "trend_sma_days": 20},
    "trend 100d": {**BASE, "trend_sma_days": 100},
    "spacing 2%": {**BASE, "spacing_pct": 2.0},
    "deep 30% no stop": {**DEEP, "down_pct": 30},
    "deep 50% no stop": {**DEEP, "down_pct": 50},
    "deep 70% no stop": {**DEEP, "down_pct": 70},
    "deep 50% 2% spacing": {**DEEP, "down_pct": 50, "spacing_pct": 2.0},
    "deep 50% + trend gate": {**DEEP, "down_pct": 50, "trend_sma_days": 50, "trend_mode": "ignore"},
    "deep 50% + pause buys": {**DEEP, "down_pct": 50, "trend_sma_days": 50, "trend_mode": "pause_buys"},
}


def fmt(m: dict) -> str:
    return (f"per yr {m['cagr']:+6.1%}  total {m['total_return']:+7.1%}  max dd {m['max_drawdown']:5.1%}  "
            f"underwater {m['underwater_days']:4.0f}d  sharpe {m['sharpe']:5.2f}")


def main() -> None:
    which = sys.argv[1] if len(sys.argv) > 1 else "btc-eth"
    names = sys.argv[2:] or list(CONFIGS)
    coins = ["BTC", "ETH"] if which == "btc-eth" else UNIVERSE
    symbols = [f"{c}/USDT" for c in coins]

    history_months = last_complete_months(40)
    dev = history_months[4:]
    windows = {
        "oos": Window("oos", month_start_ms(dev[12]), month_end_ms(dev[-1])),
        "dev": Window("dev", month_start_ms(dev[0]), month_end_ms(dev[-1])),
    }
    mx = ccxt.mexc()
    mx.load_markets()
    markets = {s: MarketInfo.from_ccxt(mx.market(s)) for s in symbols}
    budget = CAPITAL * (1 - RESERVE_PCT / 100) / len(symbols)
    base_settings = GridSettings().model_dump(mode="json")

    jobs = [Job(s, markets[s], base_settings, CONFIGS[n], budget, w, True)
            for n in names for w in windows.values() for s in symbols]
    with ProcessPoolExecutor(6, initializer=_init_worker, initargs=(symbols, history_months, str(DATA))) as pool:
        done = list(pool.map(_run_job, jobs, chunksize=1))

    summary = {}
    for n in names:
        for wname in windows:
            runs = [(j, m, r) for j, m, r in done if j.params == CONFIGS[n] and j.window.name == wname]
            length = min(len(r.equity) for _, _, r in runs)
            ts = runs[0][2].sample_ts[-length:]
            total = sum(r.equity[-length:] for _, _, r in runs) + CAPITAL * RESERVE_PCT / 100
            pm = compute_metrics(ts, total)
            per_coin = {j.symbol: {**m, "stop_losses": r.stop_losses, "trend_exits": r.trend_exits} for j, m, r in runs}
            summary[f"{n} | {wname}"] = {"portfolio": pm, "per_coin": per_coin,
                                          "ts": ts[::24].tolist(), "equity": total[::24].tolist()}
    print(f"\n=== {which}: portfolio of {len(symbols)} grids + {RESERVE_PCT}% reserve ===")
    for wname in windows:
        print(f"-- {wname} window --")
        for n in names:
            s = summary[f"{n} | {wname}"]
            exits = sum(c["trend_exits"] for c in s["per_coin"].values())
            stops = sum(c["stop_losses"] for c in s["per_coin"].values())
            worst = min(s["per_coin"].items(), key=lambda kv: kv[1]["total_return"])
            print(f"{n:24s} {fmt(s['portfolio'])}  exits {exits:3d} stops {stops:2d}  worst coin {worst[0][:-5]} {worst[1]['total_return']:+.0%}")

    OUT.mkdir(parents=True, exist_ok=True)
    out = OUT / f"r2_{which}_{int(CAPITAL)}.json"
    prev = json.loads(out.read_text()) if out.exists() else {}
    prev.update(summary)
    out.write_text(json.dumps(prev, default=str))


if __name__ == "__main__":
    main()
