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
.\.venv\Scripts\python -m pytest          # run tests
```

## Project layout

```
src/mexcbot/
  cli.py            command-line entry point
  config.py         YAML settings + .env secrets
  exchange.py       async MEXC client (ccxt)
  market.py         tick/lot sizes, minimums, fees, Decimal rounding
  logging_setup.py  console + rotating file logs
tests/
```
