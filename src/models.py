"""Shared data objects for positions, orders and fills."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any, Mapping

from .risk_manager import PositionState


@dataclass
class TradePosition:
    """A risk position plus the contract metadata needed for execution."""

    state: PositionState
    trade_date: date
    strike: float
    expiry: date
    tick_size: float
    freeze_qty: int
    exchange: str = "NFO"
    mode: str = "DRY_RUN"
    run_id: str = ""

    @property
    def position_id(self) -> str:
        return self.state.position_id

    @property
    def symbol(self) -> str:
        return self.state.symbol

    @property
    def direction(self) -> str:
        return self.state.direction

    @property
    def lot_size(self) -> int:
        return self.state.lot_size

    @property
    def remaining_lots(self) -> int:
        return self.state.remaining_lots

    @property
    def is_open(self) -> bool:
        return self.state.is_open

    def quantity_for_lots(self, lots: int) -> int:
        if lots < 0 or lots > self.state.remaining_lots:
            raise ValueError("lots outside the remaining position")
        return int(lots) * self.state.lot_size

    def to_row(self) -> dict[str, Any]:
        s = self.state
        return {
            "position_id": s.position_id,
            "run_id": self.run_id,
            "trade_date": self.trade_date.isoformat(),
            "symbol": s.symbol,
            "exchange": self.exchange,
            "direction": s.direction,
            "strike": float(self.strike),
            "expiry": self.expiry.isoformat(),
            "entry_price": float(s.entry_price),
            "initial_lots": int(s.initial_lots),
            "remaining_lots": int(s.remaining_lots),
            "lot_size": int(s.lot_size),
            "tick_size": float(self.tick_size),
            "freeze_qty": int(self.freeze_qty),
            "entry_time": s.entry_time.isoformat(),
            "active_sl": float(s.active_sl),
            "t1_done": int(s.t1_done),
            "t2_done": int(s.t2_done),
            "t3_done": int(s.t3_done),
            "runner_sl_stepped": int(s.runner_sl_stepped),
            "kill_switch": int(s.kill_switch),
            "peak_ltp": float(s.peak_ltp),
            "max_drawdown": float(s.max_drawdown),
            "realized_pnl": float(s.realized_pnl),
            "day_pnl_offset": float(s.day_pnl_offset),
            "t1_exit_price": s.t1_exit_price,
            "t1_exit_qty": int(s.t1_exit_qty),
            "t2_exit_price": s.t2_exit_price,
            "t2_exit_qty": int(s.t2_exit_qty),
            "t3_exit_price": s.t3_exit_price,
            "t3_exit_qty": int(s.t3_exit_qty),
            "exit_reason": s.exit_reason,
            "vix_mode": s.vix_mode,
            "order_ids_json": json.dumps(list(s.order_ids)),
            "status": s.status,
            "mode": self.mode,
        }


@dataclass
class OrderIntentRecord:
    intent_id: str
    position_id: str
    run_id: str
    created_at: datetime
    updated_at: datetime
    symbol: str
    exchange: str
    action: str
    quantity: int
    lots: int
    price_type: str
    product: str
    purpose: str
    stage: str
    idempotency_key: str
    mode: str
    limit_price: float | None = None
    trigger_price: float | None = None
    status: str = "INTENT"
    broker_order_id: str | None = None
    attempt: int = 0
    filled_quantity: int = 0
    average_price: float | None = None
    error: str = ""

    @property
    def is_terminal(self) -> bool:
        return self.status.upper() in {"FILLED", "REJECTED", "CANCELLED", "SIMULATED"}

    @property
    def is_active(self) -> bool:
        return self.status.upper() in {"INTENT", "SENDING", "OPEN", "PARTIAL", "UNKNOWN"}

    def to_dict(self) -> dict[str, Any]:
        return {
            "intent_id": self.intent_id,
            "position_id": self.position_id,
            "run_id": self.run_id,
            "created_at": self.created_at.isoformat(),
            "updated_at": self.updated_at.isoformat(),
            "symbol": self.symbol,
            "exchange": self.exchange,
            "action": self.action,
            "quantity": self.quantity,
            "lots": self.lots,
            "price_type": self.price_type,
            "limit_price": self.limit_price,
            "trigger_price": self.trigger_price,
            "product": self.product,
            "purpose": self.purpose,
            "stage": self.stage,
            "status": self.status,
            "broker_order_id": self.broker_order_id,
            "attempt": self.attempt,
            "filled_quantity": self.filled_quantity,
            "average_price": self.average_price,
            "error": self.error,
            "idempotency_key": self.idempotency_key,
            "mode": self.mode,
        }


@dataclass
class FillRecord:
    fill_id: str
    intent_id: str
    broker_order_id: str | None
    symbol: str
    action: str
    quantity: int
    price: float
    timestamp: datetime
    trade_date: date
    simulated: bool = False
    raw_hash: str = ""

    @property
    def value(self) -> float:
        return float(self.quantity) * float(self.price)


@dataclass
class TradingDay:
    trade_date: date
    trades_count: int = 0
    loss_trades: int = 0
    realized_pnl: float = 0.0
    kill_switch: bool = False
    safe_mode: bool = False
    notes: str = ""
    updated_at: datetime | None = None
    setups_armed_today: int = 0
    setups_expired_unused_today: int = 0
    setups_blocked_by_anti_chase_today: int = 0
    breakouts_triggered_today: int = 0
    entries_taken_today: int = 0
    iv_solve_ok_today: int = 0
    iv_solve_failed_today: int = 0
    iv_fail_below_intrinsic_today: int = 0
    iv_fail_outside_bracket_today: int = 0
    iv_fail_expired_today: int = 0
    iv_fail_other_today: int = 0


@dataclass(frozen=True)
class PositionSnapshot:
    symbol: str
    exchange: str
    product: str
    quantity: int
    average_price: float
    ltp: float = 0.0
    pnl: float = 0.0


@dataclass(frozen=True)
class OrderSnapshot:
    order_id: str
    symbol: str
    exchange: str
    action: str
    quantity: int
    filled_quantity: int
    average_price: float
    status: str
    price: float = 0.0
    price_type: str = ""
    product: str = ""
    strategy: str = ""
    timestamp: str = ""

    @property
    def is_complete(self) -> bool:
        return self.status.lower() in {"complete", "completed", "filled", "executed"}

    @property
    def is_rejected(self) -> bool:
        return self.status.lower() in {"rejected", "failure", "failed"}

    @property
    def is_cancelled(self) -> bool:
        return self.status.lower() in {"cancelled", "canceled", "cancel pending"}

    @property
    def is_pending(self) -> bool:
        return self.status.lower() in {
            "open", "pending", "trigger pending", "partially filled", "partial",
            "validation pending", "sent", "placed", "new",
        }


@dataclass(frozen=True)
class BrokerTrade:
    order_id: str
    symbol: str
    exchange: str
    action: str
    quantity: int
    average_price: float
    timestamp: str = ""
    product: str = ""
    trade_id: str = ""


@dataclass(frozen=True)
class DepthLevel:
    price: float
    quantity: int
    orders: int = 0


@dataclass(frozen=True)
class DepthQuote:
    symbol: str
    exchange: str
    ltp: float
    bid: float
    ask: float
    bid_qty: int = 0
    ask_qty: int = 0


@dataclass
class EntryExecution:
    ok: bool
    position: TradePosition | None
    message: str
    order_ids: list[str] = field(default_factory=list)
    filled_quantity: int = 0
    average_price: float = 0.0
    simulated: bool = False
    safe_mode: bool = False


@dataclass
class ExitExecution:
    ok: bool
    filled_lots: int
    filled_quantity: int
    average_price: float
    message: str
    safe_mode: bool = False
    order_ids: list[str] = field(default_factory=list)
    simulated: bool = False


__all__ = [
    "BrokerTrade",
    "DepthLevel",
    "DepthQuote",
    "EntryExecution",
    "ExitExecution",
    "FillRecord",
    "OrderIntentRecord",
    "OrderSnapshot",
    "PositionSnapshot",
    "TradePosition",
    "TradingDay",
]
