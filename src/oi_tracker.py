"""NIFTY ATM-window OI tracker and intraday delta-OI PCR (pure logic)."""

from __future__ import annotations

import math
from collections import deque
from dataclasses import dataclass
from datetime import datetime
from typing import Iterable, Optional, Sequence

DEFAULT_WINDOW_HALF_WIDTH = 3


class OITrackerError(ValueError):
    """Raised when an OI snapshot is malformed."""


@dataclass(frozen=True)
class StrikeOI:
    strike: float
    ce_oi: float
    pe_oi: float


@dataclass(frozen=True)
class OISnapshot:
    timestamp: datetime
    atm_strike: float
    strikes: tuple[StrikeOI, ...]
    total_ce_oi: float
    total_pe_oi: float


@dataclass(frozen=True)
class DeltaOI:
    strike: float
    ce_delta: float
    pe_delta: float


class OITracker:
    """Rolling ATM +/- 3 option-chain snapshots.

    The tracker is pure: the caller supplies already-fetched strikes and an
    aware timestamp.  All PCR values are built from *changes* in open interest
    between consecutive polls, not from the absolute OI levels.
    """

    def __init__(
        self,
        *,
        max_polls: int = 60,
        window_half_width: int = DEFAULT_WINDOW_HALF_WIDTH,
        stale_after_polls: int = 10,
    ) -> None:
        if max_polls < 4:
            raise ValueError("max_polls must be at least 4")
        if window_half_width < 1:
            raise ValueError("window_half_width must be at least 1")
        if stale_after_polls < 2:
            raise ValueError("stale_after_polls must be at least 2")
        self._snapshots: deque[OISnapshot] = deque(maxlen=max_polls)
        self._pcr_history: deque[Optional[float]] = deque(maxlen=max_polls)
        self._window_half_width = window_half_width
        self._stale_after_polls = stale_after_polls
        self._unchanged_polls = 0
        self._last_oi_map: dict[tuple[float, str], float] | None = None

    # ------------------------------------------------------------------ input
    def add_snapshot(
        self,
        strikes: Iterable[StrikeOI | dict],
        atm_strike: float,
        timestamp: datetime,
    ) -> OISnapshot:
        if timestamp.tzinfo is None or timestamp.utcoffset() is None:
            raise OITrackerError("OI snapshot timestamp must be timezone-aware")
        atm = _positive_float(atm_strike, "atm_strike")
        parsed = [_coerce_strike(item) for item in strikes]
        if not parsed:
            raise OITrackerError("An OI snapshot needs at least one strike")
        if len({item.strike for item in parsed}) != len(parsed):
            raise OITrackerError("Duplicate strikes in OI snapshot")

        parsed.sort(key=lambda item: item.strike)
        index = min(range(len(parsed)), key=lambda i: abs(parsed[i].strike - atm))
        start = max(0, index - self._window_half_width)
        end = min(len(parsed), index + self._window_half_width + 1)
        window = tuple(parsed[start:end])

        oi_map = _oi_map(window)
        if self._last_oi_map is not None and oi_map == self._last_oi_map:
            self._unchanged_polls += 1
        else:
            self._unchanged_polls = 0
        self._last_oi_map = oi_map

        snapshot = OISnapshot(
            timestamp=timestamp,
            atm_strike=atm,
            strikes=window,
            total_ce_oi=sum(item.ce_oi for item in window),
            total_pe_oi=sum(item.pe_oi for item in window),
        )
        previous = self._snapshots[-1] if self._snapshots else None
        self._snapshots.append(snapshot)
        self._pcr_history.append(_pcr_from_deltas(self._deltas(snapshot, previous)))
        return snapshot

    # --------------------------------------------------------------- accessors
    @property
    def snapshot_count(self) -> int:
        return len(self._snapshots)

    @property
    def latest(self) -> OISnapshot | None:
        return self._snapshots[-1] if self._snapshots else None

    @property
    def timestamps(self) -> tuple[datetime, ...]:
        return tuple(snapshot.timestamp for snapshot in self._snapshots)

    def snapshot_age_seconds(self, now: datetime) -> float | None:
        if now.tzinfo is None or now.utcoffset() is None:
            raise OITrackerError("now must be timezone-aware")
        if not self._snapshots:
            return None
        return max(0.0, (now - self._snapshots[-1].timestamp).total_seconds())

    @property
    def delta_pcr(self) -> float | None:
        if not self._snapshots:
            return None
        previous = self._snapshots[-2] if len(self._snapshots) >= 2 else None
        return _pcr_from_deltas(self._deltas(self._snapshots[-1], previous))

    @property
    def pcr_values(self) -> tuple[float, ...]:
        """Computed PCR values, oldest first (``None`` polls are omitted)."""

        return tuple(value for value in self._pcr_history if value is not None)

    def pcr_rising(self, polls: int = 2) -> bool:
        values = self.pcr_values
        if polls < 1 or len(values) < polls + 1:
            return False
        recent = values[-(polls + 1):]
        return all(recent[i] < recent[i + 1] for i in range(len(recent) - 1))

    def pcr_falling(self, polls: int = 2) -> bool:
        values = self.pcr_values
        if polls < 1 or len(values) < polls + 1:
            return False
        recent = values[-(polls + 1):]
        return all(recent[i] > recent[i + 1] for i in range(len(recent) - 1))

    @property
    def latest_deltas(self) -> tuple[DeltaOI, ...]:
        if len(self._snapshots) < 2:
            return tuple(
                DeltaOI(item.strike, 0.0, 0.0) for item in self.latest.strikes
            ) if self.latest else ()
        return self._deltas(self._snapshots[-1], self._snapshots[-2])

    # ----------------------------------------------------------------- signals
    def ce_bullish(self) -> bool:
        pcr = self.delta_pcr
        return pcr is not None and pcr > 1.25 and self.pcr_rising(2)

    def pe_bearish(self) -> bool:
        pcr = self.delta_pcr
        return pcr is not None and pcr < 0.75 and self.pcr_falling(2)

    def ce_writer_trap(self) -> bool:
        """Call unwinding plus put buildup at ATM / ATM+50."""

        snapshot = self.latest
        if snapshot is None or len(self._snapshots) < 2:
            return False
        deltas = {item.strike: item for item in self.latest_deltas}
        reference = _reference_strikes(snapshot, direction="CE")
        call_unwinding = any(
            deltas.get(strike) is not None and deltas[strike].ce_delta < 0
            for strike in reference
        )
        put_buildup = any(
            deltas.get(strike) is not None and deltas[strike].pe_delta > 0
            for strike in reference
        )
        return call_unwinding and put_buildup

    def pe_writer_trap(self) -> bool:
        """Put unwinding plus call buildup at ATM / ATM-50."""

        snapshot = self.latest
        if snapshot is None or len(self._snapshots) < 2:
            return False
        deltas = {item.strike: item for item in self.latest_deltas}
        reference = _reference_strikes(snapshot, direction="PE")
        put_unwinding = any(
            deltas.get(strike) is not None and deltas[strike].pe_delta < 0
            for strike in reference
        )
        call_buildup = any(
            deltas.get(strike) is not None and deltas[strike].ce_delta > 0
            for strike in reference
        )
        return put_unwinding and call_buildup

    @property
    def oi_stale_warning(self) -> bool:
        return self._unchanged_polls >= self._stale_after_polls

    @property
    def unchanged_polls(self) -> int:
        return self._unchanged_polls

    # ---------------------------------------------------------------- internal
    @staticmethod
    def _deltas(
        current: OISnapshot,
        previous: OISnapshot | None,
    ) -> tuple[DeltaOI, ...]:
        previous_map: dict[tuple[float, str], float] = {}
        if previous is not None:
            previous_map = _oi_map(previous.strikes)
        result: list[DeltaOI] = []
        for item in current.strikes:
            ce_prev = previous_map.get((item.strike, "CE"), item.ce_oi)
            pe_prev = previous_map.get((item.strike, "PE"), item.pe_oi)
            result.append(
                DeltaOI(
                    strike=item.strike,
                    ce_delta=item.ce_oi - ce_prev,
                    pe_delta=item.pe_oi - pe_prev,
                )
            )
        return tuple(result)


