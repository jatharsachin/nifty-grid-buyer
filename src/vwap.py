"""Session VWAP calculation (pure logic; no network or storage imports)."""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Iterable, Mapping, Sequence


class VWAPError(ValueError):
    """Raised when a candle is incomplete or cannot produce a valid VWAP."""


@dataclass(frozen=True)
class Candle:
    open: float
    high: float
    low: float
    close: float
    volume: float


@dataclass(frozen=True)
class FiveMinuteCandle:
    """One wall-clock-aligned five-minute bucket of futures candles."""

    timestamp: datetime
    open: float
    high: float
    low: float
    close: float
    volume: float


@dataclass(frozen=True)
class FuturesContext:
    """Session VWAP state and completed five-minute candles for entry checks."""

    vwap: float
    last_closed_5m: FiveMinuteCandle | None
    vwap_5m_history: tuple[float, ...]
    candles_1m: int
    candles_5m: int
    vwap_candles: int


_REQUIRED_FIELDS = ("open", "high", "low", "close", "volume")
_FIVE_MINUTES = timedelta(minutes=5)


def compute_session_vwap(candles: Iterable[Any]) -> float:
    """Compute VWAP from ``sum(typical_price * volume) / sum(volume)``.

    The typical price is ``(high + low + close) / 3``.  Every candle must
    carry all OHLCV fields and a strictly positive volume; missing or zero
    volume is rejected rather than silently producing a misleading VWAP.
    """

    total_pv = 0.0
    total_volume = 0.0
    count = 0
    for candle in candles:
        typical, volume = _validated_candle(candle)
        total_pv += typical * volume
        total_volume += volume
        count += 1
    if count == 0:
        raise VWAPError("No candles supplied")
    if total_volume <= 0:
        raise VWAPError("Total volume must be positive")
    value = total_pv / total_volume
    if not math.isfinite(value):
        raise VWAPError("VWAP is not finite")
    return value


class SessionVWAP:
    """Incremental session VWAP, suitable for a rolling update per new candle."""

    __slots__ = ("_total_pv", "_total_volume", "_candles")

    def __init__(self) -> None:
        self._total_pv = 0.0
        self._total_volume = 0.0
        self._candles = 0

    @property
    def value(self) -> float:
        if self._candles == 0:
            raise VWAPError("VWAP has no candles")
        if self._total_volume <= 0:
            raise VWAPError("Total volume must be positive")
        return self._total_pv / self._total_volume

    @property
    def candle_count(self) -> int:
        return self._candles

    @property
    def total_volume(self) -> float:
        return self._total_volume

    def add_candle(self, candle: Any) -> float:
        typical, volume = _validated_candle(candle)
        self._total_pv += typical * volume
        self._total_volume += volume
        self._candles += 1
        return self.value

    def add_candles(self, candles: Iterable[Any]) -> float:
        for candle in candles:
            self.add_candle(candle)
        return self.value

    def update(self, candle: Any) -> float:
        """Alias for ``add_candle`` used by the live loop."""

        return self.add_candle(candle)

    def reset(self) -> None:
        self._total_pv = 0.0
        self._total_volume = 0.0
        self._candles = 0


def compute_vwap_from_records(records: Sequence[Mapping[str, Any]]) -> float:
    """Convenience wrapper for ``DataFrame.to_dict('records')`` output."""

    return compute_session_vwap(records)


def compute_session_vwap_from_frame(
    frame: Any,
    *,
    session_start: Any,
    now: Any,
) -> tuple[float, int]:
    """Compute VWAP from a pandas-shaped DataFrame indexed by timestamp.

    Only candles on the current date, at or after ``session_start`` and at or
    before ``now``, with positive volume, are used.  Timestamps must already be
    timezone-aware; naive timestamps are rejected rather than silently treated
    as IST.
    """

    try:
        rows = frame.iterrows()
    except AttributeError as exc:
        raise VWAPError("History is not a DataFrame-like object") from exc
    session_date = session_start.date()
    start_time = session_start.timetz().replace(tzinfo=None)
    candles: list[Mapping[str, Any]] = []
    for timestamp, row in rows:
        if not hasattr(timestamp, "tzinfo") or timestamp.tzinfo is None:
            raise VWAPError("History timestamps must be timezone-aware")
        local = timestamp
        if local.date() != session_date:
            continue
        if local.timetz().replace(tzinfo=None) < start_time:
            continue
        if local > now:
            continue
        values = row.to_dict() if hasattr(row, "to_dict") else dict(row)
        volume = float(values.get("volume", 0) or 0)
        if volume <= 0:
            continue
        candles.append(values)
    if not candles:
        raise VWAPError("No positive-volume futures candles available for VWAP")
    return compute_session_vwap(candles), len(candles)


