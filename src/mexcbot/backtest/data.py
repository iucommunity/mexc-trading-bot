"""Historical 1-minute candles for backtesting.

MEXC only serves ~30 days of 1m history, so we use Binance's public archive
(data.binance.vision) as a price proxy - BTC/ETH spot prices are arbitraged to within
a few basis points across major exchanges. `compare_with_mexc` measures how close.

Cache layout: <data_dir>/history/<BTCUSDT>/<YYYY-MM>.npy, one float64 array per month
with columns [timestamp_ms, open, high, low, close].
"""

from __future__ import annotations

import hashlib
import io
import logging
import urllib.request
import zipfile
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import date
from pathlib import Path

import numpy as np

log = logging.getLogger(__name__)

ARCHIVE_URL = "https://data.binance.vision/data/spot/monthly/klines/{pair}/1m/{pair}-1m-{month}.zip"
DAY_MS = 86_400_000
TS, OPEN, HIGH, LOW, CLOSE = range(5)


def archive_pair(symbol: str) -> str:
    return symbol.replace("/", "")


def last_complete_months(count: int, today: date | None = None) -> list[str]:
    """The `count` most recent fully finished months as 'YYYY-MM', oldest first."""
    today = today or date.today()
    year, month = today.year, today.month
    months = []
    for _ in range(count):
        month -= 1
        if month == 0:
            year, month = year - 1, 12
        months.append(f"{year:04d}-{month:02d}")
    return months[::-1]


def _fetch(url: str) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": "mexcbot-backtest"})
    with urllib.request.urlopen(req, timeout=60) as resp:
        return resp.read()


def parse_kline_csv(raw: bytes) -> np.ndarray:
    """Parse a Binance kline CSV into [ts_ms, o, h, l, c] rows."""
    text = raw.decode("utf-8")
    first_line = text.split("\n", 1)[0]
    skip = 0 if first_line[:1].isdigit() else 1  # some archive files have a header row
    arr = np.loadtxt(io.StringIO(text), delimiter=",", usecols=range(5), skiprows=skip, ndmin=2)
    # Since 2025 Binance spot archives use microsecond timestamps.
    micro = arr[:, TS] >= 1e14
    arr[micro, TS] = np.floor(arr[micro, TS] / 1000)
    return arr


def download_month(pair: str, month: str, cache_dir: Path) -> Path:
    path = cache_dir / pair / f"{month}.npy"
    if path.exists():
        return path
    url = ARCHIVE_URL.format(pair=pair, month=month)
    blob = _fetch(url)
    expected = _fetch(url + ".CHECKSUM").decode().split()[0]
    actual = hashlib.sha256(blob).hexdigest()
    if actual != expected:
        raise IOError(f"checksum mismatch for {url}")
    with zipfile.ZipFile(io.BytesIO(blob)) as zf:
        arr = parse_kline_csv(zf.read(zf.namelist()[0]))
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp.npy")
    np.save(tmp, arr)
    tmp.replace(path)  # atomic: never leave a half-written month in the cache
    log.info("downloaded %s %s (%d candles)", pair, month, len(arr))
    return path


def download_history(symbols: list[str], months: list[str], data_dir: Path, workers: int = 8) -> None:
    cache_dir = data_dir / "history"
    jobs = [(archive_pair(s), m) for s in symbols for m in months]
    with ThreadPoolExecutor(workers) as pool:
        for fut in [pool.submit(download_month, pair, m, cache_dir) for pair, m in jobs]:
            fut.result()


@dataclass
class History:
    """1-minute candles plus the matching daily candles for one symbol."""

    symbol: str
    minute: np.ndarray  # [ts, o, h, l, c]
    daily: np.ndarray  # [day_start_ts, o, h, l, c]

    @property
    def start_ms(self) -> int:
        return int(self.minute[0, TS])

    @property
    def end_ms(self) -> int:
        return int(self.minute[-1, TS]) + 60_000


def to_daily(minute: np.ndarray) -> np.ndarray:
    day = (minute[:, TS] // DAY_MS).astype(np.int64)
    starts = np.flatnonzero(np.r_[True, day[1:] != day[:-1]])
    ends = np.r_[starts[1:], len(minute)]
    return np.column_stack([
        day[starts] * DAY_MS,
        minute[starts, OPEN],
        np.maximum.reduceat(minute[:, HIGH], starts),
        np.minimum.reduceat(minute[:, LOW], starts),
        minute[ends - 1, CLOSE],
    ]).astype(np.float64)


def load_history(symbol: str, months: list[str], data_dir: Path) -> History:
    pair_dir = data_dir / "history" / archive_pair(symbol)
    missing = [m for m in months if not (pair_dir / f"{m}.npy").exists()]
    if missing:
        raise FileNotFoundError(f"{symbol}: no cached data for {', '.join(missing)} - run download-data first")
    minute = np.concatenate([np.load(pair_dir / f"{m}.npy") for m in months])
    minute = minute[np.argsort(minute[:, TS], kind="stable")]
    return History(symbol, minute, to_daily(minute))


def compare_with_mexc(history: History, mexc_rows: list[list]) -> dict[str, float]:
    """Compare archive closes with MEXC 1m closes at matching timestamps."""
    mexc = np.array([[r[0], r[4]] for r in mexc_rows], dtype=np.float64)
    ts = history.minute[:, TS]
    idx = np.searchsorted(ts, mexc[:, 0])
    valid = (idx < len(ts)) & (ts[np.minimum(idx, len(ts) - 1)] == mexc[:, 0])
    if not valid.any():
        return {"matched_minutes": 0}
    a = history.minute[idx[valid], CLOSE]
    b = mexc[valid, 1]
    diff_pct = np.abs(a - b) / b * 100
    return {
        "matched_minutes": int(valid.sum()),
        "median_diff_pct": float(np.median(diff_pct)),
        "p99_diff_pct": float(np.percentile(diff_pct, 99)),
        "return_correlation": float(np.corrcoef(np.diff(np.log(a)), np.diff(np.log(b)))[0, 1]),
    }


def fetch_mexc_minutes(symbol: str, days: int) -> list[list]:
    """Recent MEXC 1m candles (MEXC keeps ~30 days), for the parity check."""
    import ccxt  # sync client; only needed here

    ex = ccxt.mexc()
    now = ex.milliseconds()
    since = now - days * DAY_MS
    rows: list[list] = []
    while since < now:
        batch = ex.fetch_ohlcv(symbol, "1m", since=since, limit=1000)  # MEXC caps pages at 500
        if not batch:
            break
        rows += batch
        since = batch[-1][0] + 60_000
    return rows
