from __future__ import annotations

from datetime import date

import pytest

from src.config import RunMode
from src.execution import ExecutionEngine
from src.journal import Journal
from src.models import DepthQuote, OrderSnapshot, PositionSnapshot, TradePosition
from src.oa_client import OrderResult
from src.state_store import StateStore
from tests.helpers import expiry_date, ist, state, trade_date

SYMBOL = "NIFTY05JAN2620100CE"


class FakeLogger:
    def __init__(self) -> None:
        self.events: list[tuple[str, str, str, dict]] = []

    def _record(self, level: str, category: str, message: str, **data) -> None:
        self.events.append((level, category, str(message), dict(data)))

    def info(self, category: str, message: str, **data) -> None:
        self._record("INFO", category, message, **data)

    def warning(self, category: str, message: str, **data) -> None:
        self._record("WARNING", category, message, **data)

    def error(self, category: str, message: str, **data) -> None:
        self._record("ERROR", category, message, **data)

    def critical(self, category: str, message: str, **data) -> None:
        self._record("CRITICAL", category, message, **data)


class FakeBroker:
    """In-memory broker. Every SDK-shaped call is keyword-only."""

    def __init__(self) -> None:
        self.placed: list[dict] = []
        self.modified: list[dict] = []
        self.cancelled: list[str] = []
        self.positions: list[PositionSnapshot] = []
        self.trades: list = []
        self.depth_asks: list[float] = []
        self.positionbook_error: Exception | None = None
        self.complete = True
        self.on_place = None
        self._next = 1
        self._status: dict[str, str] = {}
        self._quantity: dict[str, int] = {}
        self._price: dict[str, float] = {}

    def place_order(self, **kwargs) -> OrderResult:
        if self.on_place is not None:
            self.on_place(kwargs)
        order_id = f"OID{self._next}"
        self._next += 1
        self._quantity[order_id] = int(kwargs["quantity"])
        self._price[order_id] = float(kwargs.get("price") or 100.0)
        self._status[order_id] = "complete" if self.complete else "open"
        self.placed.append({**kwargs, "order_id": order_id})
        return OrderResult(
            accepted=True, order_id=order_id, status="open", message="accepted"
        )

    def modify_order(self, **kwargs) -> None:
        self.modified.append(kwargs)
        self._price[str(kwargs["order_id"])] = float(kwargs["price"])

    def cancel_order(self, order_id: str, strategy: str | None = None) -> None:
        self.cancelled.append(order_id)
        self._status[order_id] = "cancelled"

    def order_status(self, order_id: str, strategy: str | None = None) -> OrderSnapshot:
        status = self._status.get(order_id, "open")
        quantity = self._quantity.get(order_id, 0)
        return OrderSnapshot(
            order_id=order_id,
            symbol=SYMBOL,
            exchange="NFO",
            action="BUY",
            quantity=quantity,
            filled_quantity=quantity if status == "complete" else 0,
            average_price=self._price.get(order_id, 0.0),
            status=status,
        )

    def depth(self, symbol: str, exchange: str) -> DepthQuote:
        if self.depth_asks:
            ask = self.depth_asks.pop(0) if len(self.depth_asks) > 1 else self.depth_asks[0]
        else:
            ask = 100.0
        return DepthQuote(
            symbol=symbol, exchange=exchange, ltp=ask, bid=ask - 0.5, ask=ask
        )

    def quotes(self, symbol: str, exchange: str):
        raise AssertionError("depth should be available")

    def positionbook(self) -> list[PositionSnapshot]:
        if self.positionbook_error is not None:
            raise self.positionbook_error
        return list(self.positions)

    def tradebook(self) -> list:
        return list(self.trades)


def _store(tmp_path) -> StateStore:
    return StateStore(tmp_path / "state.db")


def _journal(tmp_path) -> Journal:
    return Journal(tmp_path / "journal.csv", mode="ANALYZER", clock=ist)


