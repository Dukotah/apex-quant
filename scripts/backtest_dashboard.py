"""
scripts/backtest_dashboard.py
=============================
Backtest the full experiment roster on real historical data and emit a rich
analytics JSON the apex-trader dashboard renders: per-strategy equity curve,
drawdown, rolling Sharpe, monthly returns, a headline metric block, and a
cross-strategy daily-return correlation matrix.

This is the "show me every strategy's potential" surface — backtest *evidence*
(years of history), NOT the few-days-old forward paper books. It imports the
SAME strategies the multi-book harness forward-tests
(``scripts.run_experiments.default_experiments``) so the leaderboard matches the
books, replays each over ``data/real/roster.csv`` through the deterministic
backtester, and writes ``state/backtests.json``.

It is read-only w.r.t. the live trading path: simulated backtests only, no
broker, no live state touched. Backtests use a permissive evaluation envelope
(``BACKTEST_RISK`` — drawdown halt off) so a strategy runs the full window and
its true shape is visible, exactly like ``scripts/value_vs_trend`` and
``scripts/portfolio``.

Run:
    python -m scripts.backtest_dashboard [data/real/roster.csv] [--out state/backtests.json]

The analytics helpers (``sample_indices`` / ``drawdown_series`` /
``monthly_returns`` / ``rolling_sharpe`` / ``correlation_matrix`` /
``build_report``) are pure and deterministic — no I/O, no clock, no RNG — and
are tested in ``tests/test_backtest_dashboard.py``. Only ``main`` touches disk.
"""

from __future__ import annotations

import argparse
import json
import logging
import statistics
import sys
from collections import OrderedDict
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Dict, List, Mapping, Optional, Sequence

from apex.core.models import AssetClass, Symbol
from apex.data.historical_feed import HistoricalDataFeed
from apex.execution.engine import BacktestResult
from apex.risk.risk_manager import RiskConfig
from apex.validation import metrics

logger = logging.getLogger(__name__)

# Permissive "show full potential" evaluation envelope — mirrors
# scripts/portfolio.SLEEVE_RISK: full capital, drawdown/daily-loss halts OFF so a
# strategy replays the whole window instead of hard-halting in the first selloff.
# This is a BACKTEST-ONLY config; the live path uses the strict EXPERIMENT_RISK.


def risk_for(n_assets: int) -> RiskConfig:
    """
    Backtest evaluation envelope, with the per-position cap scaled to the universe
    size so a multi-sleeve book deploys ACROSS its names instead of concentrating
    100% in one (which inflates drawdown and misrepresents the strategy). Aggregate
    exposure is full (1.0); drawdown/daily-loss halts are OFF so the whole window
    replays. Mirrors how value_vs_trend sized trend (0.16) vs top-3 value (0.34).

    cap = min(1.0, 1.5 / n) — a touch of headroom above equal-weight (1/n) so the
    strategy's own conviction/inverse-vol sizing has room to tilt. n=1 -> 1.0
    (single-name books deploy fully); n=10 -> 0.15.
    """
    n = max(1, n_assets)
    cap = min(Decimal("1.0"), (Decimal("1.5") / Decimal(n)).quantize(Decimal("0.01")))
    return RiskConfig(
        max_position_size_pct=cap,
        max_total_exposure_pct=Decimal("1.0"),
        max_leverage=Decimal("1.0"),
        max_drawdown_pct=Decimal("0.99"),
        max_daily_loss_pct=Decimal("0.99"),
        require_stop_loss=True,
    )


# Default envelope (single-name sizing) — kept for reference/tests.
BACKTEST_RISK = risk_for(1)

INITIAL_CAPITAL = Decimal("100000")
ROLLING_WINDOW = 63  # ~3 trading months for the rolling-Sharpe series
MAX_CURVE_POINTS = 260  # downsample target for charts (≈1y of daily points)


