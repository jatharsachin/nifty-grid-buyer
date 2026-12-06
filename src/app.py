"""Main intraday application runtime."""

from __future__ import annotations

import copy
import math
import time
import uuid
from collections import deque
from dataclasses import dataclass
from datetime import date, datetime, time as dtime, timedelta
from typing import Any

from .backtest.recorder import MarketDataRecorder
from .config import AppConfig, IST, RunMode, ensure_ist, now_ist, safe_config_summary
from .entry_engine import (
    EntryAccount,
    EntryDecision,
    EntryEngine,
    EntryMarket,
    FutCandle,
    OptionCandidate,
)
from .feed import FeedManager, MarketData, PriceSnapshot
from .greeks import GreeksError, compute_greeks, time_to_expiry
from .instruments import (
    ExpiryChoice,
    InstrumentMaster,
    InstrumentSpec,
    format_openalgo_expiry,
    resolve_freeze_qty,
)
from .journal import Journal
from .models import TradePosition
from .oi_tracker import OITracker, OITrackerError, StrikeOI
from .reconciliation import reconcile_startup
from .risk_manager import (
    ActionType,
    PositionState,
    RiskAction,
    process_tick,
    record_fill_adjustment,
)
from .state_store import StateStore
from .strike_selector import calculate_atm_strike
from .system_utils import (
    age_seconds,
    is_fresh,
    round_down_to_tick,
    round_to_tick,
    safe_float,
    safe_int,
)
from .vix_filter import VixAssessment, classify_vix
from .vwap import (
    FuturesContext,
    VWAPError,
    build_futures_context,
    compute_session_vwap_from_frame,
)


class AppError(RuntimeError):
    """A fatal application error with a user-safe message."""


@dataclass(frozen=True)
class MarketContract:
    future: InstrumentSpec
    option_expiry: date
    expiry_choice: ExpiryChoice
    spot_symbol: str
    spot_exchange: str
    vix_symbol: str
    vix_exchange: str
    strike_step: float


def expiry_status_line(is_expiry_day: bool, trades_today: int, limit: int) -> str:
    """Console status for the expiry-day one-trade limit."""

    if not is_expiry_day:
        return ""
    if trades_today >= limit:
        return f"EXPIRY | TRADES {trades_today}/{limit} | NEW ENTRIES BLOCKED"
    return f"EXPIRY | TRADES {trades_today}/{limit}"


def quote_usable_for_entry(snapshot: Any) -> bool:
    """Entry ``feed_fresh``: a genuinely fresh WS or exchange-stamped quote.

    A timestamp-less REST quote is accepted only for risk-reducing exit
    evaluation, never for opening a new entry.
    """

    if snapshot is None or not getattr(snapshot, "fresh", False):
        return False
    return str(getattr(snapshot, "source", "")) != "rest_no_exchange_ts"


IV_COUNTER_KEYS = (
    "iv_solve_ok_today",
    "iv_solve_failed_today",
    "iv_fail_below_intrinsic_today",
    "iv_fail_outside_bracket_today",
    "iv_fail_expired_today",
    "iv_fail_other_today",
)


def classify_iv_failure(message: Any) -> str:
    """Map a solver error message to its diagnostic counter (no behaviour)."""

    text = str(message).lower()
    if "below its discounted intrinsic" in text:
        return "iv_fail_below_intrinsic_today"
    if "outside the volatility solver range" in text:
        return "iv_fail_outside_bracket_today"
    if "expiry is not in the future" in text:
        return "iv_fail_expired_today"
    return "iv_fail_other_today"


