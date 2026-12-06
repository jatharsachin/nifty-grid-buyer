"""Backtest CLI.

    python -m src.backtest.run --from YYYY-MM-DD --to YYYY-MM-DD

Reads cached data from ``runtime/backtest/data`` and writes the report to
``runtime/backtest``.  It never touches live state, journals or logs.
"""

from __future__ import annotations

import argparse
import time
from datetime import date
from pathlib import Path
from typing import Any, Callable

from ..config import StrategyConfig, load_config
from .engine import BacktestOptions, run_backtest
from .models import BacktestResult, DayData, DayResult
from .report import CAVEAT, write_report
from .storage import load_cached_days


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Offline NIFTY backtest")
    parser.add_argument("--from", dest="start", required=True, help="first date YYYY-MM-DD")
    parser.add_argument("--to", dest="end", required=True, help="last date YYYY-MM-DD")
    return parser.parse_args(argv)


def options_from_strategy(
    strategy: StrategyConfig,
    *,
    current_master_lot: int | None = None,
    warn: Callable[[str], None] | None = None,
) -> BacktestOptions:
    return BacktestOptions(
        lot_size=int(strategy.backtest_lot_size),
        cost_per_order=float(strategy.backtest_cost_per_order_rs),
        charges_pct=float(strategy.backtest_charges_pct),
        entry_buffer_pct=float(strategy.limit_buffer_pct),
        current_master_lot_size=current_master_lot,
        warn=warn,
    )


def format_progress_line(index: int, total: int, day: DayResult) -> str:
    counters = day.counters or {}
    return (
        f"[{index}/{total}] {day.trade_date.isoformat()}  "
        f"setups {counters.get('setups_armed_today', 0)}  "
        f"entries {counters.get('entries_taken_today', 0)}  "
        f"day P&L {day.net_pnl:,.0f}"
    )


def print_summary(result: BacktestResult, *, csv_path: Path, md_path: Path) -> None:
    summary = result.summary
    print(CAVEAT)
    print(
        f"trades={summary['trades']} net_pnl={summary['net_pnl']:.2f} "
        f"win_rate={summary['win_rate']:.2%} max_drawdown={summary['max_drawdown']:.2f}"
    )
    lot_sources = summary.get("lot_size_sources") or {}
    if lot_sources:
        print(
            "Lot size sources: "
            + ", ".join(f"{name}={count}" for name, count in sorted(lot_sources.items()))
        )
    print(f"report: {csv_path}")
    print(f"report: {md_path}")


def run_and_report(
    days: list[DayData],
    strategy: StrategyConfig,
    *,
    start: date,
    end: date,
    output_dir: Path,
    warn: Callable[[str], None] | None = None,
    progress: Callable[[int, int, DayResult], None] | None = None,
) -> BacktestResult:
    # The most recent cached master value stands in for the currently listed
    # NIFTY options when an individual date has no lot size of its own.
    current_master_lot = next(
        (day.lot_size for day in reversed(days) if day.lot_size), None
    )
    printer = progress or (
        lambda index, total, day: print(format_progress_line(index, total, day))
    )
    started = time.perf_counter()
    result = run_backtest(
        days,
        strategy,
        options=options_from_strategy(
            strategy,
            current_master_lot=current_master_lot,
            warn=warn,
        ),
        progress=printer,
    )
    elapsed = time.perf_counter() - started
    csv_path, md_path = write_report(
        result, start=start, end=end, output_dir=output_dir
    )
    print_summary(result, csv_path=csv_path, md_path=md_path)
    print(f"Backtest finished in {elapsed:.1f}s")
    return result


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    start = date.fromisoformat(args.start)
    end = date.fromisoformat(args.end)
    config = load_config()
    root = config.env.project_root
    days = load_cached_days(root / "runtime" / "backtest" / "data", start, end)
    if not days:
        print("No cached data for the requested range; run src.backtest.download first.")
        return 1
    run_and_report(
        days,
        config.strategy,
        start=start,
        end=end,
        output_dir=root / "runtime" / "backtest",
        warn=lambda message: print(f"WARNING: {message}"),
    )
    return 0


if __name__ == "__main__":  # pragma: no cover - CLI
    raise SystemExit(main())
