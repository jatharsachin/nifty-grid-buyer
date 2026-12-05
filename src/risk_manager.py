"""Position risk state machine (pure logic; no network or storage imports)."""

from __future__ import annotations

import copy
import math
from dataclasses import dataclass, field, replace
from datetime import datetime, time
from enum import Enum
from typing import Protocol

T1_MULTIPLE = 1.25
T2_MULTIPLE = 1.50
T3_MULTIPLE = 1.75
T4_MULTIPLE = 2.00
T4_SL_MULTIPLE = 1.75


class RiskError(ValueError):
    """Raised when the risk engine receives invalid state or prices."""


class RiskConfig(Protocol):
    initial_sl_pct: float
    t1_sl_buffer_pct: float
    daily_max_loss_rs: float
    squareoff: time


class ActionType(str, Enum):
    SELL_PARTIAL = "SELL_PARTIAL"
    EXIT_ALL = "EXIT_ALL"
    MOVE_SL = "MOVE_SL"
    SET_KILL_SWITCH = "SET_KILL_SWITCH"
    NONE = "NONE"


@dataclass
class PositionState:
    symbol: str
    direction: str
    entry_price: float
    initial_lots: int
    remaining_lots: int
    lot_size: int
    entry_time: datetime
    active_sl: float
    t1_done: bool = False
    t2_done: bool = False
    t3_done: bool = False
    runner_sl_stepped: bool = False
    kill_switch: bool = False
    peak_ltp: float = 0.0
    max_drawdown: float = 0.0
    realized_pnl: float = 0.0
    # Realised P&L from earlier trades today.  Daily-loss checks use
    # ``day_pnl_offset + realized_pnl + open MTM``.
    day_pnl_offset: float = 0.0
    status: str = "OPEN"

    # Journal / execution bookkeeping (optional, not part of the decision math).
    t1_exit_price: float | None = None
    t1_exit_qty: int = 0
    t2_exit_price: float | None = None
    t2_exit_qty: int = 0
    t3_exit_price: float | None = None
    t3_exit_qty: int = 0
    exit_reason: str = ""
    vix_mode: str = ""
    order_ids: list[str] = field(default_factory=list)
    position_id: str = ""

    @property
    def quantity(self) -> int:
        return self.remaining_lots * self.lot_size

    @property
    def initial_quantity(self) -> int:
        return self.initial_lots * self.lot_size

    @property
    def is_open(self) -> bool:
        return self.status.upper() == "OPEN" and self.remaining_lots > 0

    def open_mtm(self, ltp: float) -> float:
        return (float(ltp) - self.entry_price) * self.remaining_lots * self.lot_size


@dataclass(frozen=True)
class RiskAction:
    action_type: ActionType
    lots: int = 0
    reason: str = ""
    price_reference: float | None = None
    stage: str = ""

    @property
    def quantity(self) -> int:
        return self.lots


