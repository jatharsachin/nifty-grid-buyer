from __future__ import annotations

import pytest

from src.oi_tracker import OITracker, OITrackerError, StrikeOI
from tests.helpers import (
    STRIKES,
    add_bearish_polls,
    add_bullish_polls,
    ist,
    no_trade_oi,
)


def test_delta_pcr_bullish_signal():
    tracker = add_bullish_polls(OITracker(), 4)

    assert tracker.snapshot_count == 4
    assert tracker.delta_pcr is not None and tracker.delta_pcr > 1.25
    assert tracker.pcr_rising(2) is True
    assert tracker.ce_bullish() is True
    assert tracker.pe_bearish() is False
    assert tracker.oi_stale_warning is False


def test_delta_pcr_bearish_signal():
    tracker = add_bearish_polls(OITracker(), 4)

    assert tracker.delta_pcr is not None and tracker.delta_pcr < 0.75
    assert tracker.pcr_falling(2) is True
    assert tracker.pe_bearish() is True
    assert tracker.ce_bullish() is False


def test_one_snapshot_cannot_confirm_a_direction():
    tracker = no_trade_oi()
    assert tracker.snapshot_count == 1
    assert tracker.delta_pcr is None
    assert tracker.ce_bullish() is False
    assert tracker.pe_bearish() is False


def test_stale_oi_warning_after_repeated_identical_polls():
    tracker = OITracker(stale_after_polls=3)
    strikes = [StrikeOI(strike, 1000.0, 2000.0) for strike in STRIKES]
    for _ in range(5):
        tracker.add_snapshot(strikes, 20000.0, ist())
    assert tracker.unchanged_polls >= 3
    assert tracker.oi_stale_warning is True


def test_atm_window_limit_and_duplicate_validation():
    tracker = OITracker(window_half_width=1)
    many = [StrikeOI(strike, 1000.0, 1000.0) for strike in range(19900, 20200, 50)]
    snapshot = tracker.add_snapshot(many, 20000.0, ist())
    assert len(snapshot.strikes) <= 3
    assert min(item.strike for item in snapshot.strikes) <= 20000 <= max(
        item.strike for item in snapshot.strikes
    )

    with pytest.raises(OITrackerError, match="Duplicate"):
        tracker.add_snapshot(
            [StrikeOI(20000, 1, 1), StrikeOI(20000, 2, 2)],
            20000,
            ist(),
        )
    with pytest.raises(OITrackerError):
        tracker.add_snapshot([], 20000, ist())
    with pytest.raises(OITrackerError, match="timezone-aware"):
        tracker.add_snapshot([StrikeOI(20000, 1, 1)], 20000, ist().replace(tzinfo=None))


def test_writer_traps():
    ce_trap = OITracker()
    ce_trap.add_snapshot(
        [StrikeOI(strike, 1000.0, 1000.0) for strike in STRIKES],
        20000.0,
        ist(),
    )
    changed = []
    for strike in STRIKES:
        ce = 990.0 if strike == 20000 else 1000.0
        pe = 1020.0 if strike == 20000 else 1000.0
        changed.append(StrikeOI(strike, ce, pe))
    ce_trap.add_snapshot(changed, 20000.0, ist(minute=1))
    assert ce_trap.ce_writer_trap() is True

    pe_trap = OITracker()
    pe_trap.add_snapshot(
        [StrikeOI(strike, 1000.0, 1000.0) for strike in STRIKES],
        20000.0,
        ist(),
    )
    changed = []
    for strike in STRIKES:
        ce = 1020.0 if strike == 20000 else 1000.0
        pe = 990.0 if strike == 20000 else 1000.0
        changed.append(StrikeOI(strike, ce, pe))
    pe_trap.add_snapshot(changed, 20000.0, ist(minute=1))
    assert pe_trap.pe_writer_trap() is True


def test_snapshot_age():
    tracker = OITracker()
    tracker.add_snapshot(
        [StrikeOI(strike, 1000.0, 1000.0) for strike in STRIKES],
        20000.0,
        ist(minute=0),
    )
    assert tracker.snapshot_age_seconds(ist(minute=30)) == pytest.approx(1800)
    with pytest.raises(OITrackerError):
        tracker.snapshot_age_seconds(ist().replace(tzinfo=None))