# ----------------------------------------------------------------------------
# Pure analytics helpers (no I/O — tested directly)
# ----------------------------------------------------------------------------
def sample_indices(n: int, max_points: int) -> List[int]:
    """
    Evenly-spaced indices into a length-``n`` sequence, always including the
    first and last point. Used to downsample curves for the wire without
    distorting their shape. Returns ``list(range(n))`` when no thinning needed.
    """
    if n <= 0:
        return []
    if max_points < 2 or n <= max_points:
        return list(range(n))
    step = (n - 1) / (max_points - 1)
    idx = {int(round(i * step)) for i in range(max_points)}
    idx.add(0)
    idx.add(n - 1)
    return sorted(idx)


def drawdown_series(equity: Sequence[float]) -> List[float]:
    """Per-point drawdown as a positive fraction (0.25 = 25% below the peak)."""
    out: List[float] = []
    peak = equity[0] if equity else 0.0
    for v in equity:
        if v > peak:
            peak = v
        out.append((peak - v) / peak if peak > 0 else 0.0)
    return out


def annualized_volatility(returns: Sequence[float], periods_per_year: int = 252) -> float:
    """Annualized standard deviation of period returns, as a fraction."""
    if len(returns) < 2:
        return 0.0
    return statistics.pstdev(returns) * (periods_per_year**0.5)


def benchmark_relative(
    strat_rets: Sequence[float],
    bench_rets: Sequence[float],
    strat_cagr_pct: float,
    bench_cagr_pct: float,
) -> Optional[Dict[str, float]]:
    """
    How a strategy stacks up against the benchmark (SPY) — the bar that actually
    matters. All vs the daily benchmark return series (rf = 0):

      - beta:   sensitivity to the benchmark  = cov(rs, rb) / var(rb)
      - alphaPct: annualized Jensen's alpha    = (mean(rs) - beta*mean(rb)) * 252
                  (return above what the beta exposure alone would earn)
      - informationRatio: skill per unit of active risk = Sharpe of (rs - rb)
      - excessCagrPct: plain CAGR edge over the benchmark (strat - bench)

    Aligned on the common (tail) length. None if too short.
    """
    n = min(len(strat_rets), len(bench_rets))
    if n < 2:
        return None
    rs = list(strat_rets)[-n:]
    rb = list(bench_rets)[-n:]
    mean_s = statistics.fmean(rs)
    mean_b = statistics.fmean(rb)
    var_b = statistics.pvariance(rb, mu=mean_b)
    cov = sum((a - mean_s) * (b - mean_b) for a, b in zip(rs, rb)) / n
    beta = cov / var_b if var_b else 0.0
    alpha_daily = mean_s - beta * mean_b
    active = [a - b for a, b in zip(rs, rb)]
    return {
        "beta": round(beta, 4),
        "alphaPct": round(alpha_daily * 252 * 100.0, 4),
        "informationRatio": round(metrics.sharpe_ratio(active), 4),
        "excessCagrPct": round(strat_cagr_pct - bench_cagr_pct, 4),
    }


def monthly_returns(
    timestamps: Sequence[datetime], equity: Sequence[float]
) -> List[Dict[str, float]]:
    """
    Calendar-month returns from month-end equity. The first month is measured
    against the opening equity. Returns ``[{year, month, returnPct}, ...]``
    oldest-first.
    """
    if not equity:
        return []
    month_end: "OrderedDict[tuple[int, int], float]" = OrderedDict()
    for ts, e in zip(timestamps, equity):
        month_end[(ts.year, ts.month)] = e
    out: List[Dict[str, float]] = []
    prev = equity[0]
    for (year, month), e in month_end.items():
        ret = (e / prev - 1.0) if prev else 0.0
        out.append({"year": year, "month": month, "returnPct": round(ret * 100.0, 4)})
        prev = e
    return out


def rolling_sharpe(returns: Sequence[float], window: int = ROLLING_WINDOW) -> List[float]:
    """
    Annualized Sharpe over a trailing ``window`` of returns, one value per
    position from ``window-1`` onward (so element ``i`` of the output ends at
    ``returns[window-1 + i]``). Empty until the window is full.
    """
    if window < 2 or len(returns) < window:
        return []
    return [metrics.sharpe_ratio(returns[i - window : i]) for i in range(window, len(returns) + 1)]


