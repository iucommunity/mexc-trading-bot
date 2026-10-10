"""Walk-forward parameter optimisation.

Rolling folds: tune on `train_months`, then evaluate the chosen settings on the next
`test_months` that the tuning never saw. Stitching the test periods together gives an
honest out-of-sample (OOS) estimate. A final sweep over the most recent `train_months`
gives the settings to deploy now.
"""

from __future__ import annotations

import itertools
import logging
import os
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

import numpy as np

from mexcbot.backtest.data import History, load_history
from mexcbot.backtest.metrics import compute_metrics, score
from mexcbot.backtest.simulate import RunResult, apply_params, run_backtest
from mexcbot.config import GridSettings
from mexcbot.market import MarketInfo

log = logging.getLogger(__name__)

PARAM_GRID: dict[str, list] = {
    "spacing_pct": [0.5, 0.75, 1.0, 1.5, 2.0],
    "atr_multiplier": [2, 3, 4, 6],
    "stop_loss_pct": [3, 5, 10],
    "restart_after_stop_hours": [24, 168, None],  # None = stay stopped
}


def param_combos(grid: dict[str, list]) -> list[dict[str, Any]]:
    keys = list(grid)
    return [dict(zip(keys, values)) for values in itertools.product(*grid.values())]


@dataclass(frozen=True)
class Window:
    name: str
    start_ms: int
    end_ms: int


def month_start_ms(month: str) -> int:
    return int(datetime.strptime(month, "%Y-%m").replace(tzinfo=timezone.utc).timestamp() * 1000)


def month_end_ms(month: str) -> int:
    year, mon = map(int, month.split("-"))
    year, mon = (year + 1, 1) if mon == 12 else (year, mon + 1)
    return month_start_ms(f"{year:04d}-{mon:02d}")


def make_folds(months: list[str], train: int, test: int) -> list[tuple[Window, Window | None]]:
    """Rolling (train, test) windows stepping by `test` months, plus a final train-only window."""
    folds: list[tuple[Window, Window | None]] = []
    k = 0
    while k + train + test <= len(months):
        tr, te = months[k:k + train], months[k + train:k + train + test]
        folds.append((
            Window(f"train {tr[0]}..{tr[-1]}", month_start_ms(tr[0]), month_end_ms(tr[-1])),
            Window(f"test {te[0]}..{te[-1]}", month_start_ms(te[0]), month_end_ms(te[-1])),
        ))
        k += test
    final = months[-train:]
    folds.append((Window(f"final {final[0]}..{final[-1]}", month_start_ms(final[0]), month_end_ms(final[-1])), None))
    return folds


# ----- worker processes ---------------------------------------------------------------

_HISTORY: dict[str, History] = {}


def _init_worker(symbols: list[str], months: list[str], data_dir: str) -> None:
    logging.disable(logging.WARNING)
    for s in symbols:
        _HISTORY[s] = load_history(s, months, Path(data_dir))


@dataclass(frozen=True)
class Job:
    symbol: str
    market: MarketInfo
    base_settings: dict
    params: dict
    budget: float
    window: Window
    keep_curve: bool


def _run_job(job: Job) -> tuple[Job, dict[str, Any], RunResult | None]:
    settings = apply_params(GridSettings.model_validate(job.base_settings), job.params)
    r = run_backtest(_HISTORY[job.symbol], job.market, settings, job.budget, job.window.start_ms, job.window.end_ms, job.params)
    m = compute_metrics(r.sample_ts, r.equity)
    m.update(round_trips=r.round_trips, grid_profit=r.grid_profit, stop_losses=r.stop_losses, rebuilds=r.rebuilds, error=r.error)
    return job, m, (r if job.keep_curve else None)


# ----- orchestration ------------------------------------------------------------------


def _stitch(segments: list[RunResult], attr: str) -> tuple[np.ndarray, np.ndarray]:
    """Chain test-period curves: each segment continues from the previous segment's end."""
    ts_parts, eq_parts, scale = [], [], 1.0
    for seg in segments:
        curve = getattr(seg, attr) * scale
        ts_parts.append(seg.sample_ts)
        eq_parts.append(curve)
        scale = curve[-1] / seg.budget
    return np.concatenate(ts_parts), np.concatenate(eq_parts)


