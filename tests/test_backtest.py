import math
from datetime import date
from decimal import Decimal

import numpy as np
import pytest

from conftest import make_market
from mexcbot.backtest.data import CLOSE, DAY_MS, History, last_complete_months, parse_kline_csv, to_daily
from mexcbot.backtest.metrics import compute_metrics, max_drawdown, monthly_returns, score
from mexcbot.backtest.report import render_report
from mexcbot.backtest.simulate import apply_params, run_backtest
from mexcbot.backtest.walkforward import PARAM_GRID, make_folds, objective, param_combos, plateau_scores
from mexcbot.config import GridSettings

MIN = 60_000


def synthetic_history(days: int, wave_pct: float = 0.03, period_min: int = 720, drift_per_day: float = 0.0) -> History:
    """Sine-wave prices around 100: a perfect sideways market for a grid."""
    n = days * 1440
    t = np.arange(n)
    close = 100 * (1 + wave_pct * np.sin(2 * np.pi * t / period_min)) * (1 + drift_per_day) ** (t / 1440)
    open_ = np.r_[close[0], close[:-1]]
    high = np.maximum(open_, close) * 1.0005
    low = np.minimum(open_, close) * 0.9995
    minute = np.column_stack([t * MIN, open_, high, low, close]).astype(np.float64)
    return History("BTC/USDT", minute, to_daily(minute))


def test_last_complete_months_excludes_current():
    assert last_complete_months(3, date(2026, 1, 15)) == ["2025-10", "2025-11", "2025-12"]


def test_parse_kline_csv_handles_header_and_microseconds():
    raw = (
        b"open_time,open,high,low,close,volume\n"
        b"1735689600000000,1,2,0.5,1.5,10\n"
        b"1735689660000000,1.5,2.5,1,2,10\n"
    )
    arr = parse_kline_csv(raw)
    assert arr[:, 0].tolist() == [1735689600000, 1735689660000]
    assert arr[1, CLOSE] == 2


def test_to_daily_aggregates_ohlc():
    minute = np.array([
        [0, 10, 12, 9, 11],
        [MIN, 11, 15, 10, 14],
        [DAY_MS, 14, 14, 7, 8],
    ], dtype=float)
    daily = to_daily(minute)
    assert daily.tolist() == [[0, 10, 15, 9, 14], [DAY_MS, 14, 14, 7, 8]]


def test_metrics_basics():
    ts = np.arange(0, 366 * 24) * 3_600_000
    eq = np.linspace(100, 110, len(ts))
    m = compute_metrics(ts, eq)
    assert m["total_return"] == pytest.approx(0.10)
    assert m["max_drawdown"] == 0
    assert math.isinf(m["calmar"])
    assert max_drawdown(np.array([100, 120, 90, 130])) == pytest.approx(0.25)


def test_score_prefers_profitable_then_calmar():
    a = {"cagr": 0.05, "calmar": 0.5}
    b = {"cagr": 0.30, "calmar": 0.4}
    c = {"cagr": -0.01, "calmar": -0.1}
    assert max([a, b, c], key=score) is a
    assert min([a, b, c], key=score) is c


def test_monthly_returns_chain():
    ts = np.array([0, 15 * DAY_MS, 40 * DAY_MS])  # Jan 1, Jan 16, Feb 10 1970
    eq = np.array([100.0, 110.0, 99.0])
    assert monthly_returns(ts, eq) == [("1970-01", pytest.approx(0.10)), ("1970-02", pytest.approx(-0.10))]


def test_make_folds_rolls_and_adds_final_window():
    months = last_complete_months(36, date(2026, 10, 10))
    folds = make_folds(months, 12, 6)
    assert len(folds) == 5
    assert folds[0][0].name == "train 2023-10..2024-09" and folds[0][1].name == "test 2024-10..2025-03"
    assert folds[3][1].name == "test 2026-04..2026-09"
    assert folds[-1][1] is None and folds[-1][0].name == "final 2025-10..2026-09"


def test_param_combos_and_apply():
    combos = param_combos({"spacing_pct": [1, 2], "atr_multiplier": [3, 4]})
    assert len(combos) == 4
    s = apply_params(GridSettings(), {"spacing_pct": 2, "atr_multiplier": 4, "restart_after_stop_hours": None})
    assert s.spacing_pct == 2 and s.range.atr_multiplier == 4 and s.restart_after_stop_hours is None


def test_trend_params_dedupe_and_apply():
    combos = param_combos({"trend_sma_days": [None, 50], "trend_mode": ["pause_buys", "exit"]})
    assert len(combos) == 3  # filter off needs no mode variants
    assert len(param_combos(PARAM_GRID)) == 5 * 4 * 3 * 2 * 5
    on = apply_params(GridSettings(), {"trend_sma_days": 100, "trend_mode": "exit"})
    assert on.trend.enabled and on.trend.sma_days == 100 and on.trend.on_downtrend == "exit"
    assert not apply_params(on, {"trend_sma_days": None}).trend.enabled


def test_plateau_prefers_broad_region_over_lucky_peak():
    grid = {"spacing_pct": [0.5, 1.0, 1.5, 2.0, 2.5]}
    cagr = {0.5: -0.2, 1.0: 0.50, 1.5: -0.2, 2.0: 0.20, 2.5: 0.20}  # 1.0 is an isolated spike
    rows = [({"spacing_pct": s}, {"cagr": c, "max_drawdown": 0.1}) for s, c in cagr.items()]
    scores = dict(zip(cagr, plateau_scores(rows, grid)))
    assert max(rows, key=lambda r: objective(r[1]))[0]["spacing_pct"] == 1.0  # raw ranking picks the spike
    assert max(scores, key=scores.get) == 2.5  # plateau ranking picks the stable region
    assert scores[1.5] < scores[2.0]  # a loser next to the spike doesn't borrow its score


def test_sideways_backtest_profits_and_matches_paper_accounting():
    h = synthetic_history(60)
    r = run_backtest(h, make_market(), GridSettings(), 400.0, h.start_ms, h.end_ms)
    assert r.error is None
    assert r.round_trips > 100
    assert r.grid_profit > 0
    assert r.equity[-1] > 400
    assert r.stop_losses == 0


def test_crash_backtest_stops_out():
    h = synthetic_history(60, wave_pct=0.005, drift_per_day=-0.01)  # ~-45% over 60 days
    r = run_backtest(h, make_market(), GridSettings(), 400.0, h.start_ms, h.end_ms)
    assert r.stop_losses == 1  # stays stopped by default
    assert r.equity[-1] < 400
    assert r.equity[-1] > r.buy_hold[-1]  # but loses far less than holding


def test_report_embeds_data_safely():
    html = render_report({"x": "</script><b>"}, standalone=True)
    assert html.startswith("<!doctype html>")
    assert "</script><b>" not in html
    assert "<\\/script><b>" in html
    assert not render_report({}, standalone=False).startswith("<!doctype")


def test_trend_filter_backtest_avoids_downtrend():
    h = synthetic_history(200, wave_pct=0.01, drift_per_day=-0.004)  # slow grind down
    market = make_market()
    plain = run_backtest(h, market, GridSettings(restart_after_stop_hours=24), 400.0, h.start_ms, h.end_ms)
    filtered = run_backtest(
        h, market, GridSettings(restart_after_stop_hours=24, trend={"enabled": True, "sma_days": 50, "on_downtrend": "exit"}),
        400.0, h.start_ms, h.end_ms,
    )
    assert filtered.equity[-1] > plain.equity[-1]
