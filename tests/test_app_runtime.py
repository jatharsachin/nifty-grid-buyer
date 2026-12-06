from __future__ import annotations

import csv
from datetime import date, timedelta

from src.app import MarketContract, NiftyGridBuyerApp
from src.config import AppConfig, EnvConfig, IST, RunMode
from src.entry_engine import EntryDecision
from src.feed import Tick
from src.instruments import ExpiryChoice, InstrumentSpec
from src.journal import Journal
from src.models import EntryExecution, ExitExecution, PositionSnapshot, TradePosition
from src.oa_client import Quote
from src.state_store import StateStore
from tests.helpers import candidate, ist, settings, state

EXPIRY = date(2026, 1, 8)
NOW = ist(10, 30)
OPTION_SYMBOL = "NIFTY05JAN2620100CE"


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


class FakeCache:
    def __init__(self) -> None:
        self.ticks: dict[tuple[str, str], Tick] = {}

    def get(self, symbol: str, exchange: str) -> Tick | None:
        return self.ticks.get((exchange.upper(), symbol.upper()))

    def set(self, tick: Tick) -> None:
        self.ticks[(tick.exchange.upper(), tick.symbol.upper())] = tick


class FakeFeed:
    def __init__(self) -> None:
        self.cache = FakeCache()
        self.subscribed: list[dict] = []
        self.unsubscribed: list[dict] = []
        self.connected = True

    def subscribe(self, instruments) -> None:
        self.subscribed.extend(instruments)

    def unsubscribe(self, instruments) -> None:
        self.unsubscribed.extend(instruments)


class FakeClient:
    def __init__(self) -> None:
        self.quotes_calls: list[tuple[str, str]] = []
        self.quote_result = None

    def quotes(self, symbol: str, exchange: str):
        self.quotes_calls.append((symbol, exchange))
        if isinstance(self.quote_result, Exception):
            raise self.quote_result
        return self.quote_result


class FakeExecution:
    def __init__(self) -> None:
        self.entry_calls: list[dict] = []
        self.exit_calls: list[dict] = []
        self.entry_result: EntryExecution | None = None
        self.exit_result: ExitExecution | None = None

    def place_entry(self, **kwargs) -> EntryExecution:
        self.entry_calls.append(dict(kwargs))
        assert self.entry_result is not None
        return self.entry_result

    def place_exit(
        self, position: TradePosition, *, lots, reason, stage, reference_price
    ) -> ExitExecution:
        self.exit_calls.append(
            {
                "lots": lots,
                "reason": reason,
                "stage": stage,
                "reference_price": reference_price,
                "position_id": position.position_id,
            }
        )
        if self.exit_result is not None:
            return self.exit_result
        return ExitExecution(
            ok=True,
            filled_lots=lots,
            filled_quantity=lots * position.lot_size,
            average_price=float(reference_price),
            message="filled",
        )


class FakeMaster:
    def __init__(self, instrument: InstrumentSpec) -> None:
        self.instrument = instrument

    def find_option(self, expiry, strike, option_type) -> InstrumentSpec:
        return self.instrument


def _config(tmp_path, strategy=None) -> AppConfig:
    return AppConfig(
        env=EnvConfig(
            api_key="test-key-never-log",
            host="http://127.0.0.1:5000",
            ws_url="ws://127.0.0.1:8765",
            strategy_name="TEST",
            project_root=tmp_path,
            db_path=tmp_path / "state.db",
            journal_path=tmp_path / "journal.csv",
            log_path=tmp_path / "log.jsonl",
            live_ack_path=tmp_path / "LIVE_TRADING_ACK.txt",
        ),
        strategy=strategy or settings(),
    )


def _contract(*, is_expiry: bool = False, skipped: bool = False) -> MarketContract:
    future = InstrumentSpec(
        symbol="NIFTY05JAN26FUT",
        exchange="NFO",
        name="NIFTY",
        instrument_type="FUT",
        lot_size=75,
        tick_size=0.05,
        expiry=date(2026, 1, 29),
    )
    return MarketContract(
        future=future,
        option_expiry=EXPIRY,
        expiry_choice=ExpiryChoice(
            expiry=EXPIRY,
            is_expiry_day=is_expiry,
            skipped=skipped,
            rolled=False,
            reason="",
        ),
        spot_symbol="NIFTY",
        spot_exchange="NSE_INDEX",
        vix_symbol="INDIAVIX",
        vix_exchange="NSE_INDEX",
        strike_step=50.0,
    )


