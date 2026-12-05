from __future__ import annotations

import sqlite3
import uuid
from datetime import date

import pytest

from src.models import FillRecord, OrderIntentRecord, TradePosition
from src.state_store import StateStore, StateStoreError
from tests.helpers import expiry_date, ist, state, trade_date


def _store(tmp_path) -> StateStore:
    return StateStore(tmp_path / "state.db")


def _position(*, status: str = "OPEN", remaining: int = 2) -> TradePosition:
    position_state = state(initial_lots=2, remaining_lots=remaining)
    position_state.status = status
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


def _intent(
    *,
    position_id: str = "pos-1",
    purpose: str = "ENTRY",
    stage: str = "",
    status: str = "INTENT",
    key: str | None = None,
) -> OrderIntentRecord:
    now = ist()
    return OrderIntentRecord(
        intent_id=uuid.uuid4().hex,
        position_id=position_id,
        run_id="run-1",
        created_at=now,
        updated_at=now,
        symbol="NIFTY08JAN2620000CE",
        exchange="NFO",
        action="BUY",
        quantity=150,
        lots=2,
        price_type="LIMIT",
        product="MIS",
        purpose=purpose,
        stage=stage,
        idempotency_key=key or uuid.uuid4().hex,
        mode="DRY_RUN",
        limit_price=100.0,
        status=status,
    )


