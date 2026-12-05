"""Small shared utilities: tick rounding, time handling, logging, redaction."""

from __future__ import annotations

import json
import math
import os
import threading
from datetime import datetime, timedelta
from decimal import Decimal, ROUND_DOWN, ROUND_HALF_UP, ROUND_UP
from pathlib import Path
from typing import Any, Iterable, Mapping

from .config import IST, ensure_ist, now_ist

_SECRET_HINTS = (
    "api_key",
    "apikey",
    "api_secret",
    "secret",
    "password",
    "passwd",
    "access_token",
    "refresh_token",
    "auth_token",
    "broker_token",
    "token",
    "totp",
    "pin",
)


def redact_key(name: str) -> bool:
    lowered = str(name).lower()
    return any(hint in lowered for hint in _SECRET_HINTS)


def sanitize_text(value: Any, secrets: Iterable[str] = ()) -> str:
    """Convert a value to text and replace known secret values."""

    text = str(value)
    for secret in secrets:
        if secret:
            text = text.replace(str(secret), "***REDACTED***")
    return text


def redact_mapping(data: Mapping[str, Any], secrets: Iterable[str] = ()) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in data.items():
        if redact_key(str(key)):
            result[str(key)] = "***REDACTED***"
        elif isinstance(value, Mapping):
            result[str(key)] = redact_mapping(value, secrets)
        elif isinstance(value, (list, tuple)):
            result[str(key)] = [
                redact_mapping(item, secrets) if isinstance(item, Mapping)
                else sanitize_text(item, secrets)
                for item in value
            ]
        else:
            result[str(key)] = sanitize_text(value, secrets) if isinstance(value, str) else value
    return result


class JsonlLogger:
    """Append-only JSON line logger with secret redaction and simple rotation."""

    def __init__(
        self,
        path: str | Path | None,
        *,
        secrets: Iterable[str] = (),
        echo: bool = False,
        max_bytes: int = 20_000_000,
        clock=now_ist,
    ) -> None:
        self.path = Path(path) if path is not None else None
        self.secrets = tuple(str(item) for item in secrets if item)
        self.echo = bool(echo)
        self.max_bytes = int(max_bytes)
        self._clock = clock
        self._lock = threading.Lock()
        if self.path is not None:
            self.path.parent.mkdir(parents=True, exist_ok=True)

    def _rotate_if_needed(self) -> None:
        if self.path is None or not self.path.exists():
            return
        try:
            if self.path.stat().st_size < self.max_bytes:
                return
        except OSError:
            return
        backup = self.path.with_suffix(self.path.suffix + ".1")
        try:
            if backup.exists():
                backup.unlink()
            self.path.replace(backup)
        except OSError:
            # Logging must never break trading because of a file-system issue.
            pass

    def log(self, level: str, category: str, message: str, **data: Any) -> dict[str, Any]:
        event = {
            "ts": self._clock().isoformat(),
            "level": str(level).upper(),
            "category": str(category).upper(),
            "message": sanitize_text(message, self.secrets),
        }
        if data:
            event["data"] = redact_mapping(data, self.secrets)
        line = json.dumps(event, ensure_ascii=False, default=str, separators=(",", ":"))
        if self.echo:
            print(f"[{event['level']}] {event['category']} {event['message']}")
        if self.path is not None:
            with self._lock:
                self._rotate_if_needed()
                with self.path.open("a", encoding="utf-8", newline="\n") as handle:
                    handle.write(line + "\n")
        return event

    def info(self, category: str, message: str, **data: Any) -> dict[str, Any]:
        return self.log("INFO", category, message, **data)

    def warning(self, category: str, message: str, **data: Any) -> dict[str, Any]:
        return self.log("WARNING", category, message, **data)

    def error(self, category: str, message: str, **data: Any) -> dict[str, Any]:
        return self.log("ERROR", category, message, **data)

    def critical(self, category: str, message: str, **data: Any) -> dict[str, Any]:
        return self.log("CRITICAL", category, message, **data)


def _tick_decimal(tick_size: float) -> Decimal:
    if isinstance(tick_size, bool):
        raise ValueError("tick_size must be numeric")
    try:
        tick = Decimal(str(tick_size))
    except Exception as exc:  # noqa: BLE001 - Decimal raises several types.
        raise ValueError("tick_size must be numeric") from exc
    if not tick.is_finite() or tick <= 0:
        raise ValueError("tick_size must be positive and finite")
    return tick


def _price_decimal(price: float) -> Decimal:
    if isinstance(price, bool):
        raise ValueError("price must be numeric")
    try:
        value = Decimal(str(price))
    except Exception as exc:  # noqa: BLE001
        raise ValueError("price must be numeric") from exc
    if not value.is_finite() or value <= 0:
        raise ValueError("price must be positive and finite")
    return value


def round_to_tick(price: float, tick_size: float) -> float:
    """Round a price to the nearest tick (half away from zero)."""

    tick = _tick_decimal(tick_size)
    value = _price_decimal(price)
    steps = (value / tick).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
    return float(steps * tick)


