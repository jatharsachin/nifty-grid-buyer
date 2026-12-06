"""Replay recorded market data through the full strategy.

    python -m src.backtest.replay --from YYYY-MM-DD --to YYYY-MM-DD

Reads ``runtime/recordings/<date>/`` and writes the same report format as the
backtest.  It includes the recorded PCR, writer-trap, spread and IV data.
"""

from __future__ import annotations

import argparse
import csv
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from ..config import ensure_ist, load_config
from ..oi_tracker import StrikeOI
from .models import DayData, MinuteBar
from .run import run_and_report

_MONTHS = {
    "JAN": 1, "FEB": 2, "MAR": 3, "APR": 4, "MAY": 5, "JUN": 6,
    "JUL": 7, "AUG": 8, "SEP": 9, "OCT": 10, "NOV": 11, "DEC": 12,
}


def _read_csv(path: Path) -> list[dict[str, str]]:
    if not path.exists():
        return []
    with path.open(encoding="utf-8", newline="") as handle:
        return list(csv.DictReader(handle))


def _number(value: Any) -> float | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        return float(text)
    except ValueError:
        return None


def _expiry_from_symbol(symbol: str) -> date | None:
    text = str(symbol).upper()
    if not text.startswith("NIFTY") or len(text) < 13:
        return None
    month = text[7:10]
    if month not in _MONTHS:
        return None
    try:
        return date(2000 + int(text[10:12]), _MONTHS[month], int(text[5:7]))
    except ValueError:
        return None


def _aggregate(rows: list[tuple[datetime, dict[str, str]]]) -> list[MinuteBar]:
    buckets: dict[datetime, list[tuple[datetime, dict[str, str]]]] = {}
    for timestamp, row in rows:
        minute = timestamp.replace(second=0, microsecond=0)
        buckets.setdefault(minute, []).append((timestamp, row))
    bars: list[MinuteBar] = []
    for minute in sorted(buckets):
        ordered = [row for _, row in sorted(buckets[minute], key=lambda item: item[0])]
        prices = [value for value in (_number(row.get("ltp")) for row in ordered) if value]
        if not prices:
            continue
        bids = [value for value in (_number(row.get("bid")) for row in ordered) if value]
        asks = [value for value in (_number(row.get("ask")) for row in ordered) if value]
        bars.append(
            MinuteBar(
                timestamp=minute,
                open=prices[0],
                high=max(prices),
                low=min(prices),
                close=prices[-1],
                volume=float(len(prices)),
                bid=bids[-1] if bids else None,
                ask=asks[-1] if asks else None,
            )
        )
    return bars


def load_recording_day(base_dir: Path, trade_date: date) -> DayData | None:
    directory = Path(base_dir) / trade_date.isoformat()
    if not directory.exists():
        return None
    groups: dict[tuple, list[tuple[datetime, dict[str, str]]]] = {}
    for row in _read_csv(directory / "ticks.csv"):
        try:
            timestamp = ensure_ist(datetime.fromisoformat(row["timestamp"]))
        except (KeyError, ValueError):
            continue
        kind = str(row.get("kind", "")).lower()
        if kind in {"fut", "spot", "vix"}:
            key: tuple = (kind,)
        elif kind == "option":
            strike = _number(row.get("strike"))
            option_type = str(row.get("option_type", "")).upper()
            if strike is None or option_type not in {"CE", "PE"}:
                continue
            key = ("option", strike, option_type)
        else:
            continue
        groups.setdefault(key, []).append((timestamp, row))

    day = DayData(trade_date=trade_date)
    for key, rows in groups.items():
        bars = _aggregate(rows)
        if key[0] == "fut":
            day.fut = bars
        elif key[0] == "spot":
            day.spot = bars
        elif key[0] == "vix":
            day.vix = bars
        else:
            day.options[(key[1], key[2])] = bars

    option_expiry: date | None = None
    for row in _read_csv(directory / "ticks.csv"):
        if str(row.get("kind", "")).lower() != "option":
            continue
        option_expiry = _expiry_from_symbol(row.get("symbol", ""))
        if option_expiry is not None:
            break
    day.option_expiry = option_expiry

    by_time: dict[str, list[dict[str, str]]] = {}
    for row in _read_csv(directory / "oi.csv"):
        by_time.setdefault(str(row.get("timestamp", "")), []).append(row)
    for timestamp, rows in sorted(by_time.items()):
        try:
            moment = ensure_ist(datetime.fromisoformat(timestamp))
        except ValueError:
            continue
        strikes = tuple(
            StrikeOI(
                float(row["strike"]),
                float(row["ce_oi"]),
                float(row["pe_oi"]),
            )
            for row in rows
            if _number(row.get("strike")) is not None
        )
        atm = _number(rows[0].get("atm_strike")) if rows else None
        if strikes and atm is not None:
            day.oi_polls.append((moment, strikes, atm))

    for row in _read_csv(directory / "iv.csv"):
        try:
            moment = ensure_ist(datetime.fromisoformat(row["timestamp"]))
            value = float(row["iv"])
        except (KeyError, ValueError):
            continue
        day.iv_samples.append((moment, str(row.get("symbol", "")), value))
    return day if day.has_data else None


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Replay recorded NIFTY market data")
    parser.add_argument("--from", dest="start", required=True, help="first date YYYY-MM-DD")
    parser.add_argument("--to", dest="end", required=True, help="last date YYYY-MM-DD")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    start = date.fromisoformat(args.start)
    end = date.fromisoformat(args.end)
    config = load_config()
    root = config.env.project_root
    recordings = root / "runtime" / "recordings"
    days = []
    current = start
    while current <= end:
        day = load_recording_day(recordings, current)
        if day is not None:
            days.append(day)
        current += timedelta(days=1)
    if not days:
        print("No recorded data for the requested range.")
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
