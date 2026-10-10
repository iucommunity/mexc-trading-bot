"""Final exam: run the pre-registered candidates (see FINAL_EXAM_PLAN.md) once on the
locked hold-out period Oct 2020 - Sep 2023.

Run: .venv\\Scripts\\python research\\r3_final_exam.py
"""

from __future__ import annotations

import json
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

import ccxt
import numpy as np

from mexcbot.backtest.data import download_history, last_complete_months
from mexcbot.backtest.metrics import compute_metrics
from mexcbot.backtest.portfolio import load_panel, simulate, trend_following
from mexcbot.backtest.walkforward import Job, Window, _init_worker, _run_job, month_end_ms, month_start_ms
from mexcbot.config import GridSettings
from mexcbot.market import MarketInfo

DATA = Path("data")
OUT = Path("reports/research")
SYMBOLS = ["BTC/USDT", "ETH/USDT"]
CAPITAL, RESERVE = 1000.0, 200.0

GRIDS = {
    "G1": {"spacing_pct": 1.0, "atr_multiplier": 3, "stop_loss_pct": 5, "restart_after_stop_hours": 24,
           "trend_sma_days": 50, "trend_mode": "exit"},
    "G0": {"spacing_pct": 1.0, "atr_multiplier": 3, "stop_loss_pct": 5, "restart_after_stop_hours": 24,
           "trend_sma_days": None},
    "G2": {"spacing_pct": 1.0, "stop_loss_pct": None, "range_mode": "fixed", "down_pct": 50, "up_pct": 10,
           "restart_after_stop_hours": None, "trend_sma_days": None},
}
YEARS = [("Oct 2020 - Sep 2021", "2020-10", "2021-09"), ("Oct 2021 - Sep 2022", "2021-10", "2022-09"),
         ("Oct 2022 - Sep 2023", "2022-10", "2023-09")]


def months_between(first: str, last: str) -> list[str]:
    all_m = last_complete_months(200)
    return all_m[all_m.index(first):all_m.index(last) + 1]


def main() -> None:
    history = months_between("2020-06", "2023-09")  # 4 warm-up months + 36 exam months
    download_history(SYMBOLS, history, DATA)
    exam = Window("exam", month_start_ms("2020-10"), month_end_ms("2023-09"))

    mx = ccxt.mexc()
    mx.load_markets()
    markets = {s: MarketInfo.from_ccxt(mx.market(s)) for s in SYMBOLS}
    base = GridSettings().model_dump(mode="json")
    budget = (CAPITAL - RESERVE) / len(SYMBOLS)
    jobs = [Job(s, markets[s], base, params, budget, exam, True) for params in GRIDS.values() for s in SYMBOLS]
    with ProcessPoolExecutor(6, initializer=_init_worker, initargs=(SYMBOLS, history, str(DATA))) as pool:
        done = list(pool.map(_run_job, jobs, chunksize=1))

    curves: dict[str, tuple[np.ndarray, np.ndarray]] = {}
    details: dict[str, dict] = {}
    for gid, params in GRIDS.items():
        runs = [(j, m, r) for j, m, r in done if j.params == params]
        n = min(len(r.equity) for _, _, r in runs)
        ts = runs[0][2].sample_ts[:n][::24]
        eq = (sum(r.equity[:n] for _, _, r in runs) + RESERVE)[::24]
        curves[gid] = (ts, eq)
        details[gid] = {j.symbol: {"stop_losses": r.stop_losses, "trend_exits": r.trend_exits,
                                   "round_trips": r.round_trips, "error": r.error} for j, _, r in runs}

    # Trend core and buy & hold on daily closes, aligned to the grid's daily samples
    panel = load_panel(SYMBOLS, months_between("2019-07", "2023-09"), DATA)
    a, b = int(np.searchsorted(panel.ts, exam.start_ms)), int(np.searchsorted(panel.ts, exam.end_ms))
    t_eq, _ = simulate(panel, trend_following(panel, sma_days=50), a, b)
    h_eq, _ = simulate(panel, np.full(panel.close.shape, 0.5), a, b)
    ts1, g1 = curves["G1"]
    n = min(len(g1), len(t_eq))
    norm = lambda x: x[:n] / x[0]
    curves["T"] = (ts1[:n], norm(t_eq) * CAPITAL)
    curves["H"] = (ts1[:n], norm(h_eq) * CAPITAL)
    curves["B25"] = (ts1[:n], (0.25 * norm(t_eq) + 0.75 * norm(g1)) * CAPITAL)
    curves["B50"] = (ts1[:n], (0.5 * norm(t_eq) + 0.5 * norm(g1)) * CAPITAL)

    results = {}
    for cid, (ts, eq) in curves.items():
        m = compute_metrics(ts, eq, 1)
        yearly = {}
        for label, first, last in YEARS:
            i, j = np.searchsorted(ts, [month_start_ms(first), month_end_ms(last)])
            seg = eq[max(i - 1, 0):j]
            yearly[label] = {"return": float(seg[-1] / seg[0] - 1), "max_drawdown": float(np.max(1 - seg / np.maximum.accumulate(seg)))}
        results[cid] = {"metrics": m, "yearly": yearly, "ts": ts.tolist(), "equity": eq.tolist()}

    h_calmar = results["H"]["metrics"]["calmar"]
    print("=== FINAL EXAM: Oct 2020 - Sep 2023 (hold-out) ===")
    for cid in ["G1", "B25", "B50", "T", "G0", "G2", "H"]:
        m, y = results[cid]["metrics"], results[cid]["yearly"]
        verdict = ""
        if cid in ("G1", "B25", "B50"):
            checks = [m["total_return"] > 0, m["max_drawdown"] <= 0.25,
                      y["Oct 2021 - Sep 2022"]["return"] > -0.15, m["calmar"] > h_calmar]
            verdict = "PASS" if all(checks) else "FAIL " + "".join("1234"[k] for k, ok in enumerate(checks) if not ok)
            results[cid]["pass"] = all(checks)
        years = "  ".join(f"{v['return']:+6.1%}" for v in y.values())
        print(f"{cid:4s} total {m['total_return']:+7.1%}  per yr {m['cagr']:+6.1%}  dd {m['max_drawdown']:5.1%}  "
              f"underwater {m['underwater_days']:4.0f}d  calmar {m['calmar']:5.2f} | by year {years}  {verdict}")
    for gid, d in details.items():
        print(gid, d)
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "r3_final_exam.json").write_text(json.dumps({"results": results, "grid_details": details}, default=str))


if __name__ == "__main__":
    main()