class Harness:
    def __init__(self, tmp_path, *, is_expiry: bool = False, strategy=None) -> None:
        self.store = StateStore(tmp_path / "state.db")
        self.journal = Journal(tmp_path / "journal.csv", mode="DRY_RUN", clock=lambda: NOW)
        self.logger = FakeLogger()
        self.client = FakeClient()
        self.feed = FakeFeed()
        self.execution = FakeExecution()
        self.app = NiftyGridBuyerApp(
            config=_config(tmp_path, strategy),
            mode=RunMode.DRY_RUN,
            logger=self.logger,
            client=self.client,
            store=self.store,
            journal=self.journal,
            feed=self.feed,
            market_data=None,
            execution=self.execution,
            run_id="run-1",
        )
        self.app._contract = _contract(is_expiry=is_expiry)
        self.app._master = FakeMaster(
            InstrumentSpec(
                symbol=OPTION_SYMBOL,
                exchange="NFO",
                name="NIFTY",
                instrument_type="CE",
                lot_size=75,
                tick_size=0.05,
                expiry=EXPIRY,
                strike=20100,
                freeze_qty=1800,
            )
        )
        self.day = self.store.get_or_create_trading_day(self.app.today, NOW)

    def refetch_day(self):
        self.day = self.store.get_trading_day(self.app.today)
        return self.day

    def close(self) -> None:
        self.store.close()


def _decision() -> EntryDecision:
    return EntryDecision(
        allowed=True,
        direction="CE",
        symbol=OPTION_SYMBOL,
        strike=20100,
        candidate=candidate(strike=20100, option_type="CE", lot_size=75),
        lots=2,
        quantity=150,
    )


def _position(
    *,
    remaining: int = 4,
    active_sl: float = 80.0,
    entry_price: float = 100.0,
    t1_done: bool = False,
    realized_pnl: float = 0.0,
    day_pnl_offset: float = 0.0,
) -> TradePosition:
    position_state = state(
        entry_price=entry_price,
        initial_lots=4,
        remaining_lots=remaining,
        active_sl=active_sl,
        day_pnl_offset=day_pnl_offset,
        entry_time=NOW,
    )
    position_state.symbol = OPTION_SYMBOL
    position_state.t1_done = t1_done
    position_state.realized_pnl = realized_pnl
    position_state.status = "OPEN"
    return TradePosition(
        state=position_state,
        trade_date=date(2026, 1, 5),
        strike=20100,
        expiry=EXPIRY,
        tick_size=0.05,
        freeze_qty=1800,
        exchange="NFO",
        mode="DRY_RUN",
        run_id="run-1",
    )


def _journal_events(path) -> list[str]:
    with path.open(encoding="utf-8", newline="") as handle:
        return [row["event"] for row in csv.DictReader(handle)]


def _ws_tick(ltp: float, at) -> Tick:
    return Tick(
        symbol=OPTION_SYMBOL,
        exchange="NFO",
        ltp=ltp,
        timestamp=at,
        received_at=at,
        source="ws",
    )


def _rest_quote(ltp: float, at, *, exchange_stamp: bool = True) -> Quote:
    return Quote(
        symbol=OPTION_SYMBOL,
        exchange="NFO",
        ltp=ltp,
        open=ltp,
        high=ltp,
        low=ltp,
        close=ltp,
        previous_close=ltp,
        volume=100.0,
        timestamp=at,
        timestamp_is_exchange=exchange_stamp,
    )


# =========================================================== DEFECT 1: entries
def test_full_fill_creates_a_position(tmp_path):
    h = Harness(tmp_path)
    try:
        h.execution.entry_result = EntryExecution(
            ok=True, position=None, message="Entry filled",
            filled_quantity=150, average_price=100.0,
        )

        h.app._enter(_decision(), h.day, NOW)

        assert h.app._position is not None
        assert h.app._position.state.initial_lots == 2
        assert h.store.get_position(h.app._position.position_id) is not None
        assert h.refetch_day().trades_count == 1
        assert h.feed.subscribed == [{"exchange": "NFO", "symbol": OPTION_SYMBOL}]
    finally:
        h.close()


def test_partial_fill_with_cancelled_remainder_creates_a_managed_position(tmp_path):
    h = Harness(tmp_path)
    try:
        h.execution.entry_result = EntryExecution(
            ok=False, position=None, message="Entry partially filled",
            filled_quantity=75, average_price=101.0,
        )

        h.app._enter(_decision(), h.day, NOW)

        assert h.app._position is not None
        position = h.app._position
        assert position.state.initial_lots == 1
        assert position.state.remaining_lots == 1
        assert position.state.entry_price == 101.0
        assert position.state.active_sl > 0
        assert h.store.get_position(position.position_id) is not None
        assert "ENTRY_PARTIAL" in _journal_events(h.journal.path)
        assert h.refetch_day().trades_count == 1
    finally:
        h.close()


def test_partial_fill_increments_the_trade_count_exactly_once(tmp_path):
    h = Harness(tmp_path)
    try:
        # Two child fills aggregated by the execution engine into one entry.
        h.execution.entry_result = EntryExecution(
            ok=False, position=None, message="Entry partially filled",
            filled_quantity=150, average_price=100.0,
        )

        h.app._enter(_decision(), h.day, NOW)

        assert h.refetch_day().trades_count == 1
    finally:
        h.close()


