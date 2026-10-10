"""Research round 4: risk overlays for the trend core, optionally with tokenized gold.

Development data is now Oct 2020 - Sep 2026 (the first hold-out has been used). The
untouched Aug 2017 - Sep 2020 period is kept for the second exam.

Goal (set with the user): >= 20%/yr with a worst drawdown <= 30%, including crash years.
Re-tuning on 12-month windows performed badly for these slow strategies (+3%/yr out of
sample), so this round looks for one fixed configuration that is robust across six years.

Run: .venv\\Scripts\\python research\\r4_risk_overlays.py [gold]
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import numpy as np

from mexcbot.backtest.data import last_complete_months
from mexcbot.backtest.metrics import compute_metrics
from mexcbot.backtest.portfolio import apply_drawdown_brake, load_panel, simulate, trend_core
from mexcbot.backtest.walkforward import month_end_ms, month_start_ms, param_combos, plateau_scores

DATA = Path("data")
OUT = Path("reports/research")
GOLD = len(sys.argv) > 1 and sys.argv[1] == "gold"  # add tokenized gold (PAXG) as a third asset
SYMBOLS = ["BTC/USDT", "ETH/USDT"] + (["PAXG/USDT"] if GOLD else [])
GRID = {
    "sma_in": [30, 50, 100],
    "sma_out": [None, 20, 30],
    "vol_target": [None, 0.4, 0.6],
    "crash_pct": [None, 0.10, 0.15],
    "brake_pct": [None, 0.15, 0.25],
    **({"gold_share": [0.0, 0.25, 0.5]} if GOLD else {}),
}
AXES = ("sma_in", "vol_target", "crash_pct") + (("gold_share",) if GOLD else ())
YEARS = [(f"{y}-10", f"{y + 1}-09") for y in range(2020, 2026)]


def braked_core(panel, brake_pct=None, gold_share=None, **kw):
    if gold_share is not None:
        kw["budget"] = [(1 - gold_share) / 2, (1 - gold_share) / 2, gold_share]
    w = trend_core(panel, **kw)
    return apply_drawdown_brake(panel, w, 0, len(panel.ts), brake_pct) if brake_pct else w


def main() -> None:
    months = last_complete_months(87)
    panel = load_panel(SYMBOLS, months, DATA)
    a = int(np.searchsorted(panel.ts, month_start_ms("2020-10")))
    b = int(np.searchsorted(panel.ts, month_end_ms("2026-09")))
    ts = panel.ts[a:b]

    def evaluate(w):
        eq, turnover = simulate(panel, w, a, b)
        m = compute_metrics(ts, eq, 1)
        yearly = []
        for first, last in YEARS:
            i, j = np.searchsorted(ts, [month_start_ms(first), month_end_ms(last)])
            seg = eq[max(i - 1, 0):j]
            yearly.append(float(seg[-1] / seg[0] - 1))
        return m | {"yearly": yearly, "turnover": turnover}

    header = "per yr    dd   underw  " + "  ".join(f"{f[2:4]}/{l[2:4]}" for f, l in YEARS)
    show = lambda m: (f"{m['cagr']:+6.1%} {m['max_drawdown']:5.1%} {m['underwater_days']:5.0f}d  "
                      + "  ".join(f"{y:+6.0%}" for y in m["yearly"]))
    print(f"{'':66s} {header}")
    if GOLD:
        r = np.diff(np.log(panel.close[a:b]), axis=0)
        ok = ~np.isnan(r).any(axis=1)
        c = np.corrcoef(r[ok].T)
        print(f"daily return correlation: BTC-ETH {c[0, 1]:.2f}  BTC-gold {c[0, 2]:.2f}  ETH-gold {c[1, 2]:.2f}")
        print(f"{'gold buy & hold':66s} {show(evaluate(np.tile([0, 0, 1.0], (len(panel.ts), 1))))}")
    print(f"{'buy & hold, equal weight':66s} {show(evaluate(np.full(panel.close.shape, 1 / len(SYMBOLS))))}")
    print(f"{'trend core, 50-day, equal weight':66s} {show(evaluate(trend_core(panel, sma_in=50)))}")

    combos = [c for c in param_combos(GRID) if c["sma_out"] is None or c["sma_out"] < c["sma_in"]]
    rows = [(p, evaluate(braked_core(panel, **p))) for p in combos]
    plateau = plateau_scores(rows, GRID, AXES)

    meets = [(p, m, s) for (p, m), s in zip(rows, plateau) if m["max_drawdown"] <= 0.30 and m["cagr"] >= 0.20]
    print(f"\n{len(meets)}/{len(rows)} settings meet >=20%/yr and <=30% drawdown over 6 years. Top 15 by plateau score:")
    for p, m, s in sorted(meets, key=lambda x: -x[2])[:15]:
        label = " ".join(f"{k}={v}" for k, v in p.items())
        print(f"{label:66s} {show(m)}  plateau {s:.2f}")

    print("\nEffect of each setting (median over all others):")
    for key in GRID:
        for v in GRID[key]:
            sub = [m for p, m in rows if p[key] == v]
            print(f"  {key}={str(v):5s} per yr {np.median([m['cagr'] for m in sub]):+6.1%}  "
                  f"dd {np.median([m['max_drawdown'] for m in sub]):5.1%}  "
                  f"2022 {np.median([m['yearly'][1] for m in sub]):+6.1%}  "
                  f"meet goal {sum(m['max_drawdown'] <= 0.30 and m['cagr'] >= 0.20 for m in sub)}/{len(sub)}")

    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / f"r4_overlays{'_gold' if GOLD else ''}.json").write_text(json.dumps(
        {"rows": [{"params": p, "metrics": m, "plateau": s} for (p, m), s in zip(rows, plateau)]}, default=str))


if __name__ == "__main__":
    main()
