"""Weekly review: what the bot did, how live compares with its simulated twin and with the
strategy's own history, whether its books matched MEXC, whether the current settings
still sit in the robust region on the latest data, and whether the next capital step's
criteria are met. Nothing here changes the bot; changes stay a decision for the user.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path

from mexcbot.config import BotConfig
from mexcbot.store import StateStore

DAY_MS = 86_400_000
# 5th-95th percentile results of this exact strategy (G1, BTC+ETH grids, no reserve),
# from the 2018-2026 backtests in research/ (454 weeks, 113 four-week periods).
WEEK_RANGE = (Decimal("-0.0434"), Decimal("0.0488"))
FOUR_WEEK_RANGE = (Decimal("-0.0649"), Decimal("0.1530"))
# Capital ladder agreed with the user, and the days each step must have run first.
CAPITAL_LADDER = [(Decimal(500), 7), (Decimal(1000), 14), (Decimal(2000), 14)]
MAX_TRACKING_GAP = Decimal("0.015")  # live vs twin, as a share of capital


@dataclass
class Change:
    start_ms: int
    end_ms: int
    live_pnl: Decimal
    twin_pnl: Decimal | None
    capital: Decimal
    deposits: Decimal

    @property
    def live_pct(self) -> Decimal:
        return self.live_pnl / self.capital if self.capital else Decimal(0)

    @property
    def twin_pct(self) -> Decimal | None:
        return self.twin_pnl / self.capital if self.twin_pnl is not None and self.capital else None


def capital_at(entries: list, ts_ms: int) -> Decimal:
    """Capital in force at a moment (the first entry applies before it was recorded)."""
    value = Decimal(entries[0][1]) if entries else Decimal(0)
    for ts, amount in entries:
        if ts <= ts_ms:
            value = Decimal(amount)
    return value


def change_between(store: StateStore, start_ms: int, end_ms: int) -> Change | None:
    rows = store.equity_between(start_ms, end_ms)
    if len(rows) < 2:
        return None
    (t0, total0, d0), (t1, total1, d1) = rows[0], rows[-1]
    entries = (store.load_value("capital_history") or {}).get("entries", [])
    deposits = capital_at(entries, t1) - capital_at(entries, t0)
    live = Decimal(total1) - Decimal(total0) - deposits
    twin = None
    if "twin_total" in d0 and "twin_total" in d1:
        twin = Decimal(d1["twin_total"]) - Decimal(d0["twin_total"]) - deposits
    return Change(t0, t1, live, twin, capital_at(entries, t1), deposits)


def round_trips(state: dict | None) -> int:
    if not state:
        return 0
    return state["retired_round_trips"] + ((state.get("engine") or {}).get("round_trips") or 0)


def describe_range(pct: Decimal, band: tuple[Decimal, Decimal]) -> str:
    if pct < band[0]:
        return "worse than 95% of historical periods - worth a look"
    if pct > band[1]:
        return "better than 95% of historical periods"
    return "within the normal range"


def coin_values(config: BotConfig, store: StateStore) -> dict[str, Decimal]:
    """Current value of each coin's grid plus its short, from the saved live state."""
    values = {}
    for symbol in config.symbols:
        bot = store.load_bot(symbol)
        if not bot:
            continue
        price = Decimal(bot["last_price"] or 0)
        value = Decimal(bot["quote"]) + Decimal(bot["base"]) * price
        short = store.load_bot("short:" + symbol)
        if short and short["state"] != "flat":
            mark = Decimal(short["last_mark"] or short["entry"])
            value += (Decimal(short["margin_in"]) - Decimal(short["open_fee"])
                      + short["contracts"] * Decimal(short["contract_size"]) * (Decimal(short["entry"]) - mark))
        values[symbol] = value
    return values