def test_expiry_partial_fill_blocks_a_second_entry(tmp_path):
    h = Harness(tmp_path, is_expiry=True)
    try:
        h.execution.entry_result = EntryExecution(
            ok=False, position=None, message="Entry partially filled",
            filled_quantity=75, average_price=100.0,
        )
        h.app._enter(_decision(), h.day, NOW)
        assert h.refetch_day().trades_count == 1

        h.execution.entry_result = EntryExecution(
            ok=True, position=None, message="Entry filled",
            filled_quantity=75, average_price=100.0,
        )
        h.app._enter(_decision(), h.refetch_day(), NOW + timedelta(minutes=1))

        assert len(h.execution.entry_calls) == 1  # no second expiry-day entry
        assert "ENTRY_BLOCKED" in _journal_events(h.journal.path)
    finally:
        h.close()


def test_zero_fill_creates_no_position_and_no_trade(tmp_path):
    h = Harness(tmp_path)
    try:
        h.execution.entry_result = EntryExecution(
            ok=False, position=None, message="Entry rejected",
            filled_quantity=0, average_price=0.0,
        )

        h.app._enter(_decision(), h.day, NOW)

        assert h.app._position is None
        assert h.refetch_day().trades_count == 0
        assert h.app._cooldown_until is not None
        assert "ENTRY_FAILED" in _journal_events(h.journal.path)
    finally:
        h.close()


def test_non_whole_lot_fill_activates_safe_mode(tmp_path):
    h = Harness(tmp_path)
    try:
        h.execution.entry_result = EntryExecution(
            ok=True, position=None, message="Entry filled",
            filled_quantity=100, average_price=100.0,
        )

        h.app._enter(_decision(), h.day, NOW)

        assert h.app._safe_mode is True
        assert h.app._position is None
        assert h.refetch_day().safe_mode is True
    finally:
        h.close()


def test_positive_fill_without_average_price_activates_safe_mode(tmp_path):
    h = Harness(tmp_path)
    try:
        h.execution.entry_result = EntryExecution(
            ok=True, position=None, message="Entry filled",
            filled_quantity=75, average_price=0.0,
        )

        h.app._enter(_decision(), h.day, NOW)

        assert h.app._safe_mode is True
        assert h.app._position is None
        assert h.refetch_day().safe_mode is True
    finally:
        h.close()


# ============================================================ DEFECT 2: quotes
def _set_app_position(h: Harness, position: TradePosition) -> None:
    h.store.upsert_position(position)
    h.app._position = position


def test_fresh_ws_quote_drives_the_stop(tmp_path):
    h = Harness(tmp_path)
    try:
        _set_app_position(h, _position())
        h.feed.cache.set(_ws_tick(79.0, NOW))

        h.app._manage_position(NOW, h.day)

        assert h.execution.exit_calls and h.execution.exit_calls[0]["stage"] == "SL"
        assert h.client.quotes_calls == []
        assert h.refetch_day().kill_switch is True
    finally:
        h.close()


def test_stale_ws_with_fresh_rest_drives_the_stop(tmp_path):
    h = Harness(tmp_path)
    try:
        _set_app_position(h, _position())
        h.feed.cache.set(_ws_tick(150.0, NOW - timedelta(seconds=30)))
        h.client.quote_result = _rest_quote(79.0, NOW)

        h.app._manage_position(NOW, h.day)

        assert len(h.client.quotes_calls) == 1
        assert h.execution.exit_calls and h.execution.exit_calls[0]["stage"] == "SL"
        assert h.refetch_day().kill_switch is True
    finally:
        h.close()


def test_stale_ws_with_fresh_rest_drives_the_target(tmp_path):
    h = Harness(tmp_path)
    try:
        _set_app_position(h, _position())
        h.feed.cache.set(_ws_tick(100.0, NOW - timedelta(seconds=30)))
        h.client.quote_result = _rest_quote(125.0, NOW)

        h.app._manage_position(NOW, h.day)

        assert h.app._position.state.t1_done is True
        assert h.execution.exit_calls and h.execution.exit_calls[0]["stage"] == "T1"
        assert h.execution.exit_calls[0]["lots"] == 2
    finally:
        h.close()


def test_stale_ws_and_stale_rest_never_trigger_a_target(tmp_path):
    h = Harness(tmp_path)
    try:
        _set_app_position(h, _position())
        h.feed.cache.set(_ws_tick(100.0, NOW - timedelta(seconds=30)))
        h.client.quote_result = _rest_quote(125.0, NOW - timedelta(seconds=60))

        h.app._manage_position(NOW, h.day)

        assert h.execution.exit_calls == []
        assert h.app._position.state.t1_done is False
        assert h.app._last_option_ltp is None  # never stores stale data
        assert any("stale" in event[2].lower() for event in h.logger.events)
    finally:
        h.close()


