# Final exam plan (pre-registered 2026-10-10, before any hold-out run)

All strategy research so far used only the development period **Oct 2023 – Sep 2026**
(plus earlier months purely to warm up indicators). The hold-out period
**Oct 2020 – Sep 2023** has not been used to evaluate any strategy. It covers the 2021 bull
run, the 2022 crash (Luna in May, FTX in November) and the 2023 recovery.

This file fixes, before the run, exactly what will be tested and how it is judged. The
exam runs once (`research/r3_final_exam.py`); nothing is tuned afterwards on its result.

## Candidates (all on BTC/USDT + ETH/USDT, 50/50, $1,000)

| ID | Strategy | Settings |
|---|---|---|
| G1 | Grid + trend filter (current default) | 1% spacing, ±3×ATR(14d) range, 5% stop-loss, restart 24h after a stop, 50-day SMA filter, exit to USDT below it; 20% USDT reserve |
| G0 | Grid without trend filter (original design) | as G1 but no trend filter |
| G2 | "Never sell at a loss" deep grid | 1% spacing, fixed range −50% / +10%, no stop-loss, no trend filter, trail up; 20% reserve |
| T  | Trend core | hold each coin while its daily close is above its 50-day SMA, else USDT; 0.1% cost per trade |
| B25 | Blend | 25% T + 75% G1 (separate sleeves, not rebalanced) |
| B50 | Blend | 50% T + 50% G1 |
| H  | Benchmark: buy & hold | 50% BTC + 50% ETH bought on day one |

## Pass criteria (for G1, B25 and B50)

1. Positive total return over the 36 months.
2. Worst drawdown at most 25%.
3. The crash year (Oct 2021 – Sep 2022) loses less than 15%.
4. Better return per unit of drawdown than buy & hold (H).

## What happens next

- If at least one of G1 / B25 / B50 passes: that design goes to paper trading and live
  development; the user chooses between passing candidates by risk preference.
- If none passes: back to research, with the exam result disclosed. The hold-out is then
  "used", and any later design must be validated by paper trading instead.
