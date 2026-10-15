"""Research round 11: safety guards for an ENA-only bot (2026-10-15, after BTC/ETH were retired).

The live setup (1% grid, +/-3x ATR range capped at 25%, 5% stop below the range, 50-day trend
exit, 0.25x short with a 15% stop) is run over ENA's history, then candidate guards are applied:

  floor X     sell everything and stop for good once the bot is X% below the money put in
              (live: halt and ask the owner)
  trail X     the same, but X% below the bot's highest value so far (protects profits too)
  range 15    range capped at +/-15% instead of 25% (the stop-loss sits closer)
  reserve X   X% of the money stays in USDT inside the bot

Jun 2024 - Sep 2026 and both halves; `--starts` starts at every month instead; `--crash`
tests the crash exit (leave during the day at X% under the 50-day average, not at the close).

Results (2026-10-15):
  live setup        +103%/yr, worst drop 32%, worst month -10%; from any start month the worst
                    dip below the money put in was -25%, and no start ended below it (0/22)
  floor 10-20%      triggered near bottoms and locked in -10..-20% where the bot later made
                    +32..+342%: harmful
  trail 20-30%      cut returns by a third or more: harmful
  range 15          worse everywhere (more stop-losses)
  reserve 25-50%    lowers drop and return in proportion (the USDT kept outside does the same)
  crash exit 3%     +108%/yr, worst drop 26%, no stop-loss hit; better in both halves and for
                    every start month (worst dip -25% -> -20%); 5% similar, 8-10% no effect
  -> adopted: crash_exit_pct 3, plus Telegram loss alerts at -10% / -20% (no trading).
  Live grid at the switch: a crash straight to the stop-loss would cost -23%; with the crash
  exit it leaves at ~-5%.

Run: .venv\\Scripts\\python research\\r11_ena_guards.py [--starts | --crash]
"""

from __future__ import annotations

import sys
from datetime import datetime, timezone
from pathlib import Path

import ccxt
import numpy as np

sys.path.insert(0, str(Path(__file__).parent))

from r9_ena_safety import with_short  # noqa: E402

from mexcbot.backtest.data import CLOSE, last_complete_months, load_funding, load_history  # noqa: E402
from mexcbot.backtest.metrics import compute_metrics, monthly_returns  # noqa: E402
from mexcbot.backtest.simulate import run_backtest  # noqa: E402
from mexcbot.backtest.walkforward import month_end_ms, month_start_ms  # noqa: E402
from mexcbot.config import GridSettings, load_config  # noqa: E402
from mexcbot.market import MarketInfo  # noqa: E402

SELL_COST = 0.001  # taker fee + slippage when a guard sells everything


def guard(ts, eq, ref, limit):
    """Freeze the curve (all in USDT) the first time eq <= ref * (1 - limit). ref: array."""
    hit = np.nonzero(eq <= ref * (1 - limit))[0]
    if not len(hit):
        return eq, None
    k = hit[0]
    out = eq.copy()
    out[k:] = eq[k] * (1 - SELL_COST)
    return out, int(ts[k])


def describe(name, ts, eq, start, hit=None):
    m = compute_metrics(ts, eq)
    months = monthly_returns(ts, eq)
    worst_month = min(r for _, r in months)
    up = sum(r > 0 for _, r in months) / len(months)
    when = f"  stopped {datetime.fromtimestamp(hit / 1000, timezone.utc):%Y-%m-%d}" if hit else ""
    print(f"  {name:20s} total {eq[-1] / start - 1:+6.0%}  per yr {m['cagr']:+6.0%}  worst drop {m['max_drawdown']:4.0%}"
          f"  worst month {worst_month:+5.0%}  up months {up:4.0%}{when}")


def main() -> None:
    config = load_config("config.yaml")
    grid = config.grid_for("ENA/USDT")
    short = config.short_for("ENA/USDT")
    narrow = GridSettings.model_validate(grid.model_dump() | {"range": grid.range.model_dump() | {"max_pct": 15}})
    market = MarketInfo.from_ccxt(ccxt.mexc().load_markets()["ENA/USDT"])
    months = last_complete_months(36)
    h = load_history("ENA/USDT", [m for m in months if Path(f"data/history/ENAUSDT/{m}.npy").exists()], Path("data"))
    funding = load_funding("ENA/USDT", months, Path("data"))
    start = 1000.0
    for label, a, b in [("Jun 2024 - Sep 2026", "2024-06", "2026-09"), ("first half", "2024-06", "2025-06"),
                        ("second half", "2025-07", "2026-09")]:
        print(f"\n{label}")
        curves = {}
        for name, settings in (("live setup", grid), ("range 15", narrow)):
            r = run_backtest(h, market, settings, start, month_start_ms(a), month_end_ms(b))
            idx = np.searchsorted(h.minute[:, 0], r.sample_ts)
            price = h.minute[idx, CLOSE]
            highs = np.maximum.reduceat(h.minute[idx[0]:idx[-1] + 60, 2], idx - idx[0])[: len(idx)]
            eq, _ = with_short(r.sample_ts, r.equity, r.states, price, highs, funding,
                               float(short.size), float(short.stop_pct) / 100)
            curves[name] = (r.sample_ts, eq)
        ts, eq = curves["live setup"]
        describe("live setup", ts, eq, start)
        describe("range 15", *curves["range 15"], start)
        for x in (0.10, 0.15, 0.20):
            g, hit = guard(ts, eq, np.full(len(eq), start), x)
            describe(f"floor {x:.0%}", ts, g, start, hit)
        for x in (0.20, 0.25, 0.30):
            g, hit = guard(ts, eq, np.maximum.accumulate(eq), x)
            describe(f"trail {x:.0%}", ts, g, start, hit)
        for x in (0.25, 0.50):
            describe(f"reserve {x:.0%}", ts, eq * (1 - x) + start * x, start)


