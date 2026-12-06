from __future__ import annotations

import csv
import json
from collections import deque
from dataclasses import replace
from datetime import date, timedelta

import pytest

from src.app import (
    MarketContract,
    NiftyGridBuyerApp,
    classify_iv_failure,
    quote_usable_for_entry,
)
from src.config import AppConfig, EnvConfig, IST, RunMode
from src.entry_engine import EntryDecision
from src.feed import MarketData, PriceSnapshot, Tick
from src.instruments import ExpiryChoice, InstrumentSpec
from src.journal import Journal
from src.models import EntryExecution, ExitExecution, PositionSnapshot, TradePosition
from src.oa_client import ChainLeg, OptionChainSnapshot, Quote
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

    def update(self, tick: Tick) -> None:
        self.ticks[(tick.exchange.upper(), tick.symbol.upper())] = tick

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
        self.chain = None

    def quotes(self, symbol: str, exchange: str):
        self.quotes_calls.append((symbol, exchange))
        if isinstance(self.quote_result, Exception):
            raise self.quote_result
        return self.quote_result

    def option_chain(self, underlying, exchange, expiry, *, strike_count=None):
        return self.chain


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
        self.app._monotonic = FakeMonotonic()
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


def _journal_rows(path) -> list[dict]:
    with path.open(encoding="utf-8", newline="") as handle:
        return list(csv.DictReader(handle))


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
        received_at=at,
    )


class FakeMonotonic:
    """Deterministic monotonic clock; the step is the measured call latency."""

    def __init__(self, step: float = 0.1) -> None:
        self.value = 0.0
        self.step = step

    def __call__(self) -> float:
        current = self.value
        self.value += self.step
        return current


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


def test_rest_fallback_without_exchange_timestamp_is_accepted_when_quick(tmp_path):
    h = Harness(tmp_path)
    try:
        _set_app_position(h, _position())
        h.feed.cache.set(_ws_tick(100.0, NOW - timedelta(seconds=30)))
        h.client.quote_result = _rest_quote(125.0, NOW, exchange_stamp=False)

        h.app._manage_position(NOW, h.day)

        assert h.app._position.state.t1_done is True
        assert h.execution.exit_calls and h.execution.exit_calls[0]["stage"] == "T1"
    finally:
        h.close()


def test_rest_fallback_without_exchange_timestamp_drives_the_stop(tmp_path):
    h = Harness(tmp_path)
    try:
        _set_app_position(h, _position())
        h.feed.cache.set(_ws_tick(100.0, NOW - timedelta(seconds=30)))
        h.client.quote_result = _rest_quote(79.0, NOW, exchange_stamp=False)

        h.app._manage_position(NOW, h.day)

        assert h.execution.exit_calls and h.execution.exit_calls[0]["stage"] == "SL"
        assert h.refetch_day().kill_switch is True
    finally:
        h.close()


def test_rest_fallback_slower_than_max_latency_is_rejected(tmp_path):
    h = Harness(tmp_path)
    try:
        _set_app_position(h, _position())
        h.feed.cache.set(_ws_tick(100.0, NOW - timedelta(seconds=30)))
        h.client.quote_result = _rest_quote(125.0, NOW, exchange_stamp=False)
        h.app._monotonic = FakeMonotonic(step=5.0)  # > REST_QUOTE_MAX_LATENCY_SECONDS

        h.app._manage_position(NOW, h.day)

        assert h.execution.exit_calls == []
        assert h.app._position.state.t1_done is False
        assert any("latency" in event[2].lower() for event in h.logger.events)
    finally:
        h.close()


def test_rest_fallback_with_invalid_ltp_is_rejected(tmp_path):
    h = Harness(tmp_path)
    try:
        _set_app_position(h, _position())
        h.feed.cache.set(_ws_tick(100.0, NOW - timedelta(seconds=30)))
        for bad in (0.0, -10.0, float("nan"), float("inf")):
            h.client.quote_result = _rest_quote(bad, NOW, exchange_stamp=False)
            h.app._last_rest_quote_at = None
            h.app._manage_position(NOW, h.day)
            assert h.execution.exit_calls == []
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

# ================================================= REST fallback consistency
def test_timestampless_rest_logs_info_once_per_minute(tmp_path):
    h = Harness(tmp_path)
    try:
        _set_app_position(h, _position())
        h.feed.cache.set(_ws_tick(100.0, NOW - timedelta(seconds=30)))
        h.client.quote_result = _rest_quote(100.0, NOW, exchange_stamp=False)

        h.app._manage_position(NOW, h.day)
        h.app._manage_position(NOW + timedelta(seconds=2), h.day)

        def accepted_logs():
            return [
                event for event in h.logger.events
                if event[0] == "INFO" and "without an exchange timestamp" in event[2]
            ]

        assert len(accepted_logs()) == 1
        h.client.quote_result = _rest_quote(
            100.0, NOW + timedelta(seconds=70), exchange_stamp=False
        )
        h.app._manage_position(NOW + timedelta(seconds=70), h.day)
        assert len(accepted_logs()) == 2
    finally:
        h.close()


