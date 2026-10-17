"""Research round 12: a profit lock for the ENA short (2026-10-17).

Today the short closes only when the trend turns up (daily close above the 50-day average),
on its 15% stop above the entry, or by hand. In a long decline its profit stays unrealized and
a sharp rebound can take much of it back before the trend rule fires. Tested here on top of the
live setup (1% grid, ATR range, 5% stop, 50-day exit, 3% crash exit, 0.25x short, 15% stop):

  trail X        close the short once ENA bounces X% above its lowest price since the short
                 opened (the profit is realized); no new short until the next waiting period
  trail X after Y   the same, but only once the short is Y% in profit
  ... + new low  after a trail close, short again if ENA makes a new low below the one the
                 trail closed from (keeps shorting a decline that continues)

  half at X      close half the short at an X% bounce, keep the other half to the normal rules

Hourly bars; the lock is checked against each hour's high before that hour's low counts
(conservative: live checks every 5 seconds). Funding included. Jun 2024 - Sep 2026, both
halves, and every monthly start.

Results (2026-10-17): every lock was worse. Live setup +108%/yr, worst drop 26%, short P/L +42%;
full locks at 5-20% bounces +79..+91%/yr (short P/L +4..+21%), with a new-low re-entry
+82..+90%/yr, half-locks +94..+100%/yr; worst drop only 23-28% either way. Over 22 start months
the best candidates ended higher in 6-8 starts (median +171..+177% vs +186%). ENA bounces 10-20%
inside its declines, so a lock closes the short on a normal bounce and misses the rest of the
fall; the short's profit comes from a few long declines (8 of 24 shorts won). The live short
keeps only ~27% of its peak profit on average, but locking it costs more than it saves.
-> no change: the short stays open until the trend turns up, its 15% stop, or by hand.

Run: .venv\\Scripts\\python research\\r12_short_profit_lock.py [--starts]
"""

from __future__ import annotations

import sys
from pathlib import Path

import ccxt
import numpy as np

sys.path.insert(0, str(Path(__file__).parent))

from r8_short_side import COST_PER_SIDE, WAITING  # noqa: E402

from mexcbot.backtest.data import CLOSE, HIGH, LOW, last_complete_months, load_funding, load_history  # noqa: E402
from mexcbot.backtest.metrics import compute_metrics, monthly_returns  # noqa: E402
from mexcbot.backtest.simulate import run_backtest  # noqa: E402
from mexcbot.backtest.walkforward import month_end_ms, month_start_ms  # noqa: E402
from mexcbot.config import load_config  # noqa: E402
from mexcbot.market import MarketInfo  # noqa: E402


def short_overlay(ts, grid_eq, states, price, highs, lows, funding, size, stop,
                  trail=None, activate=0.0, rearm=False, part=1.0):
    """The grid's equity curve with the short added while the grid waits.
    Returns (equity, list of closed shorts as (result %, peak profit %, reason))."""
    out = np.empty(len(grid_eq))
    e = out[0] = grid_eq[0]
    contracts = entry = low = start = 0.0
    blocked = False  # no new short until the next waiting period (after a stop or a trail close)
    relow = None  # after a trail close: the low a new short must beat (with rearm)
    peak = 0.0
    halved = False  # the partial lock fires once per short
    f_ts, f_rate = funding[:, 0], funding[:, 1]
    trades = []
    for k in range(1, len(grid_eq)):
        waiting = states[k - 1] == WAITING
        if not waiting:
            blocked, relow = False, None
        if blocked and rearm and relow is not None and price[k - 1] < relow:
            blocked, relow = False, None  # the decline continues: short again
        if waiting and not contracts and not blocked and size > 0 and e > 0:
            contracts, entry = size * e / price[k - 1], price[k - 1]
            e -= contracts * entry * COST_PER_SIDE
            low, start, peak, halved = entry, e, 0.0, False
        if contracts:
            exit_price, reason = None, None
            if not waiting:
                exit_price, reason = price[k - 1], "trend"
            else:
                levels = []
                if stop:
                    levels.append((entry * (1 + stop), "stop"))
                if trail and not halved and (entry - low) / entry >= activate:
                    levels.append((low * (1 + trail), "trail"))
                hit = [lv for lv in levels if highs[k] >= lv[0]]
                if hit:
                    exit_price, reason = min(hit)
                if reason == "trail" and part < 1:  # lock in part of the profit, keep the rest short
                    sold = contracts * part
                    e += sold * (price[k - 1] - exit_price) - sold * exit_price * COST_PER_SIDE
                    contracts -= sold
                    halved, exit_price, reason = True, None, None
            if exit_price is not None:
                e += contracts * (price[k - 1] - exit_price)
                e -= contracts * exit_price * COST_PER_SIDE
                trades.append((e / start - 1, peak, reason))
                if reason != "trend":
                    blocked = True
                    relow = low if reason == "trail" else None
                contracts = 0.0
                if reason != "trend":
                    out[k] = e
                    continue
        if contracts:
            e += contracts * (price[k - 1] - price[k])
            i, j = np.searchsorted(f_ts, [ts[k - 1], ts[k]], side="right")
            e += contracts * price[k] * f_rate[i:j].sum()
            low = min(low, lows[k])
            peak = max(peak, contracts * (entry - low) / start)
            if e <= 0:
                e, contracts = 0.0, 0.0
        else:
            e *= grid_eq[k] / grid_eq[k - 1]
        out[k] = e
    return out, trades


