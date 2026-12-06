from __future__ import annotations

import json
import uuid
from datetime import date, timedelta
from types import SimpleNamespace

from src.app import NiftyGridBuyerApp, expiry_status_line
from src.config import RunMode
from src.journal import Journal
from src.models import FillRecord, OrderIntentRecord, TradePosition
from src.state_store import StateStore
from tests.helpers import expiry_date, ist, state, trade_date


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


def _store(tmp_path) -> StateStore:
    return StateStore(tmp_path / "state.db")


def _app(store: StateStore) -> NiftyGridBuyerApp:
    app = NiftyGridBuyerApp.__new__(NiftyGridBuyerApp)
    app.store = store
    app.today = trade_date()
    app.mode = RunMode.DRY_RUN
    app.logger = FakeLogger()
    app._last_price_source = ""
    return app


def _intent(position_id: str, *, action: str = "BUY") -> OrderIntentRecord:
    now = ist()
    return OrderIntentRecord(
        intent_id=uuid.uuid4().hex,
        position_id=position_id,
        run_id="run-1",
        created_at=now,
        updated_at=now,
        symbol="NIFTY08JAN2620000CE",
        exchange="NFO",
        action=action,
        quantity=75,
        lots=1,
        price_type="LIMIT",
        product="MIS",
        purpose="ENTRY" if action == "BUY" else "EXIT",
        stage="",
        idempotency_key=uuid.uuid4().hex,
        mode="DRY_RUN",
        limit_price=100.0,
        status="INTENT",
    )


def _fill(store: StateStore, intent: OrderIntentRecord, quantity: int) -> None:
    assert store.record_fill(
        FillRecord(
            fill_id=uuid.uuid4().hex,
            intent_id=intent.intent_id,
            broker_order_id="OID-1",
            symbol=intent.symbol,
            action=intent.action,
            quantity=quantity,
            price=100.0,
            timestamp=ist(),
            trade_date=trade_date(),
        )
    )


# --------------------------------------------------------------- status line
def test_expiry_status_line():
    assert expiry_status_line(False, 0, 2) == ""
    assert expiry_status_line(True, 0, 1) == "EXPIRY | TRADES 0/1"
    assert expiry_status_line(True, 1, 1) == "EXPIRY | TRADES 1/1 | NEW ENTRIES BLOCKED"


# ------------------------------------------------------- logical trade count
def test_sliced_child_fills_count_as_one_logical_trade(tmp_path):
    store = _store(tmp_path)
    try:
        child_a = _intent("parent-1")
        child_b = _intent("parent-1")
        other = _intent("parent-2")
        for intent in (child_a, child_b, other):
            store.record_intent(intent)
        _fill(store, child_a, 75)
        _fill(store, child_b, 75)
        _fill(store, other, 150)

        assert store.count_logical_entry_trades(trade_date()) == 2
        assert store.count_logical_entry_trades(date(2026, 1, 6)) == 0
    finally:
        store.close()


def test_zero_fill_and_exit_fills_do_not_count_as_trades(tmp_path):
    store = _store(tmp_path)
    try:
        entry = _intent("parent-1")
        exit_intent = _intent("parent-1", action="SELL")
        for intent in (entry, exit_intent):
            store.record_intent(intent)
        _fill(store, exit_intent, 75)

        assert store.count_logical_entry_trades(trade_date()) == 0
    finally:
        store.close()


# ------------------------------------------------------ restart restoration
def test_restart_restores_one_trade_from_sliced_fills(tmp_path):
    store = _store(tmp_path)
    try:
        day = store.get_or_create_trading_day(trade_date(), ist())
        child_a = _intent("parent-1")
        child_b = _intent("parent-1")
        for intent in (child_a, child_b):
            store.record_intent(intent)
        _fill(store, child_a, 75)
        _fill(store, child_b, 75)

        app = _app(store)
        day = app._restore_trade_count(day, broker_position=False)
        assert day.trades_count == 1  # not the number of child fills

        # A second intraday restart never resets the count.
        day = app._restore_trade_count(day, broker_position=False)
        assert day.trades_count == 1
    finally:
        store.close()


