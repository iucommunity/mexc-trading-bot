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

```bash
cp .env.example .env   # then fill in your MEXC API key and secret
```
