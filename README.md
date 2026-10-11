# MEXC Trading Bot

An automated trading bot for **MEXC spot** markets, written in Python.

> **Risk warning:** Crypto trading carries a high risk of loss. This bot can lose money.
> Always backtest and paper trade before using real funds, and never trade money you cannot afford to lose.

## Status

Live on MEXC since 2026-10-10 with 200 USDT: G1 grid + 50-day trend filter on BTC/USDT and
ETH/USDT (see `research/` for how this design was chosen and tested).

## Principles

- **Spot only.** No leverage, so no liquidation risk.
- **Paper trade first.** Every strategy is backtested and paper traded before it touches real funds.
- **Risk limits are enforced in code.** Max position size, daily loss limit, and a kill switch.
- **Safe API keys.** Trade-only permissions, withdrawals disabled, IP-whitelisted, and never committed to git.

## Setup

Requires Python 3.11+.

```powershell
python -m venv .venv
.\.venv\Scripts\pip install -e ".[dev]"

copy config.example.yaml config.yaml   # bot settings (git-ignored)
copy .env.example .env                 # API keys (git-ignored)

.\.venv\Scripts\python -m mexcbot check   # verify config, MEXC connectivity and API key
.\.venv\Scripts\python -m mexcbot run     # run the grid bot (paper mode by default)
.\.venv\Scripts\python -m mexcbot status  # saved state, recent events and fills
.\.venv\Scripts\python -m pytest          # run tests
```

## Running

**Paper mode** (`mode: paper`, the default) simulates orders against live MEXC prices.
**Live mode** (`mode: live`) places real orders and must be started with `--confirm-live`.

- **Resumes after crashes and reboots.** Every cycle saves each grid (levels, open orders,
  balances, counters) to `data/state-<mode>.db`. Paper and live never share state. To start
  paper trading from scratch, stop the bot and delete `data/state-paper.db`.
- **Reconciles with the exchange.** Fills and cancellations that happened while the bot was
  offline are picked up on the next cycle; an order cancelled by hand is re-placed.
- **Only touches its own orders and coins.** Bot orders carry a `mxbot…` client id; untracked
  bot orders (e.g. from a placement that timed out) are cancelled, and orders you place by hand
  are left alone. Sells never exceed the coins the bot itself bought.
- **Live pre-flight.** Live mode refuses to start new grids if free USDT is below their budget.

**Telegram** (optional): alerts for important events (grid started, stop-loss, trend exit,
uptrend resumed, orders cancelled outside the bot, restarts) plus a daily summary, and phone
commands from your chat only:

| Command | Effect |
|---|---|
| `/status` | equity, profit and each pair's state |
| `/pause` | cancel all orders, keep the coins |
| `/resume` | rebuild the grids after `/pause` or `/stop` |
| `/stop` | kill switch: cancel all orders, sell the bot's coins to USDT, no automatic restart |

Setup: create a bot with @BotFather, put its token in `.env` as `TELEGRAM_BOT_TOKEN`, send
it `/start`, run `mexcbot telegram-setup` to get your chat id, and add `TELEGRAM_CHAT_ID`.

**Short side** (`short.enabled: true`): while a coin's grid waits in USDT because the price
is below its 50-day average, the bot moves `short.size` (default half) of that coin's money to
MEXC futures and holds an isolated 1× short on the coin's USDT perpetual. When the trend turns
up, on `/pause` or `/stop`, the short is closed and the USDT returns to the grid before it
restarts. It needs Futures (view + order placing) and Spot Transfer permissions on the API key
and hedge position mode; `mexcbot futures-selftest` checks access with one unfillable order.
Backtest 2018–2026 (`research/r8_short_side.py`): +24.2%/yr → +31.1%/yr, positive months
48% → 59%, worst drop 38% → 36%; shorts lose in bull years with dips (e.g. 2019, 2024).

**Weekly review** (`mexcbot review --send`, scheduled every Monday by
`scripts\install-review-task.ps1`) sends a Telegram report:

- the week's result in USDT with deposits excluded, and whether it was a normal week by the
  strategy's 2018–2026 history (normal week −4.3% to +4.9%)
- live vs a **simulated twin**: a paper copy of each grid, started from the live grid's exact
  state, run on the same prices and given the same top-ups and commands. A gap means real
  fills differ from the backtest model
- round trips, stop-losses, trend exits and fees
- the daily **books check**: the bot's orders and coins compared with MEXC (also in the daily
  summary, alerting on any mismatch)
- a **settings check**: the 60-setting sweep re-run on the latest 12 months, ranking the live
  settings. A flag means "watch", not "change": act only if it persists for several weeks
- whether the criteria for the next capital step are met (days at the current size, clean
  books checks, live tracking the twin)

**Raising capital:** increase `capital_usdt` in `config.yaml` and restart the task. Running
grids are topped up and rebuilt around the current price; lowering capital is not automatic.

**Run 24/7 on Windows** (starts at boot, restarts after crashes, no login needed), from an
elevated PowerShell in the repo folder:

```powershell
.\scripts\install-windows-task.ps1      # add -ConfirmLive when config.yaml says mode: live
.\scripts\uninstall-windows-task.ps1    # stop and remove; saved state is kept
```

Going live, in order:
1. Create a MEXC API key with **spot trading only**, withdrawals **disabled**, IP-whitelisted
   to this server. Put it in `.env`.
