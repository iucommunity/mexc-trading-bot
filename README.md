# MEXC Trading Bot

An automated trading bot for **MEXC**, written in Python: spot grids that only run in uptrends,
plus an optional small futures short in downtrends.

> **Risk warning:** Crypto trading carries a high risk of loss. This bot can lose money, and
> backtests overstate what live trading delivers. Never trade money you cannot afford to lose.

## Status

Live on MEXC since 2026-10-10, with the short side enabled. Since 2026-10-15 the bot trades
ENA/USDT only: BTC/USDT and ETH/USDT were retired and their money moved to ENA. Capital can
grow in weekly steps, each only after the weekly review's checks pass and with the owner's OK.
See `research/` for how the design was chosen and tested.

## How it trades

Each pair runs independently with its own budget:

1. **Grid (uptrend).** A ladder of limit orders 1% apart around the price: buys below, sells
   above. When a buy fills, a sell is placed one level higher, and vice versa; each completed
   buy→sell (a *round trip*) earns about 1% of one order. The range is sized from recent
   volatility (±3× daily ATR, 5–25%). MEXC spot maker fees are 0%.
2. **Trend filter.** The grid only runs while the daily close is above its 50-day average.
   Below it, the bot sells the pair's coins and waits in USDT.
3. **Short side (downtrend, optional).** While a grid waits, part of its USDT backs an isolated
   1× short on the coin's USDT perpetual. It is closed, and the USDT returned, before the grid
   restarts.
4. **Safety.** Grid stop-loss 5% below the range (24h pause, then restart only if the trend
   allows); re-centring when price breaks above the range; optional short stop-loss; `/stop`
   kill switch. Budgets are per pair: the bot never uses more than its configured capital and
   never touches coins or orders it does not own.

Where it earns: choppy uptrends (grid round trips) and clean downtrends (shorts). Where it
loses: sharp crashes before the 50-day filter reacts, and choppy markets around the average
(short false starts). In strong bull runs it earns less than simply holding.

### Profit and compounding

- **Realized P/L** is locked in as USDT: round trips, closed shorts, stop-loss and trend-exit
  results, fees. **Unrealized P/L** is still riding on prices: coins the grids hold (value minus
  cost) and open shorts. Realized = total − unrealized, so the two always add up. Deposits and
  handed-over coins are never counted as profit. Coins kept when a grid is re-centred or paused
  keep their real cost, so their result only becomes realized when they are actually sold.
- Profits stay in the grid that earned them and compound: whenever a grid rebuilds it sizes its
  orders on its whole value. Weekly capital steps add only new money from outside the bot.

## Setup

Requires Python 3.11+ (Windows paths shown).

```powershell
python -m venv .venv
.\.venv\Scripts\pip install -e ".[dev]"
copy config.example.yaml config.yaml   # settings (git-ignored)
copy .env.example .env                 # API keys and Telegram token (git-ignored)
.\.venv\Scripts\python -m pytest       # run the tests
```

| Command | What it does |
|---|---|
| `mexcbot check` | config, MEXC connectivity, API key and balances |
| `mexcbot live-selftest` | places one tiny spot order 20% below market (cannot fill) and cancels it |
| `mexcbot futures-selftest` | moves 15 USDT to futures, places and cancels one unfillable short, moves it back |
| `mexcbot retire PAIR... --confirm-live` | closes pairs for good before removing them from the config: closes the short, cancels the orders, sells the coins to USDT (stop the bot first) |
| `mexcbot telegram-setup` | finds your Telegram chat id and sends a test message |
| `mexcbot run [--confirm-live]` | runs the bot (paper by default; live needs the flag) |
| `mexcbot status` | saved state, recent events and fills, without contacting the exchange |
| `mexcbot review [--send]` | weekly review (prints it; `--send` delivers it to Telegram) |
| `mexcbot download-data` / `backtest` / `report` | historical data, walk-forward backtest, HTML report |

Run them as `.\.venv\Scripts\python -m mexcbot <command>`.

## Going live

