"""Weekly review: what the bot did, how live compares with its simulated twin and with the
strategy's own history, whether its books matched MEXC, whether the current settings
still sit in the robust region on the latest data, and where the capital plan stands.
Nothing here changes the bot; changes stay a decision for the user.

The numbers are gathered once (`gather_review`) and rendered as plain text for the console
(`review_text`) or as HTML for Telegram (`review_html`).
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import ROUND_DOWN, Decimal
from html import escape
from pathlib import Path

from mexcbot.config import BotConfig
from mexcbot.notify.format import pct, pnl_header, pnl_row, row, signed, usdt
from mexcbot.store import StateStore

DAY_MS = 86_400_000
# 5th-95th percentile results of this exact strategy (G1, BTC+ETH grids, no reserve),
# from the 2018-2026 backtests in research/ (454 weeks, 113 four-week periods).
WEEK_RANGE = (Decimal("-0.0434"), Decimal("0.0488"))
FOUR_WEEK_RANGE = (Decimal("-0.0649"), Decimal("0.1530"))
# Capital ladder used when no capital plan is configured, with the days each step must run.
CAPITAL_LADDER = [(Decimal(500), 7), (Decimal(1000), 14), (Decimal(2000), 14)]
MAX_TRACKING_GAP = Decimal("0.015")  # live vs twin, as a share of capital
EVENT_LABELS = (("stop_loss", "Stops", "stop-losses"), ("trend_exit", "Exits", "trend exits"),
                ("grid_started", "Rebuilds", "grid starts"), ("order_lost", "Lost ord.", "orders cancelled outside the bot"))


# ----- equity changes ------------------------------------------------------------------


@dataclass
class Change:
    start_ms: int
    end_ms: int
    live_pnl: Decimal
    twin_pnl: Decimal | None
    capital: Decimal
    deposits: Decimal
    realized: Decimal | None = None  # part of live_pnl that was locked in during the period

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
    realized = None
    if "realized" in d0 and "realized" in d1:
        realized = Decimal(d1["realized"]) - Decimal(d0["realized"])
    return Change(t0, t1, live, twin, capital_at(entries, t1), deposits, realized)


def round_trips(state: dict | None) -> int:
    if not state:
        return 0
    return state.get("retired_round_trips", 0) + ((state.get("engine") or {}).get("round_trips") or 0)


def describe_range(value: Decimal, band: tuple[Decimal, Decimal]) -> str:
    if value < band[0]:
        return "worse than 95% of historical periods - worth a look"
    if value > band[1]:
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


# ----- capital plan --------------------------------------------------------------------


@dataclass
class PlanInfo:
    now: list[tuple[str, Decimal]]  # (coin, share of value)
    goal: list[tuple[str, Decimal]]
    phase: int  # 1 = growing only the weighted pairs, 2 = growing all, 0 = fully deployed
    growing: list[str]
    gap: Decimal
    step: Decimal
    capital_from: Decimal
    available: Decimal | None
    buffer: Decimal


def plan_info(config: BotConfig, store: StateStore, growth: Decimal, available: Decimal | None = None) -> PlanInfo | None:
    target = config.capital_plan.target_split
    values = coin_values(config, store)
    if not target or set(values) != set(config.symbols):
        return None
    total_target = sum(target.values())
    total_value = sum(values.values())
    coin = lambda s: s.split("/")[0]
    now = [(coin(s), values[s] / total_value) for s in config.symbols]
    goal = [(coin(s), target.get(s, Decimal(0)) / total_target) for s in config.symbols]
    fixed = [s for s, p in config.pairs.items() if p.budget_usdt is not None]
    weighted = [coin(s) for s in config.symbols if s not in fixed]
    info = PlanInfo(now, goal, 0, weighted, Decimal(0), Decimal(0), config.capital_usdt, available,
                    config.capital_plan.buffer_usdt)
    if available is not None and available < 50:
        return info  # fully deployed
    # Value the weighted pairs need so every fixed pair is at (or below) its target share
    needed_total = max((values[s] / (target.get(s, 0) / total_target) for s in fixed if target.get(s)), default=Decimal(0))
    info.gap = needed_total - total_value
    if fixed and info.gap > total_value * Decimal("0.02"):
        info.phase, step = 1, min(growth, info.gap)  # at most doubling the growing pairs per step
    else:
        info.phase, step = 2, total_value * Decimal("0.25")
    if available is not None:
        step = min(step, available)
    info.step = (step / 50).quantize(Decimal(1)) * 50 or Decimal(50)
    return info


def plan_step(config: BotConfig, store: StateStore, growth: Decimal, available: Decimal | None = None) -> str | None:
    """Plain-text line for the capital plan (None without a plan)."""
    info = plan_info(config, store, growth, available)
    if info is None:
        return None
    now = " / ".join(f"{c} {s:.0%}" for c, s in info.now)
    goal = " / ".join(f"{c} {s:.0%}" for c, s in info.goal)
    money = ""
    if info.available is not None:
        money = (f" Available for the plan: {max(info.available, Decimal(0)):.0f} USDT "
                 f"(keeping {info.buffer:.0f} outside the bot).")
    if info.phase == 0:
        return f"Split now {now} (target {goal}).{money} Fully deployed - no further steps until more USDT is added."
    if info.phase == 1:
        return (f"Split now {now} (target {goal}). Phase 1: grow {'/'.join(info.growing)} "
                f"by about {info.gap:.0f} USDT in total to reach the target; next step +{info.step:.0f} USDT "
                f"(capital_usdt {info.capital_from:.0f} -> {info.capital_from + info.step:.0f}).{money}")
    if len(info.goal) == 1:  # a single pair: just grow it
        return (f"Next step +{info.step:.0f} USDT for {info.goal[0][0]} "
                f"(capital_usdt {info.capital_from:.0f} -> {info.capital_from + info.step:.0f}).{money}")
    return (f"Split now {now} (target {goal}). Phase 2: target reached - next step grows all pairs together "
            f"by about {info.step:.0f} USDT in the target split (switch fixed budgets to weights; tell Claude).{money}")


@dataclass
class StepInfo:
    current: Decimal  # capital of the growing (weighted) pairs
    plan: PlanInfo | None
    ladder_target: Decimal | None
    reasons: list[str] = field(default_factory=list)

    @property
    def met(self) -> bool:
        return not self.reasons


def step_info(store: StateStore, now_ms: int, change: Change | None, config: BotConfig | None = None,
              available: Decimal | None = None) -> StepInfo | None:
    entries = ((store.load_value("growth_capital_history") or store.load_value("capital_history") or {})
               .get("entries", []))
    if not entries:
        return None
    current, since = Decimal(entries[-1][1]), entries[-1][0]
    ladder_target = next((c for c, _ in CAPITAL_LADDER if c > current), None)
    wait_days = next((d for c, d in CAPITAL_LADDER if c >= current), 14)
    plan = plan_info(config, store, current, available) if config else None
    if plan:
        wait_days = config.capital_plan.step_days
    info = StepInfo(current, plan, ladder_target)
    if plan and plan.phase == 0:
        info.reasons.append("no USDT left for the plan")
    days = (now_ms - since) / DAY_MS
    checks = [e for e in (store.load_value("books_checks") or {}).get("entries", []) if e[0] >= since]
    if days < wait_days:
        info.reasons.append(f"{days:.0f} of {wait_days} days at {current:.0f} USDT")
    if len(checks) < 3:
        info.reasons.append(f"{len(checks)} of 3 daily books checks done")
    if any(problems for _, problems in checks):
        info.reasons.append("a books check found a mismatch")
    if change and change.twin_pct is not None and abs(change.live_pct - change.twin_pct) > MAX_TRACKING_GAP:
        info.reasons.append(f"live and twin differ by {abs(change.live_pct - change.twin_pct):.1%}")
    return info


AUTO_KEY = "auto_capital"  # kv: capital the bot added by itself, on top of config.capital_usdt
SWITCH_KEY = "auto_invest"  # kv: the Telegram on/off switch for automatic steps (beats config.yaml)
EXIT_KINDS = ("trend_exit", "crash_exit", "stop_loss", "paused", "halted", "waiting")


def with_auto_capital(config: BotConfig, store: StateStore) -> BotConfig:
    """The config plus what the bot holds in its state: capital its automatic steps have added
    since config.yaml was set, and the Telegram switch for those steps."""
    update = {}
    added = Decimal((store.load_value(AUTO_KEY) or {}).get("added", "0"))
    if added:
        update["capital_usdt"] = config.capital_usdt + added
    switch = store.load_value(SWITCH_KEY)
    if switch is not None and switch.get("enabled") != config.capital_plan.auto:
        update["capital_plan"] = config.capital_plan.model_copy(update={"auto": bool(switch.get("enabled"))})
    return config.model_copy(update=update) if update else config


def running_since(store: StateStore, symbol: str, now: int) -> int | None:
    """When the grid last started trading after an exit, stop, pause or wait (None: not trading)."""
    since = None
    for ts, sym, kind, _ in store.events_between(0, now):
        if sym != symbol:
            continue
        if kind in EXIT_KINDS:
            since = None
        elif kind == "grid_started" and since is None:
            since = ts
    return since


@dataclass
class AutoStep:
    step: Decimal  # the plan's step, after the cap (0 when there is no plan)
    reasons: list[str]  # why not now; empty when the step should be taken

    @property
    def go(self) -> bool:
        return not self.reasons and self.step > 0


def auto_step(config: BotConfig, store: StateStore, now: int, value: Decimal, invested: Decimal,
              outside_usdt: Decimal, trading_since: int | None) -> AutoStep:
    """Decide the automatic capital step: the plan's step, taken only when the review's checks
    pass (days at the level, books, twin), the grid has traded for a while, the bot is not
    deep in loss, and the bot stays within its share of the trading money.
    outside_usdt: spot USDT not held by the grids (the buffer included)."""
    plan_cfg = config.capital_plan
    available = outside_usdt - plan_cfg.buffer_usdt
    info = step_info(store, now, change_between(store, now - 7 * DAY_MS, now), config, available)
    if info is None or info.plan is None:
        return AutoStep(Decimal(0), ["no capital plan"])
    reasons = list(info.reasons)
    if trading_since is None:
        reasons.append("the grid is not trading (waiting for an uptrend)")
    elif (days := Decimal(now - trading_since) / DAY_MS) < plan_cfg.min_running_days:
        reasons.append(f"grid trading {days:.1f} of {plan_cfg.min_running_days:g} days")
    if invested and (loss := (invested - value) / invested * 100) >= plan_cfg.max_loss_pct:
        reasons.append(f"the bot is {loss:.1f}% below the money put in")
    step = info.plan.step
    if plan_cfg.max_share_pct:
        room = (value + outside_usdt) * plan_cfg.max_share_pct / 100 - value
        step = min(step, (max(room, Decimal(0)) / 50).to_integral_value(ROUND_DOWN) * 50)
        if step < 100:
            reasons.append(f"the bot is at its {plan_cfg.max_share_pct:g}% share of your trading money")
    return AutoStep(step, reasons)


def capital_step(store: StateStore, now_ms: int, change: Change | None, config: BotConfig | None = None,
                 available: Decimal | None = None) -> str:
    """Plain-text capital step for the weighted pairs (the ones that grow), with its safety criteria."""
    info = step_info(store, now_ms, change, config, available)
    if info is None:
        return "Capital: no history yet."
    head = f"Growing capital: {info.current:.0f} USDT."
    step = f"{info.ladder_target:.0f} USDT" if info.ladder_target else "your full USDT balance (final step)"
    if info.plan:
        head += f"\n{plan_step(config, store, info.current, available)}"
        step = "the step above"
    if info.reasons:
        return f"{head}\nNext step ({step}) when: " + "; ".join(info.reasons) + "."
    if config and config.capital_plan.auto:
        return (f"{head}\nCriteria for the next step ({step}) are MET. The bot takes it by itself after a "
                f"daily summary once the grid has traded {config.capital_plan.min_running_days:g} days.")
    return f"{head}\nCriteria for the next step ({step}) are MET. Tell Claude if you want to take it."


# ----- the review ----------------------------------------------------------------------


@dataclass
class Review:
    mode: str
    days: int
    start_ms: int
    end_ms: int
    week: Change | None
    total: Change | None
    activity: list[tuple[str, str, int, int | None]]  # symbol, state, round trips, twin round trips
    events: dict[str, int]
    short_results: list[tuple[str, str]]
    fees: Decimal
    checks: list  # [ts, problems]
    settings: list  # dicts from settings_check, or plain strings
    step: StepInfo | None
    capital_text: str


def gather_review(config: BotConfig, store: StateStore, now_ms: int, days: int = 7,
                  settings: list | None = None, available: Decimal | None = None) -> Review:
    start_ms = now_ms - days * DAY_MS
    week = change_between(store, start_ms, now_ms)
    total = change_between(store, 0, now_ms)
    last = store.load_value("last_review") or {}
    activity = []
    for symbol in config.symbols:
        live_state, twin_state = store.load_bot(symbol), store.load_bot("twin:" + symbol)
        trips = round_trips(live_state) - last.get("trips", {}).get(symbol, 0)
        twin = round_trips(twin_state) - last.get("trips", {}).get("twin:" + symbol, 0) if twin_state else None
        activity.append((symbol, live_state["state"] if live_state else "not started", trips, twin))
    events = store.events_between(start_ms, now_ms)
    counts = {}
    for _, _, kind, _ in events:
        counts[kind] = counts.get(kind, 0) + 1
    short_results = [(symbol, message) for _, symbol, kind, message in events if kind in ("short_closed", "short_gone")]
    fees = Decimal(0)
    for _, symbol, side, price, amount, fee, currency in store.fills_between(start_ms, now_ms):
        if currency == "USDT":
            fees += Decimal(fee)
        elif currency == symbol.split("/")[0]:
            fees += Decimal(fee) * Decimal(price)
    checks = [e for e in (store.load_value("books_checks") or {}).get("entries", []) if e[0] >= start_ms]
    return Review(config.mode.value, days, start_ms, now_ms, week, total, activity, counts, short_results, fees,
                  checks, settings or [], step_info(store, now_ms, week, config, available),
                  capital_step(store, now_ms, week, config, available))


def settings_line(d: dict | str) -> str:
    if isinstance(d, str):
        return d
    verdict = "keep" if d["keep"] else "REVIEW - current settings fell into the weaker half"
    b = d["best"]
    return (f"{d['symbol']}: current rank {d['rank']}/{d['of']} ({verdict}); current {d['cur_cagr']:+.0%}/yr "
            f"dd {d['cur_dd']:.0%}; best region {b['spacing_pct']}% spacing, +/-{b['atr_multiplier']:g}x ATR, "
            f"{b['stop_loss_pct']:g}% stop: {d['best_cagr']:+.0%}/yr dd {d['best_dd']:.0%}")


def review_text(r: Review) -> str:
    lines = [f"Weekly review ({r.mode}), last {r.days} days"]
    if r.week:
        w = r.week
        lines.append(f"Result: {w.live_pnl:+.2f} USDT ({w.live_pct:+.2%}) on {w.capital:.0f} capital"
                     + (f", deposits {w.deposits:+.0f} excluded" if w.deposits else ""))
        if w.realized is not None:
            lines.append(f"  realized {w.realized:+.2f} USDT, unrealized {w.live_pnl - w.realized:+.2f} USDT")
        lines.append(f"  vs history: {describe_range(w.live_pct, WEEK_RANGE)} "
                     f"(normal week {WEEK_RANGE[0]:+.1%} to {WEEK_RANGE[1]:+.1%})")
        if w.twin_pnl is not None:
            gap = w.live_pct - w.twin_pct
            verdict = "tracking" if abs(gap) <= MAX_TRACKING_GAP else "DIVERGING - real fills differ from the model"
            lines.append(f"  simulated twin: {w.twin_pnl:+.2f} USDT ({w.twin_pct:+.2%}), live {gap:+.2%} vs twin: {verdict}")
    else:
        lines.append("Result: not enough equity history yet (recorded hourly).")
    if r.total and r.week and r.total.start_ms < r.week.start_ms:
        lines.append(f"Since start: {r.total.live_pnl:+.2f} USDT ({r.total.live_pct:+.2%})")
    lines.append("Activity:")
    for symbol, state, trips, twin in r.activity:
        lines.append(f"  {symbol}: {state}, {trips} round trips" + (f" (twin {twin})" if twin is not None else ""))
    for kind, _, label in EVENT_LABELS + (("short_opened", "", "shorts opened"), ("short_closed", "", "shorts closed")):
        if r.events.get(kind):
            lines.append(f"  {r.events[kind]} {label}")
    lines += [f"  {symbol} {message}" for symbol, message in r.short_results]
    lines.append(f"  fees paid: {r.fees:.2f} USDT")
    if r.checks:
        bad = [p for _, p in r.checks if p]
        lines.append(f"Books vs MEXC: {len(r.checks) - len(bad)} of {len(r.checks)} daily checks matched"
                     + ("" if not bad else " - latest problem: " + "; ".join(bad[-1])))
    elif r.mode == "live":
        lines.append("Books vs MEXC: no daily check yet (runs with the daily summary)")
    if r.settings:
        lines.append("Settings check (last 12 months):")
        lines += [f"  {settings_line(s)}" for s in r.settings]
    lines.append(r.capital_text)
    return "\n".join(lines)


def _pre(lines: list[str]) -> str:
    return "<pre>" + escape("\n".join(lines)) + "</pre>"


def _date(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, timezone.utc).strftime("%b %d")


def review_html(r: Review) -> str:
    out = [f"<b>📅 Weekly review · {escape(r.mode.upper())}</b>", f"<i>{_date(r.start_ms)} – {_date(r.end_ms)}</i>", ""]

    out.append("<b>💰 Result</b>")
    if r.week:
        w = r.week
        block = [row("Week", signed(w.live_pnl), pct(w.live_pct))]
        if w.realized is not None:
            block.append(row("Realized", signed(w.realized), "locked in"))
            block.append(row("Unrealized", signed(w.live_pnl - w.realized), "open"))
        if w.twin_pnl is not None:
            block.append(row("Twin", signed(w.twin_pnl), pct(w.twin_pct)))
        if r.total and r.total.start_ms < w.start_ms:
            block.append(row("All time", signed(r.total.live_pnl), pct(r.total.live_pct)))
        block.append(row("Capital", usdt(w.capital), "USDT"))
        if w.deposits:
            block.append(row("Added", signed(w.deposits), "not profit"))
        out.append(_pre(block))
        if w.live_pct < WEEK_RANGE[0]:
            out.append(f"⚠️ Worse than 95% of past weeks ({WEEK_RANGE[0]:+.1%}) - worth a look")
        elif w.live_pct > WEEK_RANGE[1]:
            out.append("🚀 Better than 95% of past weeks")
        else:
            out.append(f"✅ Normal week (history {WEEK_RANGE[0]:+.1%} to {WEEK_RANGE[1]:+.1%})")
        if w.twin_pnl is not None:
            gap = w.live_pct - w.twin_pct
            out.append("✅ Live is tracking the twin" if abs(gap) <= MAX_TRACKING_GAP
                       else f"⚠️ Live differs from the twin by {gap:+.2%} - real fills differ from the model")
    else:
        out.append("⏳ Not enough history yet (value is recorded hourly)")
    out.append("")

    out.append("<b>📈 Activity</b>")
    block = []
    for symbol, state, trips, twin in r.activity:
        coin = symbol.split("/")[0]
        if trips or state == "running":
            block.append(f"{coin:<6}{trips:>8,} {'trip ' if trips == 1 else 'trips'}" + (f"  twin {twin:,}" if twin is not None else ""))
        else:
            block.append(f"{coin:<6}{state:>14}")
    opened, closed = r.events.get("short_opened", 0), r.events.get("short_closed", 0)
    if opened or closed:
        block.append(f"{'Shorts':<10}{opened} opened, {closed} closed")
    for kind, short_label, _ in EVENT_LABELS:
        if r.events.get(kind):
            block.append(row(short_label, str(r.events[kind])))
    block.append(row("Fees", usdt(r.fees), "USDT"))
    out.append(_pre(block))
    out += [f"• {escape(symbol.split('/')[0])}: {escape(message)}" for symbol, message in r.short_results]
    out.append("")

    out.append("<b>🔍 Checks</b>")
    if r.checks:
        bad = [p for _, p in r.checks if p]
        out.append(f"✅ Books matched MEXC on {len(r.checks)}/{len(r.checks)} days" if not bad
                   else f"⚠️ Books mismatch on {len(bad)}/{len(r.checks)} days: {escape('; '.join(bad[-1]))}")
    elif r.mode == "live":
        out.append("⏳ No daily books check yet")
    for s in r.settings:
        if isinstance(s, str):
            out.append(f"• {escape(s)}")
            continue
        coin, b = s["symbol"].split("/")[0], s["best"]
        if s["keep"]:
            out.append(f"✅ {coin} settings rank {s['rank']}/{s['of']} - keep")
        else:
            out.append(f"👀 {coin} settings rank {s['rank']}/{s['of']} - watch "
                       f"(best last year: {b['spacing_pct']}% · ±{b['atr_multiplier']:g}× · {b['stop_loss_pct']:g}% stop)")
    out.append("")

    out.append("<b>🪜 Capital plan</b>")
    st = r.step
    if st is None:
        out.append("⏳ No capital history yet")
    else:
        block = [row("Growing", usdt(st.current), "BTC+ETH")]
        p = st.plan
        if p:
            block.append(f"{'Now':<8}" + "  ".join(f"{c} {s:.0%}" for c, s in p.now))
            block.append(f"{'Target':<8}" + "  ".join(f"{c} {s:.0%}" for c, s in p.goal))
            if p.phase == 1:
                block.append(row("To go", usdt(p.gap), "USDT"))
                block.append(row("Next step", f"+{p.step:,.0f}", "USDT"))
            elif p.phase == 2:
                block.append(row("Next step", f"+{p.step:,.0f}", "USDT" if len(p.goal) == 1 else "all coins"))
            if p.available is not None:
                block.append(row("Available", usdt(max(p.available, Decimal(0))), "USDT"))
                block.append(row("Kept out", usdt(p.buffer), "USDT"))
        out.append(_pre(block))
        if p and p.phase == 0:
            out.append("✅ Fully deployed - no further steps until more USDT is added")
        elif st.met:
            out.append("✅ <b>Criteria met</b> - reply \"go\" to take the next step")
        else:
            out.append("⏳ Next step when: " + escape("; ".join(st.reasons)))
    return "\n".join(out)


def build_review(config: BotConfig, store: StateStore, now_ms: int, days: int = 7,
                 settings_lines: list | None = None, available: Decimal | None = None) -> str:
    return review_text(gather_review(config, store, now_ms, days, settings_lines, available))


def remember_review(config: BotConfig, store: StateStore, now_ms: int) -> None:
    trips = {}
    for symbol in config.symbols:
        trips[symbol] = round_trips(store.load_bot(symbol))
        trips["twin:" + symbol] = round_trips(store.load_bot("twin:" + symbol))
    store.save({}, {"last_review": {"ts": now_ms, "trips": trips}})


def settings_check(config: BotConfig, data_dir: Path, workers: int = 4) -> list[dict]:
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

    results = []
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
        results.append({"symbol": symbol, "rank": rank, "of": len(rows), "keep": rank / len(rows) <= 0.5,
                        "cur_cagr": cur_m["cagr"], "cur_dd": cur_m["max_drawdown"], "best": best_p,
                        "best_cagr": best_m["cagr"], "best_dd": best_m["max_drawdown"]})
    return results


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


# ----- daily, weekly and monthly results -----------------------------------------------

SUMMARY_GRACE_MS = 10 * 60_000  # the daily summary records equity a minute or so after its hour


@dataclass
class PeriodResult:
    start_ms: int
    pnl: Decimal
    pct: Decimal
    realized: Decimal | None  # part of pnl locked in by completed trades; None before it was tracked
    from_start: bool  # the bot started during the period
    today: bool = False  # the day in progress


Point = tuple[int, Decimal, "Decimal | None"]  # time, equity, realized so far


def equity_points(store: StateStore, now: int, current: tuple[Decimal, Decimal] | None = None) -> list[Point]:
    """Recorded equity up to now, plus current = (equity, realized) right now if given."""
    points = [(ts, Decimal(total), Decimal(d["realized"]) if "realized" in d else None)
              for ts, total, d in store.equity_between(0, now)]
    if points and points[0][2] is None:  # nothing is locked in when the bot starts
        points[0] = (points[0][0], points[0][1], Decimal(0))
    if current is not None:
        points.append((now, current[0], current[1]))
    return points


def result_between(points: list[Point], entries: list, start: int, end_bound: int) -> PeriodResult | None:
    """Result from `start` (a day boundary, where the daily summary records equity) to the last
    point at or before end_bound; money added in between is left out."""
    def last_at(ms: int) -> Point | None:
        found = None
        for p in points:
            if p[0] > ms:
                break
            found = p
        return found

    p0, from_start = last_at(start + SUMMARY_GRACE_MS), False
    if p0 is None:  # the bot started during the period (or later)
        p0 = next((p for p in points if start < p[0] <= end_bound), None)
        if p0 is None:
            return None
        from_start = True
    p1 = last_at(end_bound)
    deposits = capital_at(entries, p1[0]) - capital_at(entries, p0[0])
    pnl = p1[1] - p0[1] - deposits
    base = p0[1] + deposits
    realized = p1[2] - p0[2] if p0[2] is not None and p1[2] is not None else None
    return PeriodResult(start, pnl, pnl / base if base else Decimal(0), realized, from_start)


def day_start(now: int, hour_utc: int) -> int:
    """Start of the trading day in progress: the latest hour_utc:00 (when the daily summary runs)."""
    return now - (now - hour_utc * 3_600_000) % DAY_MS


def daily_results(store: StateStore, now: int, days: int = 7, hour_utc: int = 7,
                  current: tuple[Decimal, Decimal] | None = None) -> list[PeriodResult]:
    """The result of each of the last `days` trading days, oldest first. A trading day runs from
    one daily summary to the next (hour_utc to hour_utc), so the days add up and match the
    summaries; the last one is the day in progress. Money added to the bot is left out.
    current = (equity, realized) right now, so today is not stuck at the last hourly record."""
    points = equity_points(store, now, current)
    entries = (store.load_value("capital_history") or {}).get("entries", [])
    today = day_start(now, hour_utc)
    results = []
    for k in range(days - 1, -1, -1):
        start = today - k * DAY_MS
        r = result_between(points, entries, start, now if k == 0 else start + DAY_MS + SUMMARY_GRACE_MS)
        if r is not None:
            r.today = k == 0
            results.append(r)
    return results


def window_result(store: StateStore, now: int, days: int = 7, hour_utc: int = 7,
                  current: tuple[Decimal, Decimal] | None = None) -> PeriodResult | None:
    """The whole span of daily_results in one figure (its realized part is known even when
    some of the early days' parts are not)."""
    points = equity_points(store, now, current)
    entries = (store.load_value("capital_history") or {}).get("entries", [])
    return result_between(points, entries, day_start(now, hour_utc) - (days - 1) * DAY_MS, now)


def period_results(store: StateStore, now: int, hour_utc: int = 7,
                   current: tuple[Decimal, Decimal] | None = None) -> list[tuple[str, PeriodResult]]:
    """Today, this week (from Monday) and this month (from the 1st) so far, with the same
    day boundary as the daily summary."""
    points = equity_points(store, now, current)
    entries = (store.load_value("capital_history") or {}).get("entries", [])
    today = day_start(now, hour_utc)
    date = datetime.fromtimestamp(today / 1000, timezone.utc)
    starts = [("Today", today), ("Week", today - date.weekday() * DAY_MS),
              ("Month", int(date.replace(day=1).timestamp() * 1000))]
    out = []
    for label, start in starts:
        r = result_between(points, entries, start, now)
        if r is not None:
            out.append((label, r))
    return out


def daily_html(results: list[PeriodResult], mode: str, hour_utc: int, capital: Decimal, days: int = 7,
               window: PeriodResult | None = None) -> str:
    out = [f"<b>📈 Daily profit · {escape(mode.upper())}</b>",
           f"<i>Last {days} days · each day starts at {hour_utc:02d}:00 UTC</i>"]
    if not results:
        return "\n".join(out + ["", "Nothing recorded yet."])
    lines = [pnl_header("Day")]
    for r in results:
        label = "Today" if r.today else _date(r.start_ms) + ("*" if r.from_start else "")
        lines.append(pnl_row(label, r.pnl, r.realized))
    total = sum((r.pnl for r in results), Decimal(0))  # the days chain, so this equals window.pnl
    known = [r.realized for r in results if r.realized is not None]
    realized = window.realized if window else sum(known, Decimal(0)) if len(known) == len(results) else None
    lines.append("─" * 34)
    lines.append(pnl_row("Total", total, realized))
    out += ["", _pre(lines),
            "<i>Realized is profit from completed trades. Unreal. is the change in value of the coins "
            "and shorts still open. Money added to the bot is left out.</i>"]
    notes = []
    if capital:
        notes.append(f"Total {pct(total / capital)} of the {usdt(capital)} USDT invested")
    if any(r.from_start for r in results):
        notes.append("* from when the bot started")
    if len(known) < len(results):
        notes.append("- realized profit was not tracked yet")
    if notes:
        out.append("<i>" + escape(" · ".join(notes)) + "</i>")
    return "\n".join(out)


def now_ms() -> int:
    return int(time.time() * 1000)
