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
from ..system_utils import JsonlLogger, sanitize_text
from .models import MinuteBar
from .storage import date_range, read_bars, read_coverage, write_bars, write_coverage

MAX_BACKOFF_SECONDS = 8.0
MAX_ATTEMPTS = 3
DISABLE_AFTER_REPEATS = 5

_NO_DATA_HINTS = (
    "no data available",
    "no data for",
    "data not available",
    "no candles",
    "no data found",
)
_RETRYABLE_HINTS = (
    "timeout",
    "timed out",
    "connection",
    "network",
    "temporary",
    "temporarily",
    "try again",
    "429",
    "rate limit",
    "too many requests",
    "502",
    "503",
    "504",
)


class _HistoryError(RuntimeError):
    pass


class _NoData(_HistoryError):
    pass


class _BrokerError(_HistoryError):
    pass


class _SeriesDisabled(_HistoryError):
    pass


def classify_history_error(message: Any) -> str:
    """Return ``no_data``, ``retryable`` or ``other`` for a broker message."""

    text = str(message).lower()
    if any(hint in text for hint in _NO_DATA_HINTS):
        return "no_data"
    if any(hint in text for hint in _RETRYABLE_HINTS):
        return "retryable"
    return "other"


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


class _Downloader:
    def __init__(
        self,
        *,
        client: Any,
        master: InstrumentMaster,
        data_dir: Path,
        logger: Any | None,
        sleep: Callable[[float], None],
        secrets: tuple[str, ...] = (),
    ) -> None:
        self.client = client
        self.master = master
        self.data_dir = Path(data_dir)
        self.logger = logger
        self.sleep = sleep
        self._secrets = tuple(item for item in secrets if item)
        self._streak: dict[str, tuple[str, int]] = {}
        self._counted_on: dict[str, date] = {}
        self._disabled: set[str] = set()
        self._closed_logged: set[str] = set()

    # ------------------------------------------------------------------ run
    def run(self, start: date, end: date) -> dict[str, dict[str, Any]]:
        coverage: dict[str, dict[str, Any]] = {}
        for trade_date in date_range(start, end):
            date_text = trade_date.isoformat()
            directory = self.data_dir / date_text
            cached = read_coverage(directory / "coverage.json")
            if cached:
                coverage[date_text] = cached
                continue
            if trade_date.weekday() >= 5:
                entry: dict[str, Any] = {
                    "date": date_text,
                    "market_closed": True,
                    "series": {},
                    "notes": ["weekend"],
                }
                self._info(
                    "Weekend: no history request is made",
                    date=date_text,
                )
                write_coverage(directory / "coverage.json", entry)
                coverage[date_text] = entry
                continue
            coverage[date_text] = self._download_date(trade_date, directory)
        return coverage

    def _download_date(self, trade_date: date, directory: Path) -> dict[str, Any]:
        entry: dict[str, Any] = {
            "date": trade_date.isoformat(),
            "series": {},
            "option_expiry": None,
            "lot_size": None,
            "notes": [],
        }
        try:
            self._fut(directory, trade_date, entry)
            self._index_series(directory, "spot", "NIFTY", trade_date, entry)
            self._index_series(directory, "vix", "INDIAVIX", trade_date, entry)
            self._options(directory, trade_date, entry)
        except Exception as exc:  # noqa: BLE001 - one date must never stop the run.
            entry["failed"] = str(exc)
            entry["notes"].append(f"date_failed: {exc}")
            self._error(
                "Date failed; continuing with the next date",
                date=trade_date.isoformat(),
                error=str(exc),
            )
        else:
            write_coverage(directory / "coverage.json", entry)
        return entry

    # -------------------------------------------------------------- history
    def _history(
        self,
        *,
        symbol: str,
        exchange: str,
        trade_date: date,
        category: str,
    ) -> Any:
        if category in self._disabled:
            raise _SeriesDisabled(
                f"stopped after {DISABLE_AFTER_REPEATS} repeated broker errors"
            )
        delay = 2.0
        for attempt in range(1, MAX_ATTEMPTS + 1):
            try:
                result = self.client.history(
                    symbol=symbol,
                    exchange=exchange,
                    interval="1m",
                    start_date=trade_date,
                    end_date=trade_date,
                )
            except Exception as exc:  # noqa: BLE001 - SDK/network errors vary.
                message = self._safe(str(exc))
                kind = classify_history_error(message)
                if kind == "retryable" and attempt < MAX_ATTEMPTS:
                    self._warning(
                        "History request failed; backing off",
                        symbol=symbol,
                        attempt=attempt,
                        delay_seconds=delay,
                        error=message,
                    )
                    self.sleep(delay)
                    delay = min(delay * 2.0, MAX_BACKOFF_SECONDS)
                    continue
                self._note_failure(category, trade_date, message)
                if kind == "no_data":
                    raise _NoData(message) from exc
                raise _BrokerError(message) from exc
            self._streak.pop(category, None)
            return result
        raise AssertionError("unreachable")

    def _note_failure(self, category: str, trade_date: date, message: str) -> None:
        if self._counted_on.get(category) == trade_date:
            return
        self._counted_on[category] = trade_date
        last_message, count = self._streak.get(category, ("", 0))
        count = count + 1 if message == last_message else 1
        self._streak[category] = (message, count)
        if count >= DISABLE_AFTER_REPEATS and category not in self._disabled:
            self._disabled.add(category)
            self._warning(
                "Stopping requests for this series after repeated broker errors",
                series=category,
                repeats=count,
                last_error=message,
            )

    # --------------------------------------------------------------- series
    def _fut(self, directory: Path, trade_date: date, entry: dict[str, Any]) -> None:
        path = directory / "fut.csv"
        if path.exists():
            entry["series"]["fut"] = "cached"
            return
        candidates = self._fut_candidates(trade_date)
        if not candidates:
            entry["series"]["fut"] = "fut_unavailable"
            entry["notes"].append("fut_unavailable: no listed NIFTY futures")
            return
        last_error = ""
        for index, contract in enumerate(candidates):
            try:
                frame = self._history(
                    symbol=contract.symbol,
                    exchange="NFO",
                    trade_date=trade_date,
                    category="fut",
                )
            except _SeriesDisabled as exc:
                entry["series"]["fut"] = "unavailable_from_broker"
                entry["notes"].append(f"fut: unavailable_from_broker ({exc})")
                return
            except _HistoryError as exc:
                last_error = str(exc)
                continue
            bars = _frame_to_bars(frame)
            if not bars:
                last_error = "no candles"
                continue
            write_bars(path, bars)
            entry["series"]["fut"] = "ok"
            entry["lot_size"] = contract.lot_size
            entry["fut_symbol"] = contract.symbol
            if index > 0:
                entry["fut_proxy"] = contract.symbol
                entry["notes"].append(
                    f"fut_proxy: nearest contract had no history; used {contract.symbol}"
                )
            return
        entry["series"]["fut"] = "fut_unavailable"
        entry["notes"].append(f"fut_unavailable: {last_error or 'no contract returned data'}")

    def _fut_candidates(self, trade_date: date) -> list[Any]:
        candidates: list[Any] = []
        seen: set[str] = set()
        try:
            primary = self.master.nearest_future(trade_date)
            candidates.append(primary)
            seen.add(primary.symbol.upper())
        except Exception:  # noqa: BLE001 - a missing contract is data, not a crash.
            pass
        try:
            for contract in self.master.nifty_futures(trade_date):
                if contract.symbol.upper() not in seen:
                    candidates.append(contract)
                    seen.add(contract.symbol.upper())
        except Exception:  # noqa: BLE001
            pass
        return candidates

    def _index_series(
        self,
        directory: Path,
        name: str,
        symbol: str,
        trade_date: date,
        entry: dict[str, Any],
    ) -> None:
        path = directory / f"{name}.csv"
        if path.exists():
            entry["series"][name] = "cached"
            return
        try:
            frame = self._history(
                symbol=symbol,
                exchange="NSE_INDEX",
                trade_date=trade_date,
                category=name,
            )
        except _SeriesDisabled as exc:
            entry["series"][name] = "unavailable_from_broker"
            entry["notes"].append(f"{name}: unavailable_from_broker ({exc})")
            return
        except _NoData as exc:
            entry["series"][name] = "market_closed"
            entry["market_closed"] = True
            entry["notes"].append(f"{name}: no data ({exc})")
            self._log_closed(trade_date, name, str(exc))
            return
        except _BrokerError as exc:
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

    def _options(self, directory: Path, trade_date: date, entry: dict[str, Any]) -> None:
        spot_path = directory / "spot.csv"
        if not spot_path.exists():
            entry["series"]["options"] = "option_history_unavailable"
            entry["notes"].append("options skipped: no spot data")
            return
        spot_bars = read_bars(spot_path)
        if not spot_bars:
            entry["series"]["options"] = "option_history_unavailable"
            return
        spot = spot_bars[-1].close
        try:
            choice = self.master.choose_option_expiry(
                trade_date, skip_expiry_day=False, allow_expiry_day_roll=True
            )
        except Exception as exc:  # noqa: BLE001
            entry["series"]["options"] = "option_history_unavailable"
            entry["notes"].append(f"options skipped: {exc}")
            return
        if choice.expiry is None:
            entry["series"]["options"] = "option_history_unavailable"
            entry["notes"].append("options skipped: no unexpired expiry")
            return
        expiry = choice.expiry
        entry["option_expiry"] = expiry.isoformat()
        try:
            step = self.master.infer_strike_step(expiry, spot)
        except Exception:  # noqa: BLE001 - fall back to the 50-point NIFTY grid.
            step = 50.0
        atm = calculate_atm_strike(spot, step)
        available = 0
        unavailable = 0
        last_error = ""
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
                instrument = self.master.find_option(expiry, strike, option_type)
            except Exception:  # noqa: BLE001
                unavailable += 1
                continue
            try:
                frame = self._history(
                    symbol=instrument.symbol,
                    exchange="NFO",
                    trade_date=trade_date,
                    category="options",
                )
            except _SeriesDisabled as exc:
                entry["series"]["options"] = "unavailable_from_broker"
                entry["notes"].append(f"options: unavailable_from_broker ({exc})")
                return
            except _HistoryError as exc:
                # An expired contract often has no history: no retry.
                last_error = str(exc)
                unavailable += 1
                continue
            bars = _frame_to_bars(frame)
            if not bars:
                unavailable += 1
                continue
            write_bars(path, bars)
            available += 1
        if available:
            entry["series"]["options"] = "ok"
        else:
            entry["series"]["options"] = "option_history_unavailable"
            if last_error:
                entry["notes"].append(f"option_history_unavailable: {last_error}")
        if unavailable:
            entry["notes"].append(f"options_unavailable_legs: {unavailable}")

    # ---------------------------------------------------------------- utils
    def _safe(self, message: str) -> str:
        return sanitize_text(message, self._secrets)

    def _log_closed(self, trade_date: date, name: str, message: str) -> None:
        date_text = trade_date.isoformat()
        if date_text in self._closed_logged:
            return
        self._closed_logged.add(date_text)
        self._info(
            "No market data for this date; marked market_closed",
            date=date_text,
            series=name,
            reason=message,
        )

    def _info(self, message: str, **data: Any) -> None:
        if self.logger is not None:
            self.logger.info("DOWNLOAD", message, **data)

    def _warning(self, message: str, **data: Any) -> None:
        if self.logger is not None:
            self.logger.warning("DOWNLOAD", message, **data)

    def _error(self, message: str, **data: Any) -> None:
        if self.logger is not None:
            self.logger.error("DOWNLOAD", message, **data)