def correlation_matrix(returns_by_id: Mapping[str, Sequence[float]]) -> Dict[str, object]:
    """
    Pairwise Pearson correlation of daily returns across strategies, aligned on
    their common (tail) length. Returns ``{ids: [...], matrix: [[...]]}``.
    """
    ids = list(returns_by_id.keys())
    if not ids:
        return {"ids": [], "matrix": []}
    n = min(len(returns_by_id[i]) for i in ids)
    aligned = {i: list(returns_by_id[i])[-n:] for i in ids}
    matrix = [[round(metrics.correlation(aligned[a], aligned[b]), 4) for b in ids] for a in ids]
    return {"ids": ids, "matrix": matrix}


def build_report(
    book_id: str,
    name: str,
    universe: Sequence[str],
    result: BacktestResult,
    benchmark: bool = False,
    bench_returns: Optional[Sequence[float]] = None,
    bench_cagr_pct: Optional[float] = None,
) -> Dict[str, object]:
    """
    Assemble one strategy's dashboard payload from its BacktestResult. Set
    ``benchmark=True`` for a passive reference line (e.g. SPY buy & hold) so the
    UI can style it distinctly and exclude it from "best strategy" defaults.
    Pass ``bench_returns`` + ``bench_cagr_pct`` (the SPY series) to attach
    ``relativeMetrics`` (alpha/beta/IR/excess) — the "did you beat SPY" block.
    """
    equity = list(result.equity_curve)
    stamps = [t.isoformat() for t in result.equity_timestamps]
    rets = metrics.returns_from_equity(equity)
    dd = drawdown_series(equity)

    # Downsample the daily curve for the wire (shape-preserving).
    idx = sample_indices(len(equity), MAX_CURVE_POINTS)
    curve = [
        {"t": stamps[i], "equity": round(equity[i], 2), "drawdownPct": round(dd[i], 6)} for i in idx
    ]

    # Rolling Sharpe ends at returns[window-1 + k]; that return is dated
    # stamps[window + k] (returns[j] sits between stamps[j] and stamps[j+1]).
    roll = rolling_sharpe(rets)
    roll_stamps = stamps[ROLLING_WINDOW:] if len(stamps) > ROLLING_WINDOW else []
    pairs = list(zip(roll_stamps, roll))
    ridx = sample_indices(len(pairs), MAX_CURVE_POINTS)
    rolling = [{"t": pairs[i][0], "sharpe": round(pairs[i][1], 4)} for i in ridx]

    cagr_pct = round(metrics.annualized_return(equity) * 100.0, 4)
    rel: Optional[Dict[str, float]] = None
    if not benchmark and bench_returns is not None and bench_cagr_pct is not None:
        rel = benchmark_relative(rets, bench_returns, cagr_pct, bench_cagr_pct)

    return {
        "id": book_id,
        "name": name,
        "universe": list(universe),
        "benchmark": bool(benchmark),
        "kind": "benchmark" if benchmark else "strategy",
        "relativeMetrics": rel,
        "metrics": {
            "sharpe": round(metrics.sharpe_ratio(rets), 4),
            "sortino": round(metrics.sortino_ratio(rets), 4),
            "cagr": cagr_pct,
            "totalReturnPct": round(metrics.total_return(equity) * 100.0, 4),
            "maxDrawdownPct": round(metrics.max_drawdown(equity) * 100.0, 4),
            "volatilityPct": round(annualized_volatility(rets) * 100.0, 4),
            "calmar": round(metrics.calmar_ratio(equity), 4),
            "winRatePct": round(metrics.win_rate(result.trade_returns) * 100.0, 4),
            "profitFactor": round(min(metrics.profit_factor(result.trade_returns), 999.0), 4),
            "numTrades": int(result.num_trades),
            "finalEquity": round(float(result.final_equity), 2),
        },
        "equityCurve": curve,
        "rollingSharpe": rolling,
        "monthlyReturns": monthly_returns(result.equity_timestamps, equity),
    }