class NiftyGridBuyerApp:
    def __init__(
        self,
        *,
        config: AppConfig,
        mode: RunMode,
        logger: Any,
        client: Any,
        store: StateStore,
        journal: Journal,
        feed: FeedManager,
        market_data: MarketData,
        execution: Any,
        run_id: str,
    ) -> None:
        self.config = config
        self.settings = config.strategy
        self.env = config.env
        self.mode = mode
        self.logger = logger
        self.client = client
        self.store = store
        self.journal = journal
        self.feed = feed
        self.market_data = market_data
        self.execution = execution
        self.run_id = run_id

        self.today: date = now_ist().date()
        self._stop = False
        self._safe_mode = False
        self._position: TradePosition | None = None
        self._master: InstrumentMaster | None = None
        self._contract: MarketContract | None = None
        self._vwap: float | None = None
        self._vwap_at: datetime | None = None
        self._vwap_candles = 0
        self._fut_context: FuturesContext | None = None
        self._entry_engine = EntryEngine(self.settings)
        self._option_vwap_cache: dict[str, tuple[float | None, datetime]] = {}
        self._spot_tick_history: deque[tuple[datetime, float]] = deque(maxlen=900)
        self._fut_tick_history: deque[tuple[datetime, float]] = deque(maxlen=900)
        self._option_tick_history: dict[str, deque[tuple[datetime, float]]] = {}
        self._oi = OITracker(max_polls=60, window_half_width=3, stale_after_polls=10)
        self._oi_at: datetime | None = None
        self._vix: VixAssessment | None = None
        self._vix_at: datetime | None = None
        self._vix_day_open: float | None = None
        self._vix_day: date | None = None
        self._last_oi_poll = 0.0
        self._last_vwap_poll = 0.0
        self._last_vix_poll = 0.0
        self._last_option_ltp: float | None = None
        self._last_rest_quote_at: datetime | None = None
        self._last_rest_source_log_at: datetime | None = None
        self._last_stale_warning_at: dict[str, datetime] = {}
        self._last_price_source = ""
        self._monotonic = time.monotonic
        self._cooldown_until: datetime | None = None
        self._freeze_cache: dict[str, int] = {}
        self._freeze_fallback_warned = False
        self._last_engine_counters: dict[str, int] = {
            "setups_armed_today": 0,
            "setups_expired_unused_today": 0,
            "setups_blocked_by_anti_chase_today": 0,
            "breakouts_triggered_today": 0,
            "entries_taken_today": 0,
        }
        self._iv_counters: dict[str, int] = {key: 0 for key in IV_COUNTER_KEYS}
        self._last_iv_counters: dict[str, int] = {key: 0 for key in IV_COUNTER_KEYS}
        self._last_iv_warning_at: dict[str, datetime] = {}
        self._recorder = (
            MarketDataRecorder(
                self.env.project_root / "runtime" / "recordings",
                logger=self.logger,
            )
            if self.settings.record_market_data
            else None
        )
        self._last_signal_key = ""
        self._last_signal_at: datetime | None = None
        self._last_warning_at: datetime | None = None
        self._last_heartbeat_at: datetime | None = None
        self._entry_attempts = 0
        self._last_entry_eval = 0.0

    # ------------------------------------------------------------------- run
    def run(self) -> int:
        self.today = now_ist().date()
        try:
            self.client.connect()
            self._startup_contracts()
            report = reconcile_startup(
                store=self.store,
                broker=self.client,
                execution=self.execution,
                mode=self.mode.value,
                trade_date=self.today,
                strategy_name=self.env.strategy_name,
                logger=self.logger,
            )
            if report.safe_mode:
                self._safe_mode = True
                self.journal.append(
                    "SAFE_MODE",
                    trade_date=self.today,
                    reason="; ".join(report.reasons),
                    details={"reasons": report.reasons},
                )
                self.logger.critical(
                    "APP",
                    "SAFE_MODE: refusing to trade until books are reconciled manually",
                    reasons=report.reasons,
                )
                return 3
            if len(report.positions) > 1:
                self.logger.critical(
                    "APP", "More than one open strategy position found; SAFE_MODE",
                    count=len(report.positions),
                )
                return 3
            day = self.store.get_or_create_trading_day(self.today, now_ist())
            day = self._restore_trade_count(day, broker_position=bool(report.positions))
            if report.positions:
                self._position = report.positions[0]
                self._contract = self._contract_for_position(self._position)
                self._last_option_ltp = None
                self.logger.info(
                    "APP",
                    "Resuming persisted position after reconciliation",
                    position_id=self._position.position_id,
                    symbol=self._position.symbol,
                    remaining_lots=self._position.remaining_lots,
                )
                self.journal.append(
                    "RESUME",
                    trade_date=self.today,
                    position_id=self._position.position_id,
                    symbol=self._position.symbol,
                    direction=self._position.direction,
                    strike=self._position.strike,
                    expiry=self._position.expiry,
                    lots=self._position.remaining_lots,
                    quantity=self._position.quantity_for_lots(self._position.remaining_lots),
                    reason="startup reconciliation matched OpenAlgo",
                )
            elif self._contract and self._contract.expiry_choice.skipped:
                self.logger.warning(
                    "APP",
                    "No entries today because of the expiry-day rule",
                    reason=self._contract.expiry_choice.reason,
                )
                self.journal.append(
                    "SKIP_DAY",
                    trade_date=self.today,
                    reason=self._contract.expiry_choice.reason,
                )
                return 0

            self._subscribe_initial()
            self.feed.start()

            if self.mode is RunMode.ANALYZER:
                self.logger.info(
                    "ANALYZER",
                    "ANALYZER: funds cap is unlikely to bind; sandbox capital may "
                    "differ from TOTAL_CAPITAL. Set sandbox capital to TOTAL_CAPITAL "
                    "for realistic sizing.",
                )

            # Warm the data pipeline before the entry window.
            self._refresh_vwap(now_ist(), force=True)
            self._refresh_vix(now_ist(), force=True)
            self._refresh_oi(now_ist(), force=True)

            self._loop()
            return 0
        except KeyboardInterrupt:
            self.logger.warning("APP", "Interrupted by user")
            self.shutdown()
            return 130
        except AppError as exc:
            self.logger.critical("APP", str(exc))
            self.journal.append("FATAL", trade_date=self.today, reason=str(exc))
            return 1
        except Exception as exc:  # noqa: BLE001
            self.logger.critical("APP", "Unhandled application error", error=str(exc))
            self.journal.append("FATAL", trade_date=self.today, reason=str(exc))
            return 1
        finally:
            if self._position is not None and not self._safe_mode:
                try:
                    self.shutdown()
                except Exception:
                    pass
            try:
                self.feed.stop()
            except Exception:
                pass
            try:
                self.store.end_run(self.run_id, "STOPPED")
            except Exception:
                pass
            try:
                self.client.close()
            except Exception:
                pass

    def stop(self) -> None:
        self._stop = True

    def _restore_trade_count(self, day: Any, *, broker_position: bool) -> Any:
        """Never reset today's logical trade count on an intraday restart."""

        from_fills = self.store.count_logical_entry_trades(self.today)
        recovered = max(
            int(day.trades_count),
            int(from_fills),
            1 if broker_position else 0,
        )
        if recovered != day.trades_count:
            self.logger.warning(
                "APP",
                "Restored today's logical trade count after restart",
                stored=day.trades_count,
                from_fills=from_fills,
                broker_position=broker_position,
                recovered=recovered,
            )
            day = self.store.update_trading_day(self.today, trades_count=recovered)
        return day

    def shutdown(self) -> None:
        """Risk-reducing exit when the process is stopped before square-off."""

        if self._position is None or self._safe_mode:
            return
        now = now_ist()
        reference = self._last_option_ltp or self._position.state.entry_price
        self.logger.warning(
            "APP",
            "Shutdown requested with an open position; sending market exit",
            position_id=self._position.position_id,
            reference_price=reference,
        )
        success = self._force_exit_all(
            now=now,
            ltp=reference,
            reason="shutdown",
            stage="SHUTDOWN",
            set_kill_switch=False,
        )
        if not success:
            self.logger.critical(
                "APP",
                "Shutdown exit failed; the broker position may still be open",
                position_id=self._position.position_id,
            )

    # --------------------------------------------------------------- startup
    def _startup_contracts(self) -> None:
        frame = self.client.instruments("NFO")
        self._master = InstrumentMaster.from_dataframe(frame, today=self.today)
        self.logger.info("INSTR", self._master.load_stats.summary())
        future = self._master.nearest_future(self.today)
        try:
            _, freeze_note = resolve_freeze_qty(
                None,
                fallback=self.settings.fallback_freeze_qty_nifty,
                lot_size=future.lot_size,
            )
        except Exception as exc:  # noqa: BLE001 - invalid fallback is fatal.
            raise AppError(f"Invalid freeze quantity configuration: {exc}") from exc
        if freeze_note:
            self.logger.warning("INSTR", freeze_note, lot_size=future.lot_size)
        spot_symbol, spot_exchange = self._discover_spot()
        vix_symbol, vix_exchange = self._discover_vix()
        expiry_choice = self._master.choose_option_expiry(
            self.today,
            skip_expiry_day=self.settings.skip_expiry_day,
            allow_expiry_day_roll=self.settings.allow_expiry_day_roll,
        )
        if expiry_choice.expiry is None:
            raise AppError("No NIFTY option expiry available from OpenAlgo")
        option_expiry = expiry_choice.expiry
        try:
            spot_ltp = self.client.quotes(spot_symbol, spot_exchange).ltp
        except Exception as exc:  # noqa: BLE001
            raise AppError(f"Could not fetch NIFTY spot: {exc}") from exc
        try:
            step = self._master.infer_strike_step(option_expiry, spot_ltp)
        except Exception as exc:  # noqa: BLE001
            raise AppError(f"Could not infer the NIFTY strike interval: {exc}") from exc
        self._contract = MarketContract(
            future=future,
            option_expiry=option_expiry,
            expiry_choice=expiry_choice,
            spot_symbol=spot_symbol,
            spot_exchange=spot_exchange,
            vix_symbol=vix_symbol,
            vix_exchange=vix_exchange,
            strike_step=step,
        )
        self.logger.info(
            "APP",
            "Contracts discovered from OpenAlgo",
            future=future.symbol,
            future_expiry=future.expiry.isoformat() if future.expiry else "",
            option_expiry=option_expiry.isoformat(),
            expiry_rule=expiry_choice.reason,
            spot=f"{spot_exchange}:{spot_symbol}",
            vix=f"{vix_exchange}:{vix_symbol}",
            strike_step=step,
        )

    def _contract_for_position(self, position: TradePosition) -> MarketContract:
        if self._contract is None:
            raise AppError("Cannot resume a position without a loaded market contract")
        return MarketContract(
            future=self._contract.future,
            option_expiry=position.expiry,
            expiry_choice=self._contract.expiry_choice,
            spot_symbol=self._contract.spot_symbol,
            spot_exchange=self._contract.spot_exchange,
            vix_symbol=self._contract.vix_symbol,
            vix_exchange=self._contract.vix_exchange,
            strike_step=self._contract.strike_step,
        )

    def _discover_spot(self) -> tuple[str, str]:
        for symbol, exchange in (("NIFTY", "NSE_INDEX"), ("NIFTY", "NSE")):
            try:
                if self.client.quotes(symbol, exchange).ltp > 0:
                    return symbol, exchange
            except Exception:
                continue
        raise AppError("NIFTY spot is unavailable on NSE_INDEX or NSE")

    def _discover_vix(self) -> tuple[str, str]:
        for symbol, exchange in (("INDIAVIX", "NSE_INDEX"), ("INDIAVIX", "NSE")):
            try:
                if self.client.quotes(symbol, exchange).ltp > 0:
                    return symbol, exchange
            except Exception:
                continue
        self.logger.warning("APP", "India VIX is unavailable; entries will be blocked")
        return "INDIAVIX", "NSE_INDEX"

    def _subscribe_initial(self) -> None:
        if self._contract is None:
            raise AppError("No market contract")
        subscriptions = [
            {"exchange": "NFO", "symbol": self._contract.future.symbol},
            {"exchange": self._contract.spot_exchange, "symbol": self._contract.spot_symbol},
        ]
        if self._position is not None:
            subscriptions.append({"exchange": self._position.exchange, "symbol": self._position.symbol})
        self.feed.subscribe(subscriptions)

    # ------------------------------------------------------------------ loop
    def _loop(self) -> None:
        last_loop = 0.0
        day = None
        while not self._stop and not self._safe_mode:
            now = now_ist()
            if now.date() != self.today:
                self.logger.warning("APP", "Calendar day changed; stopping intraday process")
                break
            day = self.store.get_or_create_trading_day(self.today, now)
            if day.safe_mode:
                self._safe_mode = True
                self.logger.critical("APP", "Trading day is already marked SAFE_MODE")
                break
            self._record_market_ticks()
            local_time = now.astimezone(IST).timetz()
            if local_time >= dtime(15, 30, tzinfo=IST):
                if self._position is not None:
                    self._force_exit_all(
                        now,
                        self._last_option_ltp or self._position.state.entry_price,
                        "day_close",
                        "DAY_CLOSE",
                        set_kill_switch=False,
                    )
                break

            if self._position is not None:
                self._manage_position(now, day)
            else:
                if local_time >= self.settings.entry_window_end(self._is_expiry_day()):
                    self.logger.info("APP", "Entry window ended; no open position. Stopping")
                    break
                if day.kill_switch or day.loss_trades >= self.settings.max_loss_trades:
                    self.logger.info("APP", "Kill switch or loss limit reached; stopping")
                    break
                if day.trades_count >= self._effective_max_trades():
                    self.logger.info("APP", "Maximum trades reached; stopping")
                    break
                self._maybe_enter(now, day)

            self._heartbeat(now, day)
            elapsed = time.monotonic() - last_loop
            if elapsed < 1.0:
                time.sleep(max(0.05, 1.0 - elapsed))
            last_loop = time.monotonic()
        if day is not None:
            self._write_daily_summary(day)

    def _write_daily_summary(self, day: Any) -> None:
        self._sync_iv_counters(day)
        counters = {
            "setups_armed_today": day.setups_armed_today,
            "setups_expired_unused_today": day.setups_expired_unused_today,
            "setups_blocked_by_anti_chase_today": day.setups_blocked_by_anti_chase_today,
            "breakouts_triggered_today": day.breakouts_triggered_today,
            "entries_taken_today": day.entries_taken_today,
            "iv_solve_ok_today": day.iv_solve_ok_today,
            "iv_solve_failed_today": day.iv_solve_failed_today,
            "iv_fail_below_intrinsic_today": day.iv_fail_below_intrinsic_today,
            "iv_fail_outside_bracket_today": day.iv_fail_outside_bracket_today,
            "iv_fail_expired_today": day.iv_fail_expired_today,
            "iv_fail_other_today": day.iv_fail_other_today,
        }
        status = expiry_status_line(
            self._is_expiry_day(), day.trades_count, self._effective_max_trades()
        )
        self.logger.info(
            "SUMMARY",
            "End-of-day summary",
            trades=day.trades_count,
            loss_trades=day.loss_trades,
            realized_pnl=day.realized_pnl,
            expiry_status=status,
            iv_status=f"IV {day.iv_solve_ok_today}/{day.iv_solve_failed_today}",
            **counters,
        )
        self.journal.append(
            "DAILY_SUMMARY",
            trade_date=self.today,
            pnl=day.realized_pnl,
            details={
                "trades": day.trades_count,
                "loss_trades": day.loss_trades,
                "iv_status": f"IV {day.iv_solve_ok_today}/{day.iv_solve_failed_today}",
                **counters,
            },
        )
        try:
            print(
                "SUMMARY "
                + " ".join(f"{key}={value}" for key, value in counters.items())
                + f" IV {day.iv_solve_ok_today}/{day.iv_solve_failed_today}"
                + f" trades={day.trades_count} realized_pnl={day.realized_pnl:.2f}"
                + (f" {status}" if status else "")
            )
        except Exception:  # noqa: BLE001 - a console failure must not stop the app.
            pass

    def _sync_setup_counters(self, day: Any) -> None:
        counters = self._entry_engine.setup_counters
        updates = {
            key: value - self._last_engine_counters.get(key, 0)
            for key, value in counters.items()
        }
        updates = {key: delta for key, delta in updates.items() if delta}
        self._last_engine_counters = counters
        if not updates:
            return
        persisted = {
            key: int(getattr(day, key, 0)) + delta for key, delta in updates.items()
        }
        self.store.update_trading_day(self.today, **persisted)
        for key, value in persisted.items():
            setattr(day, key, value)

    def _sync_iv_counters(self, day: Any) -> None:
        updates = {
            key: value - self._last_iv_counters.get(key, 0)
            for key, value in self._iv_counters.items()
        }
        updates = {key: delta for key, delta in updates.items() if delta}
        self._last_iv_counters = dict(self._iv_counters)
        if not updates:
            return
        persisted = {
            key: int(getattr(day, key, 0)) + delta for key, delta in updates.items()
        }
        self.store.update_trading_day(self.today, **persisted)
        for key, value in persisted.items():
            setattr(day, key, value)

    def _record_iv_success(self) -> None:
        self._iv_counters["iv_solve_ok_today"] += 1

    def _record_iv_failure(
        self,
        *,
        symbol: str,
        strike: float,
        option_type: str,
        option_price: float,
        forward_price: float,
        minutes_to_expiry: float,
        now: datetime,
        error: Any,
    ) -> None:
        """Count one solver failure and log the first one per symbol/minute."""

        self._iv_counters["iv_solve_failed_today"] += 1
        self._iv_counters[classify_iv_failure(error)] += 1
        last = self._last_iv_warning_at.get(symbol)
        if last is not None and (now - last).total_seconds() < 60.0:
            return
        self._last_iv_warning_at[symbol] = now
        self.logger.warning(
            "IV",
            "IV solve failed for candidate",
            symbol=symbol,
            strike=strike,
            option_type=option_type,
            option_price=option_price,
            forward_price=forward_price,
            minutes_to_expiry=round(float(minutes_to_expiry), 2),
            error=str(error),
        )

    def _maybe_enter(self, now: datetime, day: Any) -> None:
        if self._contract is None or self._master is None:
            raise AppError("Market contract is not loaded")
        if self._cooldown_until is not None and now >= self._cooldown_until:
            self._cooldown_until = None
            self._entry_attempts = 0
            self.logger.info("ENTRY", "Entry retry cooldown finished")
        if now.astimezone(IST).timetz() < self.settings.entry_start:
            self._refresh_vwap(now)
            self._refresh_vix(now)
            self._refresh_oi(now)
            return
        self._refresh_vwap(now)
        self._refresh_vix(now)
        self._refresh_oi(now)

        interval = max(5.0, float(self.settings.greeks_poll_seconds))
        if time.monotonic() - self._last_entry_eval < interval:
            return
        self._last_entry_eval = time.monotonic()

        future_snapshot = self.market_data.get_price(
            self._contract.future.symbol, "NFO", now=now
        )
        spot_snapshot = self.market_data.get_price(
            self._contract.spot_symbol, self._contract.spot_exchange, now=now
        )
        if future_snapshot is None or spot_snapshot is None:
            self._warn("Futures or spot quote unavailable for entry")
            return
        self._append_tick(
            self._fut_tick_history, future_snapshot.timestamp, future_snapshot.ltp
        )
        self._append_tick(
            self._spot_tick_history, spot_snapshot.timestamp, spot_snapshot.ltp
        )

        context = self._fut_context
        if context is not None and (
            self._vwap_at is None or (now - self._vwap_at).total_seconds() > 120
        ):
            self._warn("Futures VWAP is too old for an entry")
            context = None
        last_closed = (
            self._to_fut_candle(context.last_closed_5m)
            if context is not None and context.last_closed_5m is not None
            else None
        )
        candidates = self._build_candidates(
            now=now,
            spot=spot_snapshot.ltp,
            forward=future_snapshot.ltp,
        )
        self._sync_iv_counters(day)
        require_funds = self.mode is not RunMode.DRY_RUN
        funds: float | None = None
        if require_funds:
            try:
                funds = self.client.funds()
            except Exception as exc:  # noqa: BLE001
                self._warn(f"Funds unavailable: {exc}", category="FUNDS")
        account = EntryAccount(
            trades_today=day.trades_count,
            loss_trades=day.loss_trades,
            realized_pnl_today=day.realized_pnl,
            kill_switch=day.kill_switch,
            cooldown_until=self._cooldown_until,
        )
        market = EntryMarket(
            futures_ltp=future_snapshot.ltp,
            vwap=context.vwap if context is not None else 0.0,
            spot_ltp=spot_snapshot.ltp,
            strike_step=self._contract.strike_step,
            candidates=candidates,
            is_expiry_day=self._contract.expiry_choice.is_expiry_day,
            feed_ok=bool(
                quote_usable_for_entry(future_snapshot)
                and quote_usable_for_entry(spot_snapshot)
            ),
            vix=self._fresh_vix(now),
            oi=self._oi,
            available_funds=funds,
            has_open_position=self._position is not None,
            expiry_rolled=self._contract.expiry_choice.rolled,
            fut_1m_candles=context.candles_1m if context is not None else 0,
            fut_5m_candles=context.candles_5m if context is not None else 0,
            vwap_candles=context.vwap_candles if context is not None else 0,
            last_closed_5m=last_closed,
            vwap_5m_history=context.vwap_5m_history if context is not None else (),
            spot_move_5s_pct=self._pct_move(self._spot_tick_history, now, 5.0),
            option_expiry=self._contract.option_expiry,
        )
        decision = self._entry_engine.evaluate(
            now_ist=now,
            market=market,
            account=account,
            expiry_skipped=self._contract.expiry_choice.skipped,
            require_funds=require_funds,
        )
        self._sync_setup_counters(day)
        self._log_decision(decision, now)
        if decision.allowed:
            self._enter(decision, day, now)

    def _log_decision(self, decision: EntryDecision, now: datetime) -> None:
        key = (decision.allowed, decision.direction, decision.reason)
        changed = key != self._last_signal_key
        recent = self._last_signal_at is not None and (now - self._last_signal_at).total_seconds() < 60
        if not decision.allowed and recent and not changed:
            return
        self._last_signal_key = key  # type: ignore[assignment]
        self._last_signal_at = now
        self.journal.signal(decision, trade_date=self.today)
        status = expiry_status_line(
            bool(getattr(decision, "is_expiry_day", False)),
            int(getattr(decision, "trades_today", 0)),
            int(getattr(decision, "effective_max_trades", 0)),
        )
        if status:
            self.logger.info("ENTRY", status)
        if decision.allowed:
            self.logger.info("ENTRY", decision.reason, checks=decision.checks, details=decision.details)
        else:
            self.logger.info("ENTRY", f"Entry blocked: {decision.reason}", checks=decision.checks)

    # -------------------------------------------------------------- entering
    def _is_expiry_day(self) -> bool:
        return bool(
            self._contract is not None and self._contract.expiry_choice.is_expiry_day
        )

    def _effective_max_trades(self) -> int:
        return int(self.settings.effective_max_trades(self._is_expiry_day()))

    def _enter(self, decision: EntryDecision, day: Any, now: datetime) -> None:
        if self._contract is None or self._master is None or decision.candidate is None:
            raise AppError("Entry decision is incomplete")
        # Re-check the daily limit immediately before any order send.
        expiry_day = self._is_expiry_day()
        limit = self._effective_max_trades()
        if expiry_day and day.trades_count >= limit:
            reason = f"expiry-day maximum of {limit} trade already used"
            self.logger.warning("ENTRY", reason)
            self.journal.append(
                "ENTRY_BLOCKED",
                trade_date=self.today,
                symbol=decision.symbol,
                direction=decision.direction,
                reason=reason,
                details={
                    "is_expiry_day": True,
                    "trades_today": day.trades_count,
                    "effective_max_trades": limit,
                    "expiry_day_trade_used": True,
                },
            )
            return
        if self._entry_attempts >= 3:
            self._cooldown_until = now + timedelta(seconds=self.settings.entry_retry_cooldown_seconds)
            self.logger.warning("ENTRY", "Too many entry attempts; cooling down")
            return
        try:
            instrument = self._master.find_option(
                self._contract.option_expiry,
                float(decision.strike or 0),
                decision.direction,
            )
        except Exception as exc:  # noqa: BLE001 - instrument rediscovery can fail.
            self._cooldown_until = now + timedelta(
                seconds=self.settings.entry_retry_cooldown_seconds
            )
            self.logger.error(
                "ENTRY",
                "Could not resolve the selected option in the instrument master",
                strike=decision.strike,
                direction=decision.direction,
                error=str(exc),
            )
            return
        if instrument.lot_size != decision.candidate.lot_size:
            self.logger.critical(
                "ENTRY",
                "Lot size disagreement between option chain and instrument master; SAFE_MODE",
                chain_lot=decision.candidate.lot_size,
                master_lot=instrument.lot_size,
                symbol=instrument.symbol,
            )
            self._set_safe_mode("Lot size disagreement")
            return
        tick_size = instrument.tick_size
        freeze_qty = self._freeze_for(instrument)
        position_id = uuid.uuid4().hex
        self._entry_attempts += 1
        reference = decision.candidate.ask if decision.candidate.ask > 0 else decision.candidate.ltp
        result = self.execution.place_entry(
            position_id=position_id,
            run_id=self.run_id,
            trade_date=self.today,
            symbol=instrument.symbol,
            exchange="NFO",
            direction=decision.direction,
            lots=decision.lots,
            lot_size=instrument.lot_size,
            tick_size=tick_size,
            freeze_qty=freeze_qty,
            reference_price=reference,
        )
        filled_quantity = int(result.filled_quantity)
        if filled_quantity > 0:
            # One logical entry is one trade, no matter how many child slices
            # or partial fills produced it. This increments exactly once.
            day = self.store.update_trading_day(
                self.today, trades_count=day.trades_count + 1
            )
            self.journal.append(
                "TRADE_LIMIT",
                trade_date=self.today,
                position_id=position_id,
                symbol=instrument.symbol,
                direction=decision.direction,
                quantity=filled_quantity,
                reason=(
                    "expiry-day trade limit consumed by first positive entry fill"
                    if expiry_day
                    else "logical entry filled"
                ),
                details={
                    "is_expiry_day": expiry_day,
                    "trades_today": day.trades_count,
                    "effective_max_trades": limit,
                    "expiry_day_trade_used": bool(
                        expiry_day and day.trades_count >= limit
                    ),
                    "parent_entry_id": position_id,
                },
            )
            self.logger.info(
                "ENTRY",
                "Logical entry filled; daily trade count incremented once",
                parent_entry_id=position_id,
                filled_quantity=filled_quantity,
                trades_today=day.trades_count,
                effective_max_trades=limit,
                is_expiry_day=expiry_day,
            )
            if expiry_day and day.trades_count >= limit:
                self._entry_engine.reset_setup()
                try:
                    print(expiry_status_line(True, day.trades_count, limit))
                except Exception:  # noqa: BLE001 - console output is best effort.
                    pass
        if filled_quantity <= 0:
            if result.safe_mode:
                self._set_safe_mode("Entry order outcome is uncertain")
                return
            self._cooldown_until = now + timedelta(seconds=self.settings.entry_retry_cooldown_seconds)
            self.journal.append(
                "ENTRY_FAILED",
                trade_date=self.today,
                symbol=instrument.symbol,
                direction=decision.direction,
                reason=result.message,
                details={"order_ids": result.order_ids},
            )
            self.logger.warning("ENTRY", f"Entry failed: {result.message}")
            return
        lots, remainder = divmod(filled_quantity, instrument.lot_size)
        if remainder or lots < 1:
            # A positive but non-whole-lot fill cannot be represented safely.
            # Never assume the broker is flat.
            self._set_safe_mode(
                "Entry fill is not a whole lot multiple; broker position must be reconciled"
            )
            return
        entry_price = float(result.average_price)
        if not math.isfinite(entry_price) or entry_price <= 0:
            self._set_safe_mode(
                "Entry filled without a valid average price; broker position must be reconciled"
            )
            return
        active_sl = round_to_tick(entry_price * (1.0 - self.settings.initial_sl_pct), tick_size)
        if active_sl >= entry_price:
            active_sl = round_down_to_tick(entry_price - tick_size, tick_size)
        if active_sl <= 0:
            self._set_safe_mode("Computed stop loss is invalid")
            return
        state = PositionState(
            symbol=instrument.symbol,
            direction=decision.direction,
            entry_price=entry_price,
            initial_lots=lots,
            remaining_lots=lots,
            lot_size=instrument.lot_size,
            entry_time=now,
            active_sl=active_sl,
            kill_switch=False,
            day_pnl_offset=float(day.realized_pnl),
            status="OPEN",
            vix_mode=decision.details.get("vix_mode", ""),
            order_ids=list(result.order_ids),
            position_id=position_id,
        )
        position = TradePosition(
            state=state,
            trade_date=self.today,
            strike=instrument.strike or float(decision.strike or 0),
            expiry=self._contract.option_expiry,
            tick_size=tick_size,
            freeze_qty=int(freeze_qty),
            exchange="NFO",
            mode=self.mode.value,
            run_id=self.run_id,
        )
        self.store.upsert_position(position)
        self._position = position
        self._last_option_ltp = None
        self._cooldown_until = None
        self._entry_attempts = 0
        self.feed.subscribe([{"exchange": "NFO", "symbol": instrument.symbol}])
        self.journal.append(
            "TRADE_OPEN",
            trade_date=self.today,
            position_id=position_id,
            symbol=instrument.symbol,
            direction=decision.direction,
            strike=position.strike,
            expiry=position.expiry,
            lots=lots,
            quantity=filled_quantity,
            price=entry_price,
            reason=decision.offset,
            details={
                "active_sl": active_sl,
                "tick_size": tick_size,
                "freeze_qty": freeze_qty,
                "checks": decision.checks,
                "order_ids": result.order_ids,
                "simulated": result.simulated,
            },
        )
        self.logger.info(
            "ENTRY",
            "Position opened",
            position_id=position_id,
            symbol=instrument.symbol,
            direction=decision.direction,
            lots=lots,
            quantity=filled_quantity,
            entry_price=entry_price,
            active_sl=active_sl,
            simulated=result.simulated,
        )
        if result.safe_mode:
            # The known part is persisted first; new entries stay blocked until
            # the broker books are reconciled manually.
            self._set_safe_mode(
                "Entry order outcome is uncertain; broker position persisted for reconciliation"
            )
            return
        if not result.ok:
            # Partial fill: the position is now managed normally and the
            # unfilled remainder was cancelled by the bounded execution policy.
            self.journal.append(
                "ENTRY_PARTIAL",
                trade_date=self.today,
                position_id=position_id,
                symbol=instrument.symbol,
                direction=decision.direction,
                lots=lots,
                quantity=filled_quantity,
                price=entry_price,
                reason=result.message,
                details={
                    "requested_lots": decision.lots,
                    "order_ids": result.order_ids,
                    "remainder": "cancelled by the bounded execution policy",
                },
            )
            self.logger.warning(
                "ENTRY",
                "Entry partially filled; managing the filled quantity",
                position_id=position_id,
                filled_quantity=filled_quantity,
                requested_quantity=decision.quantity,
            )

    # ------------------------------------------------------------ monitoring
    def _manage_position(self, now: datetime, day: Any) -> None:
        if self._position is None:
            return
        local_time = now.astimezone(IST).timetz()
        ltp, source = self._fresh_option_price(now)
        self._last_price_source = source
        if ltp is None:
            if local_time >= self.settings.squareoff:
                # No trustworthy quote: flatten with a MARKET exit anyway.
                # The entry price is a journal reference, not a real fill.
                self._force_exit_all(
                    now,
                    self._position.state.entry_price,
                    "square_off_no_quote",
                    "SQUAREOFF",
                    set_kill_switch=False,
                )
            else:
                symbol = self._position.symbol
                last_warning = self._last_stale_warning_at.get(symbol)
                if (
                    last_warning is None
                    or (now - last_warning).total_seconds() >= 10.0
                ):
                    self._last_stale_warning_at[symbol] = now
                    self.logger.warning(
                        "RISK",
                        "Option quote is stale and no fresh REST fallback is available; "
                        "risk checks will retry in one second",
                        symbol=symbol,
                    )
            return
        self._last_option_ltp = ltp

        planned, actions = process_tick(
            self._position.state,
            ltp,
            now,
            self.settings,
        )
        if not actions:
            self._position.state = planned
            self.store.upsert_position(self._position)
            return
        self._apply_risk_actions(planned, actions, ltp, day, now)

    def _fresh_option_price(self, now: datetime) -> tuple[float | None, str]:
        """Fresh WebSocket quote first, then a strictly validated REST fallback."""

        if self._position is None:
            return None, ""
        symbol = self._position.symbol
        exchange = self._position.exchange
        tick = self.feed.cache.get(symbol, exchange) if self.feed is not None else None
        if (
            tick is not None
            and tick.source == "ws"
            and is_fresh(tick.timestamp, now, self.settings.stale_tick_seconds)
        ):
            return float(tick.ltp), "ws"
        return self._rest_option_quote(now)

    def _rest_option_quote(self, now: datetime) -> tuple[float | None, str]:
        """One REST quotes call per second, accepted only when genuinely fresh.

        OpenAlgo's documented ``quotes`` payload has no timestamp, so the
        bounded call latency is the freshness reference in that case.
        """

        if self._position is None:
            return None, ""
        if (
            self._last_rest_quote_at is not None
            and (now - self._last_rest_quote_at).total_seconds() < 1.0
        ):
            return None, ""
        self._last_rest_quote_at = now
        started = self._monotonic()
        try:
            quote = self.client.quotes(
                self._position.symbol, self._position.exchange
            )
        except Exception as exc:  # noqa: BLE001 - fallback failure is reported.
            self.logger.warning(
                "RISK",
                "REST option quote fallback failed",
                symbol=self._position.symbol,
                error=str(exc),
            )
            return None, ""
        latency = max(0.0, self._monotonic() - started)
        max_latency = float(self.settings.rest_quote_max_latency_seconds)
        ltp = float(getattr(quote, "ltp", 0) or 0)
        if not math.isfinite(ltp) or ltp <= 0:
            self.logger.warning(
                "RISK", "REST option quote has no positive finite LTP; rejected"
            )
            return None, ""
        if latency > max_latency:
            self.logger.warning(
                "RISK",
                "REST option quote exceeded the maximum latency; rejected",
                symbol=self._position.symbol,
                latency_seconds=latency,
                limit_seconds=max_latency,
            )
            return None, ""
        if getattr(quote, "timestamp_is_exchange", False):
            timestamp = getattr(quote, "timestamp", None)
            if timestamp is None or not is_fresh(
                timestamp, now, self.settings.stale_tick_seconds
            ):
                self.logger.warning(
                    "RISK",
                    "REST option quote has a stale exchange timestamp; rejected",
                    symbol=self._position.symbol,
                    timestamp=timestamp.isoformat() if timestamp else None,
                )
                return None, ""
            return ltp, "rest_exchange_ts"
        received_at = getattr(quote, "received_at", None) or now
        if (
            self._last_rest_source_log_at is None
            or (now - self._last_rest_source_log_at).total_seconds() >= 60.0
        ):
            self._last_rest_source_log_at = now
            self.logger.info(
                "RISK",
                "REST quote accepted without an exchange timestamp",
                symbol=self._position.symbol,
                latency_ms=round(latency * 1000.0, 1),
                received_at=received_at.isoformat(),
            )
        return ltp, "rest_no_exchange_ts"

    def _apply_risk_actions(
        self,
        planned: PositionState,
        actions: list[RiskAction],
        ltp: float,
        day: Any,
        now: datetime,
    ) -> None:
        if self._position is None:
            return
        # Persist trailing-stop / kill-switch changes before any exit order,
        # but keep the *unexecuted* remaining lots and P&L on disk.
        pre_exit = copy.deepcopy(self._position.state)
        pre_exit.active_sl = planned.active_sl
        pre_exit.kill_switch = planned.kill_switch or pre_exit.kill_switch
        pre_exit.runner_sl_stepped = planned.runner_sl_stepped
        pre_exit.peak_ltp = max(pre_exit.peak_ltp, planned.peak_ltp)
        pre_exit.max_drawdown = max(pre_exit.max_drawdown, planned.max_drawdown)
        self._position.state = pre_exit
        self.store.upsert_position(self._position)

        if planned.kill_switch or pre_exit.kill_switch:
            self.store.set_day_kill_switch(self.today, True)

        final = planned
        safe = False
        for action in actions:
            if action.action_type in (ActionType.MOVE_SL, ActionType.SET_KILL_SWITCH):
                self.journal.append(
                    "RISK_ACTION",
                    trade_date=self.today,
                    position_id=self._position.position_id,
                    symbol=self._position.symbol,
                    direction=self._position.direction,
                    price=action.price_reference,
                    reason=action.reason,
                    details={"stage": action.stage, "action": action.action_type.value},
                )
                continue
            if action.action_type not in (ActionType.SELL_PARTIAL, ActionType.EXIT_ALL):
                continue
            result = self.execution.place_exit(
                self._position,
                lots=action.lots,
                reason=action.reason,
                stage=action.stage,
                reference_price=ltp,
            )
            fill_price = result.average_price if result.average_price > 0 else ltp
            final = record_fill_adjustment(final, action, result.filled_lots, fill_price)
            self.journal.append(
                "EXIT_FILL",
                trade_date=self.today,
                position_id=self._position.position_id,
                symbol=self._position.symbol,
                direction=self._position.direction,
                lots=result.filled_lots,
                quantity=result.filled_quantity,
                price=fill_price,
                pnl=(fill_price - self._position.state.entry_price) * result.filled_quantity,
                reason=action.reason,
                details={
                    "stage": action.stage,
                    "planned_lots": action.lots,
                    "order_ids": result.order_ids,
                    "simulated": result.simulated,
                    "price_source": self._last_price_source,
                },
            )
            if result.safe_mode:
                safe = True
                self.logger.critical(
                    "EXIT",
                    "Exit order outcome is uncertain; SAFE_MODE required",
                    position_id=self._position.position_id,
                    message=result.message,
                )
                break
            if result.filled_lots < action.lots:
                self.logger.warning(
                    "EXIT",
                    "Exit only partially filled; the remainder will be retried",
                    planned_lots=action.lots,
                    filled_lots=result.filled_lots,
                )
                # Do not submit later-stage exits from the same plan when an
                # earlier exit is still short; the next tick re-plans from the
                # restored state.
                break
        final.kill_switch = final.kill_switch or planned.kill_switch
        self._position.state = final
        self.store.upsert_position(self._position)
        if safe:
            self._set_safe_mode("Exit order outcome is uncertain")
            return
        if not final.is_open:
            self._close_position(final, day, now)

    def _close_position(self, state: PositionState, day: Any, now: datetime) -> None:
        if self._position is None:
            return
        trade_pnl = float(state.realized_pnl)
        day = self.store.get_or_create_trading_day(self.today, now)
        day = self.store.update_trading_day(
            self.today,
            realized_pnl=day.realized_pnl + trade_pnl,
            loss_trades=day.loss_trades + (1 if trade_pnl < 0 else 0),
            kill_switch=day.kill_switch or state.kill_switch,
        )
        if state.kill_switch:
            day = self.store.set_day_kill_switch(self.today, True)
        self.journal.append(
            "TRADE_CLOSE",
            trade_date=self.today,
            position_id=self._position.position_id,
            symbol=self._position.symbol,
            direction=self._position.direction,
            strike=self._position.strike,
            expiry=self._position.expiry,
            lots=state.initial_lots,
            quantity=state.initial_quantity,
            price=state.entry_price,
            pnl=trade_pnl,
            reason=state.exit_reason or "closed",
            details={
                "entry_price": state.entry_price,
                "active_sl": state.active_sl,
                "peak_ltp": state.peak_ltp,
                "max_drawdown": state.max_drawdown,
                "t1_exit_price": state.t1_exit_price,
                "t2_exit_price": state.t2_exit_price,
                "t3_exit_price": state.t3_exit_price,
                "t1_exit_qty": state.t1_exit_qty,
                "t2_exit_qty": state.t2_exit_qty,
                "t3_exit_qty": state.t3_exit_qty,
                "kill_switch": state.kill_switch,
                "price_source": self._last_price_source,
            },
        )
        self.logger.info(
            "TRADE",
            "Position closed",
            position_id=self._position.position_id,
            symbol=self._position.symbol,
            pnl=trade_pnl,
            reason=state.exit_reason,
            daily_pnl=day.realized_pnl,
            loss_trades=day.loss_trades,
        )
        try:
            self.feed.unsubscribe([{"exchange": self._position.exchange, "symbol": self._position.symbol}])
        except Exception:
            pass
        self._position = None
        self._last_option_ltp = None

    def _force_exit_all(
        self,
        now: datetime,
        ltp: float,
        reason: str,
        stage: str,
        *,
        set_kill_switch: bool = False,
    ) -> bool:
        if self._position is None:
            return True
        if self._safe_mode:
            self.logger.critical("APP", "SAFE_MODE blocks forced exit; manual action required")
            return False
        position = self._position
        state = position.state
        if state.remaining_lots <= 0:
            self._close_position(state, self.store.get_or_create_trading_day(self.today, now), now)
            return True
        plan = copy.deepcopy(state)
        # Only a daily-loss exit (or an explicit kill-switch exit) arms the kill
        # switch. Square-off, shutdown and risk-reducing exits never do, and an
        # already-active risk-manager kill switch is always preserved.
        arm_kill = bool(set_kill_switch) or reason == "daily_max_loss"
        plan.kill_switch = arm_kill or state.kill_switch
        plan.exit_reason = reason
        plan.realized_pnl += (ltp - state.entry_price) * state.remaining_lots * state.lot_size
        action = RiskAction(
            action_type=ActionType.EXIT_ALL,
            lots=state.remaining_lots,
            reason=reason,
            price_reference=ltp,
            stage=stage,
        )
        plan.remaining_lots = 0
        plan.status = "CLOSED"
        result = self.execution.place_exit(
            position,
            lots=state.remaining_lots,
            reason=reason,
            stage=stage,
            reference_price=ltp,
        )
        fill_price = result.average_price if result.average_price > 0 else ltp
        final = record_fill_adjustment(plan, action, result.filled_lots, fill_price)
        self._position.state = final
        self.store.upsert_position(position)
        if result.filled_quantity:
            self.journal.append(
                "EXIT_FILL",
                trade_date=self.today,
                position_id=position.position_id,
                symbol=position.symbol,
                direction=position.direction,
                lots=result.filled_lots,
                quantity=result.filled_quantity,
                price=fill_price,
                pnl=(fill_price - state.entry_price) * result.filled_quantity,
                reason=reason,
                details={
                    "stage": stage,
                    "order_ids": result.order_ids,
                    "price_source": self._last_price_source,
                },
            )
        if result.safe_mode:
            self._set_safe_mode("Forced exit outcome is uncertain")
            return False
        if not final.is_open:
            self._close_position(final, self.store.get_or_create_trading_day(self.today, now), now)
            return True
        return False

    # --------------------------------------------------------------- market
    def _refresh_vwap(self, now: datetime, *, force: bool = False) -> None:
        if self._contract is None:
            return
        if not force and self._vwap_at is not None:
            if (now - self._vwap_at).total_seconds() < 45:
                return
        if not force and time.monotonic() - self._last_vwap_poll < 30:
            return
        self._last_vwap_poll = time.monotonic()
        try:
            frame = self.client.history(
                self._contract.future.symbol,
                "NFO",
                "1m",
                self.today,
                self.today,
            )
            context = build_futures_context(
                frame,
                session_start=datetime.combine(self.today, self.settings.data_start).astimezone(IST),
                now=now,
            )
        except (Exception, VWAPError) as exc:
            self._warn(f"Futures VWAP unavailable: {exc}", category="VWAP")
            return
        self._fut_context = context
        self._vwap = context.vwap
        self._vwap_at = now
        self._vwap_candles = context.vwap_candles
        self.logger.info(
            "VWAP",
            "Futures session VWAP and 5-minute context updated (spot VWAP is never used)",
            symbol=self._contract.future.symbol,
            vwap=context.vwap,
            candles=context.candles_1m,
            five_minute_candles=context.candles_5m,
            last_closed_5m=(
                context.last_closed_5m.timestamp.isoformat()
                if context.last_closed_5m is not None
                else ""
            ),
        )

    def _refresh_oi(self, now: datetime, *, force: bool = False) -> None:
        if self._contract is None:
            return
        interval = max(5, int(self.settings.oi_poll_seconds))
        if not force and time.monotonic() - self._last_oi_poll < interval:
            return
        self._last_oi_poll = time.monotonic()
        try:
            spot = self.market_data.get_price(
                self._contract.spot_symbol,
                self._contract.spot_exchange,
                now=now,
                allow_stale=True,
            )
            if spot is None:
                return
            chain = self.client.option_chain(
                "NIFTY",
                "NSE_INDEX",
                self._contract.option_expiry,
                strike_count=3,
            )
            strikes: list[StrikeOI] = []
            for strike in chain.strikes():
                ce = chain.leg(strike, "CE")
                pe = chain.leg(strike, "PE")
                if ce is None or pe is None:
                    continue
                strikes.append(StrikeOI(strike=strike, ce_oi=ce.oi, pe_oi=pe.oi))
            if not strikes:
                raise AppError("Option chain has no paired CE/PE OI legs")
            atm = calculate_atm_strike(spot.ltp, self._contract.strike_step)
            self._oi.add_snapshot(strikes, atm, now)
            self._oi_at = now
            self._record(
                "record_oi",
                snapshot=self._oi.latest,
                at=now,
            )
            self.logger.info(
                "OI",
                "Option OI snapshot added",
                strikes=len(strikes),
                delta_pcr=self._oi.delta_pcr,
                polls=self._oi.snapshot_count,
                stale_warning=self._oi.oi_stale_warning,
            )
        except Exception as exc:  # noqa: BLE001
            self._warn(f"Option-chain OI poll failed: {exc}", category="OI")

    def _refresh_vix(self, now: datetime, *, force: bool = False) -> None:
        if self._contract is None:
            return
        if not force and time.monotonic() - self._last_vix_poll < 30:
            return
        self._last_vix_poll = time.monotonic()
        try:
            quote = self.client.quotes(self._contract.vix_symbol, self._contract.vix_exchange)
            if quote.ltp <= 0:
                raise AppError("VIX LTP is not positive")
            if self._vix_day != self.today:
                self._vix_day_open = None
                self._vix_day = self.today
            if self._vix_day_open is None and quote.open > 0:
                self._vix_day_open = quote.open
            if self._vix_day_open is None:
                frame = self.client.history(
                    self._contract.vix_symbol,
                    self._contract.vix_exchange,
                    "1m",
                    self.today,
                    self.today,
                )
                try:
                    first = next(iter(frame.iterrows()))
                except StopIteration as exc:
                    raise AppError("VIX day open is unavailable") from exc
                open_value = safe_float(first[1].get("open"))
                if open_value and open_value > 0:
                    self._vix_day_open = open_value
            if self._vix_day_open is None:
                raise AppError("VIX day open is unavailable")
            self._vix = classify_vix(
                quote.ltp,
                self._vix_day_open,
                hard_crush_pct=self.settings.vix_hard_crush_change_pct,
                caution_pct=self.settings.vix_caution_change_pct,
            )
            self._vix_at = now
            self._record(
                "record_tick",
                symbol=self._contract.vix_symbol,
                exchange=self._contract.vix_exchange,
                ltp=quote.ltp,
                timestamp=quote.timestamp,
                source="rest",
                kind="vix",
            )
            self.logger.info(
                "VIX",
                "India VIX updated",
                current=self._vix.current_vix,
                day_open=self._vix.day_open_vix,
                change_pct=round(self._vix.intraday_pct_change, 2),
                mode=self._vix.mode.value,
            )
        except Exception as exc:  # noqa: BLE001
            self._warn(f"VIX update failed: {exc}", category="VIX")

    def _fresh_vix(self, now: datetime) -> VixAssessment | None:
        if self._vix is None or self._vix_at is None:
            return None
        if (now - self._vix_at).total_seconds() > 90:
            return None
        return self._vix

    def _build_candidates(
        self,
        *,
        now: datetime,
        spot: float,
        forward: float,
    ) -> dict[tuple[float, str], OptionCandidate]:
        if self._contract is None or self._master is None:
            return {}
        try:
            chain = self.client.option_chain(
                "NIFTY",
                "NSE_INDEX",
                self._contract.option_expiry,
                strike_count=3,
            )
        except Exception as exc:  # noqa: BLE001
            self._warn(f"Entry option chain unavailable: {exc}", category="CHAIN")
            return {}
        atm = calculate_atm_strike(spot, self._contract.strike_step)
        required = [
            (atm, "CE"),
            (atm - self._contract.strike_step, "CE"),
            (atm, "PE"),
            (atm + self._contract.strike_step, "PE"),
        ]
        result: dict[tuple[float, str], OptionCandidate] = {}
        for strike, option_type in required:
            leg = chain.leg(strike, option_type)
            if leg is None:
                continue
            ltp = leg.ltp
            bid = leg.bid
            ask = leg.ask
            bid_qty = 0
            ask_qty = 0
            if ltp <= 0 or bid <= 0 or ask <= 0:
                try:
                    depth = self.client.depth(leg.symbol, "NFO")
                    if ltp <= 0:
                        ltp = depth.ltp
                    bid = bid if bid > 0 else depth.bid
                    ask = ask if ask > 0 else depth.ask
                    bid_qty = depth.bid_qty
                    ask_qty = depth.ask_qty
                except Exception:
                    pass
            try:
                instrument = self._master.find_option(
                    self._contract.option_expiry, strike, option_type
                )
                lot_size = instrument.lot_size
                tick_size = instrument.tick_size
            except Exception:
                lot_size = leg.lot_size
                tick_size = leg.tick_size
            iv = None
            delta = None
            if ltp > 0 and forward > 0:
                try:
                    minutes_to_expiry = (
                        time_to_expiry(now, self._contract.option_expiry)
                        * 365.0
                        * 24.0
                        * 60.0
                    )
                except GreeksError:
                    minutes_to_expiry = 0.0
                try:
                    greeks = compute_greeks(
                        option_price=ltp,
                        forward_price=forward,
                        strike=strike,
                        now_ist=now,
                        expiry=self._contract.option_expiry,
                        option_type=option_type,
                        interest_rate=self.settings.interest_rate,
                    )
                except GreeksError as exc:
                    # Observability only: IV stays None and no entry rule changes.
                    self._record_iv_failure(
                        symbol=leg.symbol,
                        strike=float(strike),
                        option_type=option_type,
                        option_price=float(ltp),
                        forward_price=float(forward),
                        minutes_to_expiry=minutes_to_expiry,
                        now=now,
                        error=str(exc),
                    )
                except Exception as exc:  # noqa: BLE001 - a bad quote must not stop entry.
                    self._record_iv_failure(
                        symbol=leg.symbol,
                        strike=float(strike),
                        option_type=option_type,
                        option_price=float(ltp),
                        forward_price=float(forward),
                        minutes_to_expiry=minutes_to_expiry,
                        now=now,
                        error=str(exc),
                    )
                else:
                    iv = greeks.implied_volatility
                    delta = greeks.delta
                    self._record_iv_success()
            result[(round(float(strike), 6), option_type)] = OptionCandidate(
                symbol=leg.symbol,
                strike=float(strike),
                option_type=option_type,
                ltp=float(ltp),
                bid=float(bid),
                ask=float(ask),
                iv=iv,
                delta=delta,
                lot_size=int(lot_size),
                tick_size=float(tick_size),
                bid_qty=int(bid_qty),
                ask_qty=int(ask_qty),
                option_vwap=self._option_session_vwap(leg.symbol, now),
                ltp_move_10s_pct=self._option_move_10s(leg.symbol, ltp, now),
            )
            self._record(
                "record_tick",
                symbol=leg.symbol,
                exchange="NFO",
                ltp=float(ltp),
                timestamp=now,
                bid=float(bid) if bid > 0 else None,
                ask=float(ask) if ask > 0 else None,
                source="chain",
                kind="option",
                strike=float(strike),
                option_type=option_type,
            )
            if iv is not None:
                self._record("record_iv", symbol=leg.symbol, iv=float(iv), at=now)
        if result:
            try:
                self.feed.subscribe(
                    [
                        {"exchange": "NFO", "symbol": item.symbol}
                        for item in result.values()
                    ]
                )
            except Exception as exc:  # noqa: BLE001 - quoting is best effort.
                self.logger.warning(
                    "FEED", "Could not subscribe to entry option quotes", error=str(exc)
                )
        return result

    def _option_session_vwap(self, symbol: str, now: datetime) -> float | None:
        cached = self._option_vwap_cache.get(symbol)
        if cached is not None and 0 <= (now - cached[1]).total_seconds() < 60:
            return cached[0]
        try:
            frame = self.client.history(symbol, "NFO", "1m", self.today, self.today)
            value, _ = compute_session_vwap_from_frame(
                frame,
                session_start=datetime.combine(
                    self.today, self.settings.data_start
                ).astimezone(IST),
                now=now,
            )
        except Exception:  # noqa: BLE001 - a missing option VWAP blocks the setup.
            self._option_vwap_cache[symbol] = (None, now)
            return None
        self._option_vwap_cache[symbol] = (value, now)
        return value

    def _option_move_10s(self, symbol: str, ltp: float, now: datetime) -> float | None:
        history = self._option_tick_history.setdefault(
            symbol, deque(maxlen=900)
        )
        self._append_tick(history, now, ltp)
        return self._pct_move(history, now, 10.0)

    def _record(self, method_name: str, **kwargs: Any) -> None:
        """Best-effort recording: failures never affect trading or risk."""

        recorder = getattr(self, "_recorder", None)
        if recorder is None:
            return
        try:
            getattr(recorder, method_name)(**kwargs)
        except Exception:  # noqa: BLE001 - recording is never allowed to raise.
            pass

    def _record_market_ticks(self) -> None:
        if self._contract is None:
            return
        # Only WebSocket ticks feed the 5s/10s bad-tick histories. A REST quote
        # cached by MarketData must never be mistaken for a live WS tick.
        tick = self.feed.cache.get(self._contract.future.symbol, "NFO")
        if tick is not None:
            self._record(
                "record_tick",
                symbol=tick.symbol,
                exchange=tick.exchange,
                ltp=tick.ltp,
                timestamp=tick.timestamp,
                source=tick.source,
                kind="fut",
            )
            if tick.source == "ws":
                self._append_tick(self._fut_tick_history, tick.timestamp, tick.ltp)
        tick = self.feed.cache.get(
            self._contract.spot_symbol, self._contract.spot_exchange
        )
        if tick is not None:
            self._record(
                "record_tick",
                symbol=tick.symbol,
                exchange=tick.exchange,
                ltp=tick.ltp,
                timestamp=tick.timestamp,
                source=tick.source,
                kind="spot",
            )
            if tick.source == "ws":
                self._append_tick(self._spot_tick_history, tick.timestamp, tick.ltp)
        for symbol, history in list(self._option_tick_history.items()):
            tick = self.feed.cache.get(symbol, "NFO")
            if tick is not None and tick.source == "ws":
                self._append_tick(history, tick.timestamp, tick.ltp)

    @staticmethod
    def _append_tick(
        history: deque[tuple[datetime, float]],
        timestamp: datetime | None,
        price: float | None,
    ) -> None:
        if timestamp is None or price is None or price <= 0:
            return
        value = float(price)
        if history:
            last_timestamp, last_price = history[-1]
            if timestamp <= last_timestamp:
                if timestamp == last_timestamp and value != last_price:
                    history[-1] = (timestamp, value)
                return
            if value == last_price and (timestamp - last_timestamp).total_seconds() < 1.0:
                return
        history.append((timestamp, value))

    @staticmethod
    def _pct_move(
        history: deque[tuple[datetime, float]],
        now: datetime,
        seconds: float,
    ) -> float | None:
        cutoff = now - timedelta(seconds=seconds)
        recent = [(timestamp, price) for timestamp, price in history if timestamp >= cutoff]
        if len(recent) < 2:
            return None
        first_timestamp, first = recent[0]
        last_timestamp, last = recent[-1]
        if first <= 0 or (last_timestamp - first_timestamp).total_seconds() < 1.0:
            return None
        return (last - first) / first * 100.0

    @staticmethod
    def _to_fut_candle(candle: Any) -> FutCandle:
        return FutCandle(
            timestamp=candle.timestamp,
            open=float(candle.open),
            high=float(candle.high),
            low=float(candle.low),
            close=float(candle.close),
            volume=float(candle.volume),
        )

    def _freeze_for(self, instrument: InstrumentSpec) -> int:
        symbol = instrument.symbol
        cached = self._freeze_cache.get(symbol)
        if cached:
            return cached
        raw: int | None = None
        if instrument.freeze_qty and instrument.freeze_qty > 0:
            raw = int(instrument.freeze_qty)
        if raw is None:
            try:
                details = self.client.symbol_details(symbol, "NFO")
                for key in ("freeze_qty", "freezeqty", "freeze_quantity"):
                    value = safe_int(details.get(key))
                    if value and value > 0:
                        raw = value
                        break
            except Exception as exc:  # noqa: BLE001
                self.logger.warning("INSTR", "symbol details failed", symbol=symbol, error=str(exc))
        if raw is None:
            try:
                for row in self.client.search(symbol, "NFO"):
                    if str(row.get("symbol", "")).upper() != symbol.upper():
                        continue
                    for key in ("freeze_qty", "freezeqty", "freeze_quantity"):
                        value = safe_int(row.get(key))
                        if value and value > 0:
                            raw = value
                            break
                    if raw is not None:
                        break
            except Exception:  # noqa: BLE001 - fallback covers a failed search.
                pass
        freeze_qty, note = resolve_freeze_qty(
            raw,
            fallback=self.settings.fallback_freeze_qty_nifty,
            lot_size=instrument.lot_size,
        )
        if note:
            self.logger.warning("INSTR", note, symbol=symbol)
        if raw is None and not self._freeze_fallback_warned:
            self._freeze_fallback_warned = True
            self.logger.warning(
                "INSTR",
                "freeze qty not provided by OpenAlgo, using configured fallback",
                symbol=symbol,
                fallback=freeze_qty,
                lot_size=instrument.lot_size,
            )
        self._freeze_cache[symbol] = freeze_qty
        return freeze_qty

    # --------------------------------------------------------------- helpers
    def _set_safe_mode(self, reason: str) -> None:
        self._safe_mode = True
        try:
            self.store.set_day_safe_mode(self.today, True, note=reason)
        except Exception:
            pass
        self.journal.append("SAFE_MODE", trade_date=self.today, reason=reason)
        self.logger.critical("APP", f"SAFE_MODE: {reason}")

    def _heartbeat(self, now: datetime, day: Any) -> None:
        if self._last_heartbeat_at is not None:
            if (now - self._last_heartbeat_at).total_seconds() < 60:
                return
        self._last_heartbeat_at = now
        position = self._position
        self.logger.info(
            "HEARTBEAT",
            "Process alive",
            position="FLAT" if position is None else position.symbol,
            remaining_lots=0 if position is None else position.remaining_lots,
            trades=day.trades_count,
            losses=day.loss_trades,
            daily_pnl=day.realized_pnl,
            iv_status=f"IV {day.iv_solve_ok_today}/{day.iv_solve_failed_today}",
            expiry_status=expiry_status_line(
                self._is_expiry_day(), day.trades_count, self._effective_max_trades()
            ),
            setups_armed=day.setups_armed_today,
            setups_expired_unused=day.setups_expired_unused_today,
            setups_blocked_by_anti_chase=day.setups_blocked_by_anti_chase_today,
            breakouts_triggered=day.breakouts_triggered_today,
            entries_taken=day.entries_taken_today,
            kill_switch=day.kill_switch,
            vwap=self._vwap,
            vix=None if self._vix is None else self._vix.current_vix,
            oi_polls=self._oi.snapshot_count,
            feed_connected=self.feed.connected,
            analyzer_mode=self.mode.value,
        )

    def _warn(self, message: str, *, category: str = "APP") -> None:
        now = now_ist()
        if self._last_warning_at is not None and (now - self._last_warning_at).total_seconds() < 30:
            return
        self._last_warning_at = now
        self.logger.warning(category, message)


__all__ = ["AppError", "MarketContract", "NiftyGridBuyerApp"]