def test_market_data_shares_the_rest_freshness_rule(tmp_path):
    feed = FakeFeed()
    client = FakeClient()
    client.quote_result = _rest_quote(100.0, NOW, exchange_stamp=False)
    market_data = MarketData(
        feed,
        client,
        FakeLogger(),
        stale_seconds=5.0,
        rest_quote_max_latency_seconds=3.0,
        monotonic=FakeMonotonic(step=0.5),
        clock=lambda: NOW,
    )

    snapshot = market_data.get_price(OPTION_SYMBOL, "NFO", now=NOW)

    assert snapshot is not None
    assert snapshot.fresh is True
    assert snapshot.source == "rest_no_exchange_ts"
    assert quote_usable_for_entry(snapshot) is False


def test_market_data_rejects_timestampless_rest_quote_over_latency(tmp_path):
    feed = FakeFeed()
    client = FakeClient()
    client.quote_result = _rest_quote(100.0, NOW, exchange_stamp=False)
    market_data = MarketData(
        feed,
        client,
        FakeLogger(),
        stale_seconds=5.0,
        rest_quote_max_latency_seconds=3.0,
        monotonic=FakeMonotonic(step=5.0),
        clock=lambda: NOW,
    )

    snapshot = market_data.get_price(OPTION_SYMBOL, "NFO", now=NOW)

    assert snapshot is not None
    assert snapshot.fresh is False
    assert snapshot.source == "rest_no_exchange_ts"


def test_entry_feed_gate_accepts_ws_and_exchange_stamped_only():
    base = dict(
        symbol=OPTION_SYMBOL, exchange="NFO", ltp=100.0, timestamp=NOW
    )
    assert quote_usable_for_entry(PriceSnapshot(**base, source="ws", fresh=True)) is True
    assert (
        quote_usable_for_entry(
            PriceSnapshot(**base, source="rest_exchange_ts", fresh=True)
        )
        is True
    )
    assert (
        quote_usable_for_entry(
            PriceSnapshot(**base, source="rest_no_exchange_ts", fresh=True)
        )
        is False
    )
    assert quote_usable_for_entry(PriceSnapshot(**base, source="ws", fresh=False)) is False


def test_exit_journal_rows_contain_the_price_source(tmp_path):
    h = Harness(tmp_path)
    try:
        _set_app_position(h, _position())
        h.feed.cache.set(_ws_tick(79.0, NOW))

        h.app._manage_position(NOW, h.day)

        rows = _journal_rows(h.journal.path)
        exit_fill = next(row for row in rows if row["event"] == "EXIT_FILL")
        trade_close = next(row for row in rows if row["event"] == "TRADE_CLOSE")
        assert json.loads(exit_fill["details"])["price_source"] == "ws"
        assert json.loads(trade_close["details"])["price_source"] == "ws"
    finally:
        h.close()


def test_exit_journal_records_timestampless_rest_source(tmp_path):
    h = Harness(tmp_path)
    try:
        _set_app_position(h, _position())
        h.feed.cache.set(_ws_tick(100.0, NOW - timedelta(seconds=30)))
        h.client.quote_result = _rest_quote(79.0, NOW, exchange_stamp=False)

        h.app._manage_position(NOW, h.day)

        rows = _journal_rows(h.journal.path)
        exit_fill = next(row for row in rows if row["event"] == "EXIT_FILL")
        assert json.loads(exit_fill["details"])["price_source"] == "rest_no_exchange_ts"
    finally:
        h.close()

# ============================================== entry freshness & cache guards
@pytest.mark.parametrize(("age_seconds", "usable"), [(4, True), (6, False), (14, False)])
def test_exchange_stamped_rest_entry_freshness_uses_exact_stale_seconds(
    age_seconds, usable
):
    feed = FakeFeed()
    client = FakeClient()
    client.quote_result = _rest_quote(
        100.0, NOW - timedelta(seconds=age_seconds), exchange_stamp=True
    )
    market_data = MarketData(
        feed,
        client,
        FakeLogger(),
        stale_seconds=5.0,
        rest_quote_max_latency_seconds=3.0,
        monotonic=FakeMonotonic(step=0.2),
        clock=lambda: NOW,
    )

    snapshot = market_data.get_price(OPTION_SYMBOL, "NFO", now=NOW)

    assert snapshot is not None
    assert snapshot.source == "rest_exchange_ts"
    assert snapshot.fresh is usable
    assert quote_usable_for_entry(snapshot) is usable