def spy_benchmark(data_path: str, ticker: str = "SPY") -> Optional[BacktestResult]:
    """
    A passive 100%-invested buy & hold of ``ticker`` over the same window — the
    honest yardstick every strategy must beat. No strategy, no risk sizing, no
    costs: equity[i] = capital * close[i] / close[0]. Returns None if the ticker
    isn't in the data. (Trade-based metrics are N/A for buy & hold; only the
    curve-derived ones — Sharpe/CAGR/maxDD/vol/Calmar — are meaningful.)
    """
    feed = HistoricalDataFeed([Symbol(ticker, AssetClass.ETF)], data_path)
    feed.connect()
    closes: List[float] = []
    stamps = []
    for event in feed.stream():
        if event.bar is not None:
            closes.append(float(event.bar.close))
            stamps.append(event.bar.timestamp)
    feed.disconnect()
    if len(closes) < 2 or closes[0] == 0:
        return None
    cap = float(INITIAL_CAPITAL)
    equity = [cap * (c / closes[0]) for c in closes]
    return BacktestResult(
        equity_curve=equity,
        equity_timestamps=stamps,
        trade_returns=[],
        trade_timestamps=[],
        initial_capital=cap,
        final_equity=equity[-1],
        num_trades=0,
    )


def blend_benchmark(
    data_path: str,
    weights: Sequence[tuple[str, float]] = (("SPY", 0.6), ("AGG", 0.4)),
) -> Optional[BacktestResult]:
    """
    A daily-rebalanced static-weight portfolio (default 60/40 SPY/AGG) — the
    "lazy advisor" yardstick: less drawdown than 100% SPY, still passive, still
    something a real strategy ought to beat. Returns None if any leg is missing.
    """
    closes_by_ticker: Dict[str, Dict[object, float]] = {}
    for ticker, _ in weights:
        feed = HistoricalDataFeed([Symbol(ticker, AssetClass.ETF)], data_path)
        feed.connect()
        d: Dict[object, float] = {}
        for event in feed.stream():
            if event.bar is not None:
                d[event.bar.timestamp] = float(event.bar.close)
        feed.disconnect()
        if len(d) < 2:
            return None
        closes_by_ticker[ticker] = d

    common = sorted(set.intersection(*[set(closes_by_ticker[t].keys()) for t, _ in weights]))
    if len(common) < 2:
        return None

    cap = float(INITIAL_CAPITAL)
    equity = [cap]
    for i in range(1, len(common)):
        port_ret = 0.0
        for ticker, w in weights:
            prev = closes_by_ticker[ticker][common[i - 1]]
            cur = closes_by_ticker[ticker][common[i]]
            if prev:
                port_ret += w * (cur / prev - 1.0)
        equity.append(equity[-1] * (1.0 + port_ret))

    return BacktestResult(
        equity_curve=equity,
        equity_timestamps=list(common),
        trade_returns=[],
        trade_timestamps=[],
        initial_capital=cap,
        final_equity=equity[-1],
        num_trades=0,
    )


# ----------------------------------------------------------------------------
# I/O orchestration
# ----------------------------------------------------------------------------
def _utf8_stdout() -> None:
    try:
        sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[attr-defined]
    except Exception:  # noqa: BLE001
        pass