def process_tick(
    state: PositionState,
    ltp: float,
    now_ist: datetime,
    config: RiskConfig,
) -> tuple[PositionState, list[RiskAction]]:
    """Apply one tick to a position and return ``(new_state, actions)``.

    The function never mutates the supplied state.  Repeated calls with the
    same tick cannot emit the same target stage twice because stage flags are
    carried in the returned state.
    """

    _validate_state(state)
    price = _positive_price(ltp)
    if now_ist.tzinfo is None or now_ist.utcoffset() is None:
        raise RiskError("now_ist must be timezone-aware")

    new_state = copy.deepcopy(state)
    actions: list[RiskAction] = []
    if not new_state.is_open:
        if new_state.remaining_lots <= 0 and new_state.status.upper() != "CLOSED":
            new_state.status = "CLOSED"
        return new_state, actions

    if new_state.active_sl <= 0:
        new_state.active_sl = new_state.entry_price * (1 - config.initial_sl_pct)

    if new_state.peak_ltp <= 0:
        new_state.peak_ltp = price
    new_state.peak_ltp = max(new_state.peak_ltp, price)
    drawdown_rupees = max(0.0, new_state.peak_ltp - price) * new_state.remaining_lots * new_state.lot_size
    new_state.max_drawdown = max(new_state.max_drawdown, drawdown_rupees)

    local_time = _local_time(now_ist, config.squareoff)
    if local_time >= config.squareoff:
        actions.extend(_force_exit(
            new_state,
            price,
            reason="square_off",
            stage="SQUAREOFF",
            set_kill=False,
        ))
        new_state.status = "CLOSED"
        return new_state, actions

    if new_state.kill_switch:
        actions.extend(_force_exit(
            new_state,
            price,
            reason="kill_switch_active",
            stage="KILL_SWITCH",
            set_kill=False,
        ))
        new_state.status = "CLOSED"
        return new_state, actions

    if price <= new_state.active_sl:
        # Only a losing full exit arms the kill switch. A trailing stop after
        # T1/T2 is at breakeven or better and must not stop the day.
        exit_pnl = (
            new_state.realized_pnl
            + (price - new_state.entry_price) * new_state.remaining_lots * new_state.lot_size
        )
        actions.extend(_force_exit(
            new_state,
            price,
            reason="stop_loss",
            stage="SL",
            set_kill=exit_pnl < 0,
        ))
        new_state.status = "CLOSED"
        return new_state, actions

    effective_day_pnl = (
        new_state.day_pnl_offset
        + new_state.realized_pnl
        + (price - new_state.entry_price) * new_state.remaining_lots * new_state.lot_size
    )
    if effective_day_pnl <= -abs(config.daily_max_loss_rs):
        actions.extend(_force_exit(
            new_state,
            price,
            reason="daily_max_loss",
            stage="DAILY_LOSS",
            set_kill=True,
        ))
        new_state.status = "CLOSED"
        return new_state, actions

    entry = new_state.entry_price

    if not new_state.t1_done and price >= entry * T1_MULTIPLE:
        new_state.t1_done = True
        lots = _partial_lots(new_state, stage="T1")
        if lots > 0:
            _execute_partial(
                new_state,
                lots=lots,
                exit_price=entry * T1_MULTIPLE,
                reason="target_t1",
                stage="T1",
                actions=actions,
            )
        _move_stop(
            new_state,
            new_sl=entry * (1 - config.t1_sl_buffer_pct),
            reason="trail_sl_to_t1",
            stage="T1",
            actions=actions,
        )

    if not new_state.t2_done and price >= entry * T2_MULTIPLE:
        new_state.t2_done = True
        lots = _partial_lots(new_state, stage="T2")
        if lots > 0:
            _execute_partial(
                new_state,
                lots=lots,
                exit_price=entry * T2_MULTIPLE,
                reason="target_t2",
                stage="T2",
                actions=actions,
            )
        _move_stop(
            new_state,
            new_sl=entry * T1_MULTIPLE,
            reason="trail_sl_to_t2",
            stage="T2",
            actions=actions,
        )

    if not new_state.t3_done and price >= entry * T3_MULTIPLE:
        new_state.t3_done = True
        lots = _partial_lots(new_state, stage="T3")
        if lots > 0:
            _execute_partial(
                new_state,
                lots=lots,
                exit_price=entry * T3_MULTIPLE,
                reason="target_t3",
                stage="T3",
                actions=actions,
            )
        _move_stop(
            new_state,
            new_sl=entry * T2_MULTIPLE,
            reason="trail_sl_to_t3",
            stage="T3",
            actions=actions,
        )

    if (
        not new_state.runner_sl_stepped
        and price >= entry * T4_MULTIPLE
        and new_state.remaining_lots > 0
    ):
        new_state.runner_sl_stepped = True
        _move_stop(
            new_state,
            new_sl=entry * T4_SL_MULTIPLE,
            reason="runner_target",
            stage="T4",
            actions=actions,
        )

    if new_state.remaining_lots <= 0:
        new_state.status = "CLOSED"
    return new_state, actions