def _position(*, remaining: int = 4, freeze_qty: int = 1800) -> TradePosition:
    position_state = state(initial_lots=4, remaining_lots=remaining, lot_size=75)
    position_state.symbol = SYMBOL
    position_state.trade_date = trade_date()
    return TradePosition(
        state=position_state,
        trade_date=trade_date(),
        strike=20100,
        expiry=expiry_date(),
        tick_size=0.05,
        freeze_qty=freeze_qty,
        exchange="NFO",
        mode="ANALYZER",
        run_id="run-1",
    )


def _engine(tmp_path, broker: FakeBroker, *, mode=RunMode.ANALYZER, store=None, journal=None):
    store = store or _store(tmp_path)
    journal = journal or _journal(tmp_path)
    engine = ExecutionEngine(
        broker=broker,
        store=store,
        journal=journal,
        logger=FakeLogger(),
        mode=mode,
        strategy_name="TEST",
        entry_buffer_pct=0.015,
        max_modify_attempts=2,
        entry_wait_seconds=0.0,
        exit_wait_seconds=0.0,
        poll_seconds=0.0,
        sleep=lambda seconds: None,
    )
    return engine, store


# ------------------------------------------------------------------ entries
def test_entry_slices_use_units_whole_lots_and_respect_freeze(tmp_path):
    broker = FakeBroker()
    engine, store = _engine(tmp_path, broker)
    try:
        result = engine.place_entry(
            position_id="pos-1",
            run_id="run-1",
            trade_date=trade_date(),
            symbol=SYMBOL,
            exchange="NFO",
            direction="CE",
            lots=25,
            lot_size=75,
            tick_size=0.05,
            freeze_qty=1800,
            reference_price=120.0,
        )
        quantities = [order["quantity"] for order in broker.placed]
        assert quantities == [1800, 75]
        assert all(quantity % 75 == 0 for quantity in quantities)
        assert all(quantity <= 1800 for quantity in quantities)
        assert result.filled_quantity == 1875
        assert result.average_price == pytest.approx(121.8)  # filled at the limit
    finally:
        store.close()


def test_entry_limit_price_is_rounded_up_to_tick(tmp_path):
    broker = FakeBroker()
    engine, store = _engine(tmp_path, broker)
    try:
        engine.place_entry(
            position_id="pos-1",
            run_id="run-1",
            trade_date=trade_date(),
            symbol=SYMBOL,
            exchange="NFO",
            direction="CE",
            lots=1,
            lot_size=75,
            tick_size=0.05,
            freeze_qty=1800,
            reference_price=120.03,
        )
        # 120.03 * 1.015 = 121.83045 -> next tick boundary is 121.85.
        assert broker.placed[0]["price"] == pytest.approx(121.85)
    finally:
        store.close()


def test_every_child_intent_is_persisted_before_the_sdk_send(tmp_path):
    broker = FakeBroker()
    engine, store = _engine(tmp_path, broker)
    seen: list[tuple[int, str]] = []

    def on_place(kwargs):
        rows = store.connection.execute(
            "SELECT quantity, status FROM order_intents WHERE quantity=?",
            (int(kwargs["quantity"]),),
        ).fetchall()
        assert rows, "intent must exist before the order is sent"
        seen.append((int(kwargs["quantity"]), str(rows[-1]["status"])))

    broker.on_place = on_place
    try:
        engine.place_entry(
            position_id="pos-1",
            run_id="run-1",
            trade_date=trade_date(),
            symbol=SYMBOL,
            exchange="NFO",
            direction="CE",
            lots=25,
            lot_size=75,
            tick_size=0.05,
            freeze_qty=1800,
            reference_price=120.0,
        )
        assert [quantity for quantity, _ in seen] == [1800, 75]
        assert all(status == "SENDING" for _, status in seen)
    finally:
        store.close()