def plan_step(config: BotConfig, store: StateStore, growth: Decimal, available: Decimal | None = None) -> str | None:
    """Where the target split stands and how much the next step adds (None without a plan)."""
    target = config.capital_plan.target_split
    values = coin_values(config, store)
    if not target or set(values) != set(config.symbols):
        return None
    total_target = sum(target.values())
    total_value = sum(values.values())
    now = " / ".join(f"{s.split('/')[0]} {values[s] / total_value:.0%}" for s in config.symbols)
    goal = " / ".join(f"{s.split('/')[0]} {target.get(s, 0) / total_target:.0%}" for s in config.symbols)
    fixed = [s for s, p in config.pairs.items() if p.budget_usdt is not None]
    weighted = [s for s in config.symbols if s not in fixed]
    money = ""
    if available is not None:
        money = f" Available for the plan: {max(available, Decimal(0)):.0f} USDT (keeping {config.capital_plan.buffer_usdt:.0f} outside the bot)."
        if available < 50:
            return f"Split now {now} (target {goal}).{money} Fully deployed - no further steps until more USDT is added."
    # Phase 1: value the weighted pairs need so every fixed pair is at (or below) its target share
    needed_total = max((values[s] / (target.get(s, 0) / total_target) for s in fixed if target.get(s)), default=Decimal(0))
    gap = needed_total - total_value
    if fixed and gap > total_value * Decimal("0.02"):
        step = min(growth, gap)  # at most doubling the growing pairs per step
        if available is not None:
            step = min(step, available)
        step = (step / 50).quantize(Decimal(1)) * 50 or Decimal(50)
        return (f"Split now {now} (target {goal}). Phase 1: grow {'/'.join(s.split('/')[0] for s in weighted)} "
                f"by about {gap:.0f} USDT in total to reach the target; next step +{step:.0f} USDT "
                f"(capital_usdt {config.capital_usdt:.0f} -> {config.capital_usdt + step:.0f}).{money}")
    step = total_value * Decimal("0.25")
    if available is not None:
        step = min(step, available)
    step = (step / 50).quantize(Decimal(1)) * 50
    return (f"Split now {now} (target {goal}). Phase 2: target reached - next step grows all pairs together "
            f"by about {step:.0f} USDT in the target split (switch fixed budgets to weights; tell Claude).{money}")


def capital_step(store: StateStore, now_ms: int, change: Change | None, config: BotConfig | None = None,
                 available: Decimal | None = None) -> str:
    """Next capital step for the weighted pairs (BTC/ETH), with its safety criteria."""
    entries = ((store.load_value("growth_capital_history") or store.load_value("capital_history") or {})
               .get("entries", []))
    if not entries:
        return "Capital: no history yet."
    current, since = Decimal(entries[-1][1]), entries[-1][0]
    next_steps = [c for c, _ in CAPITAL_LADDER if c > current] + [None]
    target = next_steps[0]
    wait_days = next((d for c, d in CAPITAL_LADDER if c >= current), 14)
    plan = plan_step(config, store, current, available) if config else None
    if plan:
        wait_days = config.capital_plan.step_days
    days = (now_ms - since) / DAY_MS
    checks = [e for e in (store.load_value("books_checks") or {}).get("entries", []) if e[0] >= since]
    reasons = []
    if days < wait_days:
        reasons.append(f"{days:.0f} of {wait_days} days at {current:.0f} USDT")
    if len(checks) < 3:
        reasons.append(f"{len(checks)} of 3 daily books checks done")
    if any(problems for _, problems in checks):
        reasons.append("a books check found a mismatch")
    if change and change.twin_pct is not None and abs(change.live_pct - change.twin_pct) > MAX_TRACKING_GAP:
        reasons.append(f"live and twin differ by {abs(change.live_pct - change.twin_pct):.1%}")
    step = f"{target:.0f} USDT" if target else "your full USDT balance (final step)"
    head = f"BTC/ETH capital: {current:.0f} USDT."
    if plan:
        head += f"\n{plan}"
        step = "the step above"
    if reasons:
        return f"{head}\nNext step ({step}) when: " + "; ".join(reasons) + "."
    return f"{head}\nCriteria for the next step ({step}) are MET. Tell Claude if you want to take it."