2. `mexcbot check` confirms the key and shows balances; `mexcbot live-selftest` places one
   tiny order 20% below market (it cannot fill) and cancels it, to prove the order path.
3. Set `mode: live` and a small `capital_usdt` in `config.yaml`.
4. `mexcbot run --confirm-live`.

## Strategy: grid trading

The bot places a ladder of limit orders around the current price: buys below, sells above.
When a buy fills, it places a sell one level higher; when that sell fills, it places the buy again.
Each completed buy→sell earns one grid step (~1%). Only limit (maker) orders are used in normal
operation, and MEXC spot maker fees are 0%.

| Setting | Default | Meaning |
|---|---|---|
| `capital_usdt` / `reserve_pct` | 1000 / 0% | Budget the bot may use; an optional reserve stays as idle USDT |
| `pairs` | BTC/USDT 50, ETH/USDT 50 | Capital split by weight; or a fixed `budget_usdt`, `adopt_coins` to hand over coins you hold, and per-pair `grid` / `short` overrides |
| `grid.spacing_pct` | 1.0 | Distance between levels |
| `grid.range.*` | ±3×daily ATR, clamped to 5–25% | Auto range, sized to current volatility |
| `grid.stop_loss_pct` | 5 | Sell everything if price falls 5% below the range |
| `grid.trail_up` | true | Re-centre the grid when price breaks above the range |
| `grid.restart_after_stop_hours` | 24 | Restart 24h after a stop-loss (once the trend allows); null = stay stopped |
| `grid.trend.*` | on, 50-day, exit | Only run while price is above its N-day average; sell to USDT below it |

**Where it makes money:** sideways, choppy markets. **Where it loses:** strong downtrends,
where it accumulates coins on the way down until the stop-loss sells them at a loss.

## Backtesting

```powershell
.\.venv\Scripts\python -m mexcbot download-data --months 36   # 1m candles, cached in data/history
.\.venv\Scripts\python -m mexcbot backtest --months 36        # walk-forward sweep -> reports/*.html
.\.venv\Scripts\python -m mexcbot report reports\backtest-YYYY-MM-DD.json   # re-render a report
```

The backtester replays 1-minute candles through the **same GridBot code** that trades paper and live,
via a backtest `Broker`. History comes from Binance's public archive (MEXC keeps only ~30 days of 1m
data); the report shows how closely it matches MEXC prices (median difference under 0.01%).

Walk-forward: every parameter combination is tuned on 12 months, then tested on the following 6
unseen months, rolling forward. Each setting scores annual return ÷ worst drawdown, and the pick
maximises half its own score plus half its neighbours' average, so stable regions beat lucky peaks.

**Findings (2026-10-10, Oct 2024 – Sep 2026 out of sample, $1,000 incl. reserve):**

| | Total | Per year | Worst drawdown |
|---|---|---|---|
| Run 1: walk-forward tuned, no trend filter | +7.9% | +3.9% | 26.8% |
| Run 2: walk-forward tuned, with trend filter | +24.7% | +11.7% | 13.1% |
| Defaults without trend filter | +5.8% | +2.9% | 14.5% |
| Fixed 1% / ±3×ATR / 5% stop / 24h restart / 50-day exit ¹ | +47.8% | +21.6% | 9.9% |
| Buy & hold | +13.7% | +6.6% | 53.3% |

¹ Not fully blind: the 50-day exit rule was chosen using the whole 3 years. Across all 120
combinations of the other settings, it raised the median 3-year return and roughly halved the
median drawdown on both pairs, and every filtered run was profitable.

Run 1 showed the cost of restarting grids into downtrends. The trend filter (grid only while price
is above its 50-day average, cash otherwise) fixed most of it. Results barely change between 1% and
2% spacing, a sign of a robust setting rather than a tuned spike.

## Project layout

```
src/mexcbot/
  cli.py            command-line entry point (check, run)
  config.py         YAML settings + .env secrets
  runner.py         main loop driving one GridBot per pair
  grid/
    levels.py       geometric price levels, ATR-based auto range
    engine.py       pure grid state machine (slots, sizing, profit)
    bot.py          grid lifecycle: start, fills, stop-loss, trail up
  broker/
    base.py         Broker interface shared by paper / backtest / live
    paper.py        simulated exchange (conservative fills, MEXC fee model)
    live.py         real MEXC orders: client ids, fill polling, orphan sweep, exact fees
  store.py          SQLite state, trade journal, events, equity history
  notify/telegram.py  Telegram alerts, daily summary and phone commands
  reconcile.py      books check: bot records vs MEXC orders and balances
  review.py         weekly review: results, twin, history ranges, settings check, capital step
  backtest/
    data.py         history download (checksummed), daily resampling, MEXC parity check
    simulate.py     replays 1m candles through GridBot, skipping idle candles
    walkforward.py  parameter sweep with rolling train/test folds (multiprocess)
    metrics.py      CAGR, max drawdown, Calmar, Sharpe, monthly returns
    report.py       self-contained HTML report (report_template.html)
  exchange.py       async MEXC client (ccxt)
  market.py         tick/lot sizes, minimums, fees, Decimal rounding
  indicators.py     ATR
  models.py         Side, Fill, Candle
tests/
```