def test_entry_chase_is_bounded_then_the_remainder_is_cancelled(tmp_path):
    broker = FakeBroker()
    broker.complete = False
    broker.depth_asks = [105.0, 110.0, 115.0]
    engine, store = _engine(tmp_path, broker)
    try:
        engine.place_entry(
            position_id="pos-1",
            run_id="run-1",
            trade_date=trade_date(),
            symbol=SYMBOL,
            exchange="NFO",
            direction="CE",
            lots=1,
            lot_size=75,
            tick_size=0.05,
            freeze_qty=1800,
            reference_price=100.0,
        )
        assert len(broker.modified) == 2  # exactly MAX_MODIFY_ATTEMPTS
        assert broker.cancelled == [broker.placed[0]["order_id"]]
        limits = [modify["price"] for modify in broker.modified]
        assert limits == sorted(limits)  # only ever chases upward, bounded
        assert all(modify["quantity"] == 75 for modify in broker.modified)
    finally:
        store.close()


def test_dry_run_never_calls_an_order_mutating_sdk_method(tmp_path):
    broker = FakeBroker()

    def forbidden(**kwargs):
        raise AssertionError("order-mutating call reached the broker in DRY_RUN")

    broker.place_order = forbidden  # type: ignore[method-assign]
    engine, store = _engine(tmp_path, broker, mode=RunMode.DRY_RUN)
    try:
        result = engine.place_entry(
            position_id="pos-1",
            run_id="run-1",
            trade_date=trade_date(),
            symbol=SYMBOL,
            exchange="NFO",
            direction="CE",
            lots=2,
            lot_size=75,
            tick_size=0.05,
            freeze_qty=1800,
            reference_price=120.0,
        )
        assert result.ok is True
        assert result.simulated is True
    finally:
        store.close()


# -------------------------------------------------------------------- exits
def _broker_long(broker: FakeBroker, quantity: int = 300) -> None:
    broker.positions = [
        PositionSnapshot(
            symbol=SYMBOL, exchange="NFO", product="MIS",
            quantity=quantity, average_price=100.0,
        )
    ]


def test_exit_quantity_is_lots_times_lot_size(tmp_path):
    broker = FakeBroker()
    _broker_long(broker)
    engine, store = _engine(tmp_path, broker)
    try:
        result = engine.place_exit(
            _position(),
            lots=2,
            reason="target_t1",
            stage="T1",
            reference_price=125.0,
        )
        assert [order["quantity"] for order in broker.placed] == [150]
        assert broker.placed[0]["price_type"] == "MARKET"
        assert result.filled_lots == 2
    finally:
        store.close()


def test_exit_is_not_sent_when_the_broker_is_already_flat(tmp_path):
    broker = FakeBroker()
    broker.positions = []
    engine, store = _engine(tmp_path, broker)
    try:
        result = engine.place_exit(
            _position(), lots=2, reason="stop_loss", stage="SL", reference_price=80.0
        )
        assert broker.placed == []
        assert result.ok is True
        assert result.filled_quantity == 0
    finally:
        store.close()


def test_unknown_broker_position_requires_safe_mode_and_sends_nothing(tmp_path):
    broker = FakeBroker()
    broker.positionbook_error = RuntimeError("positionbook down")
    engine, store = _engine(tmp_path, broker)
    try:
        result = engine.place_exit(
            _position(), lots=2, reason="stop_loss", stage="SL", reference_price=80.0
        )
        assert result.safe_mode is True
        assert broker.placed == []
    finally:
        store.close()


def test_second_full_exit_is_never_sent_while_a_flatten_is_live(tmp_path):
    broker = FakeBroker()
    _broker_long(broker)
    engine, store = _engine(tmp_path, broker)
    try:
        from src.models import OrderIntentRecord
        import uuid

        live = OrderIntentRecord(
            intent_id=uuid.uuid4().hex,
            position_id=_position().position_id,
            run_id="run-1",
            created_at=ist(),
            updated_at=ist(),
            symbol=SYMBOL,
            exchange="NFO",
            action="SELL",
            quantity=150,
            lots=2,
            price_type="MARKET",
            product="MIS",
            purpose="EXIT",
            stage="SL",
            idempotency_key=uuid.uuid4().hex,
            mode="ANALYZER",
            status="SENDING",
            broker_order_id="OIDLIVE",
        )
        store.record_intent(live)

        engine.place_exit(
            _position(), lots=2, reason="square_off", stage="SQUAREOFF", reference_price=100.0
        )

        assert broker.placed == []  # the live flatten is resumed, never duplicated
    finally:
        store.close()
