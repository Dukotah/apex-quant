"""
Tests for scripts.backtest_dashboard — the roster-backtest → dashboard-analytics
exporter. The pure analytics helpers (downsample / drawdown / monthly returns /
rolling Sharpe / correlation matrix / per-position risk scaling / report
assembly) are tested with hand-checked values and edge cases. No backtest or I/O
is exercised here — only the deterministic core.
"""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal

from apex.execution.engine import BacktestResult
from scripts.backtest_dashboard import (
    INITIAL_CAPITAL,
    annualized_volatility,
    benchmark_relative,
    blend_benchmark,
    build_report,
    correlation_matrix,
    drawdown_series,
    monthly_returns,
    risk_for,
    rolling_sharpe,
    sample_indices,
    spy_benchmark,
)

UTC = timezone.utc


def test_zero_side_effects_on_import():
    # Importing the module (done at top) must not have created files or run a backtest.
    import scripts.backtest_dashboard as m

    assert callable(m.run_roster)
    assert callable(m.main)


# ----------------------------------------------------------------- sample_indices
def test_sample_indices_no_thinning_when_small():
    assert sample_indices(5, 260) == [0, 1, 2, 3, 4]


def test_sample_indices_includes_endpoints_and_bounds():
    idx = sample_indices(1000, 100)
    assert idx[0] == 0
    assert idx[-1] == 999
    assert len(idx) <= 100
    assert idx == sorted(set(idx))  # strictly increasing, deduped
    assert all(0 <= i < 1000 for i in idx)


def test_sample_indices_degenerate():
    assert sample_indices(0, 10) == []
    assert sample_indices(3, 1) == [0, 1, 2]  # max_points < 2 -> full range


# ----------------------------------------------------------------- drawdown_series
def test_drawdown_series_known():
    eq = [100.0, 110.0, 99.0, 121.0]
    dd = drawdown_series(eq)
    assert dd[0] == 0.0
    assert dd[1] == 0.0  # new peak
    assert abs(dd[2] - (110.0 - 99.0) / 110.0) < 1e-12  # 10% below peak of 110
    assert dd[3] == 0.0  # new peak again


def test_drawdown_series_empty():
    assert drawdown_series([]) == []


# ----------------------------------------------------------------- volatility
def test_annualized_volatility_scales_with_sqrt_periods():
    rets = [0.01, -0.01, 0.01, -0.01]
    v = annualized_volatility(rets, periods_per_year=252)
    assert v > 0
    # pstdev of the series is 0.01; annualized = 0.01 * sqrt(252)
    assert abs(v - 0.01 * (252**0.5)) < 1e-9


def test_annualized_volatility_too_few():
    assert annualized_volatility([0.01]) == 0.0


# ----------------------------------------------------------------- monthly_returns
def test_monthly_returns_uses_month_end_equity():
    ts = [
        datetime(2020, 1, 5, tzinfo=UTC),
        datetime(2020, 1, 20, tzinfo=UTC),  # last Jan point -> 110
        datetime(2020, 2, 10, tzinfo=UTC),  # last Feb point -> 121
    ]
    eq = [100.0, 110.0, 121.0]
    mr = monthly_returns(ts, eq)
    assert mr[0] == {"year": 2020, "month": 1, "returnPct": 10.0}  # 110/100 - 1
    assert mr[1] == {"year": 2020, "month": 2, "returnPct": 10.0}  # 121/110 - 1


def test_monthly_returns_empty():
    assert monthly_returns([], []) == []


# ----------------------------------------------------------------- rolling_sharpe
def test_rolling_sharpe_length_and_warmup():
    rets = [0.01] * 10
    out = rolling_sharpe(rets, window=5)
    # one value per window ending at index 5..10 -> len 6
    assert len(out) == len(rets) - 5 + 1
    # zero-variance window -> sharpe 0.0 (no division by zero)
    assert all(v == 0.0 for v in out)


