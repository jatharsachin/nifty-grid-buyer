from __future__ import annotations

from dataclasses import replace
from datetime import time

import pytest

from src.config import IST
from src.risk_manager import (
    ActionType,
    RiskAction,
    RiskError,
    process_tick,
    record_fill_adjustment,
    with_active_sl,
)
from tests.helpers import ist, settings, state


def _types(actions: list[RiskAction]) -> list[ActionType]:
    return [action.action_type for action in actions]


def test_stop_loss_triggers_at_or_below_active_sl_and_sets_kill_switch():
    original = state(entry_price=100, initial_lots=4, active_sl=80)
    planned, actions = process_tick(original, 79.95, ist(10, 30), settings())

    assert original.remaining_lots == 4
    assert planned.remaining_lots == 0
    assert planned.status == "CLOSED"
    assert planned.kill_switch is True
    assert ActionType.SET_KILL_SWITCH in _types(actions)
    exit_all = next(action for action in actions if action.action_type is ActionType.EXIT_ALL)
    assert exit_all.lots == 4
    assert exit_all.stage == "SL"
    assert exit_all.reason == "stop_loss"
    assert planned.realized_pnl == pytest.approx((79.95 - 100) * 4 * 75)


def test_stop_loss_does_not_trigger_above_active_sl():
    planned, actions = process_tick(state(active_sl=80), 80.05, ist(10, 30), settings())
    assert planned.remaining_lots == 4
    assert ActionType.EXIT_ALL not in _types(actions)


def test_t1_scales_out_half_and_moves_stop_to_entry():
    planned, actions = process_tick(state(initial_lots=4), 125.0, ist(10, 30), settings())
    assert planned.t1_done is True
    assert planned.t1_exit_qty == 150
    assert planned.t1_exit_price == 125.0
    assert planned.remaining_lots == 2
    assert planned.active_sl == 100.0
    assert planned.realized_pnl == pytest.approx((125 - 100) * 2 * 75)
    partial = next(action for action in actions if action.action_type is ActionType.SELL_PARTIAL)
    assert partial.stage == "T1"
    assert partial.lots == 2
    assert any(action.action_type is ActionType.MOVE_SL for action in actions)


def test_t2_and_t3_scale_out_and_t4_moves_runner_stop():
    planned, actions = process_tick(state(initial_lots=4), 150.0, ist(10, 30), settings())
    assert planned.t1_done and planned.t2_done
    assert planned.remaining_lots == 1
    assert planned.active_sl == 125.0
    assert [action.stage for action in actions if action.action_type is ActionType.SELL_PARTIAL] == [
        "T1",
        "T2",
    ]

    planned, actions = process_tick(state(initial_lots=4), 200.0, ist(10, 30), settings())
    assert planned.t1_done and planned.t2_done
    assert planned.runner_sl_stepped is True
    assert planned.remaining_lots == 1
    assert planned.active_sl == 175.0
    assert any(
        action.action_type is ActionType.MOVE_SL and action.stage == "T4"
        for action in actions
    )


def test_single_lot_position_is_never_fully_scaled_out_by_targets():
    planned, actions = process_tick(state(initial_lots=1, remaining_lots=1), 200.0, ist(10, 30), settings())
    assert planned.remaining_lots == 1
    assert ActionType.SELL_PARTIAL not in _types(actions)
    assert planned.runner_sl_stepped is True


def test_daily_max_loss_forces_exit():
    planned, actions = process_tick(
        state(active_sl=50, day_pnl_offset=-500),
        90.0,
        ist(10, 30),
        settings(daily_max_loss_rs=1000),
    )
    assert planned.remaining_lots == 0
    assert planned.kill_switch is True
    assert ActionType.SET_KILL_SWITCH in _types(actions)
    exit_all = next(action for action in actions if action.action_type is ActionType.EXIT_ALL)
    assert exit_all.stage == "DAILY_LOSS"


def test_trailing_stop_after_t1_does_not_set_kill_switch():
    original = replace(
        state(active_sl=100.0, remaining_lots=2),
        t1_done=True,
        t1_exit_qty=150,
        t1_exit_price=125.0,
        realized_pnl=(125 - 100) * 2 * 75,
    )
    planned, actions = process_tick(original, 100.0, ist(10, 30), settings())

    assert ActionType.EXIT_ALL in _types(actions)
    assert ActionType.SET_KILL_SWITCH not in _types(actions)
    assert planned.kill_switch is False
    assert planned.status == "CLOSED"


