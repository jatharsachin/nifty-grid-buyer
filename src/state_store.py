"""SQLite persistence for runs, positions, order intents, fills and events.

Every order intent is written here before the order is sent.  The database is
an audit trail and a recovery aid; OpenAlgo's order/position books remain the
source of truth when the two disagree.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import uuid
from datetime import date, datetime
from pathlib import Path
from typing import Any, Iterable, Mapping

from .config import ensure_ist, now_ist
from .models import FillRecord, OrderIntentRecord, TradePosition, TradingDay
from .risk_manager import PositionState

SCHEMA_VERSION = 2

# Additive-only columns. Existing databases are upgraded in place with
# ALTER TABLE ADD COLUMN; no row, table or file is ever deleted or rewritten.
_DAY_COUNTER_COLUMNS = (
    "setups_armed_today",
    "setups_expired_unused_today",
    "setups_blocked_by_anti_chase_today",
    "breakouts_triggered_today",
    "entries_taken_today",
    "iv_solve_ok_today",
    "iv_solve_failed_today",
    "iv_fail_below_intrinsic_today",
    "iv_fail_outside_bracket_today",
    "iv_fail_expired_today",
    "iv_fail_other_today",
)
ACTIVE_INTENT_STATUSES = ("INTENT", "SENDING", "OPEN", "PARTIAL", "UNKNOWN")
TERMINAL_INTENT_STATUSES = ("FILLED", "REJECTED", "CANCELLED", "SIMULATED")


class StateStoreError(RuntimeError):
    """Raised for database or state-conversion failures."""


_SCHEMA = """
CREATE TABLE IF NOT EXISTS schema_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS runs (
    run_id TEXT PRIMARY KEY,
    started_at TEXT NOT NULL,
    ended_at TEXT,
    mode TEXT NOT NULL,
    status TEXT NOT NULL,
    config_json TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS trading_days (
    trade_date TEXT PRIMARY KEY,
    trades_count INTEGER NOT NULL DEFAULT 0,
    loss_trades INTEGER NOT NULL DEFAULT 0,
    realized_pnl REAL NOT NULL DEFAULT 0,
    kill_switch INTEGER NOT NULL DEFAULT 0,
    safe_mode INTEGER NOT NULL DEFAULT 0,
    notes TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL,
    setups_armed_today INTEGER NOT NULL DEFAULT 0,
    setups_expired_unused_today INTEGER NOT NULL DEFAULT 0,
    setups_blocked_by_anti_chase_today INTEGER NOT NULL DEFAULT 0,
    breakouts_triggered_today INTEGER NOT NULL DEFAULT 0,
    entries_taken_today INTEGER NOT NULL DEFAULT 0,
    iv_solve_ok_today INTEGER NOT NULL DEFAULT 0,
    iv_solve_failed_today INTEGER NOT NULL DEFAULT 0,
    iv_fail_below_intrinsic_today INTEGER NOT NULL DEFAULT 0,
    iv_fail_outside_bracket_today INTEGER NOT NULL DEFAULT 0,
    iv_fail_expired_today INTEGER NOT NULL DEFAULT 0,
    iv_fail_other_today INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS positions (
    position_id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL DEFAULT '',
    trade_date TEXT NOT NULL,
    symbol TEXT NOT NULL,
    exchange TEXT NOT NULL,
    direction TEXT NOT NULL,
    strike REAL NOT NULL,
    expiry TEXT NOT NULL,
    entry_price REAL NOT NULL,
    initial_lots INTEGER NOT NULL,
    remaining_lots INTEGER NOT NULL,
    lot_size INTEGER NOT NULL,
    tick_size REAL NOT NULL,
    freeze_qty INTEGER NOT NULL,
    entry_time TEXT NOT NULL,
    active_sl REAL NOT NULL,
    t1_done INTEGER NOT NULL DEFAULT 0,
    t2_done INTEGER NOT NULL DEFAULT 0,
    t3_done INTEGER NOT NULL DEFAULT 0,
    runner_sl_stepped INTEGER NOT NULL DEFAULT 0,
    kill_switch INTEGER NOT NULL DEFAULT 0,
    peak_ltp REAL NOT NULL DEFAULT 0,
    max_drawdown REAL NOT NULL DEFAULT 0,
    realized_pnl REAL NOT NULL DEFAULT 0,
    day_pnl_offset REAL NOT NULL DEFAULT 0,
    t1_exit_price REAL,
    t1_exit_qty INTEGER NOT NULL DEFAULT 0,
    t2_exit_price REAL,
    t2_exit_qty INTEGER NOT NULL DEFAULT 0,
    t3_exit_price REAL,
    t3_exit_qty INTEGER NOT NULL DEFAULT 0,
    exit_reason TEXT NOT NULL DEFAULT '',
    vix_mode TEXT NOT NULL DEFAULT '',
    order_ids_json TEXT NOT NULL DEFAULT '[]',
    status TEXT NOT NULL DEFAULT 'OPEN',
    mode TEXT NOT NULL DEFAULT 'DRY_RUN',
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_positions_trade_date ON positions(trade_date);
CREATE INDEX IF NOT EXISTS idx_positions_status ON positions(status);

CREATE TABLE IF NOT EXISTS order_intents (
    intent_id TEXT PRIMARY KEY,
    position_id TEXT NOT NULL,
    run_id TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    symbol TEXT NOT NULL,
    exchange TEXT NOT NULL,
    action TEXT NOT NULL,
    quantity INTEGER NOT NULL,
    lots INTEGER NOT NULL,
    price_type TEXT NOT NULL,
    limit_price REAL,
    trigger_price REAL,
    product TEXT NOT NULL,
    purpose TEXT NOT NULL,
    stage TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL,
    broker_order_id TEXT,
    attempt INTEGER NOT NULL DEFAULT 0,
    filled_quantity INTEGER NOT NULL DEFAULT 0,
    average_price REAL,
    error TEXT NOT NULL DEFAULT '',
    idempotency_key TEXT NOT NULL UNIQUE,
    mode TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_intents_position ON order_intents(position_id);
CREATE INDEX IF NOT EXISTS idx_intents_status ON order_intents(status);
CREATE INDEX IF NOT EXISTS idx_intents_broker_id ON order_intents(broker_order_id);

CREATE TABLE IF NOT EXISTS fills (
    fill_id TEXT PRIMARY KEY,
    intent_id TEXT NOT NULL,
    broker_order_id TEXT,
    symbol TEXT NOT NULL,
    action TEXT NOT NULL,
    quantity INTEGER NOT NULL,
    price REAL NOT NULL,
    timestamp TEXT NOT NULL,
    trade_date TEXT NOT NULL,
    simulated INTEGER NOT NULL DEFAULT 0,
    raw_hash TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_fills_intent ON fills(intent_id);

CREATE TABLE IF NOT EXISTS order_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    intent_id TEXT NOT NULL,
    at TEXT NOT NULL,
    event TEXT NOT NULL,
    details_json TEXT NOT NULL DEFAULT '{}'
);

CREATE INDEX IF NOT EXISTS idx_order_events_intent ON order_events(intent_id);

CREATE TABLE IF NOT EXISTS app_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    at TEXT NOT NULL,
    level TEXT NOT NULL,
    category TEXT NOT NULL,
    message TEXT NOT NULL,
    data_json TEXT NOT NULL DEFAULT '{}'
);

CREATE INDEX IF NOT EXISTS idx_app_events_at ON app_events(at);

CREATE TABLE IF NOT EXISTS reconciliations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    at TEXT NOT NULL,
    status TEXT NOT NULL,
    details_json TEXT NOT NULL DEFAULT '{}'
);
"""


class StateStore:
    def __init__(self, path: str | Path, logger: Any | None = None) -> None:
        self.path = Path(path)
        self.logger = logger
        self._lock = threading.RLock()
        self._conn: sqlite3.Connection | None = None
        self.connect()

    @property
    def connection(self) -> sqlite3.Connection:
        if self._conn is None:
            raise StateStoreError("State store is closed")
        return self._conn

    def connect(self) -> None:
        if self._conn is not None:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(
            str(self.path),
            timeout=30.0,
            check_same_thread=False,
        )
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute("PRAGMA busy_timeout=10000")
        connection.execute("PRAGMA synchronous=NORMAL")
        self._conn = connection
        self.initialize()

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None

    def __enter__(self) -> "StateStore":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def initialize(self) -> None:
        with self._lock, self.connection:
            self.connection.executescript(_SCHEMA)
            self._upgrade_schema()
            self.connection.execute(
                "INSERT INTO schema_meta(key, value) VALUES('schema_version', ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (str(SCHEMA_VERSION),),
            )

    def _upgrade_schema(self) -> None:
        """Apply additive-only schema upgrades to an existing database."""

        existing = {
            str(row["name"])
            for row in self.connection.execute("PRAGMA table_info(trading_days)").fetchall()
        }
        for column in _DAY_COUNTER_COLUMNS:
            if column not in existing:
                self.connection.execute(
                    f"ALTER TABLE trading_days ADD COLUMN {column} "
                    "INTEGER NOT NULL DEFAULT 0"
                )

    @property
    def schema_version(self) -> int:
        with self._lock:
            row = self.connection.execute(
                "SELECT value FROM schema_meta WHERE key='schema_version'"
            ).fetchone()
        return int(row["value"]) if row else 0

    # ------------------------------------------------------------------- runs
    def begin_run(self, mode: str, config_summary: Mapping[str, Any]) -> str:
        run_id = uuid.uuid4().hex
        started = now_ist().isoformat()
        with self._lock, self.connection:
            self.connection.execute(
                "INSERT INTO runs(run_id, started_at, mode, status, config_json) "
                "VALUES(?, ?, ?, 'RUNNING', ?)",
                (run_id, started, str(mode), json.dumps(dict(config_summary), default=str)),
            )
        return run_id

    def end_run(self, run_id: str, status: str) -> None:
        if not run_id:
            return
        with self._lock, self.connection:
            self.connection.execute(
                "UPDATE runs SET ended_at=?, status=? WHERE run_id=?",
                (now_ist().isoformat(), str(status), run_id),
            )

    # ------------------------------------------------------------ trading day
    def get_or_create_trading_day(self, trade_date: date, at: datetime | None = None) -> TradingDay:
        timestamp = ensure_ist(at or now_ist()).isoformat()
        with self._lock, self.connection:
            self.connection.execute(
                "INSERT OR IGNORE INTO trading_days(trade_date, updated_at) VALUES(?, ?)",
                (trade_date.isoformat(), timestamp),
            )
        day = self.get_trading_day(trade_date)
        if day is None:
            raise StateStoreError("Failed to create trading day")
        return day

    def get_trading_day(self, trade_date: date) -> TradingDay | None:
        with self._lock:
            row = self.connection.execute(
                "SELECT * FROM trading_days WHERE trade_date=?",
                (trade_date.isoformat(),),
            ).fetchone()
        return _trading_day_from_row(row) if row else None

    def update_trading_day(self, trade_date: date, **fields: Any) -> TradingDay:
        allowed = {
            "trades_count", "loss_trades", "realized_pnl", "kill_switch",
            "safe_mode", "notes",
            "setups_armed_today", "setups_expired_unused_today",
            "setups_blocked_by_anti_chase_today", "breakouts_triggered_today",
            "entries_taken_today",
            "iv_solve_ok_today", "iv_solve_failed_today",
            "iv_fail_below_intrinsic_today", "iv_fail_outside_bracket_today",
            "iv_fail_expired_today", "iv_fail_other_today",
        }
        updates = {key: value for key, value in fields.items() if key in allowed}
        if updates:
            if "kill_switch" in updates:
                updates["kill_switch"] = int(bool(updates["kill_switch"]))
            if "safe_mode" in updates:
                updates["safe_mode"] = int(bool(updates["safe_mode"]))
            updates["updated_at"] = now_ist().isoformat()
            columns = ", ".join(f"{key}=?" for key in updates)
            values = [updates[key] for key in updates]
            with self._lock, self.connection:
                self.connection.execute(
                    f"UPDATE trading_days SET {columns} WHERE trade_date=?",
                    (*values, trade_date.isoformat()),
                )
        day = self.get_trading_day(trade_date)
        if day is None:
            raise StateStoreError("Trading day does not exist")
        return day

    def set_day_kill_switch(self, trade_date: date, enabled: bool = True) -> TradingDay:
        return self.update_trading_day(trade_date, kill_switch=enabled)

    def set_day_safe_mode(self, trade_date: date, enabled: bool = True, note: str = "") -> TradingDay:
        updates: dict[str, Any] = {"safe_mode": enabled}
        if note:
            day = self.get_trading_day(trade_date)
            if day is not None:
                updates["notes"] = (day.notes + "\n" + note).strip()
        return self.update_trading_day(trade_date, **updates)

    # --------------------------------------------------------------- positions
    def upsert_position(self, position: TradePosition) -> None:
        row = position.to_row()
        row["updated_at"] = now_ist().isoformat()
        columns = list(row)
        placeholders = ", ".join("?" for _ in columns)
        update_clause = ", ".join(
            f"{column}=excluded.{column}" for column in columns if column != "position_id"
        )
        sql = (
            f"INSERT INTO positions({', '.join(columns)}) VALUES({placeholders}) "
            f"ON CONFLICT(position_id) DO UPDATE SET {update_clause}"
        )
        with self._lock, self.connection:
            self.connection.execute(sql, [row[column] for column in columns])

    def get_position(self, position_id: str) -> TradePosition | None:
        with self._lock:
            row = self.connection.execute(
                "SELECT * FROM positions WHERE position_id=?",
                (position_id,),
            ).fetchone()
        return _trade_position_from_row(row) if row else None

    def load_positions(
        self,
        *,
        open_only: bool = False,
        trade_date: date | None = None,
    ) -> list[TradePosition]:
        clauses: list[str] = []
        values: list[Any] = []
        if open_only:
            clauses.append("status='OPEN' AND remaining_lots > 0")
        if trade_date is not None:
            clauses.append("trade_date=?")
            values.append(trade_date.isoformat())
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._lock:
            rows = self.connection.execute(
                f"SELECT * FROM positions{where} ORDER BY entry_time",
                values,
            ).fetchall()
        return [_trade_position_from_row(row) for row in rows]

    # ---------------------------------------------------------------- intents
    def record_intent(self, intent: OrderIntentRecord) -> None:
        row = intent.to_dict()
        columns = list(row)
        placeholders = ", ".join("?" for _ in columns)
        sql = f"INSERT INTO order_intents({', '.join(columns)}) VALUES({placeholders})"
        try:
            with self._lock, self.connection:
                self.connection.execute(sql, [row[column] for column in columns])
        except sqlite3.IntegrityError as exc:
            raise StateStoreError(
                f"Duplicate order intent idempotency key: {intent.idempotency_key}"
            ) from exc

    def get_intent(self, intent_id: str) -> OrderIntentRecord | None:
        with self._lock:
            row = self.connection.execute(
                "SELECT * FROM order_intents WHERE intent_id=?",
                (intent_id,),
            ).fetchone()
        return _intent_from_row(row) if row else None

    def get_intent_by_key(self, idempotency_key: str) -> OrderIntentRecord | None:
        with self._lock:
            row = self.connection.execute(
                "SELECT * FROM order_intents WHERE idempotency_key=?",
                (idempotency_key,),
            ).fetchone()
        return _intent_from_row(row) if row else None

    def find_active_intent(
        self,
        position_id: str,
        *,
        purpose: str | None = None,
        stage: str | None = None,
    ) -> OrderIntentRecord | None:
        clauses = ["position_id=?", f"status IN ({','.join('?' for _ in ACTIVE_INTENT_STATUSES)})"]
        values: list[Any] = [position_id, *ACTIVE_INTENT_STATUSES]
        if purpose is not None:
            clauses.append("purpose=?")
            values.append(purpose)
        if stage is not None:
            clauses.append("stage=?")
            values.append(stage)
        with self._lock:
            row = self.connection.execute(
                f"SELECT * FROM order_intents WHERE {' AND '.join(clauses)} "
                "ORDER BY created_at DESC LIMIT 1",
                values,
            ).fetchone()
        return _intent_from_row(row) if row else None

    def list_unfinished_intents(self) -> list[OrderIntentRecord]:
        placeholders = ",".join("?" for _ in ACTIVE_INTENT_STATUSES)
        with self._lock:
            rows = self.connection.execute(
                f"SELECT * FROM order_intents WHERE status IN ({placeholders}) "
                "ORDER BY created_at",
                ACTIVE_INTENT_STATUSES,
            ).fetchall()
        return [_intent_from_row(row) for row in rows]

    def list_active_intents(
        self,
        position_id: str,
        *,
        purpose: str | None = None,
        stage: str | None = None,
        stages: tuple[str, ...] | None = None,
    ) -> list[OrderIntentRecord]:
        placeholders = ",".join("?" for _ in ACTIVE_INTENT_STATUSES)
        clauses = [
            "position_id=?",
            f"status IN ({placeholders})",
        ]
        values: list[Any] = [position_id, *ACTIVE_INTENT_STATUSES]
        if purpose is not None:
            clauses.append("purpose=?")
            values.append(str(purpose).upper())
        if stage is not None:
            clauses.append("stage=?")
            values.append(str(stage).upper())
        if stages:
            clauses.append(f"stage IN ({','.join('?' for _ in stages)})")
            values.extend(str(item).upper() for item in stages)
        with self._lock:
            rows = self.connection.execute(
                f"SELECT * FROM order_intents WHERE {' AND '.join(clauses)} "
                "ORDER BY created_at",
                values,
            ).fetchall()
        return [_intent_from_row(row) for row in rows]

    def list_intents_for_position(self, position_id: str) -> list[OrderIntentRecord]:
        with self._lock:
            rows = self.connection.execute(
                "SELECT * FROM order_intents WHERE position_id=? ORDER BY created_at",
                (position_id,),
            ).fetchall()
        return [_intent_from_row(row) for row in rows]

    def list_intents_for_date(self, trade_date: date) -> list[OrderIntentRecord]:
        with self._lock:
            rows = self.connection.execute(
                "SELECT * FROM order_intents WHERE created_at LIKE ? ORDER BY created_at",
                (f"{trade_date.isoformat()}%",),
            ).fetchall()
        return [_intent_from_row(row) for row in rows]

    def update_intent(self, intent_id: str, **fields: Any) -> OrderIntentRecord:
        allowed = {
            "status", "broker_order_id", "attempt", "filled_quantity",
            "average_price", "error", "limit_price", "trigger_price",
        }
        updates = {key: value for key, value in fields.items() if key in allowed}
        if updates:
            updates["updated_at"] = now_ist().isoformat()
            columns = ", ".join(f"{key}=?" for key in updates)
            values = [updates[key] for key in updates]
            with self._lock, self.connection:
                self.connection.execute(
                    f"UPDATE order_intents SET {columns} WHERE intent_id=?",
                    (*values, intent_id),
                )
        intent = self.get_intent(intent_id)
        if intent is None:
            raise StateStoreError(f"Order intent not found: {intent_id}")
        return intent

    def mark_intent_sending(self, intent_id: str) -> OrderIntentRecord:
        return self.update_intent(intent_id, status="SENDING", error="")

    def mark_intent_sent(self, intent_id: str, broker_order_id: str) -> OrderIntentRecord:
        return self.update_intent(
            intent_id,
            status="OPEN",
            broker_order_id=str(broker_order_id),
        )

    def mark_intent_modified(
        self,
        intent_id: str,
        *,
        limit_price: float | None = None,
        attempt: int | None = None,
    ) -> OrderIntentRecord:
        current = self.get_intent(intent_id)
        if current is None:
            raise StateStoreError(f"Order intent not found: {intent_id}")
        fields: dict[str, Any] = {
            "attempt": int(attempt if attempt is not None else current.attempt + 1),
            "status": "OPEN",
        }
        if limit_price is not None:
            fields["limit_price"] = float(limit_price)
        return self.update_intent(intent_id, **fields)

    def mark_intent_terminal(
        self,
        intent_id: str,
        status: str,
        *,
        error: str = "",
        average_price: float | None = None,
        filled_quantity: int | None = None,
    ) -> OrderIntentRecord:
        status = str(status).upper()
        if status not in TERMINAL_INTENT_STATUSES and status != "UNKNOWN":
            raise StateStoreError(f"Invalid terminal intent status: {status}")
        fields: dict[str, Any] = {"status": status, "error": error}
        if average_price is not None:
            fields["average_price"] = float(average_price)
        if filled_quantity is not None:
            fields["filled_quantity"] = int(filled_quantity)
        return self.update_intent(intent_id, **fields)

    # ------------------------------------------------------------------ fills
    def record_fill(self, fill: FillRecord) -> bool:
        if fill.timestamp.tzinfo is None:
            raise StateStoreError("Fill timestamp must be timezone-aware")
        if fill.quantity <= 0 or fill.price <= 0:
            raise StateStoreError("Fill quantity and price must be positive")
        with self._lock, self.connection:
            cursor = self.connection.execute(
                "INSERT OR IGNORE INTO fills(fill_id, intent_id, broker_order_id, symbol, "
                "action, quantity, price, timestamp, trade_date, simulated, raw_hash) "
                "VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    fill.fill_id,
                    fill.intent_id,
                    fill.broker_order_id,
                    fill.symbol,
                    fill.action.upper(),
                    int(fill.quantity),
                    float(fill.price),
                    ensure_ist(fill.timestamp).isoformat(),
                    fill.trade_date.isoformat(),
                    int(bool(fill.simulated)),
                    fill.raw_hash,
                ),
            )
            inserted = cursor.rowcount > 0
        if inserted:
            self.refresh_intent_fill(fill.intent_id)
        return inserted

    def refresh_intent_fill(self, intent_id: str) -> OrderIntentRecord:
        with self._lock:
            row = self.connection.execute(
                "SELECT COALESCE(SUM(quantity),0) AS qty, "
                "COALESCE(SUM(quantity * price),0) AS value "
                "FROM fills WHERE intent_id=?",
                (intent_id,),
            ).fetchone()
        quantity = int(row["qty"]) if row else 0
        value = float(row["value"]) if row else 0.0
        average = (value / quantity) if quantity else None
        intent = self.get_intent(intent_id)
        if intent is None:
            raise StateStoreError(f"Order intent not found: {intent_id}")
        if intent.status.upper() in {"CANCELLED", "REJECTED"} and quantity == 0:
            return intent
        if quantity >= intent.quantity:
            status = "FILLED"
        elif quantity > 0:
            status = "PARTIAL"
        else:
            return intent
        return self.update_intent(
            intent_id,
            filled_quantity=quantity,
            average_price=average,
            status=status,
        )

    def count_logical_entry_trades(self, trade_date: date | str) -> int:
        """Distinct parent entries with a positive entry fill on the date."""

        day = trade_date.isoformat() if isinstance(trade_date, date) else str(trade_date)
        with self._lock:
            row = self.connection.execute(
                "SELECT COUNT(DISTINCT i.position_id) AS n FROM fills f "
                "JOIN order_intents i ON i.intent_id = f.intent_id "
                "WHERE f.trade_date=? AND f.quantity > 0 AND UPPER(f.action)='BUY'",
                (day,),
            ).fetchone()
        return int(row["n"]) if row else 0

    def fills_for_intent(self, intent_id: str) -> list[FillRecord]:
        with self._lock:
            rows = self.connection.execute(
                "SELECT * FROM fills WHERE intent_id=? ORDER BY timestamp",
                (intent_id,),
            ).fetchall()
        return [_fill_from_row(row) for row in rows]

    # ----------------------------------------------------------------- events
    def record_order_event(
        self,
        intent_id: str,
        event: str,
        details: Mapping[str, Any] | None = None,
        at: datetime | None = None,
    ) -> None:
        timestamp = ensure_ist(at or now_ist()).isoformat()
        with self._lock, self.connection:
            self.connection.execute(
                "INSERT INTO order_events(intent_id, at, event, details_json) "
                "VALUES(?, ?, ?, ?)",
                (intent_id, timestamp, str(event), json.dumps(dict(details or {}), default=str)),
            )

    def record_app_event(
        self,
        level: str,
        category: str,
        message: str,
        data: Mapping[str, Any] | None = None,
        at: datetime | None = None,
    ) -> None:
        timestamp = ensure_ist(at or now_ist()).isoformat()
        with self._lock, self.connection:
            self.connection.execute(
                "INSERT INTO app_events(at, level, category, message, data_json) "
                "VALUES(?, ?, ?, ?, ?)",
                (
                    timestamp,
                    str(level).upper(),
                    str(category).upper(),
                    str(message),
                    json.dumps(dict(data or {}), default=str),
                ),
            )

    def record_reconciliation(
        self,
        status: str,
        details: Mapping[str, Any],
        at: datetime | None = None,
    ) -> None:
        timestamp = ensure_ist(at or now_ist()).isoformat()
        with self._lock, self.connection:
            self.connection.execute(
                "INSERT INTO reconciliations(at, status, details_json) VALUES(?, ?, ?)",
                (timestamp, str(status).upper(), json.dumps(dict(details), default=str)),
            )

    def recent_app_events(self, limit: int = 50) -> list[dict[str, Any]]:
        with self._lock:
            rows = self.connection.execute(
                "SELECT * FROM app_events ORDER BY id DESC LIMIT ?",
                (max(1, int(limit)),),
            ).fetchall()
        return [dict(row) for row in rows]


def _trading_day_from_row(row: sqlite3.Row) -> TradingDay:
    return TradingDay(
        trade_date=date.fromisoformat(row["trade_date"]),
        trades_count=int(row["trades_count"]),
        loss_trades=int(row["loss_trades"]),
        realized_pnl=float(row["realized_pnl"]),
        kill_switch=bool(row["kill_switch"]),
        safe_mode=bool(row["safe_mode"]),
        notes=str(row["notes"]),
        updated_at=_parse_aware(row["updated_at"]),
        setups_armed_today=int(row["setups_armed_today"]),
        setups_expired_unused_today=int(row["setups_expired_unused_today"]),
        setups_blocked_by_anti_chase_today=int(row["setups_blocked_by_anti_chase_today"]),
        breakouts_triggered_today=int(row["breakouts_triggered_today"]),
        entries_taken_today=int(row["entries_taken_today"]),
        iv_solve_ok_today=int(row["iv_solve_ok_today"]),
        iv_solve_failed_today=int(row["iv_solve_failed_today"]),
        iv_fail_below_intrinsic_today=int(row["iv_fail_below_intrinsic_today"]),
        iv_fail_outside_bracket_today=int(row["iv_fail_outside_bracket_today"]),
        iv_fail_expired_today=int(row["iv_fail_expired_today"]),
        iv_fail_other_today=int(row["iv_fail_other_today"]),
    )


def _trade_position_from_row(row: sqlite3.Row) -> TradePosition:
    order_ids = _json_list(row["order_ids_json"])
    state = PositionState(
        symbol=str(row["symbol"]),
        direction=str(row["direction"]),
        entry_price=float(row["entry_price"]),
        initial_lots=int(row["initial_lots"]),
        remaining_lots=int(row["remaining_lots"]),
        lot_size=int(row["lot_size"]),
        entry_time=_parse_aware(row["entry_time"]),
        active_sl=float(row["active_sl"]),
        t1_done=bool(row["t1_done"]),
        t2_done=bool(row["t2_done"]),
        t3_done=bool(row["t3_done"]),
        runner_sl_stepped=bool(row["runner_sl_stepped"]),
        kill_switch=bool(row["kill_switch"]),
        peak_ltp=float(row["peak_ltp"]),
        max_drawdown=float(row["max_drawdown"]),
        realized_pnl=float(row["realized_pnl"]),
        day_pnl_offset=float(row["day_pnl_offset"]),
        status=str(row["status"]),
        t1_exit_price=row["t1_exit_price"],
        t1_exit_qty=int(row["t1_exit_qty"]),
        t2_exit_price=row["t2_exit_price"],
        t2_exit_qty=int(row["t2_exit_qty"]),
        t3_exit_price=row["t3_exit_price"],
        t3_exit_qty=int(row["t3_exit_qty"]),
        exit_reason=str(row["exit_reason"]),
        vix_mode=str(row["vix_mode"]),
        order_ids=[str(item) for item in order_ids],
        position_id=str(row["position_id"]),
    )
    return TradePosition(
        state=state,
        trade_date=date.fromisoformat(row["trade_date"]),
        strike=float(row["strike"]),
        expiry=date.fromisoformat(row["expiry"]),
        tick_size=float(row["tick_size"]),
        freeze_qty=int(row["freeze_qty"]),
        exchange=str(row["exchange"]),
        mode=str(row["mode"]),
        run_id=str(row["run_id"]),
    )


def _intent_from_row(row: sqlite3.Row) -> OrderIntentRecord:
    return OrderIntentRecord(
        intent_id=str(row["intent_id"]),
        position_id=str(row["position_id"]),
        run_id=str(row["run_id"]),
        created_at=_parse_aware(row["created_at"]),
        updated_at=_parse_aware(row["updated_at"]),
        symbol=str(row["symbol"]),
        exchange=str(row["exchange"]),
        action=str(row["action"]),
        quantity=int(row["quantity"]),
        lots=int(row["lots"]),
        price_type=str(row["price_type"]),
        product=str(row["product"]),
        purpose=str(row["purpose"]),
        stage=str(row["stage"]),
        idempotency_key=str(row["idempotency_key"]),
        mode=str(row["mode"]),
        limit_price=row["limit_price"],
        trigger_price=row["trigger_price"],
        status=str(row["status"]).upper(),
        broker_order_id=row["broker_order_id"],
        attempt=int(row["attempt"]),
        filled_quantity=int(row["filled_quantity"]),
        average_price=row["average_price"],
        error=str(row["error"]),
    )


def _fill_from_row(row: sqlite3.Row) -> FillRecord:
    return FillRecord(
        fill_id=str(row["fill_id"]),
        intent_id=str(row["intent_id"]),
        broker_order_id=row["broker_order_id"],
        symbol=str(row["symbol"]),
        action=str(row["action"]),
        quantity=int(row["quantity"]),
        price=float(row["price"]),
        timestamp=_parse_aware(row["timestamp"]),
        trade_date=date.fromisoformat(row["trade_date"]),
        simulated=bool(row["simulated"]),
        raw_hash=str(row["raw_hash"]),
    )


def _parse_aware(value: str) -> datetime:
    parsed = datetime.fromisoformat(str(value))
    if parsed.tzinfo is None:
        raise StateStoreError("Stored timestamp is missing a timezone")
    return parsed


def _json_list(value: str) -> list[Any]:
    try:
        parsed = json.loads(value or "[]")
    except json.JSONDecodeError:
        return []
    return parsed if isinstance(parsed, list) else []


__all__ = [
    "ACTIVE_INTENT_STATUSES",
    "SCHEMA_VERSION",
    "StateStore",
    "StateStoreError",
    "TERMINAL_INTENT_STATUSES",
]