def record_fill_adjustment(
    state: PositionState,
    action: RiskAction,
    filled_lots: int,
    fill_price: float,
) -> PositionState:
    """Adjust a risk state after a real exit fill differs from the plan.

    The risk engine books partial exits optimistically at target prices.  If
    the broker fills fewer lots or at a different price, main calls this helper
    once per action.  Unfilled exit lots are restored so the next tick can
    retry the exit safely.
    """

    if action.action_type not in (ActionType.SELL_PARTIAL, ActionType.EXIT_ALL):
        return copy.deepcopy(state)
    _positive_price(fill_price)
    if filled_lots < 0:
        raise RiskError("filled_lots cannot be negative")
    adjusted = copy.deepcopy(state)
    planned_lots = action.lots
    if filled_lots > planned_lots:
        raise RiskError("filled_lots cannot exceed the planned exit lots")
    planned_price = (
        float(action.price_reference)
        if action.price_reference is not None
        else fill_price
    )
    if planned_price <= 0:
        planned_price = fill_price

    unfilled = planned_lots - filled_lots
    if unfilled:
        # The planning step booked the exit at ``planned_price`` for every
        # planned lot.  Unfilled lots are still held, so put the position back
        # and reverse the P&L booked for those lots.
        adjusted.remaining_lots = min(
            adjusted.initial_lots,
            adjusted.remaining_lots + unfilled,
        )
        adjusted.realized_pnl -= (
            (planned_price - adjusted.entry_price) * unfilled * adjusted.lot_size
        )
        adjusted.status = "OPEN"
        _adjust_stage_after_partial(
            adjusted,
            stage=action.stage,
            unfilled_lots=unfilled,
            fill_price=fill_price,
        )

    # Correct the fill-price difference on the lots that actually filled.
    adjusted.realized_pnl += (
        (fill_price - planned_price) * filled_lots * adjusted.lot_size
    )
    if filled_lots > 0:
        _record_stage_fill(adjusted, action.stage, filled_lots, fill_price)
    return adjusted


def _adjust_stage_after_partial(
    state: PositionState,
    *,
    stage: str,
    unfilled_lots: int,
    fill_price: float,
) -> None:
    """Keep stage bookkeeping consistent after a partial broker fill."""

    stage = (stage or "").upper()
    unfilled_units = unfilled_lots * state.lot_size
    if stage == "T1":
        state.t1_done = False
        state.t1_exit_qty = max(0, state.t1_exit_qty - unfilled_units)
        state.t1_exit_price = fill_price if state.t1_exit_qty > 0 else None
    elif stage == "T2":
        state.t2_done = False
        state.t2_exit_qty = max(0, state.t2_exit_qty - unfilled_units)
        state.t2_exit_price = fill_price if state.t2_exit_qty > 0 else None
    elif stage == "T3":
        state.t3_done = False
        state.t3_exit_qty = max(0, state.t3_exit_qty - unfilled_units)
        state.t3_exit_price = fill_price if state.t3_exit_qty > 0 else None
    elif stage in {"SL", "KILL_SWITCH", "DAILY_LOSS", "SQUAREOFF"}:
        state.exit_reason = ""
    # A failed T4 stop-move cannot happen because T4 only moves the stop.
    # Keep the runner stop where it was if the position was restored.
    if stage == "T4":
        state.runner_sl_stepped = False


def _record_stage_fill(
    state: PositionState,
    stage: str,
    filled_lots: int,
    fill_price: float,
) -> None:
    stage = (stage or "").upper()
    if stage in {"T1", "T2", "T3"} and filled_lots > 0:
        # The planning step already added the full planned quantity; refill
        # bookkeeping must reflect what actually happened.  The caller has
        # already removed the unfilled quantity through
        # ``_adjust_stage_after_partial``.
        units = filled_lots * state.lot_size
        if stage == "T1":
            state.t1_exit_qty = max(state.t1_exit_qty, units)
            state.t1_exit_price = fill_price
        elif stage == "T2":
            state.t2_exit_qty = max(state.t2_exit_qty, units)
            state.t2_exit_price = fill_price
        else:
            state.t3_exit_qty = max(state.t3_exit_qty, units)
            state.t3_exit_price = fill_price


def _force_exit(
    state: PositionState,
    price: float,
    *,
    reason: str,
    stage: str,
    set_kill: bool,
) -> list[RiskAction]:
    actions: list[RiskAction] = []
    if set_kill and not state.kill_switch:
        state.kill_switch = True
        actions.append(RiskAction(
            action_type=ActionType.SET_KILL_SWITCH,
            reason=reason,
            stage=stage,
        ))
    lots = state.remaining_lots
    if lots > 0:
        state.realized_pnl += (price - state.entry_price) * lots * state.lot_size
        state.remaining_lots = 0
        state.exit_reason = reason
        actions.append(RiskAction(
            action_type=ActionType.EXIT_ALL,
            lots=lots,
            reason=reason,
            price_reference=price,
            stage=stage,
        ))
    return actions