if __name__ == "__main__" and len(sys.argv) == 1:
    main()


def start_dates(crash=None) -> None:
    """Start the live setup at every month from Jun 2024 to Mar 2026 (to Sep 2026): the worst
    loss against the money put in, and what a floor guard would have done."""
    config = load_config("config.yaml")
    grid, short = config.grid_for("ENA/USDT"), config.short_for("ENA/USDT")
    grid = GridSettings.model_validate(grid.model_dump() | {"trend": grid.trend.model_dump() | {"crash_exit_pct": crash}})
    print(f"\ncrash exit: {crash or 'off'}")
    market = MarketInfo.from_ccxt(ccxt.mexc().load_markets()["ENA/USDT"])
    months = last_complete_months(36)
    h = load_history("ENA/USDT", [m for m in months if Path(f"data/history/ENAUSDT/{m}.npy").exists()], Path("data"))
    funding = load_funding("ENA/USDT", months, Path("data"))
    starts = [m for m in months if "2024-06" <= m <= "2026-03"]
    print(f"\n{'start':8s} {'end':>6s} {'worst vs in':>11s}  " + "  ".join(f"floor {x:.0%}" for x in (0.10, 0.15, 0.20)))
    rows = []
    for a in starts:
        r = run_backtest(h, market, grid, 1000.0, month_start_ms(a), month_end_ms("2026-09"))
        idx = np.searchsorted(h.minute[:, 0], r.sample_ts)
        price = h.minute[idx, CLOSE]
        highs = np.maximum.reduceat(h.minute[idx[0]:idx[-1] + 60, 2], idx - idx[0])[: len(idx)]
        eq, _ = with_short(r.sample_ts, r.equity, r.states, price, highs, funding,
                           float(short.size), float(short.stop_pct) / 100)
        cells = []
        for x in (0.10, 0.15, 0.20):
            g, hit = guard(r.sample_ts, eq, np.full(len(eq), 1000.0), x)
            cells.append(f"{g[-1] / 1000 - 1:+6.0%}" + (f" {datetime.fromtimestamp(hit / 1000, timezone.utc):%y-%m}" if hit else "      "))
        rows.append((eq.min() / 1000 - 1, eq[-1] / 1000 - 1))
        print(f"{a:8s} {eq[-1] / 1000 - 1:+6.0%} {eq.min() / 1000 - 1:+11.0%}  " + "  ".join(cells))
    worst = min(w for w, _ in rows)
    print(f"\nworst loss vs money put in, any start: {worst:+.0%}; starts that ended below the money put in: "
          f"{sum(e < 0 for _, e in rows)}/{len(rows)}")


if __name__ == "__main__" and "--starts" in sys.argv:
    for crash in (None, 3, 5):
        start_dates(crash)


def crash_exits() -> None:
    """The crash guard: exit during the day once the price is X% below the 50-day average,
    instead of waiting for the daily close."""
    config = load_config("config.yaml")
    grid, short = config.grid_for("ENA/USDT"), config.short_for("ENA/USDT")
    market = MarketInfo.from_ccxt(ccxt.mexc().load_markets()["ENA/USDT"])
    months = last_complete_months(36)
    h = load_history("ENA/USDT", [m for m in months if Path(f"data/history/ENAUSDT/{m}.npy").exists()], Path("data"))
    funding = load_funding("ENA/USDT", months, Path("data"))
    variants = [("live setup", None)] + [(f"crash exit {x}%", x) for x in (3, 5, 8, 10)]
    for label, a, b in [("Jun 2024 - Sep 2026", "2024-06", "2026-09"), ("first half", "2024-06", "2025-06"),
                        ("second half", "2025-07", "2026-09")]:
        print(f"\n{label}")
        for name, x in variants:
            settings = GridSettings.model_validate(grid.model_dump() | {"trend": grid.trend.model_dump() | {"crash_exit_pct": x}})
            r = run_backtest(h, market, settings, 1000.0, month_start_ms(a), month_end_ms(b))
            idx = np.searchsorted(h.minute[:, 0], r.sample_ts)
            price = h.minute[idx, CLOSE]
            highs = np.maximum.reduceat(h.minute[idx[0]:idx[-1] + 60, 2], idx - idx[0])[: len(idx)]
            eq, _ = with_short(r.sample_ts, r.equity, r.states, price, highs, funding,
                               float(short.size), float(short.stop_pct) / 100)
            describe(name, r.sample_ts, eq, 1000.0)
            print(f"  {'':20s} trend exits {r.trend_exits}, stop-losses {r.stop_losses}")


if __name__ == "__main__" and "--crash" in sys.argv:
    crash_exits()
