# Final exam result (run once, 2026-10-10)

Plan: [FINAL_EXAM_PLAN.md](FINAL_EXAM_PLAN.md), committed before the run (357e57a).
Hold-out: Oct 2020 – Sep 2023, BTC/USDT + ETH/USDT, $1,000 start.

| ID | Strategy | Total | Per year | Worst drawdown | Oct20–Sep21 | Oct21–Sep22 | Oct22–Sep23 | Return ÷ drawdown | Verdict |
|---|---|---|---|---|---|---|---|---|---|
| G1 | Grid + 50-day trend filter | +87.7% | +23.4% | 34.2% | +103.9% | −18.3% | +12.7% | 0.68 | FAIL (2, 3, 4) |
| B25 | 25% trend core + 75% G1 | +167.7% | +38.9% | 45.7% | +201.8% | −24.3% | +17.1% | 0.85 | FAIL (2, 3) |
| B50 | 50% trend core + 50% G1 | +247.7% | +51.5% | 51.0% | +299.8% | −27.3% | +19.7% | 1.01 | FAIL (2, 3) |
| T | Trend core (50-day SMA) | +407.8% | +71.9% | 55.7% | +495.7% | −30.4% | +22.5% | 1.29 | — |
| G0 | Grid, no trend filter | +85.0% | +22.8% | 51.0% | +128.2% | −28.1% | +12.7% | 0.45 | — |
| G2 | Deep grid, never sell at a loss | +54.6% | +15.6% | 42.7% | +80.8% | −26.0% | +15.6% | 0.37 | — |
| H | Buy & hold 50/50 | +276.8% | +55.7% | 76.3% | +526.3% | −54.8% | +33.1% | 0.73 | — |

Criteria: (1) positive total, (2) drawdown ≤ 25%, (3) crash year loss < 15%, (4) better
return ÷ drawdown than H.

Peak to trough: G1 Apr 2021 → Jan 2023 (−34%), B25 and T Nov 2021 → Jan 2023 (−46%, −56%),
H Nov 2021 → Nov 2022 (−76%). None was back at its peak by Sep 2023.

## Reading

- Every candidate was profitable over the three years and fell far less than holding the
  coins in the 2022 crash, but none met the drawdown limits set before the run.
- The development period (Oct 2023 – Sep 2026) understated risk: G1's worst drawdown there
  was ~10%, here 34%. Fast crashes (May 2021, May and Nov 2022) hit before a 50-day average
  turns down.
- The trend filter was again clearly better than no filter (G1 vs G0: same return, drawdown
  34% vs 51%). The "never sell at a loss" deep grid had the weakest return per unit of risk.
- Trend core (T) had the best return per unit of drawdown in both periods.

Per the plan, no design passed, so research continues. This hold-out is now used; a later
design needs fresh evidence (the untouched Aug 2017 – Sep 2020 period, then paper trading).
