"""Historical 1-minute data downloader.

    python -m src.backtest.download --from YYYY-MM-DD --to YYYY-MM-DD

Uses the existing OpenAlgoClient wrapper, caches under
``runtime/backtest/data/<date>/`` and never overwrites an existing file.
"""

from __future__ import annotations

import argparse
import time
from datetime import date
from pathlib import Path
from typing import Any, Callable

from ..config import load_config
from ..instruments import InstrumentMaster
from ..oa_client import OpenAlgoClient
from ..strike_selector import calculate_atm_strike
from ..system_utils import JsonlLogger
from .storage import date_range, read_coverage, write_bars, write_coverage
from .models import MinuteBar

MAX_BACKOFF_SECONDS = 30.0


def _frame_to_bars(frame: Any) -> list[MinuteBar]:
    bars: list[MinuteBar] = []
    try:
        rows = frame.iterrows()
    except AttributeError:
        return bars
    for timestamp, row in rows:
        values = row.to_dict() if hasattr(row, "to_dict") else dict(row)
        try:
            bars.append(
                MinuteBar(
                    timestamp=timestamp,
                    open=float(values.get("open") or 0.0),
                    high=float(values.get("high") or 0.0),
                    low=float(values.get("low") or 0.0),
                    close=float(values.get("close") or 0.0),
                    volume=float(values.get("volume") or 0.0),
                )
            )
        except (TypeError, ValueError):
            continue
    return bars


def _history_with_retry(
    client: Any,
    *,
    symbol: str,
    exchange: str,
    trade_date: date,
    attempts: int = 3,
    sleep: Callable[[float], None] = time.sleep,
    logger: Any | None = None,
) -> Any:
    delay = 2.0
    for attempt in range(1, attempts + 1):
        try:
            return client.history(
                symbol=symbol,
                exchange=exchange,
                interval="1m",
                start_date=trade_date,
                end_date=trade_date,
            )
        except Exception as exc:  # noqa: BLE001 - SDK/network errors vary.
            if attempt >= attempts:
                raise
            if logger is not None:
                logger.warning(
                    "DOWNLOAD",
                    "History request failed; backing off",
                    symbol=symbol,
                    attempt=attempt,
                    delay_seconds=delay,
                    error=str(exc),
                )
            sleep(delay)
            delay = min(delay * 2.0, MAX_BACKOFF_SECONDS)
    raise AssertionError("unreachable")