def test_restart_broker_position_raises_the_count(tmp_path):
    store = _store(tmp_path)
    try:
        day = store.get_or_create_trading_day(trade_date(), ist())
        app = _app(store)

        day = app._restore_trade_count(day, broker_position=True)

        assert day.trades_count == 1
    finally:
        store.close()


def test_restart_never_lowers_an_existing_count(tmp_path):
    store = _store(tmp_path)
    try:
        day = store.get_or_create_trading_day(trade_date(), ist())
        day = store.update_trading_day(trade_date(), trades_count=1)
        app = _app(store)

        day = app._restore_trade_count(day, broker_position=False)

        assert day.trades_count == 1
    finally:
        store.close()


def test_new_ist_date_starts_the_count_at_zero(tmp_path):
    store = _store(tmp_path)
    try:
        store.get_or_create_trading_day(trade_date(), ist())
        store.update_trading_day(trade_date(), trades_count=1)
        app = _app(store)

        next_day = trade_date() + timedelta(days=1)
        fresh = store.get_or_create_trading_day(next_day, ist())
        restored = app._restore_trade_count(fresh, broker_position=False)

        assert restored.trades_count == 0
    finally:
        store.close()


# --------------------------------------------------------------- journal
def test_signal_journal_records_expiry_fields_and_parent_entry(tmp_path):
    journal = Journal(tmp_path / "journal.csv", mode="DRY_RUN", clock=ist)
    decision = SimpleNamespace(
        direction="CE",
        strike=20100,
        ltp=120.0,
        reason="test",
        allowed=False,
        checks={},
        is_expiry_day=True,
        trades_today=1,
        effective_max_trades=1,
        expiry_day_trade_used=True,
        parent_entry_id="parent-1",
    )

    journal.signal(decision, trade_date=trade_date())

    text = (tmp_path / "journal.csv").read_text(encoding="utf-8")
    row = list(__import__("csv").DictReader(text.splitlines()))[0]
    details = json.loads(row["details"])
    assert details["is_expiry_day"] is True
    assert details["trades_today"] == 1
    assert details["effective_max_trades"] == 1
    assert details["expiry_day_trade_used"] is True
    assert details["parent_entry_id"] == "parent-1"

# ------------------------------------------------ kill switch vs trade counts
def _position_with(state_overrides: dict) -> TradePosition:
    position_state = state()
    for key, value in state_overrides.items():
        setattr(position_state, key, value)
    return TradePosition(
        state=position_state,
        trade_date=trade_date(),
        strike=20000,
        expiry=expiry_date(),
        tick_size=0.05,
        freeze_qty=150,
        exchange="NFO",
        mode="DRY_RUN",
        run_id="run-1",
    )


def test_trailing_sl_exit_counts_trade_and_loss_but_not_kill_switch(tmp_path):
    store = _store(tmp_path)
    try:
        journal = Journal(tmp_path / "journal.csv", mode="DRY_RUN", clock=ist)
        app = _app(store)
        app.journal = journal
        # The entry already counted one trade; the exit's realised P&L is negative.
        store.get_or_create_trading_day(trade_date(), ist())
        day = store.update_trading_day(trade_date(), trades_count=1)
        position = _position_with(
            dict(remaining_lots=0, status="CLOSED", realized_pnl=-150.0, kill_switch=False)
        )
        app._position = position

        app._close_position(position.state, day, ist())

        day = store.get_trading_day(trade_date())
        assert day.trades_count == 1  # one logical trade, counted at entry
        assert day.loss_trades == 1
        assert day.kill_switch is False
    finally:
        store.close()


def test_squareoff_exit_does_not_set_kill_switch(tmp_path):
    store = _store(tmp_path)
    try:
        app = _app(store)
        app.journal = Journal(tmp_path / "journal.csv", mode="DRY_RUN", clock=ist)
        day = store.get_or_create_trading_day(trade_date(), ist())
        position = _position_with(
            dict(remaining_lots=0, status="CLOSED", realized_pnl=250.0, kill_switch=False)
        )
        app._position = position

        app._close_position(position.state, day, ist())

        day = store.get_trading_day(trade_date())
        assert day.kill_switch is False
        assert day.loss_trades == 0
    finally:
        store.close()
