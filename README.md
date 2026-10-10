# MEXC Trading Bot

An automated trading bot for **MEXC spot** markets, written in Python.

> **Risk warning:** Crypto trading carries a high risk of loss. This bot can lose money.
> Always backtest and paper trade before using real funds, and never trade money you cannot afford to lose.

## Status

🚧 In development.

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
.\.venv\Scripts\python -m pytest          # run tests
```

## Strategy: grid trading

The bot places a ladder of limit orders around the current price: buys below, sells above.
When a buy fills, it places a sell one level higher; when that sell fills, it places the buy again.
Each completed buy→sell earns one grid step (~1%). Only limit (maker) orders are used in normal
operation, and MEXC spot maker fees are 0%.

| Setting | Default | Meaning |
|---|---|---|
| `capital_usdt` / `reserve_pct` | 1000 / 20% | Budget the bot may use; the reserve stays as untouched USDT |
| `pairs` | BTC/USDT 50, ETH/USDT 50 | Capital split by weight |
| `grid.spacing_pct` | 1.0 | Distance between levels |
| `grid.range.*` | ±3×daily ATR, clamped to 5–25% | Auto range, sized to current volatility |
| `grid.stop_loss_pct` | 5 | Sell everything if price falls 5% below the range |
| `grid.trail_up` | true | Re-centre the grid when price breaks above the range |
| `grid.restart_after_stop_hours` | null | Stay stopped after a stop-loss until restarted |

**Where it makes money:** sideways, choppy markets. **Where it loses:** strong downtrends,
where it accumulates coins on the way down until the stop-loss sells them at a loss.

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
  exchange.py       async MEXC client (ccxt)
  market.py         tick/lot sizes, minimums, fees, Decimal rounding
  indicators.py     ATR
  models.py         Side, Fill, Candle
tests/
```
