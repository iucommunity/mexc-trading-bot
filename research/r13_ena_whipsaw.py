"""Research round 13: whipsaw filters for ENA (2026-10-21).

On Oct 17 the bot left ENA at 0.1904 (crash exit), ENA bottomed at 0.1745 and was back at 0.2054
four days later: sold low, the short lost, and the grid re-enters higher. Tested here: a margin
around the 50-day average (trend.band_pct: turn down below SMA x (1 - band), back up above
SMA x (1 + band)) together with the crash exit's distance (off, 3, 5, 8% under the average),
each with the 0.25x short (15% stop) and without it.

Results (2026-10-21, Jun 2024 - Sep 2026):
  live (band 0, crash 3)   +108%/yr, worst drop 26%, 23 exits; shorts 24 (8 won)
  band 1-5%, crash off-8   fewer exits (17 -> 9) but no steady gain: band 1% +91..105%/yr,
                           2% +92..113%, 3% +104..111%, 5% +91..94%; worst drops 28-36%
  band 2%, crash 3         +113%/yr but worst drop 28%; halves +88%/+136% vs +81%/+134%;
                           higher in 19 of 22 start months but by only 2-3 points; median
                           over starts +184% vs +186%
  band 3%, crash 5         worse (median +154%, worst drop 31%)
  no short                 every version far worse (+65..77%/yr): the short stays
  A margin halves the switching but trades the whipsaw cost for deeper drops; the gain is
  within noise. It would not have avoided Oct 17-21 either (exit at a close under 0.98 x SMA,
  back above 1.02 x SMA: later and higher). -> no change.

Run: .venv\\Scripts\\python research\\r13_ena_whipsaw.py [--check NAME ...]
  (no args: the full grid on Jun 2024 - Sep 2026; --check: halves and every start month)
"""

from __future__ import annotations

import sys
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).parent))

from r12_short_profit_lock import grid_run, setup, short_overlay  # noqa: E402

from mexcbot.backtest.metrics import compute_metrics, monthly_returns  # noqa: E402
from mexcbot.config import GridSettings  # noqa: E402

BANDS = (0, 1, 2, 3, 5)
CRASH = (None, 3, 5, 8)


def settings(grid, band, crash):
    trend = grid.trend.model_dump() | {"band_pct": band, "crash_exit_pct": crash}
    return GridSettings.model_validate(grid.model_dump() | {"trend": trend})


def name(band, crash, short):
    return f"band {band}% crash {crash or 'off'}{'' if short else ' no short'}"


def run(ctx, band, crash, short, a="2024-06", b="2026-09"):
    grid, short_cfg, market, h, funding = ctx
    if crash is not None and crash <= band:
        return None  # the crash exit must sit beyond the band
    r, price, highs, lows = grid_run(h, market, settings(grid, band, crash), a, b)
    size = float(short_cfg.size) if short else 0.0
    eq, trades = short_overlay(r.sample_ts, r.equity, r.states, price, highs, lows, funding,
                               size, float(short_cfg.stop_pct) / 100)
    m = compute_metrics(r.sample_ts, eq)
    months = [x for _, x in monthly_returns(r.sample_ts, eq)]
    return {"total": eq[-1] / 1000 - 1, "cagr": m["cagr"], "dd": m["max_drawdown"], "worst_month": min(months),
            "up": np.mean([x > 0 for x in months]), "exits": r.trend_exits, "stops": r.stop_losses,
            "shorts": len(trades), "short_won": sum(t[0] > 0 for t in trades)}


def grid_search() -> None:
    ctx = setup()
    print(f"{'':28s} {'total':>7s} {'per yr':>7s} {'worst':>6s} {'w.month':>8s} {'up mo':>6s}  exits stops  shorts(won)")
    for short in (True, False):
        for band in BANDS:
            for crash in CRASH:
                m = run(ctx, band, crash, short)
                if m is None:
                    continue
                print(f"{name(band, crash, short):28s} {m['total']:+7.0%} {m['cagr']:+7.0%} {m['dd']:6.0%}"
                      f" {m['worst_month']:+8.0%} {m['up']:6.0%}  {m['exits']:5d} {m['stops']:5d}"
                      f"  {m['shorts']:3d}({m['short_won']})", flush=True)


def check(picks: list[tuple[int, int | None, bool]]) -> None:
    ctx = setup()
    for label, a, b in [("first half", "2024-06", "2025-06"), ("second half", "2025-07", "2026-09")]:
        print(f"\n{label}")
        for band, crash, short in picks:
            m = run(ctx, band, crash, short, a, b)
            print(f"  {name(band, crash, short):28s} {m['total']:+7.0%} per yr {m['cagr']:+6.0%} worst {m['dd']:4.0%}"
                  f"  exits {m['exits']}", flush=True)
    from mexcbot.backtest.data import last_complete_months
    starts = [m for m in last_complete_months(36) if "2024-06" <= m <= "2026-03"]
    results = {p: [] for p in picks}
    print(f"\n{'start':8s} " + " ".join(f"{name(*p)[:24]:>24s}" for p in picks))
    for s in starts:
        row = []
        for p in picks:
            m = run(ctx, *p, a=s)
            results[p].append(m)
            row.append(f"{m['total']:+7.0%} / {m['dd']:3.0%}")
        print(f"{s:8s} " + " ".join(f"{c:>24s}" for c in row), flush=True)
    base = results[picks[0]]
    print("\nover all starts, vs the first one:")
    for p, rows in results.items():
        better = sum(x["total"] > b["total"] + 1e-9 for x, b in zip(rows, base))
        print(f"  {name(*p):28s} median end {np.median([x['total'] for x in rows]):+6.0%}  median worst "
              f"{np.median([x['dd'] for x in rows]):4.0%}  higher in {better}/{len(rows)} starts")


if __name__ == "__main__":
    if "--check" in sys.argv:
        picks = []
        for arg in sys.argv[sys.argv.index("--check") + 1:]:
            band, crash, short = arg.split(",")
            picks.append((int(band), None if crash == "off" else int(crash), short == "short"))
        check(picks)
    else:
        grid_search()
