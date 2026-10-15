"""Telegram message layouts (HTML: bold headers, fixed-width blocks so numbers line up).

Fixed-width lines stay under ~30 characters so they don't wrap on a phone.
"""

from __future__ import annotations

from decimal import Decimal
from html import escape

STATE_ICON = {"running": "🟢", "waiting": "🟡", "stopped": "🔴", "paused": "⏸", "new": "⚪"}
STATE_TEXT = {"running": "grid running", "waiting": "waiting (downtrend)", "stopped": "stopped",
              "paused": "paused", "new": "starting"}


def usdt(x: Decimal) -> str:
    return f"{x:,.2f}"


def signed(x: Decimal) -> str:
    return f"{Decimal(x).quantize(Decimal('0.01')) + 0:+,.2f}"  # + 0 turns -0.00 into +0.00


def pct(x: Decimal) -> str:
    return f"{Decimal(x * 100).quantize(Decimal('0.01')) + 0:+.2f}%"


def price(x: Decimal | None) -> str:
    if x is None or x == 0:
        return "-"
    if x >= 1000:
        return f"{x:,.2f}"
    if x >= 1:
        return f"{x:,.4f}".rstrip("0").rstrip(".")
    return f"{x:.6f}".rstrip("0")


def row(label: str, value: str, extra: str = "") -> str:
    return f"{label:<10}{value:>12}" + (f"  {extra}" if extra else "")


def pnl_header(first: str = "") -> str:
    return f"{first:<7}{'P/L':>9}{'Realized':>9}{'Unreal.':>9}"


def pnl_row(label: str, pnl: Decimal, realized: Decimal | None) -> str:
    """One line of a P/L table: the result and its realized / unrealized parts ('-' if not known)."""
    parts = ("-", "-") if realized is None else (signed(realized), signed(pnl - realized))
    return f"{label:<7}{signed(pnl):>9}{parts[0]:>9}{parts[1]:>9}"


def status_html(title: str, mode: str, start: Decimal, total: Decimal, twin_total: Decimal | None,
                coins: list[dict], periods: list[tuple] | None = None, periods_note: str = "") -> str:
    """coins: dicts with symbol, state, value, budget, price, round_trips, orders, flags, pnl,
    realized, unrealized, and optional short = {contracts, entry}.
    periods: (label, pnl, realized) rows for the profit-by-period table."""
    realized = sum((c["realized"] for c in coins), Decimal(0))
    unrealized = sum((c["unrealized"] for c in coins), Decimal(0))
    lines = [f"<b>📊 {escape(title)} · {escape(mode.upper())}</b>", "<pre>",
             row("Equity", usdt(total), "USDT"),
             row("Profit", signed(total - start), pct(total / start - 1) if start else ""),
             row("Realized", signed(realized), "locked in"),
             row("Unrealized", signed(unrealized), "open"),
             row("Started", usdt(start), "USDT")]
    if twin_total is not None:
        lines.append(row("Twin", usdt(twin_total), signed(twin_total - start)))
    lines.append("</pre>")
    if periods:
        lines.append("<b>📅 Profit by period</b>")
        lines.append("<pre>" + escape("\n".join([pnl_header()] + [pnl_row(*p) for p in periods])) + "</pre>")
        if periods_note:
            lines.append(f"<i>{escape(periods_note)}</i>")
    for c in sorted(coins, key=lambda c: -c["value"]):
        state = c["state"]
        note = STATE_TEXT.get(state, state) + "".join(f" · {f}" for f in c.get("flags", []))
        lines.append(f"<b>{STATE_ICON.get(state, '•')} {escape(c['symbol'])}</b>  <i>{escape(note)}</i>")
        block = [row("Value", usdt(c["value"]), "USDT"),
                 row("P/L", signed(c["pnl"]), pct(c["pnl"] / c["budget"]) if c["budget"] else ""),
                 row("Realized", signed(c["realized"])),
                 row("Unrealized", signed(c["unrealized"])),
                 row("Price", price(c["price"]))]
        if state == "running":
            block.append(row("Trips", f"{c['round_trips']:,}", "completed"))
            block.append(row("Orders", f"{c['orders']:,}", "open"))
        if c.get("short"):
            s = c["short"]
            block.append(row("Short", f"{s['contracts']} ctr", f"@ {price(s['entry'])}"))
        lines.append("<pre>" + "\n".join(block) + "</pre>")
    return "\n".join(lines)


def loss_alert_html(level: Decimal, total: Decimal, capital: Decimal, realized: Decimal) -> str:
    loss = total - capital
    return "\n".join([
        f"<b>⚠️ Loss alert: the bot is more than {level:g}% below the money put in</b>",
        "<pre>" + escape("\n".join([
            row("Value", usdt(total), "USDT"),
            row("Put in", usdt(capital), "USDT"),
            row("Loss", signed(loss), pct(loss / capital) if capital else ""),
            row("Realized", signed(realized), "locked in"),
            row("Unrealized", signed(loss - realized), "open"),
        ])) + "</pre>",
        "<i>The bot keeps trading with its guards (crash exit, stop-loss). Send /pause to cancel its "
        "orders and keep the coins, /stop to sell everything - or do nothing and let the grid work.</i>",
    ])


def event_html(symbol: str, message: str) -> str:
    return f"🔔 <b>{escape(symbol)}</b>\n{escape(message)}"


def plain(text: str) -> str:
    """Strip the HTML for a plain-text fallback."""
    import re
    from html import unescape

    return unescape(re.sub(r"</?(b|i|pre|code)>", "", text))