def build_futures_context(
    frame: Any,
    *,
    session_start: Any,
    now: Any,
) -> FuturesContext:
    """Build the five-minute futures context used by the entry engine.

    ``frame`` must be a pandas-shaped DataFrame indexed by timezone-aware
    timestamps.  Rows are filtered exactly like
    :func:`compute_session_vwap_from_frame`: current session date, at or after
    ``session_start``, at or before ``now``, and strictly positive volume.
    Five-minute buckets are aligned to wall-clock boundaries (10:17 falls in
    the 10:15 bucket) and only count as completed once their end is at or
    before ``now``.
    """

    try:
        rows = frame.iterrows()
    except AttributeError as exc:
        raise VWAPError("History is not a DataFrame-like object") from exc

    session_date = session_start.date()
    start_time = session_start.timetz().replace(tzinfo=None)
    candles: list[Candle] = []
    timed_candles: list[tuple[datetime, Candle, float, float]] = []
    for timestamp, row in rows:
        if not hasattr(timestamp, "tzinfo") or timestamp.tzinfo is None:
            raise VWAPError("History timestamps must be timezone-aware")
        local = timestamp
        if local.date() != session_date:
            continue
        if local.timetz().replace(tzinfo=None) < start_time:
            continue
        if local > now:
            continue
        values = row.to_dict() if hasattr(row, "to_dict") else dict(row)
        volume = float(values.get("volume", 0) or 0)
        if volume <= 0:
            continue
        candle, typical, volume = _row_candle(values)
        candles.append(candle)
        timed_candles.append((local, candle, typical, volume))
    if not candles:
        raise VWAPError("No positive-volume futures candles available for VWAP")

    vwap = compute_session_vwap(candles)

    buckets: dict[datetime, list[tuple[Candle, float, float]]] = {}
    for timestamp, candle, typical, volume in sorted(
        timed_candles, key=lambda item: item[0]
    ):
        buckets.setdefault(_five_minute_bucket(timestamp), []).append(
            (candle, typical, volume)
        )

    total_pv = 0.0
    total_volume = 0.0
    completed: list[FiveMinuteCandle] = []
    history: list[float] = []
    for bucket_start, members in buckets.items():
        first = members[0][0]
        bucket = FiveMinuteCandle(
            timestamp=bucket_start,
            open=float(first.open),
            high=max(float(candle.high) for candle, _, _ in members),
            low=min(float(candle.low) for candle, _, _ in members),
            close=float(members[-1][0].close),
            volume=sum(volume for _, _, volume in members),
        )
        for _, typical, volume in members:
            total_pv += typical * volume
            total_volume += volume
        if bucket_start + _FIVE_MINUTES <= now:
            history.append(total_pv / total_volume)
            completed.append(bucket)

    return FuturesContext(
        vwap=vwap,
        last_closed_5m=completed[-1] if completed else None,
        vwap_5m_history=tuple(history),
        candles_1m=len(candles),
        candles_5m=len(completed),
        vwap_candles=len(candles),
    )


def _five_minute_bucket(timestamp: datetime) -> datetime:
    """Floor a timestamp to its wall-clock-aligned five-minute bucket start."""

    return timestamp.replace(
        second=0,
        microsecond=0,
        minute=(timestamp.minute // 5) * 5,
    )


def _row_candle(values: Mapping[str, Any]) -> tuple[Candle, float, float]:
    """Validate one 1-minute row and return its candle, typical price, volume."""

    candle = Candle(**{name: _field(values, name) for name in _REQUIRED_FIELDS})
    typical, volume = _validated_candle(candle)
    return candle, typical, volume


def _validated_candle(candle: Any) -> tuple[float, float]:
    values = {name: _field(candle, name) for name in _REQUIRED_FIELDS}
    try:
        open_price = _finite(values["open"], "open")
        high = _finite(values["high"], "high")
        low = _finite(values["low"], "low")
        close = _finite(values["close"], "close")
        volume = _finite(values["volume"], "volume")
    except (TypeError, ValueError) as exc:
        raise VWAPError(str(exc)) from exc
    if min(open_price, high, low, close) <= 0:
        raise VWAPError("OHLC prices must be positive")
    if high < low:
        raise VWAPError("Candle high cannot be below low")
    if not (low <= close <= high):
        raise VWAPError("Candle close must be between low and high")
    if volume <= 0:
        raise VWAPError("Zero or negative volume is not allowed")
    typical = (high + low + close) / 3.0
    return typical, volume


def _field(candle: Any, name: str) -> Any:
    if isinstance(candle, Mapping):
        if name not in candle:
            raise VWAPError(f"Candle is missing required field: {name}")
        return candle[name]
    if isinstance(candle, Candle):
        return getattr(candle, name)
    if not hasattr(candle, name):
        raise VWAPError(f"Candle is missing required field: {name}")
    return getattr(candle, name)


def _finite(value: Any, name: str) -> float:
    if value is None or isinstance(value, bool):
        raise VWAPError(f"Candle field {name} must be numeric")
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise VWAPError(f"Candle field {name} must be numeric") from exc
    if not math.isfinite(number):
        raise VWAPError(f"Candle field {name} must be finite")
    return number
