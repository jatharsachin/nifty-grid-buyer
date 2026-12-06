"""CSV storage for cached backtest data and recorded market data.

Every writer creates new files or appends; an existing data file is never
overwritten.
"""

from __future__ import annotations

import csv
import json
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Iterable, Mapping

from ..config import ensure_ist
from .models import DayData, MinuteBar

BAR_COLUMNS = (
    "timestamp",
    "open",
    "high",
    "low",
    "close",
    "volume",
    "bid",
    "ask",
)


def _number(value: Any) -> float | None:
    if value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number != number or number in (float("inf"), float("-inf")):
        return None
    return number


def bar_from_mapping(row: Mapping[str, Any]) -> MinuteBar:
    timestamp = ensure_ist(datetime.fromisoformat(str(row["timestamp"])))
    return MinuteBar(
        timestamp=timestamp,
        open=float(row["open"]),
        high=float(row["high"]),
        low=float(row["low"]),
        close=float(row["close"]),
        volume=float(row.get("volume") or 0.0),
        bid=_number(row.get("bid")),
        ask=_number(row.get("ask")),
    )


def write_bars(path: Path, bars: Iterable[MinuteBar]) -> bool:
    """Write bars to a new CSV. Returns False when the file already exists."""

    path = Path(path)
    if path.exists():
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=BAR_COLUMNS)
        writer.writeheader()
        for bar in bars:
            writer.writerow(
                {
                    "timestamp": bar.timestamp.isoformat(),
                    "open": bar.open,
                    "high": bar.high,
                    "low": bar.low,
                    "close": bar.close,
                    "volume": bar.volume,
                    "bid": "" if bar.bid is None else bar.bid,
                    "ask": "" if bar.ask is None else bar.ask,
                }
            )
    return True


def read_bars(path: Path) -> list[MinuteBar]:
    path = Path(path)
    if not path.exists():
        return []
    with path.open(encoding="utf-8", newline="") as handle:
        return [bar_from_mapping(row) for row in csv.DictReader(handle)]


def write_coverage(path: Path, coverage: Mapping[str, Any]) -> bool:
    path = Path(path)
    if path.exists():
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(dict(coverage), indent=2, default=str), encoding="utf-8")
    return True


def read_coverage(path: Path) -> dict[str, Any]:
    path = Path(path)
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def load_cached_day(directory: Path, trade_date: date) -> DayData | None:
    """Load one cached date directory into a DayData, or None when empty."""

    directory = Path(directory)
    coverage = read_coverage(directory / "coverage.json")
    day = DayData(
        trade_date=trade_date,
        fut=read_bars(directory / "fut.csv"),
        spot=read_bars(directory / "spot.csv"),
        vix=read_bars(directory / "vix.csv"),
        option_expiry=_coerce_date(coverage.get("option_expiry")),
        lot_size=(
            int(coverage["lot_size"]) if coverage.get("lot_size") else None
        ),
        fut_proxy=str(coverage.get("fut_proxy") or ""),
    )
    for path in sorted(directory.glob("opt_*.csv")):
        parts = path.stem.split("_")
        if len(parts) != 3:
            continue
        try:
            key = (float(parts[1]), parts[2].upper())
        except ValueError:
            continue
        day.options[key] = read_bars(path)
    return day if day.has_data else None


def load_cached_days(root: Path, start: date, end: date) -> list[DayData]:
    days: list[DayData] = []
    root = Path(root)
    if not root.exists():
        return days
    for directory in sorted(root.iterdir()):
        if not directory.is_dir():
            continue
        try:
            trade_date = date.fromisoformat(directory.name)
        except ValueError:
            continue
        if not (start <= trade_date <= end):
            continue
        day = load_cached_day(directory, trade_date)
        if day is not None:
            days.append(day)
    return days


def _coerce_date(value: Any) -> date | None:
    if value is None:
        return None
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value))
    except ValueError:
        return None


def date_range(start: date, end: date) -> list[date]:
    if end < start:
        raise ValueError("--to must be on or after --from")
    return [start + timedelta(days=index) for index in range((end - start).days + 1)]
