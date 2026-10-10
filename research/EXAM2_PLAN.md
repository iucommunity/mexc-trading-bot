# Second exam plan (pre-registered 2026-10-10, before any run on this period)

Period: **Jan 2018 – Sep 2020** (Aug–Dec 2017 only warms up indicators). It starts at the
2017 bubble top and contains the 2018 bear market (BTC −84%, ETH −94%), the 2019 rally,
the March 2020 crash and the mid-2020 recovery. No strategy has been evaluated on it; the
only earlier use was a description of buy & hold drawdowns (recovery times).

## Candidate under test

**C1 – trend core with risk overlays** (chosen on Oct 2020 – Sep 2026, see round 4):
- Assets: 37.5% BTC, 37.5% ETH, 25% gold (PAXG).
- Each asset: enter when the daily close is above its 50-day average, exit when it closes
  below its 30-day average.
- Crash breaker: exit an asset when it closes 10% below its highest close of the last 20
  days; no re-entry for 10 days.
- Account brake: if the strategy falls 15% below its high-water mark, go to cash until the
  signals have gone fully to cash and back in.
- 0.1% cost per unit traded; decisions at the daily close.

PAXG did not exist before Sep 2019, so the 25% gold share is held as **cash** in this exam
(conservative: gold rose ~45% over the period).

References (not judged): C1 crypto-only (50/50 BTC/ETH, same overlays), G1 grid + trend
filter (1-minute simulation), and buy & hold 50/50.

## Pass criteria for C1

1. Positive total return over the period.
2. Worst drawdown at most 30%.
3. Return per unit of drawdown better than buy & hold.

## What happens next

- Pass: C1 becomes the strategy for paper trading and the live build.
- Fail: the result is recorded as-is; no further historical periods are left untouched, so
  any revised design is validated by paper trading only.
