"""Order execution with persisted intents, fill polling and duplicate guards."""

from __future__ import annotations

import hashlib
import math
import time
import uuid
from datetime import date, datetime
from typing import Any, Callable, Protocol

from .config import RunMode, ensure_ist, now_ist
from .models import (
    EntryExecution,
    ExitExecution,
    FillRecord,
    OrderIntentRecord,
    OrderSnapshot,
    TradePosition,
)
from .oa_client import (
    OpenAlgoError,
    OpenAlgoRejectedError,
    OrderResult,
    OrderUncertainError,
)
from .system_utils import chunk_quantity, round_up_to_tick


class BrokerProtocol(Protocol):
    def place_order(self, **kwargs: Any) -> OrderResult: ...
    def modify_order(self, **kwargs: Any) -> None: ...
    def cancel_order(self, order_id: str, strategy: str | None = None) -> None: ...
    def order_status(self, order_id: str, strategy: str | None = None) -> OrderSnapshot | None: ...
    def depth(self, symbol: str, exchange: str) -> Any: ...
    def quotes(self, symbol: str, exchange: str) -> Any: ...
    def positionbook(self) -> list[Any]: ...
    def tradebook(self) -> list[Any]: ...


class ExecutionError(RuntimeError):
    """Raised for invalid execution requests."""


class ExecutionUncertain(ExecutionError):
    """The broker reported fills but no safe fill price was available."""


FLATTEN_STAGES = (
    "SL",
    "KILL_SWITCH",
    "DAILY_LOSS",
    "SQUAREOFF",
    "DAY_CLOSE",
    "SHUTDOWN",
)


