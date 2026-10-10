"""Research round 1: multi-coin daily strategies on the development period.

Walk-forward (12-month train / 6-month test) over Oct 2023 - Sep 2026, same folds as the
grid backtests, so the out-of-sample window (Oct 2024 - Sep 2026) is directly comparable.
Data before Oct 2023 is used only to warm up indicators. Oct 2020 - Sep 2023 is the locked
final exam and is never evaluated here.

Run: .venv\\Scripts\\python research\\r1_daily_strategies.py
"""

from __future__ import annotations

import json
import statistics
from pathlib import Path

import numpy as np

from mexcbot.backtest.data import last_complete_months
from mexcbot.backtest.metrics import compute_metrics
from mexcbot.backtest.portfolio import (
    daily_walk_forward, load_panel, momentum_rotation, simulate, trend_following,
)
from mexcbot.backtest.walkforward import month_start_ms, month_end_ms

DEV_UNIVERSE = ["BTC", "ETH", "BNB", "XRP", "SOL", "ADA", "DOGE", "TRX", "LINK", "DOT", "LTC", "AVAX", "BCH"]
DATA = Path("data")
OUT = Path("reports/research")

TF_GRID = {
    "sma_days": [20, 50, 100, 150, 200],
    "band": [0.0, 0.02, 0.05],
    "spread_idle": [False, True],
    "vol_target": [None, 0.5, 0.8],
    "btc_filter": [False, True],
}
MOM_GRID = {
    "lookback": [14, 30, 60, 90],
    "top_k": [1, 2, 3, 5],
    "sma_days": [20, 50, 100],
    "band": [0.0, 0.02],
    "rebalance_days": [7, 14],
    "btc_filter": [True, False],
}


def fmt(m: dict) -> str:
    return (f"total {m['total_return']:+7.1%}  per yr {m['cagr']:+6.1%}  max dd {m['max_drawdown']:5.1%}  "
            f"underwater {m['underwater_days']:4.0f}d  sharpe {m['sharpe']:5.2f}")


def main() -> None:
    all_months = last_complete_months(87)  # Jul 2019 .. Sep 2026 (pre-dev months = warm-up only)
    dev_months = all_months[-36:]
    symbols = [f"{c}/USDT" for c in DEV_UNIVERSE]
    panel = load_panel(symbols, all_months, DATA)

    oos_start, oos_end = month_start_ms(dev_months[12]), month_end_ms(dev_months[-1])
    a, b = int(np.searchsorted(panel.ts, oos_start)), int(np.searchsorted(panel.ts, oos_end))
    oos_ts = panel.ts[a:b]
    results: dict[str, dict] = {}

    # Benchmarks over the same out-of-sample window
    for name, w in {
        "BTC buy & hold": np.tile(np.eye(len(symbols))[0], (len(panel.ts), 1)),
        "ETH buy & hold": np.tile(np.eye(len(symbols))[1], (len(panel.ts), 1)),
        "Equal-weight 13 coins": np.where(np.isnan(panel.close), 0, 1 / len(symbols)),
    }.items():
        eq, _ = simulate(panel, w, a, b)
        results[name] = {"metrics": compute_metrics(oos_ts, eq, 1), "equity": eq}

    for name, fn, grid, axes in [
        ("Trend following", trend_following, TF_GRID, ("sma_days", "band")),
        ("Momentum rotation", momentum_rotation, MOM_GRID, ("lookback", "top_k", "sma_days")),
    ]:
        wf = daily_walk_forward(panel, fn, grid, axes, dev_months)
        results[name + " (walk-forward)"] = {"metrics": wf["metrics"], "equity": wf["equity"], "picks": wf["picks"]}
        print(f"\n{name}: chosen per fold")
        for p in wf["picks"]:
            tm = p.get("test_metrics")
            print(f"  {p['train'][-16:]}  {p['params']}  " + (f"-> test {tm['total_return']:+.1%} dd {tm['max_drawdown']:.1%}" if tm else "(deploy)"))

        # Robustness: how does every setting do on the whole development period?
        da, db = int(np.searchsorted(panel.ts, month_start_ms(dev_months[0]))), b
        from mexcbot.backtest.walkforward import param_combos
        ms = []
        for params in param_combos(grid):
            eq, _ = simulate(panel, fn(panel, **params), da, db)
            ms.append((params, compute_metrics(panel.ts[da:db], eq, 1)))
        cagrs = [m["cagr"] for _, m in ms]
        dds = [m["max_drawdown"] for _, m in ms]
        print(f"  all {len(ms)} settings, full dev period: median per yr {statistics.median(cagrs):+.1%}, "
              f"median dd {statistics.median(dds):.1%}, profitable {sum(c > 0 for c in cagrs)}/{len(ms)}")
        best = sorted(ms, key=lambda pm: -pm[1]["cagr"] / max(pm[1]["max_drawdown"], 0.05))[:3]
        for params, m in best:
            print(f"   top: {params} {fmt(m)}")
        results[name + " (walk-forward)"]["dev_sweep"] = [{"params": p, "metrics": m} for p, m in ms]

    print("\n=== Out of sample, Oct 2024 - Sep 2026 ===")
    for name, r in results.items():
        print(f"{name:34s} {fmt(r['metrics'])}")

    OUT.mkdir(parents=True, exist_ok=True)
    serial = {k: {kk: (vv.tolist() if isinstance(vv, np.ndarray) else vv) for kk, vv in v.items()} for k, v in results.items()}
    (OUT / "r1_daily.json").write_text(json.dumps({"ts": oos_ts.tolist(), "results": serial}, default=str))


if __name__ == "__main__":
    main()
