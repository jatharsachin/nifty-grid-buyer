"""Human-readable CSV trade journal."""

from __future__ import annotations

import csv
import json
import threading
from datetime import date, datetime
from pathlib import Path
from typing import Any, Iterable

from .config import ensure_ist, now_ist
from .system_utils import sanitize_text

JOURNAL_COLUMNS = [
    "timestamp",
    "trade_date",
    "mode",
    "event",
    "position_id",
    "symbol",
    "direction",
    "strike",
    "expiry",
    "lots",
    "quantity",
    "price",
    "pnl",
    "reason",
    "order_id",
    "details",
]


class Journal:
    def __init__(
        self,
        path: str | Path,
        *,
        mode: str,
        secrets: Iterable[str] = (),
        clock=now_ist,
    ) -> None:
        self.path = Path(path)
        self.mode = str(mode)
        self.secrets = tuple(str(item) for item in secrets if item)
        self._clock = clock
        self._lock = threading.Lock()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._ensure_header()

    def _ensure_header(self) -> None:
        if self.path.exists() and self.path.stat().st_size > 0:
            return
        with self._lock:
            if self.path.exists() and self.path.stat().st_size > 0:
                return
            with self.path.open("w", encoding="utf-8", newline="") as handle:
                writer = csv.DictWriter(handle, fieldnames=JOURNAL_COLUMNS)
                writer.writeheader()

    def append(
        self,
        event: str,
        *,
        trade_date: date | None = None,
        position_id: str = "",
        symbol: str = "",
        direction: str = "",
        strike: float | None = None,
        expiry: date | str | None = None,
        lots: int | None = None,
        quantity: int | None = None,
        price: float | None = None,
        pnl: float | None = None,
        reason: str = "",
        order_id: str = "",
        details: dict[str, Any] | None = None,
        at: datetime | None = None,
    ) -> dict[str, Any]:
        timestamp = ensure_ist(at or self._clock())
        row = {
            "timestamp": timestamp.isoformat(timespec="seconds"),
            "trade_date": (trade_date.isoformat() if trade_date else timestamp.date().isoformat()),
            "mode": self.mode,
            "event": str(event),
            "position_id": str(position_id or ""),
            "symbol": str(symbol or ""),
            "direction": str(direction or ""),
            "strike": "" if strike is None else f"{float(strike):.2f}",
            "expiry": _date_text(expiry),
            "lots": "" if lots is None else int(lots),
            "quantity": "" if quantity is None else int(quantity),
            "price": "" if price is None else f"{float(price):.4f}",
            "pnl": "" if pnl is None else f"{float(pnl):.2f}",
            "reason": sanitize_text(reason, self.secrets),
            "order_id": str(order_id or ""),
            "details": sanitize_text(json.dumps(details or {}, default=str, separators=(",", ":")), self.secrets),
        }
        with self._lock:
            with self.path.open("a", encoding="utf-8", newline="") as handle:
                writer = csv.DictWriter(handle, fieldnames=JOURNAL_COLUMNS)
                writer.writerow(row)
        return row

    def signal(self, decision: Any, *, trade_date: date | None = None) -> dict[str, Any]:
        return self.append(
            "SIGNAL",
            trade_date=trade_date,
            direction=getattr(decision, "direction", ""),
            strike=getattr(decision, "strike", None),
            price=getattr(decision, "ltp", None),
            reason=getattr(decision, "reason", ""),
            details={
                "allowed": getattr(decision, "allowed", False),
                "checks": getattr(decision, "checks", {}),
                "is_expiry_day": getattr(decision, "is_expiry_day", False),
                "trades_today": getattr(decision, "trades_today", 0),
                "effective_max_trades": getattr(decision, "effective_max_trades", 0),
                "expiry_day_trade_used": getattr(decision, "expiry_day_trade_used", False),
                "parent_entry_id": getattr(decision, "parent_entry_id", ""),
            },
        )

    def order(self, intent: Any, event: str = "ORDER", **extra: Any) -> dict[str, Any]:
        return self.append(
            event,
            position_id=getattr(intent, "position_id", ""),
            symbol=getattr(intent, "symbol", ""),
            direction=getattr(intent, "action", ""),
            lots=getattr(intent, "lots", None),
            quantity=getattr(intent, "quantity", None),
            price=getattr(intent, "average_price", None) or getattr(intent, "limit_price", None),
            reason=getattr(intent, "purpose", ""),
            order_id=getattr(intent, "broker_order_id", "") or "",
            details={
                "intent_id": getattr(intent, "intent_id", ""),
                "stage": getattr(intent, "stage", ""),
                "status": getattr(intent, "status", ""),
                **extra,
            },
        )


def _date_text(value: date | str | None) -> str:
    if value is None:
        return ""
    if isinstance(value, date):
        return value.isoformat()
    return str(value)


__all__ = ["JOURNAL_COLUMNS", "Journal"]