class ExecutionEngine:
    def __init__(
        self,
        *,
        broker: BrokerProtocol,
        store: Any,
        journal: Any,
        logger: Any,
        mode: RunMode | str,
        strategy_name: str,
        entry_buffer_pct: float = 0.015,
        max_modify_attempts: int = 3,
        product: str = "MIS",
        pre_order_check: Callable[[OrderIntentRecord], None] | None = None,
        clock: Callable[[], datetime] = now_ist,
        sleep: Callable[[float], None] = time.sleep,
        entry_wait_seconds: float = 7.0,
        exit_wait_seconds: float = 20.0,
        poll_seconds: float = 0.5,
    ) -> None:
        self.broker = broker
        self.store = store
        self.journal = journal
        self.logger = logger
        self.mode = mode.value if isinstance(mode, RunMode) else str(mode).upper()
        self.dry_run = self.mode == RunMode.DRY_RUN.value
        self.strategy_name = str(strategy_name)
        self.entry_buffer_pct = float(entry_buffer_pct)
        self.max_modify_attempts = int(max_modify_attempts)
        self.product = str(product)
        self.pre_order_check = pre_order_check
        self._clock = clock
        self._sleep = sleep
        self.entry_wait_seconds = max(0.0, float(entry_wait_seconds))
        self.exit_wait_seconds = max(0.0, float(exit_wait_seconds))
        self.poll_seconds = max(0.0, float(poll_seconds))

    # --------------------------------------------------------------- entries
    def place_entry(
        self,
        *,
        position_id: str,
        run_id: str,
        trade_date: date,
        symbol: str,
        exchange: str,
        direction: str,
        lots: int,
        lot_size: int,
        tick_size: float,
        freeze_qty: int,
        reference_price: float,
    ) -> EntryExecution:
        direction = str(direction).upper()
        if direction not in {"CE", "PE"}:
            raise ExecutionError("Entry direction must be CE or PE")
        lots = int(lots)
        lot_size = int(lot_size)
        if lots < 1 or lot_size < 1:
            raise ExecutionError("Entry lots and lot size must be positive")
        if reference_price <= 0:
            raise ExecutionError("Entry reference price must be positive")
        quantity = lots * lot_size
        chunks = chunk_quantity(quantity, int(freeze_qty), lot_size)
        limit_price = round_up_to_tick(
            float(reference_price) * (1.0 + self.entry_buffer_pct),
            float(tick_size),
        )
        intent_records: list[OrderIntentRecord] = []
        for index, chunk in enumerate(chunks):
            child_lots = chunk // lot_size
            intent = self._new_intent(
                position_id=position_id,
                run_id=run_id,
                symbol=symbol,
                exchange=exchange,
                action="BUY",
                quantity=chunk,
                lots=child_lots,
                price_type="LIMIT",
                limit_price=limit_price,
                product=self.product,
                purpose="ENTRY",
                stage="",
                idempotency_key=f"entry:{position_id}:{index}",
            )
            self.store.record_intent(intent)
            self.journal.order(intent, event="ORDER_INTENT")
            intent_records.append(intent)

        total_filled = 0
        total_value = 0.0
        order_ids: list[str] = []
        safe_mode = False
        message = ""
        for intent in intent_records:
            result = self._send_and_wait(intent, tick_size=float(tick_size), is_entry=True)
            fills = self.store.fills_for_intent(intent.intent_id)
            child_filled = sum(fill.quantity for fill in fills)
            child_value = sum(fill.value for fill in fills)
            total_filled += child_filled
            total_value += child_value
            if intent.broker_order_id:
                order_ids.append(intent.broker_order_id)
            if result["safe_mode"]:
                safe_mode = True
                message = result["message"]
                break
            if child_filled < intent.quantity:
                message = result["message"]
        if safe_mode:
            self.logger.critical(
                "EXEC",
                "Entry order state is uncertain; SAFE_MODE required",
                position_id=position_id,
                filled_quantity=total_filled,
                message=message,
            )
            return EntryExecution(
                ok=False,
                position=None,
                message=message or "Entry order state is uncertain",
                order_ids=order_ids,
                filled_quantity=total_filled,
                average_price=(total_value / total_filled) if total_filled else 0.0,
                safe_mode=True,
            )
        if total_filled <= 0:
            return EntryExecution(
                ok=False,
                position=None,
                message=message or "Entry order did not fill",
                order_ids=order_ids,
            )
        if total_filled % lot_size:
            self.logger.critical(
                "EXEC",
                "Entry fill is not a whole number of lots",
                position_id=position_id,
                filled_quantity=total_filled,
                lot_size=lot_size,
            )
            return EntryExecution(
                ok=False,
                position=None,
                message="Entry fill is not a whole lot multiple; SAFE_MODE required",
                order_ids=order_ids,
                filled_quantity=total_filled,
                average_price=total_value / total_filled,
                safe_mode=True,
            )
        return EntryExecution(
            ok=True,
            position=None,
            message="Entry filled" if total_filled == quantity else "Entry partially filled",
            order_ids=order_ids,
            filled_quantity=total_filled,
            average_price=total_value / total_filled,
            simulated=self.dry_run,
        )

    # ----------------------------------------------------------------- exits
    def place_exit(
        self,
        position: TradePosition,
        *,
        lots: int,
        reason: str,
        stage: str,
        reference_price: float,
    ) -> ExitExecution:
        lots = int(lots)
        if lots < 1:
            raise ExecutionError("Exit lots must be positive")
        if lots > position.remaining_lots:
            lots = position.remaining_lots
        if lots <= 0:
            return ExitExecution(
                ok=True,
                filled_lots=0,
                filled_quantity=0,
                average_price=0.0,
                message="Position is already flat",
                simulated=self.dry_run,
            )
        stage = str(stage or "EXIT").upper()

        active = self._active_exits_for_stage(position.position_id, stage)
        if active:
            return self._resume_active_exits(
                position,
                active,
                requested_lots=lots,
                stage=stage,
            )

        if not self.dry_run:
            net_lots = self._broker_net_lots(position)
            if net_lots is None:
                return ExitExecution(
                    ok=False,
                    filled_lots=0,
                    filled_quantity=0,
                    average_price=0.0,
                    message="Positionbook unavailable; SAFE_MODE required",
                    safe_mode=True,
                )
            if net_lots <= 0:
                return ExitExecution(
                    ok=True,
                    filled_lots=0,
                    filled_quantity=0,
                    average_price=0.0,
                    message="OpenAlgo reports this position already flat",
                    safe_mode=False,
                )
            if net_lots < lots:
                lots = net_lots

        quantity = lots * position.lot_size
        chunks = chunk_quantity(quantity, position.freeze_qty, position.lot_size)
        exit_token = uuid.uuid4().hex[:8]
        intents: list[OrderIntentRecord] = []
        for index, chunk in enumerate(chunks):
            intent = self._new_intent(
                position_id=position.position_id,
                run_id=position.run_id,
                symbol=position.symbol,
                exchange=position.exchange,
                action="SELL",
                quantity=chunk,
                lots=chunk // position.lot_size,
                price_type="MARKET",
                limit_price=None,
                product=self.product,
                purpose="EXIT",
                stage=stage,
                idempotency_key=f"exit:{position.position_id}:{stage}:{exit_token}:{index}",
            )
            self.store.record_intent(intent)
            self.journal.order(intent, event="ORDER_INTENT", reason=reason)
            intents.append(intent)

        total_filled = 0
        total_value = 0.0
        order_ids: list[str] = []
        safe_mode = False
        message = ""
        for intent in intents:
            if self.dry_run:
                self._simulate_fill(intent, price=float(reference_price))
                result = {"safe_mode": False, "message": "simulated"}
            else:
                result = self._send_and_wait(
                    intent,
                    tick_size=position.tick_size,
                    is_entry=False,
                )
            fills = self.store.fills_for_intent(intent.intent_id)
            total_filled += sum(fill.quantity for fill in fills)
            total_value += sum(fill.value for fill in fills)
            if intent.broker_order_id:
                order_ids.append(intent.broker_order_id)
            message = result["message"] or message
            if result["safe_mode"]:
                safe_mode = True
                break

        if total_filled % position.lot_size:
            safe_mode = True
            message = "Exit fill is not a whole lot multiple; SAFE_MODE required"
        filled_lots = total_filled // position.lot_size
        if filled_lots > lots:
            safe_mode = True
            message = "Broker filled more than requested; SAFE_MODE required"
            filled_lots = lots
        return ExitExecution(
            ok=(filled_lots >= lots) and not safe_mode,
            filled_lots=filled_lots,
            filled_quantity=total_filled,
            average_price=(total_value / total_filled) if total_filled else 0.0,
            message=message or ("Exit filled" if filled_lots >= lots else "Exit partially filled"),
            safe_mode=safe_mode,
            order_ids=order_ids,
            simulated=self.dry_run,
        )

    def _active_exits_for_stage(
        self,
        position_id: str,
        stage: str,
    ) -> list[OrderIntentRecord]:
        """Find active exits for a stage, grouping all full-exit stages.

        All stop-loss / kill-switch / square-off exits belong to one logical
        "flatten" operation.  Grouping them prevents a second full exit from
        being sent while an earlier one is still live.
        """

        stages = FLATTEN_STAGES if stage in FLATTEN_STAGES else (stage,)
        lister = getattr(self.store, "list_active_intents", None)
        if callable(lister):
            return lister(
                position_id,
                purpose="EXIT",
                stages=stages,
            )
        # Compatibility for a minimal store implementation.
        found: list[OrderIntentRecord] = []
        for item in stages:
            intent = self.store.find_active_intent(
                position_id,
                purpose="EXIT",
                stage=item,
            )
            if intent is not None:
                found.append(intent)
        return found

    def _resume_active_exits(
        self,
        position: TradePosition,
        active: list[OrderIntentRecord],
        *,
        requested_lots: int,
        stage: str,
    ) -> ExitExecution:
        """Poll live exit orders and return only fills recorded in this call.

        Returning only new fills is deliberate: every fill is booked into the
        local position exactly once, even when an exit is retried on later
        ticks.  A new order is never created while any live exit exists.
        """

        request_quantity = requested_lots * position.lot_size
        before = {
            intent.intent_id: sum(
                fill.quantity for fill in self.store.fills_for_intent(intent.intent_id)
            )
            for intent in active
        }
        safe_mode = False
        messages: list[str] = []
        order_ids: list[str] = []
        for intent in active:
            status = intent.status.upper()
            if intent.broker_order_id:
                order_ids.append(intent.broker_order_id)
            if status == "INTENT" and not intent.broker_order_id:
                # Persisted before send, but the process stopped before the
                # broker call.  No order can exist, so this is safe to cancel.
                self.store.mark_intent_terminal(
                    intent.intent_id,
                    "CANCELLED",
                    error="Unsent exit intent cancelled during recovery",
                )
                messages.append("unsent intent cancelled")
                continue
            if not intent.broker_order_id:
                safe_mode = True
                messages.append(f"exit intent {intent.intent_id[:8]} has no broker order id")
                continue
            result = self.poll_intent(intent, tick_size=position.tick_size)
            messages.append(result["message"])
            if result["safe_mode"]:
                safe_mode = True
                continue

        new_quantity = 0
        total_value = 0.0
        for intent in active:
            fills = self.store.fills_for_intent(intent.intent_id)
            previous = before[intent.intent_id]
            skipped = 0
            for fill in fills:
                if skipped < previous:
                    skip = min(previous - skipped, fill.quantity)
                    skipped += skip
                    remaining = fill.quantity - skip
                else:
                    remaining = fill.quantity
                if remaining > 0:
                    new_quantity += remaining
                    total_value += remaining * fill.price
        if new_quantity % position.lot_size:
            safe_mode = True
            messages.append("partial exit fill is not a whole lot multiple")
        filled_lots = new_quantity // position.lot_size
        if new_quantity > request_quantity:
            safe_mode = True
            messages.append("broker filled more than the requested exit quantity")
        return ExitExecution(
            ok=(new_quantity == request_quantity) and not safe_mode,
            filled_lots=filled_lots,
            filled_quantity=new_quantity,
            average_price=(total_value / new_quantity) if new_quantity else 0.0,
            message="; ".join(item for item in messages if item)[:500]
            or f"Resumed live exit for stage {stage}",
            safe_mode=safe_mode,
            order_ids=order_ids,
            simulated=self.dry_run,
        )

    def poll_intent(self, intent: OrderIntentRecord, *, tick_size: float) -> dict[str, Any]:
        """Poll one existing order without ever sending a replacement."""

        if not intent.broker_order_id:
            return {"safe_mode": True, "message": "Order id is missing; SAFE_MODE required"}
        snapshot = self.broker.order_status(
            intent.broker_order_id,
            strategy=self._order_strategy(intent.intent_id),
        )
        if snapshot is None:
            return {"safe_mode": True, "message": "Order status is unavailable; SAFE_MODE required"}
        try:
            self._absorb_snapshot(intent.intent_id, snapshot)
        except ExecutionUncertain as exc:
            self.store.mark_intent_terminal(
                intent.intent_id, "UNKNOWN", error=str(exc)
            )
            return {"safe_mode": True, "message": str(exc)}
        current = self.store.get_intent(intent.intent_id)
        if current is None:
            return {"safe_mode": True, "message": "Order intent disappeared"}
        if snapshot.is_complete and current.filled_quantity == 0 and current.quantity > 0:
            self.store.mark_intent_terminal(
                intent.intent_id,
                "UNKNOWN",
                error="Broker says complete but no fill quantity was available",
            )
            return {
                "safe_mode": True,
                "message": "Broker says complete but no fill quantity was available",
            }
        if snapshot.is_complete:
            self.store.mark_intent_terminal(intent.intent_id, "FILLED")
            return {"safe_mode": False, "message": "Order complete"}
        if snapshot.is_rejected:
            self.store.mark_intent_terminal(intent.intent_id, "REJECTED", error="Broker rejected")
            return {"safe_mode": False, "message": "Order rejected"}
        if snapshot.is_cancelled:
            self.store.mark_intent_terminal(intent.intent_id, "CANCELLED")
            return {"safe_mode": False, "message": "Order cancelled"}
        return {"safe_mode": False, "message": f"Order still {snapshot.status}"}

    # -------------------------------------------------------------- internals
    def _new_intent(
        self,
        *,
        position_id: str,
        run_id: str,
        symbol: str,
        exchange: str,
        action: str,
        quantity: int,
        lots: int,
        price_type: str,
        limit_price: float | None,
        product: str,
        purpose: str,
        stage: str,
        idempotency_key: str,
    ) -> OrderIntentRecord:
        timestamp = self._clock()
        return OrderIntentRecord(
            intent_id=uuid.uuid4().hex,
            position_id=position_id,
            run_id=run_id,
            created_at=timestamp,
            updated_at=timestamp,
            symbol=symbol,
            exchange=exchange,
            action=action,
            quantity=int(quantity),
            lots=int(lots),
            price_type=price_type,
            product=product,
            purpose=purpose,
            stage=stage,
            idempotency_key=idempotency_key,
            mode=self.mode,
            limit_price=limit_price,
        )

    def _send_and_wait(
        self,
        intent: OrderIntentRecord,
        *,
        tick_size: float,
        is_entry: bool,
    ) -> dict[str, Any]:
        if self.dry_run:
            return self._simulate_fill(intent, price=float(intent.limit_price or 0.0))
        if self.pre_order_check is not None:
            try:
                self.pre_order_check(intent)
            except Exception as exc:
                self.store.mark_intent_terminal(
                    intent.intent_id,
                    "REJECTED",
                    error=f"Pre-order safety check failed: {exc}",
                )
                self.logger.critical(
                    "EXEC",
                    "Pre-order safety check failed",
                    intent_id=intent.intent_id,
                    error=str(exc),
                )
                return {"safe_mode": True, "message": f"Pre-order safety check failed: {exc}"}
        self.store.mark_intent_sending(intent.intent_id)
        try:
            result = self.broker.place_order(
                symbol=intent.symbol,
                action=intent.action,
                exchange=intent.exchange,
                quantity=intent.quantity,
                price_type=intent.price_type,
                product=intent.product,
                price=intent.limit_price,
                strategy=self._order_strategy(intent.intent_id),
            )
        except OpenAlgoRejectedError as exc:
            self.store.mark_intent_terminal(intent.intent_id, "REJECTED", error=str(exc))
            self.logger.error("EXEC", "Order rejected", intent_id=intent.intent_id, error=str(exc))
            return {"safe_mode": False, "message": f"Order rejected: {exc}"}
        except (OrderUncertainError, OpenAlgoError) as exc:
            self.store.mark_intent_terminal(intent.intent_id, "UNKNOWN", error=str(exc))
            self.logger.critical(
                "EXEC",
                "Order outcome is unknown; SAFE_MODE required",
                intent_id=intent.intent_id,
                error=str(exc),
            )
            return {"safe_mode": True, "message": f"Order outcome unknown: {exc}"}
        except Exception as exc:  # noqa: BLE001
            self.store.mark_intent_terminal(intent.intent_id, "UNKNOWN", error=str(exc))
            self.logger.critical(
                "EXEC",
                "Unexpected order error; SAFE_MODE required",
                intent_id=intent.intent_id,
                error=str(exc),
            )
            return {"safe_mode": True, "message": f"Order outcome unknown: {exc}"}

        self.store.mark_intent_sent(intent.intent_id, result.order_id)
        self.journal.order(
            self.store.get_intent(intent.intent_id),
            event="ORDER_SENT",
            broker_order_id=result.order_id,
        )
        return self._wait_for_order(intent, tick_size=tick_size, is_entry=is_entry)

    def _wait_for_order(
        self,
        intent: OrderIntentRecord,
        *,
        tick_size: float,
        is_entry: bool,
    ) -> dict[str, Any]:
        current = self.store.get_intent(intent.intent_id)
        if current is None or not current.broker_order_id:
            return {"safe_mode": True, "message": "Missing broker order id after send"}
        wait_seconds = self.entry_wait_seconds if is_entry else self.exit_wait_seconds
        attempts = self.max_modify_attempts if is_entry else 0
        deadline = time.monotonic() + wait_seconds
        for attempt in range(attempts + 1):
            while True:
                snapshot = self.broker.order_status(
                    current.broker_order_id,
                    strategy=self._order_strategy(intent.intent_id),
                )
                if snapshot is None:
                    if time.monotonic() >= deadline:
                        break
                    self._sleep(self.poll_seconds)
                    continue
                try:
                    self._absorb_snapshot(intent.intent_id, snapshot)
                except ExecutionUncertain as exc:
                    self.store.mark_intent_terminal(
                        intent.intent_id, "UNKNOWN", error=str(exc)
                    )
                    return {"safe_mode": True, "message": str(exc)}
                current = self.store.get_intent(intent.intent_id) or current
                if snapshot.is_complete and current.filled_quantity == 0 and current.quantity > 0:
                    self.store.mark_intent_terminal(
                        intent.intent_id,
                        "UNKNOWN",
                        error="Broker says complete but no fill quantity was available",
                    )
                    return {
                        "safe_mode": True,
                        "message": "Broker says complete but no fill quantity was available",
                    }
                if snapshot.is_complete:
                    self.store.mark_intent_terminal(intent.intent_id, "FILLED")
                    return {"safe_mode": False, "message": "Order complete"}
                if snapshot.is_rejected:
                    self.store.mark_intent_terminal(
                        intent.intent_id, "REJECTED", error="Broker rejected the order"
                    )
                    return {"safe_mode": False, "message": "Order rejected"}
                if snapshot.is_cancelled:
                    self.store.mark_intent_terminal(intent.intent_id, "CANCELLED")
                    return {"safe_mode": False, "message": "Order cancelled"}
                if not snapshot.is_pending:
                    self.store.mark_intent_terminal(
                        intent.intent_id,
                        "UNKNOWN",
                        error=f"Unrecognised order status: {snapshot.status}",
                    )
                    return {
                        "safe_mode": True,
                        "message": f"Unrecognised order status: {snapshot.status}",
                    }
                if time.monotonic() >= deadline:
                    break
                self._sleep(self.poll_seconds)

            if attempt >= attempts:
                break
            latest = self._latest_buy_price(current.symbol, current.exchange)
            if latest is None:
                break
            new_limit = round_up_to_tick(
                latest * (1.0 + self.entry_buffer_pct),
                tick_size,
            )
            old_limit = float(current.limit_price or 0.0)
            if new_limit <= old_limit:
                new_limit = round_up_to_tick(old_limit + tick_size, tick_size)
            try:
                self.broker.modify_order(
                    order_id=current.broker_order_id,
                    symbol=current.symbol,
                    action=current.action,
                    exchange=current.exchange,
                    quantity=current.quantity,
                    price_type="LIMIT",
                    product=current.product,
                    price=new_limit,
                    strategy=self._order_strategy(intent.intent_id),
                )
            except OpenAlgoRejectedError as exc:
                self.logger.warning(
                    "EXEC", "Order modify rejected", intent_id=intent.intent_id, error=str(exc)
                )
                break
            except Exception as exc:  # noqa: BLE001
                self.store.mark_intent_terminal(
                    intent.intent_id, "UNKNOWN", error=f"Modify outcome unknown: {exc}"
                )
                return {
                    "safe_mode": True,
                    "message": f"Modify outcome unknown: {exc}",
                }
            self.store.mark_intent_modified(
                intent.intent_id,
                limit_price=new_limit,
                attempt=attempt + 1,
            )
            current = self.store.get_intent(intent.intent_id) or current
            deadline = time.monotonic() + wait_seconds

        return self._cancel_and_reconcile(intent)

    def _cancel_and_reconcile(self, intent: OrderIntentRecord) -> dict[str, Any]:
        current = self.store.get_intent(intent.intent_id)
        if current is None or not current.broker_order_id:
            return {"safe_mode": True, "message": "Missing broker order id before cancel"}
        try:
            self.broker.cancel_order(
                current.broker_order_id,
                strategy=self._order_strategy(intent.intent_id),
            )
        except Exception as exc:  # noqa: BLE001
            self.store.mark_intent_terminal(
                intent.intent_id, "UNKNOWN", error=f"Cancel outcome unknown: {exc}"
            )
            return {"safe_mode": True, "message": f"Cancel outcome unknown: {exc}"}
        for _ in range(3):
            snapshot = self.broker.order_status(
                current.broker_order_id,
                strategy=self._order_strategy(intent.intent_id),
            )
            if snapshot is not None:
                try:
                    self._absorb_snapshot(intent.intent_id, snapshot)
                except ExecutionUncertain as exc:
                    self.store.mark_intent_terminal(
                        intent.intent_id, "UNKNOWN", error=str(exc)
                    )
                    return {"safe_mode": True, "message": str(exc)}
                if snapshot.is_complete:
                    self.store.mark_intent_terminal(intent.intent_id, "FILLED")
                    return {"safe_mode": False, "message": "Order filled before cancel"}
                if snapshot.is_cancelled:
                    self.store.mark_intent_terminal(intent.intent_id, "CANCELLED")
                    return {"safe_mode": False, "message": "Order cancelled"}
                if snapshot.is_rejected:
                    self.store.mark_intent_terminal(intent.intent_id, "REJECTED")
                    return {"safe_mode": False, "message": "Order rejected"}
            self._sleep(self.poll_seconds)
        self.store.mark_intent_terminal(
            intent.intent_id, "UNKNOWN", error="Cancel did not reach a terminal state"
        )
        return {"safe_mode": True, "message": "Cancel did not reach a terminal state"}

    def _absorb_snapshot(self, intent_id: str, snapshot: OrderSnapshot) -> None:
        intent = self.store.get_intent(intent_id)
        if intent is None:
            raise ExecutionError(f"Unknown order intent: {intent_id}")

        # Tradebook rows carry the actual fill price; use them first and make
        # the fill IDs deterministic so repeated polling cannot double count.
        tradebook = getattr(self.broker, "tradebook", None)
        if callable(tradebook):
            try:
                trades = tradebook()
            except Exception as exc:  # noqa: BLE001
                self.logger.warning(
                    "EXEC", "Tradebook read failed; using order status", error=str(exc)
                )
                trades = []
            matching = [
                trade for trade in trades
                if str(getattr(trade, "order_id", "")) == str(snapshot.order_id)
                and int(getattr(trade, "quantity", 0)) > 0
                and float(getattr(trade, "average_price", 0.0)) > 0
            ]
            for index, trade in enumerate(matching):
                quantity = int(getattr(trade, "quantity", 0))
                price = float(getattr(trade, "average_price", 0.0))
                stamp = str(getattr(trade, "timestamp", ""))
                trade_id = str(getattr(trade, "trade_id", ""))
                fill_id = "tb:" + hashlib.sha1(
                    f"{snapshot.order_id}|{index}|{stamp}|{quantity}|{price:.4f}|{trade_id}".encode()
                ).hexdigest()
                fill = FillRecord(
                    fill_id=fill_id,
                    intent_id=intent_id,
                    broker_order_id=snapshot.order_id,
                    symbol=intent.symbol,
                    action=intent.action,
                    quantity=quantity,
                    price=price,
                    timestamp=self._clock(),
                    trade_date=self._clock().date(),
                )
                if self.store.record_fill(fill):
                    self._journal_fill(intent, fill, snapshot.order_id)

        intent = self.store.get_intent(intent_id) or intent
        if snapshot.filled_quantity > intent.filled_quantity:
            delta = snapshot.filled_quantity - intent.filled_quantity
            price = snapshot.average_price
            if price <= 0:
                raise ExecutionUncertain(
                    "Broker reported fills without a usable average price"
                )
            fill_id = "st:" + hashlib.sha1(
                f"{snapshot.order_id}|{snapshot.filled_quantity}|{price:.4f}".encode()
            ).hexdigest()
            fill = FillRecord(
                fill_id=fill_id,
                intent_id=intent_id,
                broker_order_id=snapshot.order_id,
                symbol=intent.symbol,
                action=intent.action,
                quantity=delta,
                price=price,
                timestamp=self._clock(),
                trade_date=self._clock().date(),
            )
            if self.store.record_fill(fill):
                self._journal_fill(intent, fill, snapshot.order_id)

    def _journal_fill(self, intent: OrderIntentRecord, fill: FillRecord, order_id: str) -> None:
        lot_size = max(1, intent.quantity // max(1, intent.lots))
        self.journal.append(
            "FILL",
            trade_date=fill.trade_date,
            position_id=intent.position_id,
            symbol=intent.symbol,
            direction=intent.action,
            lots=fill.quantity // lot_size,
            quantity=fill.quantity,
            price=fill.price,
            reason=intent.purpose,
            order_id=order_id,
            details={"stage": intent.stage, "intent_id": intent.intent_id},
        )

    def _simulate_fill(self, intent: OrderIntentRecord, *, price: float) -> dict[str, Any]:
        if price <= 0:
            self.store.mark_intent_terminal(
                intent.intent_id, "REJECTED", error="No reference price for simulation"
            )
            return {"safe_mode": False, "message": "No reference price for simulation"}
        fill = FillRecord(
            fill_id=f"sim:{intent.intent_id}",
            intent_id=intent.intent_id,
            broker_order_id=None,
            symbol=intent.symbol,
            action=intent.action,
            quantity=intent.quantity,
            price=float(price),
            timestamp=self._clock(),
            trade_date=self._clock().date(),
            simulated=True,
        )
        self.store.record_fill(fill)
        self.store.mark_intent_terminal(intent.intent_id, "SIMULATED")
        self.journal.append(
            "SIM_FILL",
            trade_date=fill.trade_date,
            position_id=intent.position_id,
            symbol=intent.symbol,
            direction=intent.action,
            lots=intent.lots,
            quantity=intent.quantity,
            price=price,
            reason=intent.purpose,
            details={"stage": intent.stage, "intent_id": intent.intent_id},
        )
        return {"safe_mode": False, "message": "Simulated fill"}

    def _latest_buy_price(self, symbol: str, exchange: str) -> float | None:
        try:
            depth = self.broker.depth(symbol, exchange)
            if getattr(depth, "ask", 0) > 0:
                return float(depth.ask)
            if getattr(depth, "ltp", 0) > 0:
                return float(depth.ltp)
        except Exception:
            pass
        try:
            quote = self.broker.quotes(symbol, exchange)
            if getattr(quote, "ltp", 0) > 0:
                return float(quote.ltp)
        except Exception:
            pass
        return None

    def _broker_net_lots(self, position: TradePosition) -> int | None:
        try:
            positions = self.broker.positionbook()
        except Exception as exc:
            self.logger.error(
                "EXEC", "Could not read positionbook; refusing duplicate exit", error=str(exc)
            )
            return None
        net_quantity = 0
        for item in positions:
            if str(getattr(item, "symbol", "")).upper() != position.symbol.upper():
                continue
            if str(getattr(item, "exchange", "")).upper() != position.exchange.upper():
                continue
            product = str(getattr(item, "product", "")).upper()
            if product and product != self.product.upper():
                continue
            net_quantity += int(getattr(item, "quantity", 0))
        if net_quantity < 0:
            self.logger.critical(
                "EXEC", "Broker shows a short position for a long-only strategy",
                symbol=position.symbol,
                net_quantity=net_quantity,
            )
            return 0
        return net_quantity // position.lot_size

    def _order_strategy(self, intent_id: str) -> str:
        base = self.strategy_name[:20]
        return f"{base}:{intent_id[:8]}"


__all__ = ["BrokerProtocol", "ExecutionEngine", "ExecutionError"]