def build_review(config: BotConfig, store: StateStore, now_ms: int, days: int = 7,
                 settings_lines: list[str] | None = None, available: Decimal | None = None) -> str:
    start_ms = now_ms - days * DAY_MS
    lines = [f"Weekly review ({config.mode.value}), last {days} days"]

    week = change_between(store, start_ms, now_ms)
    total = change_between(store, 0, now_ms)
    if week:
        lines.append(f"Result: {week.live_pnl:+.2f} USDT ({week.live_pct:+.2%}) on {week.capital:.0f} capital"
                     + (f", deposits {week.deposits:+.0f} excluded" if week.deposits else ""))
        lines.append(f"  vs history: {describe_range(week.live_pct, WEEK_RANGE)} "
                     f"(normal week {WEEK_RANGE[0]:+.1%} to {WEEK_RANGE[1]:+.1%})")
        if week.twin_pnl is not None:
            gap = week.live_pct - week.twin_pct
            verdict = "tracking" if abs(gap) <= MAX_TRACKING_GAP else "DIVERGING - real fills differ from the model"
            lines.append(f"  simulated twin: {week.twin_pnl:+.2f} USDT ({week.twin_pct:+.2%}), live {gap:+.2%} vs twin: {verdict}")
    else:
        lines.append("Result: not enough equity history yet (recorded hourly).")
    if total and week and total.start_ms < week.start_ms:
        lines.append(f"Since start: {total.live_pnl:+.2f} USDT ({total.live_pct:+.2%})")

    last = store.load_value("last_review") or {}
    lines.append("Activity:")
    for symbol in config.symbols:
        live_state, twin_state = store.load_bot(symbol), store.load_bot("twin:" + symbol)
        trips = round_trips(live_state) - last.get("trips", {}).get(symbol, 0)
        twin_trips = round_trips(twin_state) - last.get("trips", {}).get("twin:" + symbol, 0)
        state = live_state["state"] if live_state else "not started"
        lines.append(f"  {symbol}: {state}, {trips} round trips" + (f" (twin {twin_trips})" if twin_state else ""))
    events = store.events_between(start_ms, now_ms)
    for kind, label in (("stop_loss", "stop-losses"), ("trend_exit", "trend exits"), ("grid_started", "grid starts"),
                        ("order_lost", "orders cancelled outside the bot"), ("short_opened", "shorts opened"),
                        ("short_closed", "shorts closed")):
        n = sum(1 for e in events if e[2] == kind)
        if n:
            lines.append(f"  {n} {label}")
    for _, symbol, kind, message in events:
        if kind in ("short_closed", "short_gone"):
            lines.append(f"  {symbol} {message}")
    fees = Decimal(0)
    for _, symbol, side, price, amount, fee, currency in store.fills_between(start_ms, now_ms):
        if currency == "USDT":
            fees += Decimal(fee)
        elif currency == symbol.split("/")[0]:
            fees += Decimal(fee) * Decimal(price)
    lines.append(f"  fees paid: {fees:.2f} USDT")

    checks = [e for e in (store.load_value("books_checks") or {}).get("entries", []) if e[0] >= start_ms]
    if checks:
        bad = [p for _, p in checks if p]
        lines.append(f"Books vs MEXC: {len(checks) - len(bad)} of {len(checks)} daily checks matched"
                     + ("" if not bad else " - latest problem: " + "; ".join(bad[-1])))
    elif config.mode.value == "live":
        lines.append("Books vs MEXC: no daily check yet (runs with the daily summary)")

    if settings_lines:
        lines.append("Settings check (last 12 months):")
        lines += [f"  {line}" for line in settings_lines]
    lines.append(capital_step(store, now_ms, week, config, available))
    return "\n".join(lines)