def download_range(
    *,
    client: Any,
    master: InstrumentMaster,
    start: date,
    end: date,
    data_dir: Path,
    logger: Any | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> dict[str, dict[str, Any]]:
    """Download and cache each date. Returns the coverage mapping."""

    data_dir = Path(data_dir)
    coverage: dict[str, dict[str, Any]] = {}
    for trade_date in date_range(start, end):
        directory = data_dir / trade_date.isoformat()
        cached = read_coverage(directory / "coverage.json")
        if cached:
            coverage[trade_date.isoformat()] = cached
            continue
        entry: dict[str, Any] = {
            "date": trade_date.isoformat(),
            "series": {},
            "option_expiry": None,
            "lot_size": None,
            "notes": [],
        }
        try:
            future = None
            try:
                future = master.nearest_future(trade_date)
            except Exception as exc:  # noqa: BLE001 - a missing contract is data, not a crash.
                entry["notes"].append(f"futures_unavailable: {exc}")
            if future is not None:
                entry["lot_size"] = future.lot_size
                _download_series(
                    client, directory, "fut", future.symbol, "NFO",
                    trade_date, entry, sleep=sleep, logger=logger,
                )
            _download_series(
                client, directory, "spot", "NIFTY", "NSE_INDEX",
                trade_date, entry, sleep=sleep, logger=logger,
            )
            _download_series(
                client, directory, "vix", "INDIAVIX", "NSE_INDEX",
                trade_date, entry, sleep=sleep, logger=logger,
            )
            _download_options(
                client, master, directory, trade_date, entry,
                sleep=sleep, logger=logger,
            )
        except Exception as exc:  # noqa: BLE001 - one date must never stop the run.
            entry["failed"] = str(exc)
            entry["notes"].append(f"date_failed: {exc}")
            if logger is not None:
                logger.error(
                    "DOWNLOAD",
                    "Date failed; continuing with the next date",
                    date=trade_date.isoformat(),
                    error=str(exc),
                )
        else:
            write_coverage(directory / "coverage.json", entry)
        coverage[trade_date.isoformat()] = entry
    return coverage


def _download_series(
    client: Any,
    directory: Path,
    name: str,
    symbol: str,
    exchange: str,
    trade_date: date,
    entry: dict[str, Any],
    *,
    sleep: Callable[[float], None],
    logger: Any | None,
) -> None:
    path = directory / f"{name}.csv"
    if path.exists():
        entry["series"][name] = "cached"
        return
    try:
        frame = _history_with_retry(
            client,
            symbol=symbol,
            exchange=exchange,
            trade_date=trade_date,
            sleep=sleep,
            logger=logger,
        )
    except Exception as exc:  # noqa: BLE001
        entry["series"][name] = "unavailable"
        entry["notes"].append(f"{name}_unavailable: {exc}")
        return
    bars = _frame_to_bars(frame)
    if not bars:
        entry["series"][name] = "unavailable"
        entry["notes"].append(f"{name}_unavailable: no candles")
        return
    write_bars(path, bars)
    entry["series"][name] = "ok"


def _download_options(
    client: Any,
    master: InstrumentMaster,
    directory: Path,
    trade_date: date,
    entry: dict[str, Any],
    *,
    sleep: Callable[[float], None],
    logger: Any | None,
) -> None:
    spot_path = directory / "spot.csv"
    if not spot_path.exists():
        entry["series"]["options"] = "option_history_unavailable"
        entry["notes"].append("options skipped: no spot data")
        return
    from .storage import read_bars

    spot_bars = read_bars(spot_path)
    if not spot_bars:
        entry["series"]["options"] = "option_history_unavailable"
        return
    spot = spot_bars[-1].close
    try:
        choice = master.choose_option_expiry(
            trade_date, skip_expiry_day=False, allow_expiry_day_roll=True
        )
    except Exception as exc:  # noqa: BLE001
        entry["series"]["options"] = "option_history_unavailable"
        entry["notes"].append(f"options skipped: {exc}")
        return
    if choice.expiry is None:
        entry["series"]["options"] = "option_history_unavailable"
        return
    expiry = choice.expiry
    entry["option_expiry"] = expiry.isoformat()
    try:
        step = master.infer_strike_step(expiry, spot)
    except Exception:  # noqa: BLE001 - fall back to the 50-point NIFTY grid.
        step = 50.0
    atm = calculate_atm_strike(spot, step)
    available = 0
    unavailable = 0
    for strike, option_type in (
        (atm, "CE"),
        (atm - step, "CE"),
        (atm, "PE"),
        (atm + step, "PE"),
    ):
        name = f"opt_{strike:g}_{option_type}"
        path = directory / f"{name}.csv"
        if path.exists():
            available += 1
            continue
        try:
            instrument = master.find_option(expiry, strike, option_type)
        except Exception:  # noqa: BLE001
            unavailable += 1
            continue
        try:
            frame = _history_with_retry(
                client,
                symbol=instrument.symbol,
                exchange="NFO",
                trade_date=trade_date,
                sleep=sleep,
                logger=logger,
            )
            bars = _frame_to_bars(frame)
        except Exception:  # noqa: BLE001 - expired contracts often have no data.
            unavailable += 1
            continue
        if not bars:
            unavailable += 1
            continue
        write_bars(path, bars)
        available += 1
    if available:
        entry["series"]["options"] = "ok"
    else:
        entry["series"]["options"] = "option_history_unavailable"
    if unavailable:
        entry["notes"].append(f"options_unavailable_legs: {unavailable}")


def coverage_report(coverage: dict[str, dict[str, Any]]) -> str:
    lines = ["Coverage report:"]
    earliest_fut: str | None = None
    for date_text in sorted(coverage):
        entry = coverage[date_text]
        if entry.get("failed"):
            lines.append(f"  {date_text}: FAILED - {entry['failed']}")
            continue
        series = entry.get("series", {})
        available = sorted(
            name for name, status in series.items() if status in {"ok", "cached"}
        )
        if "fut" in available and earliest_fut is None:
            earliest_fut = date_text
        lines.append(f"  {date_text}: {', '.join(available) or 'no series'}")
        for note in (entry.get("notes") or [])[:3]:
            lines.append(f"      note: {note}")
    lines.append(f"Earliest date with FUT data: {earliest_fut or 'none'}")
    return "\n".join(lines)


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Download 1-minute NIFTY data for backtests")
    parser.add_argument("--from", dest="start", required=True, help="first date YYYY-MM-DD")
    parser.add_argument("--to", dest="end", required=True, help="last date YYYY-MM-DD")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    start = date.fromisoformat(args.start)
    end = date.fromisoformat(args.end)
    config = load_config()
    root = config.env.project_root
    logger = JsonlLogger(
        root / "runtime" / "backtest" / "logs" / "download.jsonl",
        secrets=(config.env.api_key,),
        echo=True,
    )
    client = OpenAlgoClient(
        api_key=config.env.api_key,
        host=config.env.host,
        ws_url=config.env.ws_url,
        strategy_name=config.env.strategy_name,
        logger=logger,
    )
    try:
        client.connect()
        master = InstrumentMaster.from_dataframe(
            client.instruments("NFO"), today=start
        )
        logger.info("DOWNLOAD", master.load_stats.summary())
        coverage = download_range(
            client=client,
            master=master,
            start=start,
            end=end,
            data_dir=root / "runtime" / "backtest" / "data",
            logger=logger,
        )
        print(coverage_report(coverage))
        return 0
    finally:
        client.close()


if __name__ == "__main__":  # pragma: no cover - CLI
    raise SystemExit(main())