def download_range(
    *,
    client: Any,
    master: InstrumentMaster,
    start: date,
    end: date,
    data_dir: Path,
    logger: Any | None = None,
    sleep: Callable[[float], None] = time.sleep,
    secrets: tuple[str, ...] = (),
) -> dict[str, dict[str, Any]]:
    """Download and cache each date. Returns the coverage mapping."""

    return _Downloader(
        client=client,
        master=master,
        data_dir=data_dir,
        logger=logger,
        sleep=sleep,
        secrets=secrets,
    ).run(start, end)


def _status_text(entry: dict[str, Any], name: str) -> str:
    status = str(entry.get("series", {}).get(name, "none"))
    if status in {"ok", "cached"}:
        return "ok"
    if status == "market_closed":
        return "closed"
    if status == "unavailable_from_broker":
        return "unavailable_from_broker"
    return "none"


def coverage_report(coverage: dict[str, dict[str, Any]]) -> str:
    lines = ["Coverage report:"]
    usable: list[str] = []
    for date_text in sorted(coverage):
        entry = coverage[date_text]
        if entry.get("market_closed") and not entry.get("series"):
            lines.append(f"  {date_text}: market closed (weekend)")
            continue
        series = entry.get("series", {})
        if entry.get("fut_proxy"):
            fut_text = f"proxy ({entry['fut_proxy']})"
        elif series.get("fut") in {"ok", "cached"}:
            fut_text = f"real ({entry.get('fut_symbol', '')})"
        else:
            fut_text = "none"
        options_text = "real" if series.get("options") in {"ok", "cached"} else "synthetic"
        missing = []
        if entry.get("market_closed"):
            missing.append("market_closed")
        if fut_text == "none":
            missing.append("no FUT")
        if options_text == "synthetic":
            missing.append("no option history")
        notes = [note for note in (entry.get("notes") or []) if note]
        reason = "; ".join(notes)[:140]
        lines.append(
            f"  {date_text}: fut {fut_text} | options {options_text} | "
            f"spot {_status_text(entry, 'spot')} | vix {_status_text(entry, 'vix')}"
            + (f" | reason: {reason}" if reason else "")
        )
        if series.get("fut") in {"ok", "cached"}:
            usable.append(date_text)
    lines.append(f"Earliest date with usable FUT data: {usable[0] if usable else 'none'}")
    if usable:
        lines.append(
            f"Recommended backtest range: {usable[0]} to {usable[-1]} "
            f"({len(usable)} day(s) with FUT data)"
        )
    else:
        lines.append("Recommended backtest range: none - no FUT data was downloaded")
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
            secrets=(config.env.api_key,),
        )
        print(coverage_report(coverage))
        return 0
    finally:
        client.close()


if __name__ == "__main__":  # pragma: no cover - CLI
    raise SystemExit(main())
