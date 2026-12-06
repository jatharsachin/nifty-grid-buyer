"""Non-blocking market-data recorder for exact offline replay.

Every write is best effort: a failure logs a warning and never affects
trading or risk decisions. Files are append-only per IST date.
"""

from __future__ import annotations

import csv
import threading
from datetime import datetime
from pathlib import Path
from typing import Any

from ..config import ensure_ist, now_ist
from ..oi_tracker import OISnapshot

TICK_COLUMNS = (
    "timestamp",
    "symbol",
    "exchange",
    "kind",
    "strike",
    "option_type",
    "ltp",
    "bid",
    "ask",
    "source",
)
OI_COLUMNS = ("timestamp", "atm_strike", "strike", "ce_oi", "pe_oi")
IV_COLUMNS = ("timestamp", "symbol", "iv")


class MarketDataRecorder:
    def __init__(
        self,
        base_dir: str | Path,
        *,
        logger: Any | None = None,
        clock=now_ist,
    ) -> None:
        self.base_dir = Path(base_dir)
        self.logger = logger
        self._clock = clock
        self._lock = threading.Lock()

    # ---------------------------------------------------------------- writers
    def _append(
        self,
        filename: str,
        columns: tuple[str, ...],
        row: dict[str, Any],
        at: datetime,
    ) -> None:
        try:
            directory = self.base_dir / ensure_ist(at).date().isoformat()
            directory.mkdir(parents=True, exist_ok=True)
            path = directory / filename
            new_file = not path.exists() or path.stat().st_size == 0
            with self._lock:
                with path.open("a", encoding="utf-8", newline="") as handle:
                    writer = csv.DictWriter(handle, fieldnames=columns)
                    if new_file:
                        writer.writeheader()
                    writer.writerow(row)
        except Exception as exc:  # noqa: BLE001 - recording must never break trading.
            self._warn(filename, exc)

    def _warn(self, filename: str, exc: Exception) -> None:
        if self.logger is not None:
            try:
                self.logger.warning(
                    "RECORD",
                    "Market-data recording failed; trading continues",
                    file=filename,
                    error=str(exc),
                )
            except Exception:  # noqa: BLE001 - even logging is best effort.
                pass

    # ----------------------------------------------------------------- public
    def record_tick(
        self,
        *,
        symbol: str,
        exchange: str,
        ltp: float,
        timestamp: datetime | None = None,
        bid: float | None = None,
        ask: float | None = None,
        source: str = "ws",
        kind: str = "fut",
        strike: float | None = None,
        option_type: str | None = None,
    ) -> None:
        at = ensure_ist(timestamp or self._clock())
        self._append(
            "ticks.csv",
            TICK_COLUMNS,
            {
                "timestamp": at.isoformat(),
                "symbol": str(symbol),
                "exchange": str(exchange),
                "kind": str(kind),
                "strike": "" if strike is None else float(strike),
                "option_type": option_type or "",
                "ltp": float(ltp),
                "bid": "" if bid is None else float(bid),
                "ask": "" if ask is None else float(ask),
                "source": str(source),
            },
            at,
        )

    def record_oi(self, snapshot: OISnapshot, *, at: datetime | None = None) -> None:
        moment = ensure_ist(at or snapshot.timestamp)
        for strike in snapshot.strikes:
            self._append(
                "oi.csv",
                OI_COLUMNS,
                {
                    "timestamp": moment.isoformat(),
                    "atm_strike": float(snapshot.atm_strike),
                    "strike": float(strike.strike),
                    "ce_oi": float(strike.ce_oi),
                    "pe_oi": float(strike.pe_oi),
                },
                moment,
            )

    def record_iv(self, symbol: str, iv: float, *, at: datetime | None = None) -> None:
        moment = ensure_ist(at or self._clock())
        self._append(
            "iv.csv",
            IV_COLUMNS,
            {
                "timestamp": moment.isoformat(),
                "symbol": str(symbol),
                "iv": float(iv),
            },
            moment,
        )