def test_cached_rest_tick_is_never_a_fresh_ws_tick():
    feed = FakeFeed()
    feed.cache.set(
        Tick(
            symbol=OPTION_SYMBOL, exchange="NFO", ltp=111.0,
            timestamp=NOW, received_at=NOW, source="rest",
        )
    )
    client = FakeClient()
    client.quote_result = _rest_quote(99.0, NOW - timedelta(seconds=1))
    market_data = MarketData(
        feed,
        client,
        FakeLogger(),
        stale_seconds=5.0,
        monotonic=FakeMonotonic(step=0.2),
        clock=lambda: NOW,
    )

    snapshot = market_data.get_price(OPTION_SYMBOL, "NFO", now=NOW)

    assert len(client.quotes_calls) == 1  # the cached REST tick did not short-circuit
    assert snapshot is not None
    assert snapshot.source == "rest_exchange_ts"
    assert snapshot.ltp == 99.0


def test_cached_rest_tick_does_not_enter_bad_tick_histories(tmp_path):
    h = Harness(tmp_path)
    try:
        for symbol, exchange in (
            ("NIFTY05JAN26FUT", "NFO"),
            ("NIFTY", "NSE_INDEX"),
            (OPTION_SYMBOL, "NFO"),
        ):
            h.feed.cache.set(
                Tick(
                    symbol=symbol, exchange=exchange, ltp=20000.0,
                    timestamp=NOW, received_at=NOW, source="rest",
                )
            )
        h.app._option_tick_history[OPTION_SYMBOL] = deque(maxlen=10)

        h.app._record_market_ticks()

        assert len(h.app._fut_tick_history) == 0
        assert len(h.app._spot_tick_history) == 0
        assert len(h.app._option_tick_history[OPTION_SYMBOL]) == 0

        for symbol, exchange in (
            ("NIFTY05JAN26FUT", "NFO"),
            ("NIFTY", "NSE_INDEX"),
            (OPTION_SYMBOL, "NFO"),
        ):
            h.feed.cache.set(
                Tick(
                    symbol=symbol, exchange=exchange, ltp=20000.0,
                    timestamp=NOW, received_at=NOW, source="ws",
                )
            )
        h.app._record_market_ticks()

        assert len(h.app._fut_tick_history) == 1
        assert len(h.app._spot_tick_history) == 1
        assert len(h.app._option_tick_history[OPTION_SYMBOL]) == 1
    finally:
        h.close()


def test_stale_warning_is_throttled_to_once_per_ten_seconds(tmp_path):
    h = Harness(tmp_path)
    try:
        _set_app_position(h, _position())
        h.feed.cache.set(_ws_tick(100.0, NOW - timedelta(seconds=30)))
        h.client.quote_result = RuntimeError("REST down")

        def stale_warnings():
            return [
                event for event in h.logger.events
                if "Option quote is stale" in event[2]
            ]

        h.app._manage_position(NOW, h.day)
        for offset in range(1, 6):
            h.app._manage_position(NOW + timedelta(seconds=offset), h.day)
        assert len(stale_warnings()) == 1

        h.app._manage_position(NOW + timedelta(seconds=11), h.day)
        assert len(stale_warnings()) == 2
        assert h.execution.exit_calls == []
    finally:
        h.close()

# ============================================================ IV diagnostics
def _chain(prices: dict[tuple[float, str], float] | None = None) -> OptionChainSnapshot:
    prices = prices or {}
    legs = {}
    for strike, option_type in (
        (20100.0, "CE"),
        (20050.0, "CE"),
        (20100.0, "PE"),
        (20150.0, "PE"),
    ):
        ltp = prices.get((strike, option_type), 120.0)
        legs[(strike, option_type)] = ChainLeg(
            symbol=f"NIFTY05JAN26{int(strike)}{option_type}",
            strike=strike,
            option_type=option_type,
            ltp=ltp,
            bid=ltp - 0.5,
            ask=ltp + 0.5,
            oi=1000.0,
            volume=100.0,
            lot_size=75,
            tick_size=0.05,
        )
    return OptionChainSnapshot(
        underlying="NIFTY",
        underlying_ltp=20090.0,
        atm_strike=20100.0,
        expiry=EXPIRY,
        legs=legs,
    )