def run_roster(data_path: str) -> Dict[str, object]:
    """Backtest every roster book over ``data_path`` and assemble the export dict."""
    from apex.backtest.backtester import run_backtest
    from scripts.run_experiments import default_experiments

    reports: List[Dict[str, object]] = []
    returns_by_id: Dict[str, List[float]] = {}
    names: Dict[str, str] = {}
    window_start: Optional[str] = None
    window_end: Optional[str] = None
    trading_days = 0

    # SPY first — it's the bar. Its daily returns + CAGR feed each strategy's
    # relativeMetrics (alpha/beta/IR/excess), i.e. "did you actually beat SPY".
    spy = spy_benchmark(data_path)
    spy_rets: Optional[List[float]] = None
    spy_cagr: Optional[float] = None
    if spy is not None and len(spy.equity_curve) >= 2:
        spy_rets = metrics.returns_from_equity(list(spy.equity_curve))
        spy_cagr = round(metrics.annualized_return(list(spy.equity_curve)) * 100.0, 4)

    for book in default_experiments():
        try:
            strategy = book.make_strategies()[0]
            universe = [s.ticker for s in strategy.symbols]
            feed = HistoricalDataFeed(strategy.symbols, data_path)
            feed.connect()
            events = list(feed.stream())
            feed.disconnect()
            result = run_backtest(
                events, strategy, risk_for(len(universe)), initial_capital=INITIAL_CAPITAL
            )
            if len(result.equity_curve) < 2:
                logger.warning("book %s produced < 2 equity points — skipped", book.id)
                continue
            report = build_report(
                book.id,
                book.name,
                universe,
                result,
                bench_returns=spy_rets,
                bench_cagr_pct=spy_cagr,
            )
            reports.append(report)
            returns_by_id[book.id] = metrics.returns_from_equity(list(result.equity_curve))
            names[book.id] = book.name
            stamps = result.equity_timestamps
            window_start = min(window_start or stamps[0].isoformat(), stamps[0].isoformat())
            window_end = max(window_end or stamps[-1].isoformat(), stamps[-1].isoformat())
            trading_days = max(trading_days, len(result.equity_curve))
            print(
                f"  {book.id:18s} Sharpe {report['metrics']['sharpe']:>6} "
                f"CAGR {report['metrics']['cagr']:>7}%  maxDD {report['metrics']['maxDrawdownPct']:>6}%"
            )
        except Exception as exc:  # noqa: BLE001 — a bad book can't sink the roster
            logger.exception("book %s failed to backtest: %s", book.id, exc)

    # Passive yardsticks every strategy must beat — added to the leaderboard, the
    # overlay, and the correlation matrix (corr-to-SPY is Gauntlet Gate 7). SPY is
    # the headline bar; 60/40 SPY/AGG is the "lazy advisor" bar (less drawdown).
    benches: List[tuple[str, str, list, Optional[BacktestResult]]] = [
        ("spy_buyhold", "SPY Buy & Hold", ["SPY"], spy),
        ("blend_6040", "60/40 SPY/AGG", ["SPY", "AGG"], blend_benchmark(data_path)),
    ]
    for bid, blabel, buniverse, bres in benches:
        if bres is None or len(bres.equity_curve) < 2:
            continue
        report = build_report(bid, blabel, buniverse, bres, benchmark=True)
        reports.append(report)
        returns_by_id[bid] = metrics.returns_from_equity(list(bres.equity_curve))
        names[bid] = blabel
        print(
            f"  {bid:18s} Sharpe {report['metrics']['sharpe']:>6} "
            f"CAGR {report['metrics']['cagr']:>7}%  maxDD {report['metrics']['maxDrawdownPct']:>6}%  <- BENCHMARK"
        )

    # Sort the leaderboard best-Sharpe-first for a sensible default order.
    reports.sort(key=lambda r: r["metrics"]["sharpe"], reverse=True)  # type: ignore[index]

    corr = correlation_matrix(returns_by_id)
    corr["labels"] = [names[i] for i in corr["ids"]]  # type: ignore[index]

    return {
        "generatedAt": datetime.now(timezone.utc).isoformat(),
        "source": "backtest",
        "window": {"start": window_start, "end": window_end, "tradingDays": trading_days},
        "initialCapital": float(INITIAL_CAPITAL),
        "rollingWindow": ROLLING_WINDOW,
        "strategies": reports,
        "correlation": corr,
    }


def main() -> int:
    _utf8_stdout()
    logging.basicConfig(level=logging.WARNING)
    ap = argparse.ArgumentParser(
        description="Backtest the roster and emit dashboard analytics JSON."
    )
    ap.add_argument("data", nargs="?", default="data/real/roster.csv", help="combined OHLCV CSV")
    ap.add_argument("--out", default="state/backtests.json", help="output JSON path")
    args = ap.parse_args()

    if not Path(args.data).exists():
        print(f"error: data file not found: {args.data}", file=sys.stderr)
        print(
            "fetch it first, e.g.:  python -m scripts.fetch_yahoo SPY EFA TLT GLD DBC AGG "
            "XLK XLF XLE XLV XLY XLI XLP XLU XLB --range 15y --out data/real/roster.csv",
            file=sys.stderr,
        )
        return 2

    print(f"Backtesting roster on {args.data} ...")
    payload = run_roster(args.data)
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    print(f"\nWrote {len(payload['strategies'])} strategies -> {out}")  # type: ignore[arg-type]
    return 0


if __name__ == "__main__":
    sys.exit(main())
