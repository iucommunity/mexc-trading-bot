"""Second exam: run the pre-registered candidate (EXAM2_PLAN.md) once on Jan 2018 - Sep 2020.

Run: .venv\\Scripts\\python research\\r5_exam2.py
"""

from __future__ import annotations

import json
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

import ccxt
import numpy as np

from mexcbot.backtest.data import download_history, last_complete_months
from mexcbot.backtest.metrics import compute_metrics
from mexcbot.backtest.portfolio import apply_drawdown_brake, load_panel, simulate, trend_core
from mexcbot.backtest.walkforward import Job, Window, _init_worker, _run_job, month_end_ms, month_start_ms
from mexcbot.config import GridSettings
from mexcbot.market import MarketInfo

DATA = Path("data")
OUT = Path("reports/research")
SYMBOLS = ["BTC/USDT", "ETH/USDT"]
G1 = {"spacing_pct": 1.0, "atr_multiplier": 3, "stop_loss_pct": 5, "restart_after_stop_hours": 24,
      "trend_sma_days": 50, "trend_mode": "exit"}
PERIODS = [("2018", "2018-01", "2018-12"), ("2019", "2019-01", "2019-12"), ("Jan-Sep 2020", "2020-01", "2020-09")]


def months_between(first: str, last: str) -> list[str]:
    all_m = last_complete_months(200)
    return all_m[all_m.index(first):all_m.index(last) + 1]


def c1(panel, budget):
    w = trend_core(panel, sma_in=50, sma_out=30, crash_pct=0.10, crash_days=20, cooldown_days=10, budget=budget)
    return apply_drawdown_brake(panel, w, 0, len(panel.ts), 0.15)


def main() -> None:
    history = months_between("2017-08", "2020-09")
    download_history(SYMBOLS, history, DATA, interval="1d", allow_missing=True)
    download_history(SYMBOLS, history, DATA, allow_missing=True)
    exam = Window("exam2", month_start_ms("2018-01"), month_end_ms("2020-09"))

    panel = load_panel(SYMBOLS, history, DATA)
    a, b = int(np.searchsorted(panel.ts, exam.start_ms)), int(np.searchsorted(panel.ts, exam.end_ms))
    ts = panel.ts[a:b]
    curves = {
        # 25% gold share held as cash: 37.5% BTC + 37.5% ETH budgets, the rest never invested
        "C1": simulate(panel, c1(panel, [0.375, 0.375]), a, b)[0],
        "C1 crypto-only": simulate(panel, c1(panel, [0.5, 0.5]), a, b)[0],
        "Buy & hold": simulate(panel, np.full(panel.close.shape, 0.5), a, b)[0],
    }

    mx = ccxt.mexc()
    mx.load_markets()
    markets = {s: MarketInfo.from_ccxt(mx.market(s)) for s in SYMBOLS}
    jobs = [Job(s, markets[s], GridSettings().model_dump(mode="json"), G1, 400.0, exam, True) for s in SYMBOLS]
    with ProcessPoolExecutor(2, initializer=_init_worker, initargs=(SYMBOLS, history, str(DATA))) as pool:
        done = list(pool.map(_run_job, jobs))
    k = min(len(r.equity) for _, _, r in done)
    grid = (sum(r.equity[:k] for _, _, r in done) + 200)[::24]
    curves["G1 grid"] = grid[:len(ts)] / grid[0]

    results = {}
    hold_calmar = compute_metrics(ts, curves["Buy & hold"], 1)["calmar"]
    print("=== SECOND EXAM: Jan 2018 - Sep 2020 ===")
    for name, eq in curves.items():
        n = min(len(eq), len(ts))
        m = compute_metrics(ts[:n], eq[:n], 1)
        parts = []
        for label, first, last in PERIODS:
            i, j = np.searchsorted(ts[:n], [month_start_ms(first), month_end_ms(last)])
            seg = eq[max(i - 1, 0):j]
            parts.append(f"{label} {seg[-1] / seg[0] - 1:+6.1%}")
        verdict = ""
        if name == "C1":
            checks = [m["total_return"] > 0, m["max_drawdown"] <= 0.30, m["calmar"] > hold_calmar]
            verdict = "PASS" if all(checks) else "FAIL " + "".join("123"[i] for i, ok in enumerate(checks) if not ok)
        print(f"{name:16s} total {m['total_return']:+7.1%}  per yr {m['cagr']:+6.1%}  dd {m['max_drawdown']:5.1%}  "
              f"underwater {m['underwater_days']:4.0f}d  calmar {m['calmar']:5.2f} | {'  '.join(parts)}  {verdict}")
        results[name] = {"metrics": m, "ts": ts[:n].tolist(), "equity": eq[:n].tolist()}
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "r5_exam2.json").write_text(json.dumps(results, default=str))


if __name__ == "__main__":
    main()
