# Second exam result (run once, 2026-10-10)

Plan: [EXAM2_PLAN.md](EXAM2_PLAN.md), committed before the run (e92373e).
Period: Jan 2018 – Sep 2020, BTC/USDT + ETH/USDT (gold share held as cash).

| Strategy | Total | Per year | Worst drawdown | 2018 | 2019 | Jan–Sep 2020 | Return ÷ drawdown | Verdict |
|---|---|---|---|---|---|---|---|---|
| C1 trend core + overlays (25% cash) | +18.2% | +6.3% | 37.9% | −20.8% | +15.7% | +29.0% | 0.17 | FAIL (2) |
| C1 crypto-only (reference) | +70.8% | +21.5% | 47.8% | −27.5% | +20.7% | +95.2% | 0.45 | — |
| G1 grid + 50-day trend filter (reference) | +39.0% | +12.8% | 24.1% | +1.9% | +12.9% | +20.7% | 0.53 | — |
| Buy & hold 50/50 | −30.9% | −12.6% | 87.9% | −76.9% | +42.3% | +109.9% | −0.14 | — |

## Reading

- C1 was profitable and far better than buy & hold, but its 37.9% drawdown broke the 30%
  limit, so it fails as pre-registered.
- The account drawdown brake is path-dependent: the same signals with 75% vs 100% exposure
  ended at +18% vs +71% because the brake fired at different moments and then waited for
  a full signal reset. It is not robust enough to rely on.
- G1, the grid with the 50-day trend filter, is the most consistent design across all
  three periods tested:

| Period | G1 per year | G1 worst drawdown | Market regime |
|---|---|---|---|
| Jan 2018 – Sep 2020 | +12.8% | 24.1% | 2018 bear (−84%), 2020 crash |
| Oct 2020 – Sep 2023 | +23.4% | 34.2% | 2021 bull, 2022 crash |
| Oct 2023 – Sep 2026 | +24.0% | 10.7% | 2024 bull, 2025–26 bear |

No untouched history remains. Any further design change is validated by paper trading.
