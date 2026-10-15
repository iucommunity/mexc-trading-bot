"""SQLite persistence: bot snapshots, paper exchange state, trade journal and events.

Paper and live trading use separate database files, so their state can never mix.
Each save is one transaction: snapshots and the journal always agree after a crash.
"""

from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path

from mexcbot.models import Fill

SCHEMA = """
CREATE TABLE IF NOT EXISTS bot_state (
    symbol TEXT PRIMARY KEY,
    state TEXT NOT NULL,
    updated_ms INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS kv (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS fills (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    symbol TEXT NOT NULL,
    order_id TEXT NOT NULL,
    side TEXT NOT NULL,
    price TEXT NOT NULL,
    amount TEXT NOT NULL,
    fee TEXT NOT NULL,
    fee_currency TEXT NOT NULL,
    ts_ms INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    symbol TEXT NOT NULL,
    kind TEXT NOT NULL,
    message TEXT NOT NULL,
    ts_ms INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS equity (
    ts_ms INTEGER PRIMARY KEY,
    total TEXT NOT NULL,
    detail TEXT NOT NULL
);
"""


class StateStore:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self.db = sqlite3.connect(path, timeout=30)  # the weekly review reads while the bot writes
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript(SCHEMA)

    def close(self) -> None:
        self.db.close()

    def load_bot(self, symbol: str) -> dict | None:
        row = self.db.execute("SELECT state FROM bot_state WHERE symbol = ?", (symbol,)).fetchone()
        return json.loads(row[0]) if row else None

    def saved_symbols(self) -> list[str]:
        return [row[0] for row in self.db.execute("SELECT symbol FROM bot_state ORDER BY symbol")]

    def load_value(self, key: str) -> dict | None:
        row = self.db.execute("SELECT value FROM kv WHERE key = ?", (key,)).fetchone()
        return json.loads(row[0]) if row else None

    def save(
        self,
        bots: dict[str, dict],
        values: dict[str, dict] | None = None,
        fills: list[Fill] = (),
        events: list[tuple[str, int, str, str]] = (),
    ) -> None:
        now = int(time.time() * 1000)
        with self.db:  # one transaction
            self.db.executemany(
                "INSERT INTO bot_state (symbol, state, updated_ms) VALUES (?, ?, ?) "
                "ON CONFLICT(symbol) DO UPDATE SET state = excluded.state, updated_ms = excluded.updated_ms",
                [(s, json.dumps(state), now) for s, state in bots.items()],
            )
            for key, value in (values or {}).items():
                self.db.execute(
                    "INSERT INTO kv (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                    (key, json.dumps(value)),
                )
            self.db.executemany(
                "INSERT INTO fills (symbol, order_id, side, price, amount, fee, fee_currency, ts_ms) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                [(f.symbol, f.order_id, f.side.value, str(f.price), str(f.amount), str(f.fee), f.fee_currency,
                  f.timestamp_ms) for f in fills],
            )
            self.db.executemany(
                "INSERT INTO events (symbol, ts_ms, kind, message) VALUES (?, ?, ?, ?)", list(events)
            )

    def record_equity(self, ts_ms: int, total: str, detail: dict) -> None:
        with self.db:
            self.db.execute(
                "INSERT OR REPLACE INTO equity (ts_ms, total, detail) VALUES (?, ?, ?)",
                (ts_ms, total, json.dumps(detail)),
            )

    def equity_between(self, start_ms: int, end_ms: int) -> list[tuple[int, str, dict]]:
        rows = self.db.execute(
            "SELECT ts_ms, total, detail FROM equity WHERE ts_ms >= ? AND ts_ms <= ? ORDER BY ts_ms", (start_ms, end_ms)
        ).fetchall()
        return [(ts, total, json.loads(detail)) for ts, total, detail in rows]

    def fills_between(self, start_ms: int, end_ms: int) -> list[tuple]:
        return self.db.execute(
            "SELECT ts_ms, symbol, side, price, amount, fee, fee_currency FROM fills "
            "WHERE ts_ms >= ? AND ts_ms <= ? ORDER BY id", (start_ms, end_ms)
        ).fetchall()

    def events_between(self, start_ms: int, end_ms: int) -> list[tuple]:
        return self.db.execute(
            "SELECT ts_ms, symbol, kind, message FROM events WHERE ts_ms >= ? AND ts_ms <= ? ORDER BY id",
            (start_ms, end_ms),
        ).fetchall()

    def recent_fills(self, limit: int = 20) -> list[tuple]:
        return self.db.execute(
            "SELECT ts_ms, symbol, side, price, amount FROM fills ORDER BY id DESC LIMIT ?", (limit,)
        ).fetchall()

    def recent_events(self, limit: int = 20) -> list[tuple]:
        return self.db.execute(
            "SELECT ts_ms, symbol, kind, message FROM events ORDER BY id DESC LIMIT ?", (limit,)
        ).fetchall()
