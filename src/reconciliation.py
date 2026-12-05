"""Startup reconciliation against OpenAlgo's order and position books.

OpenAlgo is the source of truth.  Any mismatch that could affect an order,
fill or open position puts the process into SAFE_MODE instead of guessing.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from typing import Any

from .config import RunMode, normalize_run_mode
from .models import OrderIntentRecord, PositionSnapshot, TradePosition


@dataclass
class RecoveryReport:
    safe_mode: bool
    reasons: list[str] = field(default_factory=list)
    positions: list[TradePosition] = field(default_factory=list)
    broker_positions: list[PositionSnapshot] = field(default_factory=list)
    details: dict[str, Any] = field(default_factory=dict)


def reconcile_startup(
    *,
    store: Any,
    broker: Any,
    execution: Any,
    mode: RunMode | str,
    trade_date: date,
    strategy_name: str,
    logger: Any,
) -> RecoveryReport:
    reasons: list[str] = []
    details: dict[str, Any] = {}
    selected_mode = normalize_run_mode(mode)

    if selected_mode is RunMode.DRY_RUN:
        positions = store.load_positions(open_only=True)
        report = RecoveryReport(
            safe_mode=False,
            positions=positions,
            details={"dry_run": True, "reused_open_positions": len(positions)},
        )
        store.record_reconciliation("OK", report.details)
        return report

    try:
        broker_positions = broker.positionbook()
    except Exception as exc:  # noqa: BLE001
        reasons.append(f"Positionbook unavailable at startup: {exc}")
        broker_positions = []
        report = RecoveryReport(
            safe_mode=True,
            reasons=reasons,
            broker_positions=[],
            details={"error": str(exc)},
        )
        _mark_safe(store, trade_date, logger, report)
        return report

    unfinished = [
        intent
        for intent in store.list_unfinished_intents()
        if _intent_matches_mode(intent.mode, selected_mode)
    ]
    details["unfinished_intents"] = len(unfinished)
    for intent in unfinished:
        try:
            _reconcile_intent(
                intent=intent,
                store=store,
                broker=broker,
                execution=execution,
                strategy_name=strategy_name,
                logger=logger,
            )
            refreshed = store.get_intent(intent.intent_id)
            if refreshed and refreshed.filled_quantity > 0:
                reasons.append(
                    f"Recovered fills on unfinished intent {refreshed.intent_id[:8]} "
                    f"({refreshed.filled_quantity} units); manual reconciliation required"
                )
        except Exception as exc:  # noqa: BLE001
            reasons.append(f"Could not reconcile intent {intent.intent_id[:8]}: {exc}")

    local_positions = store.load_positions(open_only=True)
    watched_symbols = {
        position.symbol.upper()
        for position in local_positions
    } | {
        intent.symbol.upper()
        for intent in store.list_unfinished_intents()
    } | {
        intent.symbol.upper()
        for intent in store.list_intents_for_date(trade_date)
    }

    recovered: list[TradePosition] = []
    for position in local_positions:
        net_quantity = _net_quantity(broker_positions, position.symbol, position.exchange)
        expected = position.remaining_lots * position.lot_size
        if net_quantity == expected and expected > 0:
            recovered.append(position)
        elif net_quantity == 0:
            position.state.status = "CLOSED"
            position.state.remaining_lots = 0
            position.state.exit_reason = "broker_flat_reconciled"
            store.upsert_position(position)
            reasons.append(
                f"Local position {position.position_id[:8]} was open but OpenAlgo is flat"
            )
        else:
            reasons.append(
                f"Position mismatch for {position.symbol}: local {expected} units, "
                f"OpenAlgo {net_quantity} units"
            )

    local_symbols = {position.symbol.upper() for position in local_positions}
    for snapshot in broker_positions:
        symbol = snapshot.symbol.upper()
        if symbol not in watched_symbols or symbol in local_symbols:
            continue
        if int(snapshot.quantity) != 0:
            reasons.append(
                f"OpenAlgo has an unmatched position in {snapshot.symbol}: "
                f"{snapshot.quantity} units"
            )
    details["recovered_positions"] = len(recovered)
    details["open_positions"] = len(local_positions)
    details["broker_positions"] = len(broker_positions)
    report = RecoveryReport(
        safe_mode=bool(reasons),
        reasons=reasons,
        positions=recovered if not reasons else [],
        broker_positions=broker_positions,
        details=details,
    )
    _mark_safe(store, trade_date, logger, report)
    store.record_reconciliation("SAFE_MODE" if report.safe_mode else "OK", details)
    return report


def _reconcile_intent(
    *,
    intent: OrderIntentRecord,
    store: Any,
    broker: Any,
    execution: Any,
    strategy_name: str,
    logger: Any,
) -> None:
    status = intent.status.upper()
    if status == "INTENT" and not intent.broker_order_id:
        store.mark_intent_terminal(
            intent.intent_id,
            "CANCELLED",
            error="Unsent intent cancelled at startup",
        )
        return

    if not intent.broker_order_id:
        matched = _find_order_by_tag(broker, intent, strategy_name)
        if matched is None:
            store.mark_intent_terminal(
                intent.intent_id,
                "UNKNOWN",
                error="Sending was interrupted and no matching broker order was found",
            )
            return
        store.update_intent(
            intent.intent_id,
            broker_order_id=matched.order_id,
            status="OPEN",
        )
        intent = store.get_intent(intent.intent_id) or intent

    if execution is not None and intent.broker_order_id:
        result = execution.poll_intent(intent, tick_size=1.0)
        refreshed = store.get_intent(intent.intent_id)
        if result.get("safe_mode"):
            logger.warning(
                "RECON",
                "Intent could not be reconciled safely",
                intent_id=intent.intent_id,
                message=result.get("message", ""),
            )
            return
        if refreshed and refreshed.is_active and intent.purpose.upper() == "ENTRY":
            _cancel_entry_intent(broker, store, refreshed, logger)
        return

    if not intent.broker_order_id:
        return
    snapshot = broker.order_status(intent.broker_order_id)
    if snapshot is None:
        return
    if snapshot.is_complete:
        store.mark_intent_terminal(
            intent.intent_id,
            "FILLED",
            filled_quantity=snapshot.filled_quantity,
            average_price=snapshot.average_price or None,
        )
    elif snapshot.is_rejected:
        store.mark_intent_terminal(intent.intent_id, "REJECTED")
    elif snapshot.is_cancelled:
        store.mark_intent_terminal(intent.intent_id, "CANCELLED")


def _cancel_entry_intent(broker: Any, store: Any, intent: OrderIntentRecord, logger: Any) -> None:
    try:
        broker.cancel_order(intent.broker_order_id)
    except Exception as exc:  # noqa: BLE001
        store.mark_intent_terminal(
            intent.intent_id, "UNKNOWN", error=f"Startup cancel failed: {exc}"
        )
        logger.warning(
            "RECON", "Could not cancel a recovered entry order",
            intent_id=intent.intent_id, error=str(exc),
        )
        return
    snapshot = broker.order_status(intent.broker_order_id)
    if snapshot is not None and snapshot.is_complete:
        store.mark_intent_terminal(
            intent.intent_id,
            "FILLED",
            filled_quantity=snapshot.filled_quantity,
            average_price=snapshot.average_price or None,
        )
    else:
        store.mark_intent_terminal(
            intent.intent_id,
            "CANCELLED",
            error="Recovered entry order cancelled at startup",
        )


def _find_order_by_tag(broker: Any, intent: OrderIntentRecord, strategy_name: str) -> Any | None:
    orderbook = getattr(broker, "orderbook", None)
    if not callable(orderbook):
        return None
    tag = f"{strategy_name[:20]}:{intent.intent_id[:8]}"
    try:
        orders = orderbook()
    except Exception:
        return None
    matches = [
        order for order in orders
        if str(getattr(order, "strategy", "")) == tag
        and str(getattr(order, "symbol", "")).upper() == intent.symbol.upper()
        and str(getattr(order, "action", "")).upper() == intent.action.upper()
        and int(getattr(order, "quantity", 0)) == intent.quantity
    ]
    return matches[0] if len(matches) == 1 else None


def _net_quantity(
    positions: list[PositionSnapshot],
    symbol: str,
    exchange: str,
    product: str = "MIS",
) -> int:
    total = 0
    for item in positions:
        if item.symbol.upper() != symbol.upper():
            continue
        if item.exchange.upper() != exchange.upper():
            continue
        if product and item.product and item.product.upper() != product.upper():
            continue
        total += int(item.quantity)
    return total


def _intent_matches_mode(stored_mode: str, selected: RunMode) -> bool:
    """Compare a persisted intent mode against the enum selected for this run.

    An unknown persisted value is never treated as a match, so it is
    reconciled instead of being silently ignored.
    """

    try:
        return normalize_run_mode(stored_mode) is selected
    except ValueError:
        return False


def _mark_safe(store: Any, trade_date: date, logger: Any, report: RecoveryReport) -> None:
    if not report.safe_mode:
        return
    try:
        store.set_day_safe_mode(trade_date, True, note="Startup reconciliation mismatch")
    except Exception:
        pass
    logger.critical(
        "RECON",
        "SAFE_MODE: startup reconciliation did not match OpenAlgo books",
        reasons=report.reasons,
    )


__all__ = ["RecoveryReport", "reconcile_startup"]