1. Create a MEXC API key: **Spot** view account + view orders + trade; for the short side also
   **Futures** view account + order placing and **Spot Transfer**. **Never enable withdrawals.**
   Whitelist the server's IP. Put the key in `.env`.
2. `mexcbot check`, then `mexcbot live-selftest` (and `futures-selftest` for shorts).
3. For Telegram: create a bot with @BotFather, put `TELEGRAM_BOT_TOKEN` in `.env`, send it
   `/start`, run `mexcbot telegram-setup`, add `TELEGRAM_CHAT_ID`.
4. In `config.yaml` set `mode: live` and a small `capital_usdt`.
5. Run 24/7 as a Windows scheduled task (starts at boot, restarts after crashes), from an
   elevated PowerShell in the repo folder:

```powershell
.\scripts\install-windows-task.ps1 -ConfirmLive   # the bot
.\scripts\install-review-task.ps1                 # weekly review, Mondays 09:30
.\scripts\uninstall-windows-task.ps1              # stop and remove; saved state is kept
```

## Configuration

`config.example.yaml` documents every option. The main ones:

| Setting | Default | Meaning |
|---|---|---|
| `mode` | paper | `paper` simulates orders on live prices; `live` trades real money |
| `capital_usdt` / `reserve_pct` | 1000 / 0% | USDT the bot may use; an optional reserve stays idle |
| `pairs.<SYMBOL>.weight` | BTC 50, ETH 50 | Share of the capital; weighted pairs grow when `capital_usdt` is raised |
| `pairs.<SYMBOL>.budget_usdt` | none | Fixed USDT budget instead of a weight (does not grow with capital) |
| `pairs.<SYMBOL>.adopt_coins` | none | Coins you already hold, handed to the pair's grid once at its first start; the bot may sell them |
| `pairs.<SYMBOL>.grid` / `.short` | none | Per-pair overrides of the settings below |
| `grid.spacing_pct` | 1.0 | Distance between levels |
| `grid.range.*` | ±3× daily ATR, 5–25% | Auto range from recent volatility |
| `grid.stop_loss_pct` | 5 | Sell everything if price falls this far below the range |
| `grid.restart_after_stop_hours` | 24 | Restart after a stop-loss (only once the trend allows) |
| `grid.trend.*` | on, 50-day, exit | Grid only above the N-day average; sell to USDT below it |
| `grid.trend.crash_exit_pct` | off (live: 3) | Crash guard: sell at once when price is this % under the average, instead of at the daily close |
| `short.enabled` / `size` / `leverage` | off / 0.5 / 1 | Short while a grid waits; notional as a share of the coin's equity |
| `short.stop_pct` | none | Close a short at once if price rises this % above entry |
| `capital_plan.target_split` | none | Target split of the bot's value; the weekly review proposes steps toward it |
| `capital_plan.step_days` / `buffer_usdt` | 7 / 0 | Minimum days per capital step; USDT always kept outside the bot |
| `capital_plan.auto` / `max_share_pct` / `min_running_days` / `max_loss_pct` | off / none / 3 / 10 | Automatic steps: after a daily summary the bot takes the plan's step itself once every check passes (days at the level, books, twin, grid trading N days, not N% in loss, within its share of your money) |
| `telegram.daily_summary_utc_hour` | 7 | When the daily summary is sent |
| `telegram.loss_alert_pcts` | 10, 20 | Warn once when the bot's value is this % below the money put in (no trading) |

The live setup runs ENA alone (weight 100) with the coins it took over, a safer short
(`size: 0.25`, `stop_pct: 15`), and weekly capital steps that keep a 1,000 USDT buffer outside
the bot. To drop a pair: stop the bot, run `mexcbot retire PAIR --confirm-live`, remove the
pair from `config.yaml` (moving its USDT to another pair by raising `capital_usdt`), and start
the bot. A pair removed without retiring is reported at start-up.

**Changing capital:** raise `capital_usdt` and restart the task. A running grid keeps its range
and its coins (nothing is sold): every level grows by the same USDT, so resting buys are
re-placed bigger and levels holding coins buy back more after their next sale. Lowering capital
is not automatic.