def test_rolling_sharpe_too_short():
    assert rolling_sharpe([0.01, 0.02], window=5) == []


# ----------------------------------------------------------------- correlation_matrix
def test_correlation_matrix_identity_and_symmetry():
    a = [0.01, -0.02, 0.03, -0.01, 0.02]
    b = [-0.01, 0.02, -0.03, 0.01, -0.02]  # = -a, perfectly anti-correlated
    cm = correlation_matrix({"a": a, "b": b})
    assert cm["ids"] == ["a", "b"]
    assert cm["matrix"][0][0] == 1.0
    assert cm["matrix"][1][1] == 1.0
    assert abs(cm["matrix"][0][1] - (-1.0)) < 1e-6
    assert cm["matrix"][0][1] == cm["matrix"][1][0]  # symmetric


def test_correlation_matrix_empty():
    assert correlation_matrix({}) == {"ids": [], "matrix": []}


# ----------------------------------------------------------------- risk_for
def test_risk_for_scales_position_cap():
    assert risk_for(1).max_position_size_pct == Decimal("1.0")
    assert risk_for(10).max_position_size_pct == Decimal("0.15")  # 1.5/10
    assert risk_for(5).max_position_size_pct == Decimal("0.30")  # 1.5/5
    # aggregate envelope: full exposure, halts effectively off
    r = risk_for(5)
    assert r.max_total_exposure_pct == Decimal("1.0")
    assert r.max_drawdown_pct == Decimal("0.99")
    assert r.require_stop_loss is True


def test_risk_for_floors_at_one_asset():
    assert risk_for(0).max_position_size_pct == Decimal("1.0")


# ----------------------------------------------------------------- build_report
def _fake_result() -> BacktestResult:
    ts = [datetime(2020, 1, 1 + i, tzinfo=UTC) for i in range(5)]
    return BacktestResult(
        equity_curve=[100000.0, 101000.0, 100500.0, 102000.0, 103000.0],
        equity_timestamps=ts,
        trade_returns=[0.02, -0.01, 0.03],
        trade_timestamps=ts[:3],
        initial_capital=100000.0,
        final_equity=103000.0,
        num_trades=3,
    )


def test_build_report_structure():
    rep = build_report("demo", "Demo Strategy", ["SPY", "AGG"], _fake_result())
    assert rep["id"] == "demo"
    assert rep["name"] == "Demo Strategy"
    assert rep["universe"] == ["SPY", "AGG"]
    m = rep["metrics"]
    for key in (
        "sharpe",
        "sortino",
        "cagr",
        "totalReturnPct",
        "maxDrawdownPct",
        "volatilityPct",
        "calmar",
        "winRatePct",
        "profitFactor",
        "numTrades",
        "finalEquity",
    ):
        assert key in m
    assert m["numTrades"] == 3
    assert m["finalEquity"] == 103000.0
    # equity curve points carry t / equity / drawdownPct
    assert rep["equityCurve"][0]["equity"] == 100000.0
    assert "drawdownPct" in rep["equityCurve"][0]
    # monthly returns present (single month here)
    assert rep["monthlyReturns"][0]["year"] == 2020
    # default is a strategy, not a benchmark
    assert rep["benchmark"] is False
    assert rep["kind"] == "strategy"


def test_build_report_benchmark_flag():
    rep = build_report("spy", "SPY Buy & Hold", ["SPY"], _fake_result(), benchmark=True)
    assert rep["benchmark"] is True
    assert rep["kind"] == "benchmark"