def _pcr_from_deltas(deltas: Sequence[DeltaOI]) -> float | None:
    call_sum = sum(item.ce_delta for item in deltas)
    put_sum = sum(item.pe_delta for item in deltas)
    if call_sum == 0:
        return None
    value = put_sum / call_sum
    if not math.isfinite(value):
        return None
    return value


def _reference_strikes(snapshot: OISnapshot, *, direction: str) -> tuple[float, ...]:
    strikes = [item.strike for item in snapshot.strikes]
    if not strikes:
        return ()
    atm_index = min(range(len(strikes)), key=lambda i: abs(strikes[i] - snapshot.atm_strike))
    if direction == "CE":
        candidates = [strikes[atm_index]]
        if atm_index + 1 < len(strikes):
            candidates.append(strikes[atm_index + 1])
        return tuple(candidates)
    candidates = [strikes[atm_index]]
    if atm_index - 1 >= 0:
        candidates.append(strikes[atm_index - 1])
    return tuple(candidates)


def _oi_map(strikes: Sequence[StrikeOI]) -> dict[tuple[float, str], float]:
    result: dict[tuple[float, str], float] = {}
    for item in strikes:
        result[(item.strike, "CE")] = item.ce_oi
        result[(item.strike, "PE")] = item.pe_oi
    return result


def _coerce_strike(value: StrikeOI | dict) -> StrikeOI:
    if isinstance(value, StrikeOI):
        strike, ce_oi, pe_oi = value.strike, value.ce_oi, value.pe_oi
    elif isinstance(value, dict):
        try:
            strike = value["strike"]
            ce_oi = value["ce_oi"]
            pe_oi = value["pe_oi"]
        except KeyError as exc:
            raise OITrackerError(
                "Strike dict must contain strike, ce_oi and pe_oi"
            ) from exc
    else:
        raise OITrackerError("Strike entries must be StrikeOI or dict")
    return StrikeOI(
        strike=_positive_float(strike, "strike"),
        ce_oi=_non_negative_float(ce_oi, "ce_oi"),
        pe_oi=_non_negative_float(pe_oi, "pe_oi"),
    )


def _positive_float(value: object, name: str) -> float:
    number = _finite_float(value, name)
    if number <= 0:
        raise OITrackerError(f"{name} must be positive")
    return number


def _non_negative_float(value: object, name: str) -> float:
    number = _finite_float(value, name)
    if number < 0:
        raise OITrackerError(f"{name} cannot be negative")
    return number


def _finite_float(value: object, name: str) -> float:
    if value is None or isinstance(value, bool):
        raise OITrackerError(f"{name} must be numeric")
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise OITrackerError(f"{name} must be numeric") from exc
    if not math.isfinite(number):
        raise OITrackerError(f"{name} must be finite")
    return number