def _partial_lots(state: PositionState, *, stage: str) -> int:
    remaining = state.remaining_lots
    if remaining <= 1:
        return 0
    if stage == "T1":
        target = max(1, int(math.floor(state.initial_lots * 0.5)))
        done = state.t1_exit_qty // state.lot_size
    elif stage == "T2":
        after_t1 = state.initial_lots - state.t1_exit_qty // state.lot_size
        target = max(1, int(math.floor(after_t1 * 0.5))) if after_t1 > 1 else 0
        done = state.t2_exit_qty // state.lot_size
    elif stage == "T3":
        after_t1_t2 = (
            state.initial_lots
            - state.t1_exit_qty // state.lot_size
            - state.t2_exit_qty // state.lot_size
        )
        target = max(1, int(math.floor(after_t1_t2 * 0.5))) if after_t1_t2 > 1 else 0
        done = state.t3_exit_qty // state.lot_size
    else:
        target = max(1, int(math.floor(remaining * 0.5)))
        done = 0
    lots = target - done
    if lots <= 0:
        return 0
    return min(lots, remaining - 1)


def _execute_partial(
    state: PositionState,
    *,
    lots: int,
    exit_price: float,
    reason: str,
    stage: str,
    actions: list[RiskAction],
) -> None:
    state.remaining_lots -= lots
    state.realized_pnl += (exit_price - state.entry_price) * lots * state.lot_size
    if stage == "T1":
        state.t1_exit_price = exit_price
        state.t1_exit_qty += lots * state.lot_size
    elif stage == "T2":
        state.t2_exit_price = exit_price
        state.t2_exit_qty += lots * state.lot_size
    elif stage == "T3":
        state.t3_exit_price = exit_price
        state.t3_exit_qty += lots * state.lot_size
    actions.append(RiskAction(
        action_type=ActionType.SELL_PARTIAL,
        lots=lots,
        reason=reason,
        price_reference=exit_price,
        stage=stage,
    ))


def _move_stop(
    state: PositionState,
    *,
    new_sl: float,
    reason: str,
    stage: str,
    actions: list[RiskAction],
) -> None:
    if new_sl <= state.active_sl + 1e-9:
        return
    state.active_sl = float(new_sl)
    actions.append(RiskAction(
        action_type=ActionType.MOVE_SL,
        reason=reason,
        price_reference=state.active_sl,
        stage=stage,
    ))


def _validate_state(state: PositionState) -> None:
    if not state.symbol or not state.direction:
        raise RiskError("Position state needs a symbol and direction")
    if state.direction.upper() not in {"CE", "PE"}:
        raise RiskError("Position direction must be CE or PE")
    _positive_price(state.entry_price)
    if state.initial_lots < 1 or state.lot_size < 1:
        raise RiskError("initial_lots and lot_size must be at least 1")
    if state.remaining_lots < 0 or state.remaining_lots > state.initial_lots:
        raise RiskError("remaining_lots must be between 0 and initial_lots")
    if state.entry_time.tzinfo is None or state.entry_time.utcoffset() is None:
        raise RiskError("entry_time must be timezone-aware")


def _positive_price(value: float) -> float:
    if isinstance(value, bool):
        raise RiskError("price must be numeric")
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise RiskError("price must be numeric") from exc
    if not math.isfinite(number) or number <= 0:
        raise RiskError("price must be positive and finite")
    return number


def _local_time(now_ist: datetime, reference_time: time) -> time:
    tz = reference_time.tzinfo
    if tz is None:
        raise RiskError("squareoff time must be timezone-aware")
    local = now_ist.astimezone(tz)
    return local.timetz().replace(tzinfo=tz)


def with_active_sl(state: PositionState, sl: float) -> PositionState:
    """Small convenience used by recovery code, kept pure."""

    return replace(state, active_sl=float(sl))