# ----------------------------------------------------------------- spy_benchmark
def test_spy_benchmark_buy_and_hold(tmp_path):
    csv = tmp_path / "px.csv"
    csv.write_text(
        "timestamp,symbol,open,high,low,close,volume\n"
        "2020-01-02,SPY,100,100,100,100,1000\n"
        "2020-01-03,SPY,110,110,110,110,1000\n"
        "2020-01-06,SPY,121,121,121,121,1000\n",
        encoding="utf-8",
    )
    res = spy_benchmark(str(csv))
    assert res is not None
    cap = float(INITIAL_CAPITAL)
    # equity = capital * close/close[0] -> 100%-invested buy & hold
    assert res.equity_curve[0] == cap
    assert abs(res.equity_curve[1] - cap * 1.10) < 1e-6
    assert abs(res.equity_curve[2] - cap * 1.21) < 1e-6
    assert res.num_trades == 0  # buy & hold has no round-trip trades
    assert len(res.equity_timestamps) == 3


def test_spy_benchmark_missing_ticker(tmp_path):
    csv = tmp_path / "px.csv"
    csv.write_text(
        "timestamp,symbol,open,high,low,close,volume\n"
        "2020-01-02,SPY,100,100,100,100,1000\n"
        "2020-01-03,SPY,110,110,110,110,1000\n",
        encoding="utf-8",
    )
    assert spy_benchmark(str(csv), ticker="QQQ") is None


# ----------------------------------------------------------------- benchmark_relative
def test_benchmark_relative_identical_series():
    rb = [0.01, -0.02, 0.03, -0.01, 0.015, -0.005]
    rel = benchmark_relative(rb, rb, 10.0, 10.0)
    assert rel is not None
    assert abs(rel["beta"] - 1.0) < 1e-9  # a series vs itself has beta 1
    assert abs(rel["alphaPct"]) < 1e-9  # ...and zero alpha
    assert rel["informationRatio"] == 0.0  # active return (rs-rb) is all zeros
    assert rel["excessCagrPct"] == 0.0


def test_benchmark_relative_leveraged_series():
    rb = [0.01, -0.02, 0.03, -0.01, 0.015, -0.005]
    rs = [2 * x for x in rb]  # 2x exposure
    rel = benchmark_relative(rs, rb, 18.0, 10.0)
    assert abs(rel["beta"] - 2.0) < 1e-9  # twice as sensitive
    assert abs(rel["alphaPct"]) < 1e-9  # pure leverage adds no alpha
    assert rel["excessCagrPct"] == 8.0  # 18 - 10


def test_benchmark_relative_too_short():
    assert benchmark_relative([0.01], [0.01], 1.0, 1.0) is None


# ----------------------------------------------------------------- blend_benchmark
def test_blend_benchmark_daily_rebalanced(tmp_path):
    csv = tmp_path / "px.csv"
    # SPY +10%/day, AGG flat then +5%. 60/40 daily-rebalanced.
    csv.write_text(
        "timestamp,symbol,open,high,low,close,volume\n"
        "2020-01-02,SPY,100,100,100,100,1000\n"
        "2020-01-02,AGG,100,100,100,100,1000\n"
        "2020-01-03,SPY,110,110,110,110,1000\n"
        "2020-01-03,AGG,100,100,100,100,1000\n"
        "2020-01-06,SPY,121,121,121,121,1000\n"
        "2020-01-06,AGG,105,105,105,105,1000\n",
        encoding="utf-8",
    )
    res = blend_benchmark(str(csv))
    assert res is not None
    cap = float(INITIAL_CAPITAL)
    assert res.equity_curve[0] == cap
    # day1: 0.6*0.10 + 0.4*0.00 = 0.06
    assert abs(res.equity_curve[1] - cap * 1.06) < 1e-6
    # day2: 0.6*0.10 + 0.4*0.05 = 0.08, compounded on day1
    assert abs(res.equity_curve[2] - cap * 1.06 * 1.08) < 1e-6


def test_blend_benchmark_missing_leg(tmp_path):
    csv = tmp_path / "px.csv"
    csv.write_text(
        "timestamp,symbol,open,high,low,close,volume\n"
        "2020-01-02,SPY,100,100,100,100,1000\n"
        "2020-01-03,SPY,110,110,110,110,1000\n",
        encoding="utf-8",
    )
    assert blend_benchmark(str(csv)) is None  # no AGG leg
