"""Research round 8: add a short side for downtrends.

Rule (mirrors the live long rule, no new tuning): whenever a coin's grid is waiting in USDT
because the price is below its 50-day average, use that USDT as margin for a 1x short on
the coin's USDT perpetual; close the short when the grid restarts.

Costs: MEXC futures taker fee 0.02% + 0.05% slippage per side. Funding every 8h from
Binance's archive (Jan 2020 on); before that, the median funding seen during downtrends in
2020-2026 is assumed. Prices: 1-minute spot data (perpetuals track spot closely).

Run: .venv\\Scripts\\python research\\r8_short_side.py
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).parent))

from r7_current_strategy import END, START, months_between  # noqa: E402

from mexcbot.backtest.data import CLOSE, load_funding, load_history  # noqa: E402
from mexcbot.backtest.metrics import compute_metrics, monthly_returns  # noqa: E402
from mexcbot.backtest.simulate import STATE_CODES, run_backtest  # noqa: E402
from mexcbot.backtest.walkforward import month_end_ms, month_start_ms  # noqa: E402
from mexcbot.config import load_config  # noqa: E402
from mexcbot.grid.bot import GridState  # noqa: E402
from mexcbot.market import MarketInfo  # noqa: E402

DATA = Path("data")
OUT = Path("reports/research")
SYMBOLS = ["BTC/USDT", "ETH/USDT"]
COST_PER_SIDE = 0.0007
WAITING = STATE_CODES[GridState.WAITING]
HOUR_MS = 3_600_000


def add_short_side(ts, grid_eq, states, price, funding, pre2020_rate, size=1.0):
    """Combined equity: grid while not waiting, a `size`x short while waiting."""
    out = np.empty(len(grid_eq))
    e = out[0] = grid_eq[0]
    contracts, trades, funding_paid, fees = 0.0, 0, 0.0, 0.0
    f_ts, f_rate = funding[:, 0], funding[:, 1]
    first_funding = f_ts[0] if len(f_ts) else np.inf
    for k in range(1, len(grid_eq)):
        waiting = states[k - 1] == WAITING
        if waiting and contracts == 0 and e > 0:
            contracts = size * e / price[k - 1]
            cost = contracts * price[k - 1] * COST_PER_SIDE
            e -= cost
            fees += cost
            trades += 1
        elif not waiting and contracts:
            cost = contracts * price[k - 1] * COST_PER_SIDE
            e -= cost
            fees += cost
            contracts = 0.0
        if contracts:
            e += contracts * (price[k - 1] - price[k])
            if ts[k] < first_funding:
                rate = pre2020_rate / 8  # per hour, from an 8-hour rate
            else:
                i, j = np.searchsorted(f_ts, [ts[k - 1], ts[k]], side="right")
                rate = f_rate[i:j].sum()
            received = contracts * price[k] * rate  # positive rate: longs pay shorts
            e += received
            funding_paid -= received
            if e <= 0:
                e, contracts = 0.0, 0.0  # liquidated
        else:
            e *= grid_eq[k] / grid_eq[k - 1]
        out[k] = e
    return out, {"short_trades": trades, "funding_paid": funding_paid, "fees": fees}


def yearly(ts, eq):
    res = {}
    for y in range(int(START[:4]), int(END[:4]) + 1):
        i, j = np.searchsorted(ts, [month_start_ms(f"{y}-01"), month_end_ms(f"{y}-12")])
        if j - i > 24 * 20:
            res[y] = eq[j - 1] / eq[max(i - 1, 0)] - 1
    return res


def main() -> None:
    import ccxt

    config = load_config("config.yaml")
    markets = ccxt.mexc().load_markets()
    hist_months = months_between("2017-08", END)
    curves, info = {}, {}
    for symbol in SYMBOLS:
        h = load_history(symbol, hist_months, DATA)
        r = run_backtest(h, MarketInfo.from_ccxt(markets[symbol]), config.grid_for(symbol), 250.0,
                         month_start_ms(START), month_end_ms(END))
        price = h.minute[np.searchsorted(h.minute[:, 0], r.sample_ts), CLOSE]
        funding = load_funding(symbol, hist_months, DATA)
        # Median funding while the grid waits (downtrends), 2020 onwards, as the pre-2020 assumption
        f_at = np.searchsorted(r.sample_ts, funding[:, 0]) - 1
        waiting_rates = funding[(f_at >= 0) & (r.states[np.clip(f_at, 0, None)] == WAITING), 1]
        pre2020 = float(np.median(waiting_rates))
        combos = {}
        for size in (0.5, 1.0):
            eq, stats = add_short_side(r.sample_ts, r.equity, r.states, price, funding, pre2020, size)
            combos[size] = (eq, stats)
        curves[symbol] = {"ts": r.sample_ts, "long": r.equity, **{f"short {s}x": c[0] for s, c in combos.items()}}
        info[symbol] = {"waiting_share": float(np.mean(r.states == WAITING)), "pre2020_rate_8h": pre2020,
                        "funding_in_downtrends_per_year": float(np.mean(waiting_rates) * 3 * 365),
                        **{f"{s}x": c[1] for s, c in combos.items()}}

    n = min(len(c["ts"]) for c in curves.values())
    ts = curves["BTC/USDT"]["ts"][:n]
    variants = ["long", "short 0.5x", "short 1.0x"]
    total = {v: sum(c[v][:n] for c in curves.values()) for v in variants}
    names = {"long": "live strategy (long only)", "short 0.5x": "+ 0.5x short in downtrends",
             "short 1.0x": "+ 1x short in downtrends"}

    print(f"$500 ($250 per coin), {START} .. {END}\n")
    print(f"{'':30s}{'end value':>11s}{'per yr':>9s}{'worst drop':>12s}{'underwater':>12s}{'pos. months':>13s}")
    for v in variants:
        m = compute_metrics(ts, total[v])
        mr = np.array([x for _, x in monthly_returns(ts, total[v])][1:])
        print(f"{names[v]:30s}{total[v][-1]:>10,.0f}${m['cagr']:>+9.1%}{m['max_drawdown']:>12.0%}"
              f"{m['underwater_days']:>10.0f} d{np.mean(mr > 0):>12.0%}")
    print("\nyear      " + "".join(f"{names[v][:24]:>27s}" for v in variants))
    ys = {v: yearly(ts, total[v]) for v in variants}
    for y in ys["long"]:
        print(f"{y}      " + "".join(f"{ys[v][y]:>+27.1%}" for v in variants))
    print()
    for s, i in info.items():
        x = i["1.0x"]
        print(f"{s}: grid waiting {i['waiting_share']:.0%} of the time; funding during downtrends "
              f"{i['funding_in_downtrends_per_year']:+.1%}/yr for shorts; 1x short: {x['short_trades']} trades, "
              f"funding paid {x['funding_paid']:+,.0f}$, fees {x['fees']:,.0f}$")

    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "r8_short_side.json").write_text(json.dumps({
        "ts": ts[::24].tolist(), **{v: total[v][::24].tolist() for v in variants},
        "years": {v: ys[v] for v in variants}, "info": info}, default=str))


if __name__ == "__main__":
    main()