def walk_forward(
    symbols: list[str],
    markets: dict[str, MarketInfo],
    base_settings: dict[str, GridSettings],
    budgets: dict[str, float],
    months: list[str],
    data_dir: Path,
    train_months: int = 12,
    test_months: int = 6,
    grid: dict[str, list] | None = None,
    workers: int | None = None,
    progress: Callable[[int, int], None] | None = None,
) -> dict[str, Any]:
    combos = param_combos(grid or PARAM_GRID)
    folds = make_folds(months, train_months, test_months)
    full = Window(f"full {months[0]}..{months[-1]}", month_start_ms(months[0]), month_end_ms(months[-1]))
    workers = workers or max(1, (os.cpu_count() or 2) - 1)

    def job(symbol, params, window, keep_curve=False):
        return Job(symbol, markets[symbol], base_settings[symbol].model_dump(mode="json"), params,
                   budgets[symbol], window, keep_curve)

    with ProcessPoolExecutor(workers, initializer=_init_worker, initargs=(symbols, months, str(data_dir))) as pool:
        def run_all(jobs: list[Job]) -> list[tuple[Job, dict, RunResult | None]]:
            out = []
            for n, res in enumerate(pool.map(_run_job, jobs, chunksize=4), 1):
                out.append(res)
                if progress:
                    progress(n, len(jobs))
            return out

        # 1. Sweep every combo on every training window (+ the full period for the heatmap).
        sweep_windows = [train for train, _ in folds] + [full]
        sweep = run_all([job(s, p, w) for w in sweep_windows for s in symbols for p in combos])
        by_window: dict[tuple[str, str], list[tuple[dict, dict]]] = {}
        for j, m, _ in sweep:
            by_window.setdefault((j.window.name, j.symbol), []).append((j.params, m))

        def best(window: Window, symbol: str) -> tuple[dict, dict]:
            return max(by_window[(window.name, symbol)], key=lambda pm: score(pm[1]))

        # 2. Evaluate each fold's winner (and the unchanged defaults) on its unseen test window.
        fold_info, test_jobs = [], []
        for train, test in folds:
            for s in symbols:
                params, train_metrics = best(train, s)
                fold_info.append({"symbol": s, "train": train.name, "test": test.name if test else None,
                                  "params": params, "train_metrics": train_metrics})
                if test:
                    test_jobs.append(job(s, params, test, keep_curve=True))
                    test_jobs.append(job(s, {}, test, keep_curve=True))
        tested = run_all(test_jobs)

    # 3. Stitch out-of-sample curves per symbol: tuned, defaults, buy & hold.
    oos: dict[str, dict[str, Any]] = {}
    for s in symbols:
        tuned = [r for j, _, r in tested if j.symbol == s and j.params]
        default = [r for j, _, r in tested if j.symbol == s and not j.params]
        for name, segs, attr in (("tuned", tuned, "equity"), ("defaults", default, "equity"), ("buy_hold", tuned, "buy_hold")):
            ts, eq = _stitch(segs, attr)
            oos.setdefault(s, {})[name] = {"ts": ts, "equity": eq, "metrics": compute_metrics(ts, eq)}
        for info in fold_info:
            if info["symbol"] == s and info["test"]:
                seg = next(r for j, _, r in tested if j.symbol == s and j.params == info["params"] and j.window.name == info["test"])
                info["test_metrics"] = compute_metrics(seg.sample_ts, seg.equity)
                info["test_round_trips"] = seg.round_trips
                info["test_stop_losses"] = seg.stop_losses

    full_sweep = {s: by_window[(full.name, s)] for s in symbols}
    final = {s: best(folds[-1][0], s) for s in symbols}
    return {
        "months": months, "folds": fold_info, "oos": oos, "full_sweep": full_sweep,
        "recommended": {s: final[s][0] for s in symbols}, "grid": grid or PARAM_GRID,
        "budgets": budgets, "combos": len(combos),
    }
