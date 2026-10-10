"""The live strategy, backtested continuously from Jan 2018 to Sep 2026.

Same settings and capital split as the live bot ($500: $200 BTC grid, $200 ETH grid,
$100 reserve). G1 was chosen on Oct 2023 - Sep 2026 data, so Jan 2018 - Sep 2023 is
out-of-sample for its design; Oct 2023 onwards is in-sample.

Run: .venv\\Scripts\\python research\\r7_current_strategy.py
"""

from __future__ import annotations

import json
from concurrent.futures import ProcessPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

import ccxt
import numpy as np

from mexcbot.backtest.data import CLOSE, last_complete_months, load_history
from mexcbot.backtest.metrics import compute_metrics, monthly_returns
from mexcbot.backtest.simulate import run_backtest
from mexcbot.backtest.walkforward import month_end_ms, month_start_ms
from mexcbot.config import load_config
from mexcbot.market import MarketInfo

DATA = Path("data")
OUT = Path("reports/research")
SYMBOLS = ["BTC/USDT", "ETH/USDT"]
START, END = "2018-01", "2026-09"


def months_between(first: str, last: str) -> list[str]:
    all_m = last_complete_months(200)
    return all_m[all_m.index(first):all_m.index(last) + 1]


def run(symbol: str) -> dict:
    config = load_config("config.yaml")
    market = MarketInfo.from_ccxt(ccxt.mexc().load_markets()[symbol])
    history = load_history(symbol, months_between("2017-08", END), DATA)
    budget = float(config.budget_for(symbol))
    r = run_backtest(history, market, config.grid_for(symbol), budget, month_start_ms(START), month_end_ms(END))
    closes = history.minute[np.searchsorted(history.minute[:, 0], r.sample_ts), CLOSE]
    return {"ts": r.sample_ts.tolist(), "equity": r.equity.tolist(), "price": closes.tolist(), "budget": budget,
            "round_trips": r.round_trips, "grid_profit": r.grid_profit, "stop_losses": r.stop_losses,
            "rebuilds": r.rebuilds, "trend_exits": r.trend_exits, "error": r.error}


def fmt_date(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, timezone.utc).strftime("%b %Y")


def main() -> None:
    config = load_config("config.yaml")
    with ProcessPoolExecutor(2) as pool:
        res = dict(zip(SYMBOLS, pool.map(run, SYMBOLS)))
    n = min(len(r["equity"]) for r in res.values())
    ts = np.array(res["BTC/USDT"]["ts"][:n], dtype=np.int64)
    reserve = float(config.capital_usdt) - sum(r["budget"] for r in res.values())
    bot = sum(np.array(r["equity"][:n]) for r in res.values()) + reserve
    capital = float(config.capital_usdt)
    hold = sum(capital / len(SYMBOLS) * np.array(r["price"][:n]) / r["price"][0] for r in res.values())

    print(f"Live strategy, {fmt_date(ts[0])} - {fmt_date(ts[-1])}, start {capital:.0f} USDT\n")
    print(f"{'':16s}{'bot':>12s}{'buy & hold':>14s}")
    mb, mh = compute_metrics(ts, bot), compute_metrics(ts, hold)
    for label, key, f in [("end value", None, None), ("total return", "total_return", "{:+.0%}"),
                          ("per year", "cagr", "{:+.1%}"), ("worst drop", "max_drawdown", "{:.0%}"),
                          ("longest below peak", "underwater_days", "{:.0f} days")]:
        if key is None:
            print(f"{label:16s}{bot[-1]:>11,.0f}${hold[-1]:>13,.0f}$")
        else:
            print(f"{label:16s}{f.format(mb[key]):>12s}{f.format(mh[key]):>14s}")

    peak = np.maximum.accumulate(bot)
    t = int(np.argmax(1 - bot / peak))
    p = int(np.flatnonzero(bot[: t + 1] == peak[t])[0])
    print(f"\nworst drop: {fmt_date(ts[p])} {bot[p]:,.0f}$ -> {fmt_date(ts[t])} {bot[t]:,.0f}$")

    print("\nyear      bot        buy & hold")
    years = {}
    for y in range(int(START[:4]), int(END[:4]) + 1):
        i, j = np.searchsorted(ts, [month_start_ms(f"{y}-01"), month_end_ms(f"{y}-12")])
        if j - i < 24 * 20:
            continue
        a = max(i - 1, 0)
        rb, rh = bot[j - 1] / bot[a] - 1, hold[j - 1] / hold[a] - 1
        years[y] = (rb, rh)
        print(f"{y}{' (to Sep)' if y == int(END[:4]) else '         '} {rb:+7.1%}    {rh:+8.1%}")

    months = np.array([r for _, r in monthly_returns(ts, bot)][1:])
    print(f"\nmonths: {len(months)}, positive {np.mean(months > 0):.0%}, median {np.median(months):+.1%}, "
          f"average {months.mean():+.1%}, worst {months.min():+.1%}, best {months.max():+.1%}")
    for s, r in res.items():
        print(f"{s}: {r['round_trips']:,} round trips, grid profit {r['grid_profit']:+,.0f}$, "
              f"{r['trend_exits']} trend exits, {r['stop_losses']} stop-losses, {r['rebuilds']} rebuilds, error={r['error']}")

    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "r7_current_strategy.json").write_text(json.dumps({
        "ts": ts[::24].tolist(), "bot": bot[::24].tolist(), "hold": hold[::24].tolist(),
        "metrics_bot": mb, "metrics_hold": mh, "years": years,
        "monthly": monthly_returns(ts, bot), "per_coin": {s: {k: v for k, v in r.items() if k not in ("ts", "equity", "price")}
                                                         for s, r in res.items()},
    }, default=str))


if __name__ == "__main__":
    main()