**Automatic steps** (`capital_plan.auto: true`, live since 2026-10-19): after each daily summary
the bot checks the plan and adds the step itself, from your free USDT, when all of these hold:
7+ days since the last change, the books checks matched, live tracks its twin, the grid has
traded for 3+ days (never while waiting), the bot is less than 10% below the money put in, the
1,000 USDT buffer stays outside, and the bot stays within two-thirds of your trading money. The
step is a quarter of the bot's value (capped by those limits); the summary says what it did or
what it is waiting for. Added capital is kept in the state (`auto_capital`) on top of
`capital_usdt`.

## Running and monitoring

- **Resumes after crashes and reboots.** Every cycle saves each grid and short (levels, orders,
  balances, counters) to `data/state-<mode>.db`; paper and live never share state. Interrupted
  futures steps (transfer, open, close) are resolved against MEXC on start-up.
- **Reconciles with the exchange.** Fills and cancellations made while offline are picked up;
  orders cancelled by hand are re-placed; untracked bot orders (`mxbot…` client ids) are
  cancelled; your own orders and positions are left alone.
- **Pre-flight.** Live mode refuses to start if the account cannot fund the grids, and the
  short side requires hedge position mode.

**Telegram** (from your chat only; type `/` in the chat for the menu):

| Command | Effect |
|---|---|
| `/status` | equity, profit (realized / unrealized), profit for today / this week / this month, and each pair's value, P/L, price, trades and open short |
| `/summary` | the daily summary right now, with a fresh books check (does not replace the 07:00 one) |
| `/daily_profit` | profit of each of the last 7 days (07:00→07:00 UTC, like the daily summary), with the part locked in and a total; `/daily-profit` and `/daily` work too |
| `/autoinvest` | automatic weekly investment: on or off, what the bot has added, and the next step or what it waits for |
| `/autoinvest_on` / `/autoinvest_off` | switch automatic weekly investment on or off (kept across restarts; overrides `capital_plan.auto`) |
| `/pause` | cancel all orders and close shorts; keep the coins |
| `/resume` | rebuild the grids after `/pause` or `/stop` |
| `/stop` | kill switch: cancel everything, sell the bot's coins to USDT, close shorts; no automatic restart |

Alerts are sent for important events (grid starts, stop-losses, trend and crash exits, shorts
opened and closed with their result, orders cancelled outside the bot, restarts), and a loss
alert when the bot's value falls 10% and 20% below the money put in.

**Daily summary** (07:00 UTC): the `/status` layout plus the day's result (with how much was
locked in), round trips since yesterday, and a **books check** comparing the bot's orders, coins
and short positions with MEXC (alerting on any mismatch). If building the summary fails it is
logged and retried a minute later; it never stops trading.

**Weekly review** (Mondays): the week's result split into realized and unrealized, and whether
it was a normal week by the strategy's history (−4.3% to +4.9%); live vs a **simulated twin**
(a paper copy of each grid and short on the same prices, so a gap means real fills differ from
the model); activity and fees; books checks; a **settings check** re-running the parameter sweep
on the latest 12 months (a flag means "watch", not "change"); and the **capital plan**: split now
vs target, next step, money available after the buffer, and whether the step's criteria are met
(days at the current size, clean books checks, live tracking the twin).

## Research and backtesting

The backtester replays 1-minute candles through the **same bot code** that trades live, with a
simulated broker. History comes from Binance's public archive (MEXC keeps only ~30 days of 1m
data); it matches MEXC to a median 0.007% (BTC) and 0.03% (ENA). Funding rates for shorts come
from the same archive.

Key results ($500 split $250 per coin, Jan 2018 – Sep 2026, `research/r8_short_side.py`):

| | Per year | Worst drop | Months positive |
|---|---|---|---|
| Grids + trend filter (long only) | +24.2% | 38% | 48% |
| **+ half-size short in downtrends** | **+31.1%** | **36%** | **59%** |
| + full-size short | +33.7% | 46% | 54% |

Shorts earn in bear years (2018, 2025–26) and give back some in bull years with dips (2019,
2020, 2023, 2024). Treat these as optimistic: live results usually come in lower.

