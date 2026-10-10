"""Performance metrics from an hourly equity curve."""

from __future__ import annotations

import math
from datetime import datetime, timezone

import numpy as np

YEAR_MS = 365.25 * 86_400_000


def max_drawdown(equity: np.ndarray) -> float:
    peak = np.maximum.accumulate(equity)
    return float(np.max(1 - equity / peak))


def compute_metrics(ts_ms: np.ndarray, equity: np.ndarray) -> dict[str, float]:
    years = (ts_ms[-1] - ts_ms[0]) / YEAR_MS
    growth = equity[-1] / equity[0]
    cagr = growth ** (1 / years) - 1 if years > 0 and growth > 0 else -1.0
    mdd = max_drawdown(equity)
    if mdd > 0:
        calmar = cagr / mdd
    else:
        calmar = math.inf if cagr > 0 else 0.0
    daily = equity[::24]
    rets = np.diff(np.log(daily)) if len(daily) > 2 else np.array([0.0])
    sharpe = float(rets.mean() / rets.std() * math.sqrt(365)) if rets.std() > 0 else 0.0
    return {
        "total_return": float(growth - 1),
        "cagr": float(cagr),
        "max_drawdown": mdd,
        "calmar": float(calmar),
        "sharpe": sharpe,
    }


def score(m: dict[str, float]) -> tuple[bool, float]:
    """Ranking key: profitable runs first, then by return per unit of drawdown."""
    profitable = m["cagr"] > 0
    return (profitable, m["calmar"] if profitable else m["cagr"])


def monthly_returns(ts_ms: np.ndarray, equity: np.ndarray) -> list[tuple[str, float]]:
    months = np.array([datetime.fromtimestamp(t / 1000, timezone.utc).strftime("%Y-%m") for t in ts_ms])
    out = []
    prev_end = equity[0]
    for month in dict.fromkeys(months):  # ordered unique
        idx = np.flatnonzero(months == month)
        end = equity[idx[-1]]
        out.append((str(month), float(end / prev_end - 1)))
        prev_end = end
    return out