def round_up_to_tick(price: float, tick_size: float) -> float:
    tick = _tick_decimal(tick_size)
    value = _price_decimal(price)
    steps = (value / tick).to_integral_value(rounding=ROUND_UP)
    return float(steps * tick)


def round_down_to_tick(price: float, tick_size: float) -> float:
    tick = _tick_decimal(tick_size)
    value = _price_decimal(price)
    steps = (value / tick).to_integral_value(rounding=ROUND_DOWN)
    return float(steps * tick)


def is_fresh(timestamp: datetime | None, now: datetime, max_age_seconds: float) -> bool:
    if timestamp is None:
        return False
    if timestamp.tzinfo is None or now.tzinfo is None:
        return False
    if max_age_seconds < 0:
        return False
    age = (now - timestamp).total_seconds()
    return -1.0 <= age <= float(max_age_seconds)


def age_seconds(timestamp: datetime | None, now: datetime) -> float | None:
    if timestamp is None or timestamp.tzinfo is None or now.tzinfo is None:
        return None
    return max(0.0, (now - timestamp).total_seconds())


def timestamp_from_millis(value: Any, *, fallback: datetime | None = None) -> datetime | None:
    """Convert an epoch-millisecond value to an aware IST datetime."""

    if value is None or isinstance(value, bool):
        return fallback
    try:
        number = float(value)
    except (TypeError, ValueError):
        return fallback
    if not math.isfinite(number) or number <= 0:
        return fallback
    # The OpenAlgo feed sends milliseconds.  Accept seconds defensively.
    seconds = number / 1000.0 if number > 10_000_000_000 else number
    try:
        return datetime.fromtimestamp(seconds, tz=IST)
    except (OverflowError, OSError, ValueError):
        return fallback


def safe_float(value: Any, default: float | None = None) -> float | None:
    if value is None or isinstance(value, bool):
        return default
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    return number if math.isfinite(number) else default


def safe_int(value: Any, default: int | None = None) -> int | None:
    number = safe_float(value)
    if number is None:
        return default
    try:
        return int(number)
    except (TypeError, ValueError):
        return default


def atomic_write_text(path: str | Path, text: str) -> None:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name(target.name + ".tmp")
    with temporary.open("w", encoding="utf-8", newline="\n") as handle:
        handle.write(text)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, target)


def chunk_quantity(quantity: int, freeze_qty: int, lot_size: int) -> list[int]:
    """Split an order quantity into freeze-safe child quantities.

    All chunks are positive multiples of ``lot_size``.  ``freeze_qty`` is
    fetched from OpenAlgo; nothing here assumes a NIFTY contract size.
    """

    if isinstance(quantity, bool) or isinstance(freeze_qty, bool) or isinstance(lot_size, bool):
        raise ValueError("quantity, freeze_qty and lot_size must be integers")
    quantity = int(quantity)
    freeze_qty = int(freeze_qty)
    lot_size = int(lot_size)
    if quantity <= 0:
        raise ValueError("quantity must be positive")
    if lot_size <= 0:
        raise ValueError("lot_size must be positive")
    if freeze_qty <= 0:
        raise ValueError("freeze_qty must be positive (fetch it from OpenAlgo)")
    if quantity % lot_size:
        raise ValueError("quantity must be a multiple of lot_size")
    if freeze_qty < lot_size:
        raise ValueError("freeze_qty is smaller than one lot; refusing to split")
    if quantity <= freeze_qty:
        return [quantity]
    chunk = (freeze_qty // lot_size) * lot_size
    chunks: list[int] = []
    remaining = quantity
    while remaining > 0:
        take = min(chunk, remaining)
        if take % lot_size:
            raise ValueError("internal split produced a non-lot quantity")
        chunks.append(take)
        remaining -= take
    return chunks


def format_ist(value: datetime) -> str:
    return ensure_ist(value).isoformat(timespec="seconds")


def parse_ist_datetime(value: str) -> datetime:
    text = str(value).strip()
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError as exc:
        raise ValueError(f"Invalid ISO datetime: {value!r}") from exc
    if parsed.tzinfo is None:
        raise ValueError("Datetime must include a UTC offset or timezone")
    return parsed.astimezone(IST)


def seconds_until(target: datetime, now: datetime) -> float:
    if target.tzinfo is None or now.tzinfo is None:
        raise ValueError("Both datetimes must be timezone-aware")
    return max(0.0, (target - now).total_seconds())


__all__ = [
    "JsonlLogger",
    "age_seconds",
    "atomic_write_text",
    "chunk_quantity",
    "format_ist",
    "is_fresh",
    "now_ist",
    "parse_ist_datetime",
    "redact_key",
    "redact_mapping",
    "round_down_to_tick",
    "round_to_tick",
    "round_up_to_tick",
    "safe_float",
    "safe_int",
    "sanitize_text",
    "seconds_until",
    "timestamp_from_millis",
]
