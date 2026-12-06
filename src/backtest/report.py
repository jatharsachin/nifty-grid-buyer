"""Backtest report writer (CSV + Markdown)."""

from __future__ import annotations

import csv
from datetime import date
from pathlib import Path
from typing import Any

from .models import BacktestResult

CAVEAT = (
    "PCR and writer-trap not tested (no historical OI). "
    "Synthetic premiums are estimates."
)

TRADE_COLUMNS = (
    "date",
    "direction",
    "strike",
    "premium_source",
    "entry_time",
    "entry_price",
    "exit_time",
    "exit_price",
    "lots",
    "stages",
    "exit_reason",
    "gross_pnl",
    "net_pnl",
    "costs",
    "charges",
    "score",
    "points",
    "assumed_spread",
)


def _unique_path(path: Path) -> Path:
    if not path.exists():
        return path
    for index in range(1, 1000):
        candidate = path.with_name(f"{path.stem}_{index}{path.suffix}")
        if not candidate.exists():
            return candidate
    raise RuntimeError(f"Could not find a free report name for {path}")


def write_report(
    result: BacktestResult,
    *,
    start: date,
    end: date,
    output_dir: Path,
) -> tuple[Path, Path]:
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    csv_path = _unique_path(output_dir / f"report_{start}_{end}.csv")
    md_path = _unique_path(output_dir / f"report_{start}_{end}.md")

    with csv_path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=TRADE_COLUMNS)
        writer.writeheader()
        for trade in result.trades:
            writer.writerow(trade.to_row())

    md_path.write_text(
        _markdown(result, start=start, end=end), encoding="utf-8"
    )
    return csv_path, md_path


def _markdown(result: BacktestResult, *, start: date, end: date) -> str:
    summary = result.summary
    lines = [
        f"# Backtest report {start} to {end}",
        "",
        f"> **Caveat:** {CAVEAT}",
        "",
        "## Summary",
        "",
        "| Metric | Value |",
        "|---|---|",
    ]
    for key in (
        "trading_days",
        "zero_trade_days",
        "fut_proxy_days",
        "no_fut_days",
        "setups_armed",
        "setups_expired_unused",
        "anti_chase_blocks",
        "breakouts",
        "entries",
        "trades",
        "win_rate",
        "t1_to_t2_pct",
        "t1_to_t3_pct",
        "initial_sl_rate",
        "average_win",
        "average_loss",
        "gross_pnl",
        "net_pnl",
        "max_drawdown",
        "longest_losing_streak",
    ):
        lines.append(f"| {key} | {_format(summary.get(key))} |")
    worst = summary.get("worst_day")
    lines.append(f"| worst_day | {_format(worst)} |")
    lines.extend(["", "## By premium source", "", "| Source | Trades | Net P&L |", "|---|---:|---:|"])
    for source, values in sorted((summary.get("by_premium_source") or {}).items()):
        lines.append(f"| {source} | {values['trades']} | {values['net_pnl']:.2f} |")
    lines.extend(["", "## Top reject reasons", ""])
    reasons = summary.get("top_reject_reasons") or []
    if reasons:
        for label, count in reasons:
            lines.append(f"- {label}: {count}")
    else:
        lines.append("- none")
    lines.extend(
        [
            "",
            "## Trades",
            "",
            "| Date | Dir | Strike | Source | Entry | Exit | Lots | Stages | Reason | Gross | Net | Score | Points |",
            "|---|---|---:|---|---|---|---:|---|---|---:|---:|---:|---|",
        ]
    )
    for trade in result.trades:
        lines.append(
            "| {date} | {direction} | {strike:g} | {source} | {entry_price:.2f} | "
            "{exit_price:.2f} | {lots} | {stages} | {reason} | {gross:.2f} | "
            "{net:.2f} | {score} | {points} |".format(
                date=trade.trade_date,
                direction=trade.direction,
                strike=trade.strike,
                source=trade.premium_source,
                entry_price=trade.entry_price,
                exit_price=trade.exit_price,
                lots=trade.lots,
                stages=",".join(trade.stages),
                reason=trade.exit_reason,
                gross=trade.gross_pnl,
                net=trade.net_pnl,
                score=trade.score,
                points=",".join(k for k, v in trade.points.items() if v),
            )
        )
    lines.append("")
    return "\n".join(lines)


def _format(value: Any) -> str:
    if isinstance(value, float):
        return f"{value:.4f}"
    if value is None:
        return "-"
    return str(value)