def test_schema_and_schema_version(tmp_path):
    store = _store(tmp_path)
    try:
        assert store.schema_version == 2
        tables = {
            row["name"]
            for row in store.connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        assert {
            "runs",
            "trading_days",
            "positions",
            "order_intents",
            "fills",
            "order_events",
            "app_events",
            "reconciliations",
        } <= tables
    finally:
        store.close()


def test_trading_day_round_trip_and_flags(tmp_path):
    store = _store(tmp_path)
    try:
        day = store.get_or_create_trading_day(trade_date(), ist())
        assert day.trades_count == 0
        assert day.safe_mode is False
        day = store.update_trading_day(trade_date(), trades_count=1, realized_pnl=-500)
        assert day.trades_count == 1
        assert day.realized_pnl == -500
        day = store.set_day_kill_switch(trade_date(), True)
        assert day.kill_switch is True
        day = store.set_day_safe_mode(trade_date(), True, note="mismatch")
        assert day.safe_mode is True
        assert "mismatch" in day.notes
        assert store.get_trading_day(date(2026, 1, 6)) is None
    finally:
        store.close()


def test_existing_database_is_upgraded_additively_without_data_loss(tmp_path):
    path = tmp_path / "legacy.db"
    connection = sqlite3.connect(str(path))
    connection.execute(
        "CREATE TABLE trading_days ("
        "trade_date TEXT PRIMARY KEY, trades_count INTEGER NOT NULL DEFAULT 0, "
        "loss_trades INTEGER NOT NULL DEFAULT 0, realized_pnl REAL NOT NULL DEFAULT 0, "
        "kill_switch INTEGER NOT NULL DEFAULT 0, safe_mode INTEGER NOT NULL DEFAULT 0, "
        "notes TEXT NOT NULL DEFAULT '', updated_at TEXT NOT NULL)"
    )
    connection.execute(
        "INSERT INTO trading_days(trade_date, trades_count, realized_pnl, updated_at) "
        "VALUES(?, ?, ?, ?)",
        ("2026-01-05", 2, -1234.5, ist().isoformat()),
    )
    connection.commit()
    connection.close()

    store = StateStore(path)
    try:
        day = store.get_trading_day(date(2026, 1, 5))
        assert day is not None
        assert day.trades_count == 2
        assert day.realized_pnl == -1234.5
        assert day.setups_armed_today == 0
        assert day.entries_taken_today == 0
        updated = store.update_trading_day(
            date(2026, 1, 5), entries_taken_today=1, setups_armed_today=3
        )
        assert updated.entries_taken_today == 1
        assert updated.setups_armed_today == 3
        assert updated.trades_count == 2
    finally:
        store.close()


def test_position_round_trip(tmp_path):
    store = _store(tmp_path)
    try:
        position = _position()
        store.upsert_position(position)
        loaded = store.get_position(position.position_id)
        assert loaded is not None
        assert loaded.symbol == position.symbol
        assert loaded.strike == 20000
        assert loaded.expiry == expiry_date()
        assert loaded.remaining_lots == 2
        assert loaded.state.active_sl == 80
        assert loaded.state.entry_time.tzinfo is not None

        assert len(store.load_positions(open_only=True)) == 1
        position.state.status = "CLOSED"
        position.state.remaining_lots = 0
        position.state.exit_reason = "target_t1"
        store.upsert_position(position)
        assert store.load_positions(open_only=True) == []
        assert len(store.load_positions()) == 1
    finally:
        store.close()


def test_intent_idempotency_and_status_updates(tmp_path):
    store = _store(tmp_path)
    try:
        intent = _intent(key="entry:pos-1:0")
        store.record_intent(intent)
        with pytest.raises(StateStoreError, match="Duplicate"):
            store.record_intent(_intent(key="entry:pos-1:0"))

        assert store.get_intent(intent.intent_id) is not None
        assert store.get_intent_by_key("entry:pos-1:0").intent_id == intent.intent_id
        store.mark_intent_sending(intent.intent_id)
        store.mark_intent_sent(intent.intent_id, "OID-1")
        current = store.get_intent(intent.intent_id)
        assert current.status == "OPEN"
        assert current.broker_order_id == "OID-1"

        assert len(store.list_unfinished_intents()) == 1
        store.mark_intent_terminal(intent.intent_id, "CANCELLED", error="test")
        assert store.list_unfinished_intents() == []
        assert store.get_intent(intent.intent_id).is_terminal is True
        assert [item.intent_id for item in store.list_intents_for_date(trade_date())] == [
            intent.intent_id
        ]
    finally:
        store.close()


def test_list_active_intents_filters_stage_and_purpose(tmp_path):
    store = _store(tmp_path)
    try:
        t1 = _intent(purpose="EXIT", stage="T1", status="OPEN")
        sl = _intent(purpose="EXIT", stage="SL", status="OPEN")
        entry = _intent(purpose="ENTRY", status="OPEN")
        done = _intent(purpose="EXIT", stage="T1", status="FILLED")
        for item in (t1, sl, entry, done):
            store.record_intent(item)

        active_t1 = store.list_active_intents("pos-1", purpose="EXIT", stage="T1")
        assert [item.intent_id for item in active_t1] == [t1.intent_id]
        flatten = store.list_active_intents(
            "pos-1",
            purpose="EXIT",
            stages=("SL", "SQUAREOFF"),
        )
        assert [item.intent_id for item in flatten] == [sl.intent_id]
        assert len(store.list_active_intents("pos-1", purpose="ENTRY")) == 1
    finally:
        store.close()


def test_fill_recording_is_idempotent_and_updates_intent(tmp_path):
    store = _store(tmp_path)
    try:
        intent = _intent()
        store.record_intent(intent)
        first = FillRecord(
            fill_id="fill-1",
            intent_id=intent.intent_id,
            broker_order_id="OID-1",
            symbol=intent.symbol,
            action="BUY",
            quantity=75,
            price=101.0,
            timestamp=ist(),
            trade_date=trade_date(),
        )
        assert store.record_fill(first) is True
        assert store.record_fill(first) is False
        partial = store.get_intent(intent.intent_id)
        assert partial.status == "PARTIAL"
        assert partial.filled_quantity == 75
        assert partial.average_price == pytest.approx(101.0)

        second = FillRecord(
            fill_id="fill-2",
            intent_id=intent.intent_id,
            broker_order_id="OID-1",
            symbol=intent.symbol,
            action="BUY",
            quantity=75,
            price=103.0,
            timestamp=ist(),
            trade_date=trade_date(),
        )
        assert store.record_fill(second) is True
        complete = store.get_intent(intent.intent_id)
        assert complete.status == "FILLED"
        assert complete.filled_quantity == 150
        assert complete.average_price == pytest.approx(102.0)
        assert len(store.fills_for_intent(intent.intent_id)) == 2
    finally:
        store.close()


def test_fill_validation_rejects_naive_or_negative_values(tmp_path):
    store = _store(tmp_path)
    try:
        intent = _intent()
        store.record_intent(intent)
        with pytest.raises(StateStoreError, match="timezone"):
            store.record_fill(
                FillRecord(
                    fill_id="bad",
                    intent_id=intent.intent_id,
                    broker_order_id=None,
                    symbol=intent.symbol,
                    action="BUY",
                    quantity=75,
                    price=100,
                    timestamp=ist().replace(tzinfo=None),
                    trade_date=trade_date(),
                )
            )
        with pytest.raises(StateStoreError, match="positive"):
            store.record_fill(
                FillRecord(
                    fill_id="bad2",
                    intent_id=intent.intent_id,
                    broker_order_id=None,
                    symbol=intent.symbol,
                    action="BUY",
                    quantity=0,
                    price=100,
                    timestamp=ist(),
                    trade_date=trade_date(),
                )
            )
    finally:
        store.close()


def test_events_reconciliation_and_runs(tmp_path):
    store = _store(tmp_path)
    try:
        run_id = store.begin_run("DRY_RUN", {"safe": True})
        store.record_order_event("intent-1", "SUBMITTED", {"attempt": 1})
        store.record_app_event("info", "TEST", "hello", {"value": 1})
        store.record_reconciliation("OK", {"matched": 1})
        store.end_run(run_id, "STOPPED")

        events = store.recent_app_events(10)
        assert events[0]["message"] == "hello"
        run_row = store.connection.execute(
            "SELECT status FROM runs WHERE run_id=?", (run_id,)
        ).fetchone()
        assert run_row["status"] == "STOPPED"
        assert store.connection.execute("SELECT COUNT(*) AS n FROM reconciliations").fetchone()["n"] == 1
        assert store.connection.execute("SELECT COUNT(*) AS n FROM order_events").fetchone()["n"] == 1
    finally:
        store.close()


def test_state_store_missing_updates_raise(tmp_path):
    store = _store(tmp_path)
    try:
        with pytest.raises(StateStoreError):
            store.update_intent("missing", status="OPEN")
        with pytest.raises(StateStoreError):
            store.mark_intent_terminal("missing", "FILLED")
        with pytest.raises(StateStoreError):
            store.mark_intent_terminal("missing", "BOGUS")
        with pytest.raises(StateStoreError):
            store.update_trading_day(date(2026, 1, 9), trades_count=1)
    finally:
        store.close()
