"""Serialise walk-forward results to JSON (curves downsampled to daily) for reporting."""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any

import numpy as np

from mexcbot.backtest.metrics import compute_metrics, monthly_returns


def _clean(obj: Any) -> Any:
    if isinstance(obj, dict):
        return {str(k): _clean(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_clean(v) for v in obj]
    if isinstance(obj, np.ndarray):
        return _clean(obj.tolist())
    if isinstance(obj, (np.floating, float)):
        return None if math.isnan(obj) else (1e9 if math.isinf(obj) else round(float(obj), 6))
    if isinstance(obj, np.integer):
        return int(obj)
    return obj


def to_json(
    results: dict[str, Any], parity: dict[str, Any], reserve: float, extra: dict[str, Any] | None = None
) -> dict[str, Any]:
    oos_out: dict[str, Any] = {}
    combined: dict[str, np.ndarray] = {}
    combined_ts = None
    for symbol, curves in results["oos"].items():
        oos_out[symbol] = {}
        for name, c in curves.items():
            ts, eq = c["ts"], c["equity"]
            oos_out[symbol][name] = {
                "metrics": c["metrics"],
                "monthly": monthly_returns(ts, eq),
                "ts": ts[::24],
                "equity": eq[::24],
            }
            combined[name] = combined.get(name, 0) + eq
            combined_ts = ts

    portfolio = {}
    for name, eq in combined.items():
        total = eq + reserve
        portfolio[name] = {
            "metrics": compute_metrics(combined_ts, total),
            "monthly": monthly_returns(combined_ts, total),
            "ts": combined_ts[::24],
            "equity": total[::24],
        }

    return _clean({
        "months": results["months"],
        "budgets": results["budgets"],
        "reserve": reserve,
        "grid": results["grid"],
        "combos": results["combos"],
        "folds": results["folds"],
        "recommended": results["recommended"],
        "full_sweep": {s: [{"params": p, "metrics": m} for p, m in rows] for s, rows in results["full_sweep"].items()},
        "oos": oos_out,
        "portfolio": portfolio,
        "parity": parity,
        **(extra or {}),
    })


def save_json(data: dict[str, Any], path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, separators=(",", ":")), encoding="utf-8")
