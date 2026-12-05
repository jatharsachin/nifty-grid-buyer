"""Shared test helpers and deterministic market fixtures."""

from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Any

from src.config import IST, StrategyConfig
from src.entry_engine import OptionCandidate
from src.oi_tracker import OITracker, StrikeOI
from src.risk_manager import PositionState

STRIKES = (19900.0, 19950.0, 20000.0, 20050.0, 20100.0)


def ist(
    hour: int = 10,
    minute: int = 30,
    *,
    year: int = 2026,
    month: int = 1,
    day: int = 5,
) -> datetime:
    return datetime(year, month, day, hour, minute, tzinfo=IST)


def state(
    *,
    entry_price: float = 100.0,
    initial_lots: int = 4,
    remaining_lots: int | None = None,
    lot_size: int = 75,
    active_sl: float = 80.0,
    entry_time: datetime | None = None,
    direction: str = "CE",
    day_pnl_offset: float = 0.0,
) -> PositionState:
    return PositionState(
        symbol="NIFTY05JAN2620000CE",
        direction=direction,
        entry_price=entry_price,
        initial_lots=initial_lots,
        remaining_lots=initial_lots if remaining_lots is None else remaining_lots,
        lot_size=lot_size,
        entry_time=entry_time or ist(),
        active_sl=active_sl,
        day_pnl_offset=day_pnl_offset,
        position_id="pos-test",
    )


def settings(**overrides: Any) -> StrategyConfig:
    return StrategyConfig(**overrides)


def candidate(
    *,
    strike: float = 20100.0,
    option_type: str = "CE",
    ltp: float = 120.0,
    bid: float = 119.5,
    ask: float = 120.5,
    iv: float | None = 0.18,
    lot_size: int = 75,
    tick_size: float = 0.05,
    option_vwap: float | None = 110.0,
    ltp_move_10s_pct: float | None = 0.0,
) -> OptionCandidate:
    return OptionCandidate(
        symbol=f"NIFTY05JAN26{int(strike)}{option_type}",
        strike=strike,
        option_type=option_type,
        ltp=ltp,
        bid=bid,
        ask=ask,
        iv=iv,
        delta=0.55 if option_type == "CE" else -0.55,
        lot_size=lot_size,
        tick_size=tick_size,
        bid_qty=500,
        ask_qty=500,
        option_vwap=option_vwap,
        ltp_move_10s_pct=ltp_move_10s_pct,
    )


def add_bullish_polls(
    tracker: OITracker,
    count: int = 4,
    *,
    start: datetime | None = None,
) -> OITracker:
    """Build a strict delta-PCR rise (put buildup faster than call buildup)."""

    moment = start or ist(minute=0)
    base = {strike: [1000.0, 1000.0] for strike in STRIKES}
    tracker.add_snapshot(
        [StrikeOI(strike, values[0], values[1]) for strike, values in base.items()],
        20000.0,
        moment,
    )
    pe_steps = (300.0, 400.0, 500.0, 600.0, 700.0)
    for index in range(count - 1):
        pe_delta = pe_steps[min(index, len(pe_steps) - 1)]
        strikes: list[StrikeOI] = []
        for strike in STRIKES:
            ce, pe = base[strike]
            ce += 20.0
            pe += pe_delta / len(STRIKES)
            base[strike] = [ce, pe]
            strikes.append(StrikeOI(strike, ce, pe))
        tracker.add_snapshot(
            strikes,
            20000.0,
            moment + timedelta(minutes=index + 1),
        )
    return tracker


def add_bearish_polls(
    tracker: OITracker,
    count: int = 4,
    *,
    start: datetime | None = None,
) -> OITracker:
    """Build a strict delta-PCR fall (call buildup faster than put buildup)."""

    moment = start or ist(minute=0)
    base = {strike: [1000.0, 1000.0] for strike in STRIKES}
    tracker.add_snapshot(
        [StrikeOI(strike, values[0], values[1]) for strike, values in base.items()],
        20000.0,
        moment,
    )
    pe_steps = (60.0, 50.0, 40.0, 30.0)
    for index in range(count - 1):
        pe_delta = pe_steps[min(index, len(pe_steps) - 1)]
        strikes = []
        for strike in STRIKES:
            ce, pe = base[strike]
            ce += 20.0
            pe += pe_delta / len(STRIKES)
            base[strike] = [ce, pe]
            strikes.append(StrikeOI(strike, ce, pe))
        tracker.add_snapshot(
            strikes,
            20000.0,
            moment + timedelta(minutes=index + 1),
        )
    return tracker


def no_trade_oi() -> OITracker:
    tracker = OITracker()
    tracker.add_snapshot(
        [StrikeOI(strike, 1000.0, 1000.0) for strike in STRIKES],
        20000.0,
        ist(),
    )
    return tracker


def flat_oi_polls(
    count: int = 3,
    *,
    start: datetime | None = None,
    stale_after_polls: int = 10,
) -> OITracker:
    """A warmed-up but directionless OI tracker (no PCR, no writer trap)."""

    moment = start or ist()
    tracker = OITracker(stale_after_polls=stale_after_polls)
    strikes = [StrikeOI(strike, 1000.0, 1000.0) for strike in STRIKES]
    for index in range(count):
        tracker.add_snapshot(strikes, 20000.0, moment + timedelta(minutes=index))
    return tracker


def sample_futures_csv() -> str:
    return (
        "timestamp,open,high,low,close,volume\n"
        "2026-01-05T09:15:00+05:30,20000,20020,19990,20010,1000\n"
        "2026-01-05T09:16:00+05:30,20010,20040,20000,20030,2000\n"
        "2026-01-05T09:17:00+05:30,20030,20050,20020,20040,1500\n"
        "2026-01-05T09:18:00+05:30,20040,20060,20030,20050,500\n"
    )


def expiry_date() -> date:
    return date(2026, 1, 8)


def trade_date() -> date:
    return date(2026, 1, 5)