VARIANTS = [("live setup (no lock)", None, 0.0, False)] + [
    (f"trail {t:.0%}", t, 0.0, False) for t in (0.05, 0.08, 0.10, 0.12, 0.15, 0.20)] + [
    (f"trail {t:.0%} after {a:.0%}", t, a, False) for t, a in ((0.08, 0.05), (0.10, 0.10), (0.12, 0.10))] + [
    (f"trail {t:.0%} + new low", t, 0.0, True) for t in (0.08, 0.10, 0.12)] + [
    (f"half at {t:.0%} bounce", t, 0.0, False, 0.5) for t in (0.10, 0.15, 0.20)]


def setup():
    config = load_config("config.yaml")
    grid, short = config.grid_for("ENA/USDT"), config.short_for("ENA/USDT")
    market = MarketInfo.from_ccxt(ccxt.mexc().load_markets()["ENA/USDT"])
    months = last_complete_months(36)
    h = load_history("ENA/USDT", [m for m in months if Path(f"data/history/ENAUSDT/{m}.npy").exists()], Path("data"))
    funding = load_funding("ENA/USDT", months, Path("data"))
    return grid, short, market, h, funding


def grid_run(h, market, grid, a, b):
    r = run_backtest(h, market, grid, 1000.0, month_start_ms(a), month_end_ms(b))
    idx = np.searchsorted(h.minute[:, 0], r.sample_ts)
    seg = h.minute[idx[0]:idx[-1] + 60]
    highs = np.maximum.reduceat(seg[:, HIGH], idx - idx[0])[: len(idx)]
    lows = np.minimum.reduceat(seg[:, LOW], idx - idx[0])[: len(idx)]
    return r, h.minute[idx, CLOSE], highs, lows


def main() -> None:
    grid, short, market, h, funding = setup()
    stop = float(short.stop_pct) / 100
    for label, a, b in [("Jun 2024 - Sep 2026", "2024-06", "2026-09"), ("first half", "2024-06", "2025-06"),
                        ("second half", "2025-07", "2026-09")]:
        r, price, highs, lows = grid_run(h, market, grid, a, b)
        print(f"\n{label}   (grid waiting {np.mean(r.states == WAITING):.0%} of the time)")
        print(f"  {'':26s} {'total':>7s} {'per yr':>7s} {'worst':>6s} {'w.month':>7s} {'up mo':>6s}"
              f"  shorts  won  short P/L  kept of peak")
        for name, trail, act, rearm, *part in VARIANTS:
            eq, trades = short_overlay(r.sample_ts, r.equity, r.states, price, highs, lows, funding,
                                       float(short.size), stop, trail, act, rearm, *part)
            m = compute_metrics(r.sample_ts, eq)
            months = monthly_returns(r.sample_ts, eq)
            won = sum(t[0] > 0 for t in trades)
            short_pl = sum(t[0] for t in trades)  # sum of per-short results, % of the bot
            peaks = [t for t in trades if t[1] > 0.005]
            kept = np.mean([max(t[0], 0) / t[1] for t in peaks]) if peaks else float("nan")
            print(f"  {name:26s} {eq[-1] / 1000 - 1:+7.0%} {m['cagr']:+7.0%} {m['max_drawdown']:6.0%}"
                  f" {min(x for _, x in months):+7.0%} {sum(x > 0 for _, x in months) / len(months):6.0%}"
                  f"  {len(trades):6d} {won:4d} {short_pl:+9.1%}  {kept:10.0%}")


def starts() -> None:
    """Every monthly start to Sep 2026: final result for the baseline and the lock candidates."""
    grid, short, market, h, funding = setup()
    stop = float(short.stop_pct) / 100
    picks = [v for v in VARIANTS if v[0] in ("live setup (no lock)", "trail 15%", "trail 8% + new low",
                                             "half at 15% bounce", "half at 20% bounce")]
    months = [m for m in last_complete_months(36) if "2024-06" <= m <= "2026-03"]
    results = {p[0]: [] for p in picks}
    print(f"\n{'start':8s} " + " ".join(f"{p[0][:18]:>18s}" for p in picks))
    for a in months:
        r, price, highs, lows = grid_run(h, market, grid, a, "2026-09")
        row = []
        for name, trail, act, rearm, *part in picks:
            eq, _ = short_overlay(r.sample_ts, r.equity, r.states, price, highs, lows, funding,
                                  float(short.size), stop, trail, act, rearm, *part)
            results[name].append((eq[-1] / 1000 - 1, compute_metrics(r.sample_ts, eq)["max_drawdown"]))
            row.append(f"{eq[-1] / 1000 - 1:+7.0%} / {results[name][-1][1]:3.0%}")
        print(f"{a:8s} " + " ".join(f"{c:>18s}" for c in row))
    base = results["live setup (no lock)"]
    print("\nvs the live setup, over all starts:")
    for name, rows in results.items():
        better = sum(x[0] > b[0] + 1e-9 for x, b in zip(rows, base))
        print(f"  {name:26s} median end {np.median([x[0] for x in rows]):+6.0%}  median worst drop "
              f"{np.median([x[1] for x in rows]):4.0%}  ended higher in {better}/{len(rows)} starts")


if __name__ == "__main__":
    starts() if "--starts" in sys.argv else main()
