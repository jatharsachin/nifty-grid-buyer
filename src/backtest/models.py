"""Offline backtest data structures.

This package never imports ``src.execution`` and never calls an
order-mutating SDK method.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any

from ..oi_tracker import StrikeOI


@dataclass(frozen=True)
class MinuteBar:
    """One minute of a price series (OHLC plus optional quote fields)."""

    timestamp: datetime
    open: float
    high: float
    low: float
    close: float
    volume: float = 0.0
    bid: float | None = None
    ask: float | None = None

    @property
    def typical(self) -> float:
        return (self.high + self.low + self.close) / 3.0


@dataclass
class DayData:
    """Everything available for one trading day."""

    trade_date: date
    fut: list[MinuteBar] = field(default_factory=list)
    spot: list[MinuteBar] = field(default_factory=list)
    vix: list[MinuteBar] = field(default_factory=list)
    options: dict[tuple[float, str], list[MinuteBar]] = field(default_factory=dict)
    option_expiry: date | None = None
    lot_size: int | None = None
    oi_polls: list[tuple[datetime, tuple[StrikeOI, ...], float]] = field(
        default_factory=list
    )
    iv_samples: list[tuple[datetime, str, float]] = field(default_factory=list)
    fut_proxy: str = ""

    @property
    def has_data(self) -> bool:
        return bool(self.fut)


@dataclass
class TradeRecord:
    trade_date: date
    direction: str
    strike: float
    premium_source: str
    entry_time: datetime
    entry_price: float
    exit_time: datetime
    exit_price: float
    lots: int
    stages: tuple[str, ...]
    exit_reason: str
    gross_pnl: float
    net_pnl: float
    costs: float
    charges: float
    score: int
    points: dict[str, bool]
    assumed_spread: bool = False

    def to_row(self) -> dict[str, Any]:
        return {
            "date": self.trade_date.isoformat(),
            "direction": self.direction,
            "strike": self.strike,
            "premium_source": self.premium_source,
            "entry_time": self.entry_time.isoformat(),
            "entry_price": round(self.entry_price, 4),
            "exit_time": self.exit_time.isoformat(),
            "exit_price": round(self.exit_price, 4),
            "lots": self.lots,
            "stages": ",".join(self.stages),
            "exit_reason": self.exit_reason,
            "gross_pnl": round(self.gross_pnl, 2),
            "net_pnl": round(self.net_pnl, 2),
            "costs": round(self.costs, 2),
            "charges": round(self.charges, 4),
            "score": self.score,
            "points": ",".join(key for key, value in self.points.items() if value),
            "assumed_spread": self.assumed_spread,
        }


@dataclass
class DayResult:
    trade_date: date
    trades: list[TradeRecord] = field(default_factory=list)
    counters: dict[str, int] = field(default_factory=dict)
    reject_reasons: dict[str, int] = field(default_factory=dict)
    evaluations: int = 0
    has_fut: bool = True
    fut_proxy: str = ""
    lot_size_source: str = ""

    @property
    def net_pnl(self) -> float:
        return sum(trade.net_pnl for trade in self.trades)


@dataclass
class BacktestResult:
    trades: list[TradeRecord]
    days: list[DayResult]
    summary: dict[str, Any]
    premium_sources: dict[str, int] = field(default_factory=dict)


class UnavailableOI:
    """OI history is not available in a plain backtest.

    It satisfies the OI warmup gates (so the backtest is not blocked by a data
    limitation) while every OI-derived confirmation point stays false.
    """

    snapshot_count = 3

    def snapshot_age_seconds(self, now: datetime) -> float:
        return 0.0

    @property
    def delta_pcr(self) -> None:
        return None

    def pcr_rising(self, polls: int = 2) -> bool:
        return False

    def pcr_falling(self, polls: int = 2) -> bool:
        return False

    def ce_writer_trap(self) -> bool:
        return False

    def pe_writer_trap(self) -> bool:
        return False
