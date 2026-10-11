"""Research round 10: which coins fit the strategy? A fair two-period screen.

Candidates: liquid MEXC USDT coins (>= $2M/day) with a perpetual, history since Oct 2023.
Strategy as we would run an altcoin: G1 grid + 0.25x short with a +15% short stop.
Coins are ranked on period A (Oct 2023 - Mar 2025) only, then checked on period B
(Apr 2025 - Sep 2026). If the A-ranking predicts B, the fit is a property of the coin;
if not, picking past winners is luck.

Run: .venv\\Scripts\\python research\\r10_coin_screen.py
"""

from __future__ import annotations

import json
import sys
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).parent))

DATA = Path("data")
OUT = Path("reports/research")
SCRATCH = Path(r"C:\Users\ADMINI~1\AppData\Local\Temp\claude\c--Users-Administrator-Documents-mexc"
               r"\9bf51f91-cd3d-4f0d-a60e-5702788bb81e\scratchpad\candidates.json")
REFERENCE = ["BTC", "ETH", "ENA"]
WINDOWS = {"A": ("2023-10", "2025-03"), "B": ("2025-04", "2026-09")}
SHORT_SIZE, SHORT_STOP = 0.25, 0.15


def evaluate(coin: str) -> dict:
    import ccxt

    from r9_ena_safety import with_short
    from mexcbot.backtest.data import CLOSE, HIGH, last_complete_months, load_funding, load_history
    from mexcbot.backtest.metrics import compute_metrics
    from mexcbot.backtest.simulate import run_backtest
    from mexcbot.backtest.walkforward import month_end_ms, month_start_ms
    from mexcbot.config import load_config
    from mexcbot.market import MarketInfo

    symbol = f"{coin}/USDT"
    config = load_config("config.yaml")
    market = MarketInfo.from_ccxt(ccxt.mexc().load_markets()[symbol])
    months = last_complete_months(40)
    h = load_history(symbol, [m for m in months if (DATA / "history" / f"{coin}USDT" / f"{m}.npy").exists()], DATA)
    funding = load_funding(symbol, months, DATA)
    out = {"coin": coin}
    for name, (a, b) in WINDOWS.items():
        start = max(month_start_ms(a), int(h.minute[0, 0]))
        try:
            r = run_backtest(h, market, config.grid, 1000.0, start, month_end_ms(b))
        except ValueError:
            continue  # not enough history in this window
        idx = np.searchsorted(h.minute[:, 0], r.sample_ts)
        price = h.minute[idx, CLOSE]
        highs = np.maximum.reduceat(h.minute[idx[0]:idx[-1] + 60, HIGH], idx - idx[0])[: len(idx)]
        combo, _ = with_short(r.sample_ts, r.equity, r.states, price, highs, funding, SHORT_SIZE, SHORT_STOP)
        m = compute_metrics(r.sample_ts, combo)
        mh = compute_metrics(r.sample_ts, price / price[0])
        out[name] = {"total": combo[-1] / 1000 - 1, "cagr": m["cagr"], "dd": m["max_drawdown"],
                     "score": m["cagr"] / max(m["max_drawdown"], 0.05), "hold": float(price[-1] / price[0] - 1),
                     "hold_dd": mh["max_drawdown"], "trips": r.round_trips, "error": r.error,
                     "vol": float(np.std(np.diff(np.log(price[::24]))) * np.sqrt(365))}
    return out


def main() -> None:
    import ccxt

    from mexcbot.backtest.data import (
        compare_with_mexc, download_funding, download_history, fetch_mexc_minutes, last_complete_months, load_history,
    )

    coins = json.loads(SCRATCH.read_text())
    months = last_complete_months(40)
    symbols = [f"{c}/USDT" for c in coins + REFERENCE]
    download_history(symbols, months, DATA, workers=12, allow_missing=True)
    for s in symbols:
        download_funding(s, months, DATA)

    # Same ticker can mean a different token on another exchange: require price agreement.
    kept = []
    for c in coins:
        try:
            p = compare_with_mexc(load_history(f"{c}/USDT", months[-1:], DATA), fetch_mexc_minutes(f"{c}/USDT", 20))
        except Exception as e:
            print(f"  {c}: parity check failed ({e}) - skipped")
            continue
        if p.get("matched_minutes", 0) < 1000 or p["median_diff_pct"] > 0.5:
            print(f"  {c}: MEXC and Binance prices disagree ({p}) - different token? skipped")
            continue
        kept.append(c)

    with ProcessPoolExecutor(5) as pool:
        results = list(pool.map(evaluate, kept + REFERENCE))
    cand = [r for r in results if r["coin"] in kept and "A" in r and "B" in r]
    cand.sort(key=lambda r: -r["A"]["score"])

    def row(r):
        cells = []
        for w in ("A", "B"):
            x = r.get(w)
            cells.append("n/a" if not x else f"{x['total']:+5.0%} dd {x['dd']:3.0%} (hold {x['hold']:+4.0%})")
        vol = (r.get("B") or r.get("A"))["vol"]
        return f"{r['coin']:6s} vol {vol:4.0%}  A: {cells[0]:32s} B: {cells[1]}"

    print("\nRanked by period A (grid + 0.25x short, +15% stop):")
    for r in cand:
        print("  " + row(r))
    print("Reference:")
    for r in results:
        if r["coin"] in REFERENCE:
            print("  " + row(r))
    a = np.array([r["A"]["score"] for r in cand])
    b = np.array([r["B"]["score"] for r in cand])
    rank = lambda x: np.argsort(np.argsort(-x))
    rho = np.corrcoef(rank(a), rank(b))[0, 1]
    top = cand[: max(3, len(cand) // 3)]
    print(f"\nrank correlation A -> B: {rho:+.2f} (1 = winners keep winning, 0 = no relation)")
    print(f"top third by A: average B return {np.mean([r['B']['total'] for r in top]):+.0%}; "
          f"rest: {np.mean([r['B']['total'] for r in cand[len(top):]]):+.0%}")
    print(f"positive in BOTH periods: {', '.join(r['coin'] for r in cand if r['A']['total'] > 0 and r['B']['total'] > 0)}")
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "r10_coin_screen.json").write_text(json.dumps(results, default=str))


if __name__ == "__main__":
    main()