def test_iv_failure_classification():
    assert (
        classify_iv_failure("Option price is below its discounted intrinsic value")
        == "iv_fail_below_intrinsic_today"
    )
    assert (
        classify_iv_failure(
            "Option price is outside the volatility solver range; check the quote"
        )
        == "iv_fail_outside_bracket_today"
    )
    assert (
        classify_iv_failure("Option expiry is not in the future")
        == "iv_fail_expired_today"
    )
    assert classify_iv_failure("anything else") == "iv_fail_other_today"


def test_iv_success_increments_the_ok_counter(tmp_path):
    h = Harness(tmp_path)
    try:
        h.client.chain = _chain()

        candidates = h.app._build_candidates(
            now=NOW, spot=20090.0, forward=20150.0
        )
        h.app._sync_iv_counters(h.day)

        day = h.refetch_day()
        assert day.iv_solve_ok_today >= 1
        assert day.iv_solve_failed_today == 0
        assert all(item.iv is not None for item in candidates.values())
    finally:
        h.close()


def test_iv_below_intrinsic_increments_the_right_counter(tmp_path):
    h = Harness(tmp_path)
    try:
        h.client.chain = _chain({(20100.0, "CE"): 10.0})

        candidates = h.app._build_candidates(
            now=NOW, spot=20090.0, forward=20150.0
        )
        h.app._sync_iv_counters(h.day)

        day = h.refetch_day()
        assert day.iv_fail_below_intrinsic_today == 1
        assert day.iv_solve_failed_today == 1
        assert candidates[(20100.0, "CE")].iv is None  # unchanged behaviour
    finally:
        h.close()


def test_iv_outside_bracket_increments_the_right_counter(tmp_path):
    h = Harness(tmp_path)
    try:
        # Far above the Black-76 price at the solver's maximum volatility.
        h.client.chain = _chain({(20100.0, "CE"): 5000.0})

        h.app._build_candidates(now=NOW, spot=20090.0, forward=20150.0)
        h.app._sync_iv_counters(h.day)

        day = h.refetch_day()
        assert day.iv_fail_outside_bracket_today == 1
        assert day.iv_solve_failed_today == 1
    finally:
        h.close()


def test_iv_expired_expiry_increments_the_right_counter(tmp_path):
    h = Harness(tmp_path)
    try:
        h.app._contract = replace(h.app._contract, option_expiry=date(2026, 1, 1))
        h.client.chain = _chain()

        h.app._build_candidates(now=NOW, spot=20090.0, forward=20150.0)
        h.app._sync_iv_counters(h.day)

        day = h.refetch_day()
        assert day.iv_fail_expired_today == 4  # every leg is past expiry
    finally:
        h.close()


def test_iv_failure_warning_is_throttled_per_symbol_per_minute(tmp_path):
    h = Harness(tmp_path)
    try:
        h.client.chain = _chain({(20100.0, "CE"): 10.0})

        h.app._build_candidates(now=NOW, spot=20090.0, forward=20150.0)
        h.app._build_candidates(now=NOW + timedelta(seconds=30), spot=20090.0, forward=20150.0)
        h.app._build_candidates(now=NOW + timedelta(seconds=61), spot=20090.0, forward=20150.0)

        warnings = [
            event for event in h.logger.events
            if event[0] == "WARNING" and "IV solve failed" in event[2]
        ]
        assert len(warnings) == 2  # first at NOW, then again after one minute
        data = warnings[0][3]
        assert data["symbol"] == "NIFTY05JAN2620100CE"
        assert data["strike"] == 20100.0
        assert data["option_type"] == "CE"
        assert data["option_price"] == 10.0
        assert data["forward_price"] == 20150.0
        assert data["minutes_to_expiry"] > 0
        assert "intrinsic" in data["error"]
    finally:
        h.close()


def test_daily_summary_journals_all_six_iv_counters(tmp_path):
    h = Harness(tmp_path)
    try:
        h.day = h.store.update_trading_day(
            h.app.today,
            iv_solve_ok_today=42,
            iv_solve_failed_today=7,
            iv_fail_below_intrinsic_today=2,
            iv_fail_outside_bracket_today=3,
            iv_fail_expired_today=1,
            iv_fail_other_today=1,
        )

        h.app._write_daily_summary(h.day)

        rows = _journal_rows(h.journal.path)
        summary = next(row for row in rows if row["event"] == "DAILY_SUMMARY")
        details = json.loads(summary["details"])
        assert details["iv_solve_ok_today"] == 42
        assert details["iv_solve_failed_today"] == 7
        assert details["iv_fail_below_intrinsic_today"] == 2
        assert details["iv_fail_outside_bracket_today"] == 3
        assert details["iv_fail_expired_today"] == 1
        assert details["iv_fail_other_today"] == 1
        assert details["iv_status"] == "IV 42/7"
    finally:
        h.close()