Research log (each script in `research/` is reproducible):

| Round | Finding |
|---|---|
| r1 daily strategies | Momentum rotation overfits (−32%/yr out of sample); 13-coin trend following +17%/yr, 28% drop |
| r2 grid variants | Plain 50-day filter beats hysteresis bands and "never sell at a loss" deep grids; 13-coin grids underperform BTC/ETH |
| r3 final exam (Oct 2020 – Sep 2023, pre-registered) | All candidates profitable but failed the 25% drawdown limit; grid + trend +23%/yr, 34% drop |
| r4 risk overlays | Re-tuning slow strategies on 12-month windows fails; gold (PAXG) diversifies well but has short history |
| r5 second exam (Jan 2018 – Sep 2020, pre-registered) | Trend core failed (38% drop); grid + trend most consistent across 2018–2026 |
| r6 coin choice | BTC + ETH 50/50 beats BTC alone on worst years; gold too calm for a 1% grid |
| r7 current strategy | Continuous 2018–2026 run of the live strategy |
| r8 short side | Half-size short raises return and steadiness (table above) |
| r9 ENA safety | For ENA, a 0.25× short with a +15% stop cut the worst single short from −14% to −4% |
| r10 coin screen | Ranking altcoins on one period did not predict the next (rank correlation −0.16) |
| r11 ENA guards | Hard loss floors and trailing stops sold near bottoms (harmful); a 3% intraday crash exit cut the worst drop 32% → 26% and a fast crash's cost from ~23% to ~5%, with no loss of return |
| r12 short profit lock | Locking in the short's profit on a 5–20% rebound (fully, in half, or with re-entry) cut returns from +108% to +79–100%/yr with no real drawdown gain: ENA's bounces inside declines shake it out |
| r13 ENA whipsaw | A margin around the 50-day average (1–5%) halves the switching but the gain is noise (+108% → +91–113%/yr) and drops get deeper; the short is essential (without it +65–77%/yr). No change |

Pre-registered exam plans and results: `research/FINAL_EXAM_*.md`, `research/EXAM2_*.md`.

```powershell
.\.venv\Scripts\python -m mexcbot download-data --months 36
.\.venv\Scripts\python -m mexcbot backtest --months 36    # walk-forward sweep -> reports/*.html
.\.venv\Scripts\python research\r8_short_side.py          # any research round
```

## Project layout

```
src/mexcbot/
  cli.py              command-line entry point
  config.py           YAML settings (pairs, grid, short, capital plan) + .env secrets
  runner.py           main loop: grids, shorts, simulated twins, Telegram, daily summary
  grid/
    levels.py         geometric price levels, ATR-based auto range
    engine.py         pure grid state machine (slots, sizing, profit)
    bot.py            grid lifecycle: start, fills, stop-loss, trail up, trend filter, controls
    short.py          short sleeve: open/close around the grid, crash-safe transitions
  broker/
    base.py           Broker interface shared by paper / backtest / live
    paper.py          simulated spot exchange (conservative fills, MEXC fee model)
    live.py           real MEXC spot orders: client ids, fill polling, orphan sweep, exact fees
    futures.py        MEXC futures shorts and spot/futures transfers (live and simulated)
  notify/
    telegram.py       Telegram client, alerts queue, commands from the owner's chat
    format.py         phone-width HTML layouts for status, summaries and alerts
  store.py            SQLite state, trade journal, events, equity history
  reconcile.py        books check: bot records vs MEXC orders and balances
  review.py           weekly review: results, twin, checks, settings, capital plan
  backtest/           data download, simulator, walk-forward, metrics, portfolio research, report
  exchange.py         async MEXC client (ccxt)
  market.py           tick/lot sizes, minimums, fees, Decimal rounding
  indicators.py       ATR, moving average
  models.py           Side, Fill, Candle
research/             reproducible research rounds and pre-registered exams
scripts/              Windows scheduled tasks (bot, weekly review)
tests/                unit and scenario tests (fake exchanges, no real money)
```