def remember_review(config: BotConfig, store: StateStore, now_ms: int) -> None:
    trips = {}
    for symbol in config.symbols:
        trips[symbol] = round_trips(store.load_bot(symbol))
        trips["twin:" + symbol] = round_trips(store.load_bot("twin:" + symbol))
    store.save({}, {"last_review": {"ts": now_ms, "trips": trips}})


def settings_check(config: BotConfig, data_dir: Path, workers: int = 4) -> list[str]:
    """Re-run the settings sweep on the latest 12 complete months and rank the live settings."""
    from concurrent.futures import ProcessPoolExecutor

    import ccxt

    from mexcbot.backtest.data import download_history, last_complete_months
    from mexcbot.backtest.walkforward import (
        Job, Window, _init_worker, _run_job, month_end_ms, month_start_ms, param_combos, plateau_scores,
    )
    from mexcbot.market import MarketInfo

    history = last_complete_months(16)
    months = history[4:]
    download_history(config.symbols, history, data_dir)
    window = Window("last 12 months", month_start_ms(months[0]), month_end_ms(months[-1]))
    exchange = ccxt.mexc()
    exchange.load_markets()

    lines = []
    for symbol in config.symbols:
        g = config.grid_for(symbol)
        current = {"spacing_pct": float(g.spacing_pct), "atr_multiplier": float(g.range.atr_multiplier),
                   "stop_loss_pct": float(g.stop_loss_pct)}
        grid = {"spacing_pct": [0.5, 0.75, 1.0, 1.5, 2.0], "atr_multiplier": [2.0, 3.0, 4.0, 6.0],
                "stop_loss_pct": [3.0, 5.0, 10.0]}
        for key, value in current.items():
            if value not in grid[key]:
                grid[key] = sorted(grid[key] + [value])
        combos = param_combos(grid)
        market = MarketInfo.from_ccxt(exchange.market(symbol))
        base = g.model_dump(mode="json")
        jobs = [Job(symbol, market, base, p, 1000.0, window, False) for p in combos]
        with ProcessPoolExecutor(workers, initializer=_init_worker, initargs=([symbol], history, str(data_dir))) as pool:
            rows = [(job.params, m) for job, m, _ in pool.map(_run_job, jobs)]
        scores = plateau_scores(rows, grid)
        order = sorted(range(len(rows)), key=lambda i: -scores[i])
        rank = next(pos for pos, i in enumerate(order, 1) if rows[i][0] == current)
        cur_m = rows[order[rank - 1]][1]
        best_p, best_m = rows[order[0]]
        share = rank / len(rows)
        verdict = "keep" if share <= 0.5 else "REVIEW - current settings fell into the weaker half"
        lines.append(
            f"{symbol}: current rank {rank}/{len(rows)} ({verdict}); "
            f"current {cur_m['cagr']:+.0%}/yr dd {cur_m['max_drawdown']:.0%}; "
            f"best region {best_p['spacing_pct']}% spacing, +/-{best_p['atr_multiplier']:g}x ATR, "
            f"{best_p['stop_loss_pct']:g}% stop: {best_m['cagr']:+.0%}/yr dd {best_m['max_drawdown']:.0%}"
        )
    return lines


async def available_for_plan(config: BotConfig, store: StateStore) -> Decimal | None:
    """Account USDT not already in the bot's grids, minus the buffer kept outside (live only)."""
    from mexcbot.config import Secrets
    from mexcbot.exchange import MexcClient

    secrets = Secrets()
    if config.mode.value != "live" or not secrets.has_exchange_keys:
        return None
    async with MexcClient(secrets) as client:
        balance = await client.exchange.fetch_balance()
    account = Decimal(str((balance.get("total") or {}).get("USDT") or 0))
    in_grids = sum((Decimal(b["quote"]) for b in (store.load_bot(s) for s in config.symbols) if b), Decimal(0))
    return account - in_grids - config.capital_plan.buffer_usdt


def now_ms() -> int:
    return int(time.time() * 1000)