def test_rest_polling_is_rate_limited_to_once_per_second(tmp_path):
    h = Harness(tmp_path)
    try:
        _set_app_position(h, _position())
        h.feed.cache.set(_ws_tick(100.0, NOW - timedelta(seconds=30)))
        h.client.quote_result = _rest_quote(100.0, NOW)

        h.app._manage_position(NOW, h.day)
        h.app._manage_position(NOW + timedelta(milliseconds=500), h.day)
        assert len(h.client.quotes_calls) == 1

        h.client.quote_result = _rest_quote(100.0, NOW + timedelta(seconds=1))
        h.app._manage_position(NOW + timedelta(seconds=1, milliseconds=100), h.day)
        assert len(h.client.quotes_calls) == 2
    finally:
        h.close()


def test_rest_fallback_requires_an_exchange_timestamp(tmp_path):
    h = Harness(tmp_path)
    try:
        _set_app_position(h, _position())
        h.feed.cache.set(_ws_tick(100.0, NOW - timedelta(seconds=30)))
        h.client.quote_result = _rest_quote(125.0, NOW, exchange_stamp=False)

        h.app._manage_position(NOW, h.day)

        assert h.execution.exit_calls == []
        assert h.app._position.state.t1_done is False
    finally:
        h.close()


def test_squareoff_flattens_when_both_feeds_are_unavailable(tmp_path):
    h = Harness(tmp_path)
    try:
        _set_app_position(h, _position())
        late = ist(14, 53)
        h.feed.cache.set(_ws_tick(100.0, late - timedelta(seconds=30)))
        h.client.quote_result = _rest_quote(100.0, late - timedelta(seconds=60))

        h.app._manage_position(late, h.day)

        assert h.execution.exit_calls
        call = h.execution.exit_calls[0]
        assert call["stage"] == "SQUAREOFF"
        assert call["reason"] == "square_off_no_quote"
        assert call["reference_price"] == 100.0  # entry price: journal reference only
        assert h.refetch_day().kill_switch is False
    finally:
        h.close()


# ======================================================== DEFECT 3: kill switch
def test_square_off_no_quote_exits_without_kill_switch(tmp_path):
    h = Harness(tmp_path)
    try:
        _set_app_position(h, _position())
        h.client.quote_result = RuntimeError("REST down")
        h.feed.cache.set(_ws_tick(100.0, ist(14, 0)))

        h.app._manage_position(ist(14, 53), h.day)

        assert h.execution.exit_calls[0]["reason"] == "square_off_no_quote"
        assert h.refetch_day().kill_switch is False
    finally:
        h.close()


def test_ordinary_square_off_exits_without_kill_switch(tmp_path):
    h = Harness(tmp_path)
    try:
        _set_app_position(h, _position())
        late = ist(14, 53)
        h.feed.cache.set(_ws_tick(100.0, late))

        h.app._manage_position(late, h.day)

        assert h.execution.exit_calls[0]["stage"] == "SQUAREOFF"
        assert h.refetch_day().kill_switch is False
    finally:
        h.close()


def test_daily_loss_forced_exit_sets_and_persists_kill_switch(tmp_path):
    h = Harness(tmp_path, strategy=settings(daily_max_loss_rs=1000))
    try:
        _set_app_position(h, _position(active_sl=50.0, day_pnl_offset=-500.0))
        h.feed.cache.set(_ws_tick(90.0, NOW))

        h.app._manage_position(NOW, h.day)

        assert h.execution.exit_calls[0]["stage"] == "DAILY_LOSS"
        assert h.refetch_day().kill_switch is True
    finally:
        h.close()


def test_trailing_stop_runtime_exit_leaves_day_kill_switch_false(tmp_path):
    h = Harness(tmp_path)
    try:
        _set_app_position(
            h,
            _position(
                remaining=2,
                active_sl=100.0,
                t1_done=True,
                realized_pnl=(125 - 100) * 2 * 75,
            ),
        )
        h.feed.cache.set(_ws_tick(100.0, NOW))

        h.app._manage_position(NOW, h.day)

        assert h.execution.exit_calls[0]["stage"] == "SL"
        assert h.refetch_day().kill_switch is False
    finally:
        h.close()


def test_initial_stop_runtime_exit_persists_day_kill_switch(tmp_path):
    h = Harness(tmp_path)
    try:
        _set_app_position(h, _position())
        h.feed.cache.set(_ws_tick(79.0, NOW))

        h.app._manage_position(NOW, h.day)

        assert h.execution.exit_calls[0]["stage"] == "SL"
        assert h.refetch_day().kill_switch is True
    finally:
        h.close()