def test_trailing_stop_after_t2_at_t1_level_does_not_set_kill_switch():
    original = replace(
        state(active_sl=125.0, remaining_lots=1),
        t1_done=True,
        t2_done=True,
        t1_exit_qty=150,
        t2_exit_qty=75,
        realized_pnl=(125 - 100) * 2 * 75 + (150 - 100) * 75,
    )
    planned, actions = process_tick(original, 125.0, ist(10, 30), settings())

    assert ActionType.EXIT_ALL in _types(actions)
    assert ActionType.SET_KILL_SWITCH not in _types(actions)
    assert planned.kill_switch is False


def test_partial_target_exits_never_set_kill_switch():
    planned, actions = process_tick(state(initial_lots=4), 200.0, ist(10, 30), settings())

    assert [action.stage for action in actions if action.action_type is ActionType.SELL_PARTIAL] == [
        "T1",
        "T2",
    ]
    assert ActionType.SET_KILL_SWITCH not in _types(actions)
    assert planned.kill_switch is False


def test_squareoff_forces_exit():
    planned, actions = process_tick(
        state(),
        100.0,
        ist(15, 0),
        settings(squareoff=time(14, 52, tzinfo=IST)),
    )
    assert planned.remaining_lots == 0
    exit_all = next(action for action in actions if action.action_type is ActionType.EXIT_ALL)
    assert exit_all.stage == "SQUAREOFF"
    assert exit_all.reason == "square_off"
    assert ActionType.SET_KILL_SWITCH not in _types(actions)
    assert planned.kill_switch is False


def test_partial_t1_fill_is_restored_without_over_selling():
    planned, actions = process_tick(state(initial_lots=4), 125.0, ist(10, 30), settings())
    action = next(action for action in actions if action.action_type is ActionType.SELL_PARTIAL)
    adjusted = record_fill_adjustment(planned, action, filled_lots=1, fill_price=124.0)

    assert adjusted.remaining_lots == 3
    assert adjusted.t1_done is False
    assert adjusted.t1_exit_qty == 75
    assert adjusted.t1_exit_price == 124.0
    assert adjusted.status == "OPEN"
    assert adjusted.realized_pnl == pytest.approx((124 - 100) * 1 * 75)

    retried, retry_actions = process_tick(adjusted, 125.0, ist(10, 31), settings())
    retry = next(action for action in retry_actions if action.action_type is ActionType.SELL_PARTIAL)
    assert retry.lots == 1
    assert retried.remaining_lots == 2
    assert retried.t1_done is True


def test_zero_fill_target_restores_all_lots():
    planned, actions = process_tick(state(initial_lots=4), 125.0, ist(10, 30), settings())
    action = next(action for action in actions if action.action_type is ActionType.SELL_PARTIAL)
    adjusted = record_fill_adjustment(planned, action, filled_lots=0, fill_price=125.0)

    assert adjusted.remaining_lots == 4
    assert adjusted.realized_pnl == 0
    assert adjusted.t1_done is False
    assert adjusted.t1_exit_qty == 0


def test_partial_stop_loss_exit_restores_remaining_lots():
    planned, actions = process_tick(state(active_sl=80), 79.95, ist(10, 30), settings())
    action = next(action for action in actions if action.action_type is ActionType.EXIT_ALL)
    adjusted = record_fill_adjustment(planned, action, filled_lots=2, fill_price=79.0)

    assert adjusted.remaining_lots == 2
    assert adjusted.status == "OPEN"
    assert adjusted.kill_switch is True
    assert adjusted.realized_pnl == pytest.approx((79 - 100) * 2 * 75)
    assert adjusted.exit_reason == ""


def test_fill_adjustment_validates_inputs():
    planned, actions = process_tick(state(initial_lots=4), 125.0, ist(10, 30), settings())
    action = next(action for action in actions if action.action_type is ActionType.SELL_PARTIAL)
    with pytest.raises(RiskError):
        record_fill_adjustment(planned, action, filled_lots=3, fill_price=125)
    with pytest.raises(RiskError):
        record_fill_adjustment(planned, action, filled_lots=-1, fill_price=125)
    with pytest.raises(RiskError):
        record_fill_adjustment(planned, action, filled_lots=1, fill_price=0)


def test_invalid_position_state_is_rejected():
    with pytest.raises(RiskError):
        process_tick(state(direction="XX"), 100, ist(), settings())
    with pytest.raises(RiskError):
        process_tick(state(entry_time=ist().replace(tzinfo=None)), 100, ist(), settings())
    with pytest.raises(RiskError):
        process_tick(state(), 0, ist(), settings())
    with pytest.raises(RiskError):
        process_tick(state(), 100, ist().replace(tzinfo=None), settings())


def test_with_active_sl_returns_a_copy():
    original = state(active_sl=80)
    updated = with_active_sl(original, 95)
    assert original.active_sl == 80
    assert updated.active_sl == 95
