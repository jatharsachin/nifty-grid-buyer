"""Three-layer NIFTY entry logic.

Layer 1 collects every hard safety gate.  Layer 2 arms a 5-minute price setup
from the last closed FUT candle and the futures/option VWAP.  Layer 3 only
enters after a live breakout and a confirmation score of 2/4 (NORMAL) or 3/4
(CAUTION).  The module is pure logic: it never sends orders and never imports
the OpenAlgo SDK.
"""

from __future__ import annotations

import math
from collections import deque
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Deque, Mapping, Protocol

from .config import ensure_ist
from .oi_tracker import OITracker
from .strike_selector import calculate_atm_strike
from .vix_filter import VixAssessment, VixMode

IV_WINDOW_MINUTES = 15
WARMUP_1M_CANDLES = 15
WARMUP_5M_CANDLES = 2
WARMUP_IV_SAMPLES = 5
WARMUP_OI_POLLS = 3


class EntrySettings(Protocol):
    """The subset of :class:`src.config.StrategyConfig` used by the engine."""

    total_capital: float
    trade_capital_pct: float
    min_option_price: float
    max_option_price: float
    spread_min_rs: float
    spread_pct: float
    max_loss_trades: int
    max_trades_per_day: int
    max_trades_on_expiry_day: int
    daily_max_loss_rs: float
    entry_start: object
    entry_end: object
    pcr_ce_threshold: float
    pcr_pe_threshold: float
    normal_required_confirmation_score: int
    caution_required_confirmation_score: int
    iv_confirm_ratio: float
    iv_crush_reject_ratio: float
    vix_hard_crush_change_pct: float
    vix_caution_change_pct: float
    setup_validity_minutes: int
    vwap_slope_observations: int
    oi_poll_seconds: int
    skip_expiry_day: bool
    allow_expiry_day_roll: bool

    def is_entry_window(self, now_ist: datetime, is_expiry_day: bool = False) -> bool: ...

    def is_after_squareoff(self, now_ist: datetime) -> bool: ...

    def effective_max_trades(self, is_expiry_day: bool) -> int: ...


@dataclass(frozen=True)
class OptionCandidate:
    symbol: str
    strike: float
    option_type: str
    ltp: float
    bid: float
    ask: float
    iv: float | None
    delta: float | None
    lot_size: int
    tick_size: float
    bid_qty: int = 0
    ask_qty: int = 0
    option_vwap: float | None = None
    ltp_move_10s_pct: float | None = None


@dataclass(frozen=True)
class FutCandle:
    """One completed NIFTY futures candle."""

    timestamp: datetime
    open: float
    high: float
    low: float
    close: float
    volume: float = 0.0
    closed: bool = True


@dataclass
class ArmedSetup:
    """A core price setup waiting for its breakout trigger."""

    direction: str
    signal_candle_timestamp: datetime
    signal_candle_high: float
    signal_candle_low: float
    candidate_symbol: str
    strike: float
    expiry: date | str
    created_at: datetime
    expires_at: datetime
    used: bool = False


@dataclass(frozen=True)
class EntryMarket:
    """Everything the entry engine needs for one deterministic evaluation."""

    futures_ltp: float
    vwap: float
    spot_ltp: float
    strike_step: float
    candidates: Mapping[tuple[float, str], OptionCandidate]
    is_expiry_day: bool
    feed_ok: bool
    vix: VixAssessment | None
    oi: OITracker | None
    available_funds: float | None = None
    has_open_position: bool = False
    expiry_rolled: bool = False
    fut_1m_candles: int = 0
    fut_5m_candles: int = 0
    vwap_candles: int = 0
    last_closed_5m: FutCandle | None = None
    vwap_5m_history: tuple[float, ...] = ()
    spot_move_5s_pct: float | None = None
    option_expiry: date | str | None = None
    # Optional overrides for backtests and explicit tests.  Live runs leave
    # these unset and the engine uses its own rolling 15-minute IV samples.
    iv_average: float | None = None
    iv_sample_count: int | None = None


@dataclass(frozen=True)
class EntryAccount:
    trades_today: int = 0
    loss_trades: int = 0
    realized_pnl_today: float = 0.0
    kill_switch: bool = False
    cooldown_until: datetime | None = None


@dataclass(frozen=True)
class EntryDecision:
    allowed: bool
    direction: str = ""
    symbol: str = ""
    strike: float | None = None
    offset: str = ""
    candidate: OptionCandidate | None = None
    lots: int = 0
    quantity: int = 0
    risk_budget: float = 0.0
    vix_regime: str = ""
    confirmation_score: int = 0
    required_score: int = 0
    hard_gate_results: dict[str, str] = field(default_factory=dict)
    core_setup_results: dict[str, str] = field(default_factory=dict)
    breakout_status: str = ""
    confirmation_details: dict[str, bool] = field(default_factory=dict)
    reasons: tuple[str, ...] = ()
    armed_setup: ArmedSetup | None = None
    is_expiry_day: bool = False
    trades_today: int = 0
    effective_max_trades: int = 0
    expiry_day_trade_used: bool = False
    parent_entry_id: str = ""

    @property
    def ltp(self) -> float | None:
        return self.candidate.ltp if self.candidate else None

    @property
    def ask(self) -> float | None:
        return self.candidate.ask if self.candidate else None

    @property
    def reason(self) -> str:
        return "; ".join(self.reasons)

    @property
    def checks(self) -> dict[str, str]:
        """Compatibility view used by the journal and console logging."""

        combined: dict[str, str] = dict(self.hard_gate_results)
        combined.update(self.core_setup_results)
        if self.breakout_status:
            combined["breakout"] = self.breakout_status
        for name, passed in self.confirmation_details.items():
            combined[f"confirm_{name}"] = "PASS" if passed else "FAIL"
        return combined

    @property
    def details(self) -> dict[str, str]:
        """Compatibility view used by the journal and console logging."""

        return {
            "vix_regime": self.vix_regime,
            # Kept for src/app.py, which persists this key on the position row.
            "vix_mode": self.vix_regime,
            "confirmation_score": str(self.confirmation_score),
            "required_score": str(self.required_score),
            "setup_expires_at": (
                self.armed_setup.expires_at.isoformat() if self.armed_setup else ""
            ),
            "is_expiry_day": str(self.is_expiry_day),
            "trades_today": str(self.trades_today),
            "effective_max_trades": str(self.effective_max_trades),
            "expiry_day_trade_used": str(self.expiry_day_trade_used),
            "parent_entry_id": self.parent_entry_id,
        }


class EntryEngine:
    """Stateful entry engine shared by the live loop.

    The only state is the armed setup and rolling IV samples.  Orders are never
    placed here; the caller is responsible for execution after ``allowed``.
    """

    def __init__(
        self,
        settings: EntrySettings,
        *,
        iv_window_minutes: int = IV_WINDOW_MINUTES,
    ) -> None:
        if iv_window_minutes <= 0:
            raise ValueError("iv_window_minutes must be positive")
        self.settings = settings
        self._iv_window = timedelta(minutes=int(iv_window_minutes))
        self._iv_samples: dict[str, Deque[tuple[datetime, float]]] = {}
        self._armed: ArmedSetup | None = None
        self._last_futures_ltp: float | None = None
        self._expired_signal_timestamp: datetime | None = None
        self._counters = {
            "setups_armed_today": 0,
            "setups_expired_unused_today": 0,
            "setups_blocked_by_anti_chase_today": 0,
            "breakouts_triggered_today": 0,
            "entries_taken_today": 0,
        }

    # ------------------------------------------------------------------ state
    @property
    def armed_setup(self) -> ArmedSetup | None:
        return self._armed

    @property
    def setup_counters(self) -> dict[str, int]:
        """Per-run diagnostic counters, persisted by the runtime."""

        return dict(self._counters)

    def reset_setup(self) -> None:
        """Drop the armed setup (used when the runtime intentionally resets)."""

        self._armed = None
        self._last_futures_ltp = None
        self._expired_signal_timestamp = None

    # --------------------------------------------------------------- IV state
    def observe_iv(self, symbol: str, iv: float | None, at: datetime) -> None:
        """Record a valid IV sample for the rolling 15-minute average."""

        if not symbol or iv is None or isinstance(iv, bool):
            return
        try:
            value = float(iv)
        except (TypeError, ValueError):
            return
        if not math.isfinite(value) or value <= 0:
            return
        moment = ensure_ist(at)
        samples = self._iv_samples.setdefault(symbol, deque(maxlen=500))
        if samples:
            if moment < samples[-1][0]:
                return
            if moment == samples[-1][0] and value == samples[-1][1]:
                return
        samples.append((moment, value))
        self._prune_iv(symbol, moment)

    def iv_stats(self, symbol: str, now: datetime) -> tuple[int, float | None]:
        """Return ``(sample_count, average_iv)`` inside the 15-minute window."""

        moment = ensure_ist(now)
        self._prune_iv(symbol, moment)
        samples = self._iv_samples.get(symbol)
        if not samples:
            return 0, None
        values = [value for timestamp, value in samples if timestamp >= moment - self._iv_window]
        if not values:
            return 0, None
        average = sum(values) / len(values)
        if not math.isfinite(average) or average <= 0:
            return 0, None
        return len(values), average

    def _prune_iv(self, symbol: str, now: datetime) -> None:
        samples = self._iv_samples.get(symbol)
        if not samples:
            return
        cutoff = now - self._iv_window
        while samples and samples[0][0] < cutoff:
            samples.popleft()
        if not samples:
            self._iv_samples.pop(symbol, None)

    def _prune_all_iv(self, now: datetime) -> None:
        for symbol in list(self._iv_samples):
            self._prune_iv(symbol, now)

    # -------------------------------------------------------------- evaluation
    def evaluate(
        self,
        *,
        now_ist: datetime,
        market: EntryMarket,
        account: EntryAccount,
        expiry_skipped: bool = False,
        require_funds: bool = True,
    ) -> EntryDecision:
        """Evaluate all three layers and return one auditable decision."""

        now = ensure_ist(now_ist)
        settings = self.settings
        is_expiry_day = bool(market.is_expiry_day)
        effective_limit = int(settings.effective_max_trades(is_expiry_day))
        self._prune_all_iv(now)
        for candidate in market.candidates.values():
            self.observe_iv(candidate.symbol, candidate.iv, now)

        hard: dict[str, str] = {}
        hard_failures: list[str] = []

        def gate(name: str, ok: bool, detail: str) -> bool:
            hard[name] = ("PASS: " if ok else "FAIL: ") + detail
            if not ok:
                hard_failures.append(f"{name}: {detail}")
            return ok

        # ---------------------------------------------------------- layer 1
        gate(
            "kill_switch",
            not account.kill_switch,
            "kill switch inactive"
            if not account.kill_switch
            else "daily kill switch is ACTIVE",
        )
        gate(
            "max_trades",
            account.trades_today < effective_limit,
            (
                f"expiry-day trade limit available, {account.trades_today}/"
                f"{effective_limit} trades used"
                if account.trades_today < effective_limit
                else f"expiry-day maximum of {effective_limit} trade already used"
            )
            if is_expiry_day
            else f"{account.trades_today}/{effective_limit} trades used",
        )
        gate(
            "max_loss_trades",
            account.loss_trades < int(settings.max_loss_trades),
            f"{account.loss_trades}/{settings.max_loss_trades} losing trades used",
        )
        gate(
            "daily_loss_limit",
            account.realized_pnl_today > -abs(float(settings.daily_max_loss_rs)),
            f"realised today {account.realized_pnl_today:.2f}, "
            f"limit -{abs(float(settings.daily_max_loss_rs)):.2f}",
        )
        gate(
            "entry_window",
            settings.is_entry_window(now, is_expiry_day),
            f"now {now.timetz().strftime('%H:%M:%S')} IST, window "
            f"{settings.entry_start.strftime('%H:%M')}-{settings.entry_end.strftime('%H:%M')}",
        )
        gate(
            "squareoff_time",
            not settings.is_after_squareoff(now),
            f"now {now.timetz().strftime('%H:%M:%S')} IST, square-off "
            f"{settings.squareoff.strftime('%H:%M')}",
        )
        expiry_ok = not expiry_skipped and not (
            market.is_expiry_day and settings.skip_expiry_day
        )
        gate(
            "expiry_day",
            expiry_ok,
            "not a skipped expiry day"
            if expiry_ok
            else "expiry-day entries are disabled by configuration",
        )
        rolled = bool(market.expiry_rolled)
        roll_ok = (not rolled) or bool(settings.allow_expiry_day_roll)
        gate(
            "expiry_roll",
            roll_ok,
            "no unauthorised expiry roll"
            if roll_ok
            else "expiry was rolled but ALLOW_EXPIRY_DAY_ROLL is false",
        )
        gate(
            "open_position",
            not market.has_open_position,
            "no open position"
            if not market.has_open_position
            else "a position is already open",
        )
        if account.cooldown_until is not None and now < account.cooldown_until:
            gate(
                "entry_cooldown",
                False,
                f"entry retry cooldown active until {account.cooldown_until.isoformat()}",
            )
        else:
            gate("entry_cooldown", True, "no entry retry cooldown")

        gate(
            "feed_fresh",
            market.feed_ok,
            "WebSocket/quote tick data is fresh"
            if market.feed_ok
            else "quote tick data is stale or missing",
        )
        gate(
            "futures_ltp",
            _positive(market.futures_ltp),
            f"NIFTY FUT LTP {market.futures_ltp}",
        )
        gate(
            "futures_vwap",
            _positive(market.vwap),
            f"session FUT VWAP {market.vwap}",
        )
        gate("spot_ltp", _positive(market.spot_ltp), f"NIFTY spot {market.spot_ltp}")
        gate(
            "strike_step",
            _positive(market.strike_step),
            f"strike interval {market.strike_step}",
        )
        gate(
            "warmup_1m_candles",
            int(market.fut_1m_candles) >= WARMUP_1M_CANDLES,
            f"{market.fut_1m_candles}/{WARMUP_1M_CANDLES} one-minute FUT candles",
        )
        gate(
            "warmup_5m_candles",
            int(market.fut_5m_candles) >= WARMUP_5M_CANDLES
            and market.last_closed_5m is not None,
            f"{market.fut_5m_candles}/{WARMUP_5M_CANDLES} closed 5-minute FUT candles",
        )
        gate(
            "vwap_candles",
            int(market.vwap_candles) > 0,
            f"{market.vwap_candles} positive-volume VWAP candles",
        )

        vix = market.vix
        vix_available = vix is not None
        gate(
            "vix_available",
            vix_available,
            "India VIX is available" if vix_available else "India VIX is unavailable",
        )
        hard_vix = bool(vix is not None and vix.mode is VixMode.HARD_NO_TRADE)
        gate(
            "vix_hard_reject",
            not hard_vix,
            "VIX is not in the hard-reject regime"
            if not hard_vix
            else f"VIX intraday change {vix.intraday_pct_change:.2f}% <= "
            f"{settings.vix_hard_crush_change_pct:.2f}%",
        )
        vix_regime = vix.mode.value if vix is not None else "UNAVAILABLE"

        oi = market.oi
        gate(
            "oi_available",
            oi is not None,
            "option-chain OI tracker is available"
            if oi is not None
            else "option-chain OI tracker is unavailable",
        )
        if oi is None:
            gate("oi_polls", False, "OI tracker unavailable")
            gate("oi_freshness", False, "OI tracker unavailable")
        else:
            gate(
                "oi_polls",
                oi.snapshot_count >= WARMUP_OI_POLLS,
                f"{oi.snapshot_count}/{WARMUP_OI_POLLS} valid OI polls",
            )
            age = oi.snapshot_age_seconds(now)
            max_age = max(1, int(settings.oi_poll_seconds)) * 2
            gate(
                "oi_freshness",
                age is not None and age <= max_age,
                f"OI age {age:.0f}s, limit {max_age}s" if age is not None else "OI age unavailable",
            )

        gate(
            "spot_bad_tick",
            market.spot_move_5s_pct is not None
            and abs(float(market.spot_move_5s_pct)) <= 1.0,
            f"spot 5-second move {market.spot_move_5s_pct:.3f}% (limit 1%)"
            if market.spot_move_5s_pct is not None
            else "spot 5-second move unavailable",
        )

        # --------------------------------------------------------- direction
        last = market.last_closed_5m
        potential_direction = ""
        if last is not None and _positive(market.vwap):
            if last.close > market.vwap:
                potential_direction = "CE"
            elif last.close < market.vwap:
                potential_direction = "PE"

        expired_note = ""
        if (
            is_expiry_day
            and account.trades_today >= effective_limit
            and self._armed is not None
        ):
            previous = self._armed
            self._expired_signal_timestamp = previous.signal_candle_timestamp
            self._armed = None
            if not previous.used:
                self._counters["setups_expired_unused_today"] += 1
            expired_note = (
                f"Armed {previous.direction} setup invalidated: expiry-day trade "
                "limit reached; the same signal candle cannot be re-armed"
            )
        elif self._armed is not None and now >= self._armed.expires_at:
            expired = self._armed
            self._expired_signal_timestamp = expired.signal_candle_timestamp
            self._armed = None
            if not expired.used:
                self._counters["setups_expired_unused_today"] += 1
            expired_note = (
                f"Armed {expired.direction} setup expired at "
                f"{expired.expires_at.isoformat()} without a breakout; "
                "the same signal candle cannot be re-armed"
            )
        elif (
            self._armed is not None
            and last is not None
            and last.timestamp > self._armed.signal_candle_timestamp
        ):
            previous = self._armed
            if previous.used:
                # A new completed 5-minute candle may arm a fresh setup; a
                # used setup must not block the rest of the trading day.
                self._armed = None
            else:
                # The setup is valid only through the next completed
                # 5-minute interval, even when the wall-clock validity window
                # has not fully elapsed.
                self._expired_signal_timestamp = previous.signal_candle_timestamp
                self._armed = None
                self._counters["setups_expired_unused_today"] += 1
                expired_note = (
                    f"Armed {previous.direction} setup expired because a new "
                    f"5-minute candle closed at {last.timestamp.isoformat()}; "
                    "the same signal candle cannot be re-armed"
                )

        armed = self._armed
        focus = armed.direction if armed is not None else potential_direction

        candidate: OptionCandidate | None = None
        offset = ""
        candidate_notes: list[str] = []
        if focus:
            candidate, offset, candidate_notes = self._select_candidate(focus, market, armed)
        if candidate is None:
            gate(
                "candidate_quote",
                False,
                "no eligible ATM/1-ITM candidate: " + "; ".join(candidate_notes),
            )
            for name in (
                "bid_ask",
                "spread",
                "premium_band",
                "strike_rule",
                "option_bad_tick",
                "option_move_bad_tick",
                "iv_available",
                "iv_warmup",
                "iv_crush",
                "funds",
                "sizing",
            ):
                gate(name, False, "candidate unavailable")
            lots = 0
            quantity = 0
            iv_count, iv_average = 0, None
        else:
            gate("candidate_quote", True, f"{offset or 'SETUP'} {candidate.symbol}")
            gate(
                "bid_ask",
                candidate.bid > 0 and candidate.ask > 0 and candidate.ask >= candidate.bid,
                f"bid {candidate.bid:.2f}, ask {candidate.ask:.2f}",
            )
            spread = candidate.ask - candidate.bid
            max_spread = max(
                float(settings.spread_min_rs),
                float(settings.spread_pct) * candidate.ltp,
            )
            gate(
                "spread",
                spread <= max_spread + 1e-9,
                f"spread {spread:.4f}, limit {max_spread:.4f}",
            )
            gate(
                "premium_band",
                float(settings.min_option_price)
                <= candidate.ltp
                <= float(settings.max_option_price),
                f"premium {candidate.ltp:.2f}, band "
                f"{settings.min_option_price:.2f}-{settings.max_option_price:.2f}",
            )
            strike_ok = self._strike_is_allowed(candidate.strike, focus, market)
            gate(
                "strike_rule",
                strike_ok,
                f"strike {candidate.strike:g} is ATM or 1-ITM"
                if strike_ok
                else f"strike {candidate.strike:g} is no longer ATM or 1-ITM",
            )
            inside = candidate.bid <= candidate.ltp <= candidate.ask
            gate(
                "option_bad_tick",
                inside,
                f"option LTP {candidate.ltp:.2f} inside bid-ask"
                if inside
                else f"option LTP {candidate.ltp:.2f} outside bid-ask "
                f"{candidate.bid:.2f}-{candidate.ask:.2f}",
            )
            move = candidate.ltp_move_10s_pct
            gate(
                "option_move_bad_tick",
                move is not None and abs(float(move)) <= 20.0,
                f"option 10-second move {move:.2f}% (limit 20%)"
                if move is not None
                else "option 10-second move unavailable",
            )

            iv_count, iv_average = self._iv_stats_for(candidate, market, now)
            current_iv_ok = _positive(candidate.iv)
            average_iv_ok = _positive(iv_average)
            gate(
                "iv_available",
                current_iv_ok and average_iv_ok,
                f"current IV {candidate.iv:.4f}, 15-minute average {iv_average:.4f}"
                if current_iv_ok and average_iv_ok
                else "IV unavailable or invalid",
            )
            gate(
                "iv_warmup",
                iv_count >= WARMUP_IV_SAMPLES,
                f"{iv_count}/{WARMUP_IV_SAMPLES} IV samples",
            )
            crush_ok = bool(
                current_iv_ok
                and average_iv_ok
                and candidate.iv >= float(settings.iv_crush_reject_ratio) * float(iv_average)
            )
            gate(
                "iv_crush",
                crush_ok,
                "IV is not below the hard-crush ratio"
                if crush_ok
                else "IV crush: current IV is below "
                f"{float(settings.iv_crush_reject_ratio):.2f} x 15-minute average",
            )

            budget = float(settings.total_capital) * float(settings.trade_capital_pct)
            outlay_per_lot = candidate.ask * candidate.lot_size
            lots = 0
            if outlay_per_lot > 0:
                lots = int(math.floor(budget / outlay_per_lot))
                if require_funds:
                    if market.available_funds is None:
                        gate("funds", False, "available funds are unavailable")
                        lots = 0
                    else:
                        funds_lots = int(
                            math.floor(max(0.0, float(market.available_funds)) / outlay_per_lot)
                        )
                        lots = min(lots, funds_lots)
                        gate(
                            "funds",
                            funds_lots >= 1,
                            f"{market.available_funds:.2f} available, "
                            f"{funds_lots} lots affordable",
                        )
                else:
                    gate("funds", True, "dry-run does not require funds")
                gate(
                    "sizing",
                    lots >= 1,
                    f"{lots} lot(s), quantity {lots * candidate.lot_size}"
                    if lots >= 1
                    else "capital budget cannot buy one lot",
                )
            else:
                gate("funds", False, "selected option has no valid ask or lot size")
                gate("sizing", False, "selected option has no valid ask or lot size")
            quantity = lots * candidate.lot_size if lots >= 1 else 0

        budget = float(settings.total_capital) * float(settings.trade_capital_pct)

        # ---------------------------------------------------------- layer 2
        core: dict[str, str] = {}
        core_failures: list[str] = []

        def core_check(name: str, ok: bool, detail: str) -> bool:
            core[name] = ("PASS: " if ok else "FAIL: ") + detail
            if not ok:
                core_failures.append(f"{name}: {detail}")
            return ok

        if last is None:
            core_check("last_closed_5m", False, "no closed 5-minute FUT candle")
        elif not _positive(market.vwap):
            core_check("last_closed_5m", False, "session FUT VWAP is unavailable")
        elif focus == "CE":
            core_check(
                "last_closed_5m",
                last.close > market.vwap,
                f"last closed 5-minute close {last.close:.2f} above VWAP {market.vwap:.2f}"
                if last.close > market.vwap
                else f"last closed 5-minute close {last.close:.2f} is not above "
                f"VWAP {market.vwap:.2f}",
            )
        elif focus == "PE":
            core_check(
                "last_closed_5m",
                last.close < market.vwap,
                f"last closed 5-minute close {last.close:.2f} below VWAP {market.vwap:.2f}"
                if last.close < market.vwap
                else f"last closed 5-minute close {last.close:.2f} is not below "
                f"VWAP {market.vwap:.2f}",
            )
        else:
            core_check("last_closed_5m", False, "no directional FUT/VWAP setup")

        history = tuple(market.vwap_5m_history[-(int(settings.vwap_slope_observations)):])
        observations = int(settings.vwap_slope_observations)
        if len(history) < observations:
            core_check(
                "vwap_slope",
                False,
                f"{len(history)}/{observations} completed 5-minute VWAP observations",
            )
        elif focus == "CE":
            rising = all(
                history[index] < history[index + 1]
                for index in range(len(history) - 1)
            )
            core_check(
                "vwap_slope",
                rising,
                f"FUT VWAP slope rising across the last {observations} observations"
                if rising
                else f"FUT VWAP slope is not rising across the last {observations} observations",
            )
        elif focus == "PE":
            falling = all(
                history[index] > history[index + 1]
                for index in range(len(history) - 1)
            )
            core_check(
                "vwap_slope",
                falling,
                f"FUT VWAP slope falling across the last {observations} observations"
                if falling
                else f"FUT VWAP slope is not falling across the last {observations} observations",
            )
        else:
            core_check("vwap_slope", False, "no directional FUT/VWAP setup")

        if candidate is None:
            core_check("option_vs_vwap", False, "candidate option is unavailable")
        elif not _positive(candidate.option_vwap):
            core_check("option_vs_vwap", False, "option session VWAP is unavailable")
        elif focus == "CE":
            core_check(
                "option_vs_vwap",
                candidate.ltp > float(candidate.option_vwap),
                f"CE LTP {candidate.ltp:.2f} above option VWAP "
                f"{float(candidate.option_vwap):.2f}"
                if candidate.ltp > float(candidate.option_vwap)
                else f"CE LTP {candidate.ltp:.2f} is not above option VWAP "
                f"{float(candidate.option_vwap):.2f}",
            )
        elif focus == "PE":
            core_check(
                "option_vs_vwap",
                candidate.ltp > float(candidate.option_vwap),
                f"PE LTP {candidate.ltp:.2f} above option VWAP "
                f"{float(candidate.option_vwap):.2f}"
                if candidate.ltp > float(candidate.option_vwap)
                else f"PE LTP {candidate.ltp:.2f} is not above option VWAP "
                f"{float(candidate.option_vwap):.2f}",
            )
        else:
            core_check("option_vs_vwap", False, "no directional setup")

        core_ok = all(
            core.get(name, "").startswith("PASS")
            for name in ("last_closed_5m", "vwap_slope", "option_vs_vwap")
        )

        just_armed = False
        if armed is not None:
            core["armed_setup"] = (
                f"PASS: {armed.direction} setup armed until {armed.expires_at.isoformat()}"
            )
        elif core_ok and candidate is not None and not hard_failures and last is not None:
            already_expired = self._expired_signal_timestamp == last.timestamp
            if already_expired:
                core["armed_setup"] = (
                    "FAIL: this signal candle already expired; wait for a new "
                    "5-minute candle"
                )
            else:
                # SPEC 6.3: lifetime is the earliest of the configured
                # validity window and 15 minutes after the signal candle start.
                expiry_cap = last.timestamp + timedelta(minutes=15)
                expires_at = now + timedelta(
                    minutes=int(settings.setup_validity_minutes)
                )
                if expiry_cap < expires_at:
                    expires_at = expiry_cap
                if expires_at <= now:
                    core["armed_setup"] = (
                        "FAIL: the signal candle is already too old to arm"
                    )
                else:
                    armed = ArmedSetup(
                        direction=focus,
                        signal_candle_timestamp=last.timestamp,
                        signal_candle_high=float(last.high),
                        signal_candle_low=float(last.low),
                        candidate_symbol=candidate.symbol,
                        strike=float(candidate.strike),
                        expiry=(
                            market.option_expiry
                            if market.option_expiry is not None
                            else ""
                        ),
                        created_at=now,
                        expires_at=expires_at,
                        used=False,
                    )
                    self._armed = armed
                    just_armed = True
                    self._counters["setups_armed_today"] += 1
                    current_price = float(market.futures_ltp)
                    beyond_level = (
                        armed.direction == "CE" and current_price > armed.signal_candle_high
                    ) or (
                        armed.direction == "PE" and current_price < armed.signal_candle_low
                    )
                    if beyond_level:
                        self._counters["setups_blocked_by_anti_chase_today"] += 1
                    core["armed_setup"] = (
                        f"PASS: {armed.direction} setup armed at {now.isoformat()} "
                        f"until {armed.expires_at.isoformat()}"
                    )
        else:
            if hard_failures:
                core["armed_setup"] = "FAIL: hard gates blocked arming"
            elif not core_ok:
                core["armed_setup"] = "FAIL: core setup is not formed"
            else:
                core["armed_setup"] = "FAIL: no eligible candidate to arm"

        # ---------------------------------------------------------- layer 3
        breakout_ok, breakout_status = self._breakout_status(
            armed,
            market,
            candidate,
            now,
            just_armed=just_armed,
            expired_note=expired_note,
        )
        if breakout_ok:
            self._counters["breakouts_triggered_today"] += 1

        confirmation_details: dict[str, bool] = {
            "pcr": False,
            "writer_trap": False,
            "iv": False,
            "vix": False,
        }
        score = 0
        if focus in {"CE", "PE"}:
            confirmation_details = self._confirmation_details(
                focus, market, candidate, iv_average
            )
            score = sum(1 for value in confirmation_details.values() if value)

        if vix is not None and vix.mode is VixMode.CAUTION:
            required_score = int(settings.caution_required_confirmation_score)
        else:
            # NORMAL, HARD_NO_TRADE and UNAVAILABLE all report 2/4. In the
            # last two regimes the value is diagnostic only: the hard VIX
            # gate (or the missing VIX data) blocks entry regardless of score.
            required_score = int(settings.normal_required_confirmation_score)

        score_ok = (
            vix is not None
            and vix.mode in {VixMode.NORMAL, VixMode.CAUTION}
            and score >= required_score
        )
        allowed = bool(
            not hard_failures
            and armed is not None
            and not armed.used
            and breakout_ok
            and score_ok
            and candidate is not None
            and lots >= 1
            and quantity >= 1
        )

        reasons: list[str] = []
        if allowed:
            if armed is not None:
                armed.used = True
            self._counters["entries_taken_today"] += 1
            last_text = (
                f"last closed 5-minute close {last.close:.2f} vs FUT VWAP {market.vwap:.2f}"
                if last is not None
                else "last closed 5-minute candle"
            )
            option_text = (
                f"option LTP {candidate.ltp:.2f} vs option VWAP "
                f"{float(candidate.option_vwap):.2f}"
                if candidate is not None and candidate.option_vwap is not None
                else "option VWAP confirmed"
            )
            passed_gates = [name for name, value in hard.items() if value.startswith("PASS")]
            passed_core = [name for name, value in core.items() if value.startswith("PASS")]
            slope_text = (
                "FUT VWAP "
                + ("rising" if focus == "CE" else "falling")
                + f" across the last {int(self.settings.vwap_slope_observations)} completed 5-minute observations"
            )
            reasons.extend(
                [
                    "Hard gates passed: " + ", ".join(passed_gates),
                    f"{focus} core setup: {last_text}; {slope_text}; {option_text}",
                    "Core checks passed: " + ", ".join(passed_core),
                    breakout_status,
                    f"Confirmation score {score}/4 meets required {required_score} "
                    f"({vix_regime})",
                    f"Selected {offset or 'SETUP'} {candidate.symbol if candidate else ''}; "
                    f"{lots} lot(s), quantity {quantity}, budget {budget:.2f}",
                ]
            )
            passed_points = [
                name for name, value in confirmation_details.items() if value
            ]
            if passed_points:
                reasons.append("Confirmation points passed: " + ", ".join(passed_points))
        else:
            for item in hard_failures:
                reasons.append(f"Hard gate failed: {item}")
            if expired_note:
                reasons.append(expired_note)
            for item in core_failures:
                reasons.append(f"Core setup failed: {item}")
            armed_note = core.get("armed_setup", "")
            if armed_note.startswith("FAIL:"):
                reasons.append(armed_note)
            if breakout_status:
                reasons.append(breakout_status)
            if (
                focus in {"CE", "PE"}
                and vix is not None
                and vix.mode in {VixMode.NORMAL, VixMode.CAUTION}
                and not score_ok
            ):
                reasons.append(
                    f"Confirmation score {score}/4 is below required "
                    f"{required_score} ({vix_regime})"
                )
            if not reasons:
                reasons.append("Entry conditions are not satisfied")

        if _positive(market.futures_ltp):
            self._last_futures_ltp = float(market.futures_ltp)

        return EntryDecision(
            allowed=allowed,
            direction=focus,
            symbol=candidate.symbol if candidate is not None else "",
            strike=float(candidate.strike) if candidate is not None else None,
            offset=offset,
            candidate=candidate,
            lots=lots,
            quantity=quantity,
            risk_budget=budget,
            vix_regime=vix_regime,
            confirmation_score=score,
            required_score=required_score,
            hard_gate_results=dict(hard),
            core_setup_results=dict(core),
            breakout_status=breakout_status,
            confirmation_details=dict(confirmation_details),
            reasons=tuple(reasons),
            armed_setup=self._armed,
            is_expiry_day=is_expiry_day,
            trades_today=int(account.trades_today),
            effective_max_trades=effective_limit,
            expiry_day_trade_used=bool(
                is_expiry_day and account.trades_today >= effective_limit
            ),
        )

    # --------------------------------------------------------------- selectors
    def _select_candidate(
        self,
        direction: str,
        market: EntryMarket,
        armed: ArmedSetup | None,
    ) -> tuple[OptionCandidate | None, str, list[str]]:
        direction = str(direction).upper()
        if direction not in {"CE", "PE"}:
            return None, "", ["direction is not CE or PE"]
        if not _positive(market.spot_ltp) or not _positive(market.strike_step):
            return None, "", ["spot or strike interval is unavailable"]
        atm = calculate_atm_strike(market.spot_ltp, market.strike_step)
        itm = atm - market.strike_step if direction == "CE" else atm + market.strike_step
        labels = ((f"{atm:.2f}", "ATM"), (f"{itm:.2f}", "ITM1"))

        if armed is not None and armed.direction == direction:
            candidate = market.candidates.get((round(armed.strike, 6), direction))
            if candidate is None:
                return None, "", [f"armed strike {armed.strike:g} quote is missing"]
            offset = "SETUP"
            if abs(armed.strike - atm) < 1e-6:
                offset = "ATM"
            elif abs(armed.strike - itm) < 1e-6:
                offset = "ITM1"
            return candidate, offset, [f"armed strike {armed.strike:g}"]

        notes: list[str] = []
        for text, label in labels:
            strike = float(text)
            candidate = market.candidates.get((round(strike, 6), direction))
            if candidate is None:
                notes.append(f"{label} {strike:g} missing")
                continue
            ok, note = _quote_eligible(candidate, self.settings)
            notes.append(f"{label} {strike:g}: {note}")
            if ok:
                return candidate, label, notes
        return None, "", notes

    def _strike_is_allowed(
        self,
        strike: float,
        direction: str,
        market: EntryMarket,
    ) -> bool:
        if direction not in {"CE", "PE"}:
            return False
        if not _positive(market.spot_ltp) or not _positive(market.strike_step):
            return False
        atm = calculate_atm_strike(market.spot_ltp, market.strike_step)
        itm = atm - market.strike_step if direction == "CE" else atm + market.strike_step
        return any(abs(float(strike) - value) < 1e-6 for value in (atm, itm))

    # ---------------------------------------------------------------- triggers
    def _breakout_status(
        self,
        armed: ArmedSetup | None,
        market: EntryMarket,
        candidate: OptionCandidate | None,
        now: datetime,
        *,
        just_armed: bool,
        expired_note: str = "",
    ) -> tuple[bool, str]:
        if armed is None:
            if expired_note:
                return False, "EXPIRED: " + expired_note
            return False, "NOT_ARMED: no core price setup is armed"
        if armed.used:
            return False, "USED: this setup already produced an entry"
        if now >= armed.expires_at:
            return False, f"EXPIRED: setup expired at {armed.expires_at.isoformat()}"
        if just_armed:
            return (
                False,
                "ARMED: waiting for the next evaluation to confirm a breakout",
            )

        current = float(market.futures_ltp)
        previous = self._last_futures_ltp
        if armed.direction == "CE":
            crossed = (
                _positive(current)
                and current > armed.signal_candle_high
                and (previous is None or previous <= armed.signal_candle_high)
            )
            if not crossed:
                return (
                    False,
                    f"WAITING: FUT {current:.2f} has not crossed above "
                    f"{armed.signal_candle_high:.2f}",
                )
            if not (_positive(market.vwap) and current > market.vwap):
                return (
                    False,
                    f"REJECTED: FUT {current:.2f} is not above VWAP {market.vwap:.2f}",
                )
            if (
                candidate is None
                or candidate.symbol != armed.candidate_symbol
                or abs(candidate.strike - armed.strike) >= 1e-6
            ):
                return False, "REJECTED: the armed contract quote is unavailable"
            if not (
                _positive(candidate.option_vwap)
                and candidate.ltp > float(candidate.option_vwap)
            ):
                return (
                    False,
                    f"REJECTED: CE LTP {candidate.ltp:.2f} is not above option VWAP "
                    f"{float(candidate.option_vwap or 0.0):.2f}",
                )
            return (
                True,
                f"TRIGGERED: FUT {current:.2f} crossed above "
                f"{armed.signal_candle_high:.2f}",
            )

        if armed.direction == "PE":
            crossed = (
                _positive(current)
                and current < armed.signal_candle_low
                and (previous is None or previous >= armed.signal_candle_low)
            )
            if not crossed:
                return (
                    False,
                    f"WAITING: FUT {current:.2f} has not crossed below "
                    f"{armed.signal_candle_low:.2f}",
                )
            if not (_positive(market.vwap) and current < market.vwap):
                return (
                    False,
                    f"REJECTED: FUT {current:.2f} is not below VWAP {market.vwap:.2f}",
                )
            if (
                candidate is None
                or candidate.symbol != armed.candidate_symbol
                or abs(candidate.strike - armed.strike) >= 1e-6
            ):
                return False, "REJECTED: the armed contract quote is unavailable"
            if not (
                _positive(candidate.option_vwap)
                and candidate.ltp > float(candidate.option_vwap)
            ):
                return (
                    False,
                    f"REJECTED: PE LTP {candidate.ltp:.2f} is not above option VWAP "
                    f"{float(candidate.option_vwap or 0.0):.2f}",
                )
            return (
                True,
                f"TRIGGERED: FUT {current:.2f} crossed below "
                f"{armed.signal_candle_low:.2f}",
            )

        return False, "NOT_ARMED: invalid setup direction"

    def _confirmation_details(
        self,
        direction: str,
        market: EntryMarket,
        candidate: OptionCandidate | None,
        iv_average: float | None,
    ) -> dict[str, bool]:
        oi = market.oi
        pcr = oi.delta_pcr if oi is not None else None
        if direction == "CE":
            pcr_point = bool(
                oi is not None
                and pcr is not None
                and pcr > float(self.settings.pcr_ce_threshold)
                and oi.pcr_rising(1)
            )
            trap_point = bool(oi is not None and oi.ce_writer_trap())
            vix_point = bool(market.vix is not None and market.vix.ce_confirmation)
        else:
            pcr_point = bool(
                oi is not None
                and pcr is not None
                and pcr < float(self.settings.pcr_pe_threshold)
                and oi.pcr_falling(1)
            )
            trap_point = bool(oi is not None and oi.pe_writer_trap())
            vix_point = bool(market.vix is not None and market.vix.pe_confirmation)

        iv_point = bool(
            candidate is not None
            and _positive(candidate.iv)
            and _positive(iv_average)
            and float(candidate.iv)
            >= float(self.settings.iv_confirm_ratio) * float(iv_average)
        )
        return {
            "pcr": pcr_point,
            "writer_trap": trap_point,
            "iv": iv_point,
            "vix": vix_point,
        }

    def _iv_stats_for(
        self,
        candidate: OptionCandidate,
        market: EntryMarket,
        now: datetime,
    ) -> tuple[int, float | None]:
        if market.iv_sample_count is not None or market.iv_average is not None:
            count = int(market.iv_sample_count) if market.iv_sample_count is not None else 0
            average = market.iv_average
            try:
                average_value = float(average) if average is not None else None
            except (TypeError, ValueError):
                average_value = None
            if average_value is not None and (
                not math.isfinite(average_value) or average_value <= 0
            ):
                average_value = None
            return max(0, count), average_value
        return self.iv_stats(candidate.symbol, now)


def evaluate_entry(
    *,
    now_ist: datetime,
    settings: EntrySettings,
    market: EntryMarket,
    account: EntryAccount,
    expiry_skipped: bool = False,
    require_funds: bool = True,
) -> EntryDecision:
    """One-shot compatibility wrapper.

    Callers that need setup arming across ticks must keep an
    :class:`EntryEngine` instance instead.
    """

    return EntryEngine(settings).evaluate(
        now_ist=now_ist,
        market=market,
        account=account,
        expiry_skipped=expiry_skipped,
        require_funds=require_funds,
    )


def _quote_eligible(candidate: OptionCandidate, settings: EntrySettings) -> tuple[bool, str]:
    if candidate.ltp <= 0:
        return False, "LTP is not positive"
    if candidate.lot_size <= 0:
        return False, "lot size is missing"
    if candidate.tick_size <= 0:
        return False, "tick size is missing"
    if candidate.bid <= 0 or candidate.ask <= 0:
        return False, "bid/ask unavailable"
    if candidate.ask < candidate.bid:
        return False, "ask is below bid"
    if not (
        float(settings.min_option_price)
        <= candidate.ltp
        <= float(settings.max_option_price)
    ):
        return False, (
            f"premium {candidate.ltp:.2f} outside "
            f"{settings.min_option_price:.2f}-{settings.max_option_price:.2f}"
        )
    spread = candidate.ask - candidate.bid
    max_spread = max(
        float(settings.spread_min_rs),
        float(settings.spread_pct) * candidate.ltp,
    )
    if spread > max_spread + 1e-9:
        return False, f"spread {spread:.2f} above limit {max_spread:.2f}"
    return True, (
        f"premium {candidate.ltp:.2f}, spread {spread:.2f}, "
        f"bid {candidate.bid:.2f}/ask {candidate.ask:.2f}"
    )


def _positive(value: float | None) -> bool:
    if value is None or isinstance(value, bool):
        return False
    try:
        number = float(value)
    except (TypeError, ValueError):
        return False
    return math.isfinite(number) and number > 0


__all__ = [
    "ArmedSetup",
    "EntryAccount",
    "EntryDecision",
    "EntryEngine",
    "EntryMarket",
    "EntrySettings",
    "FutCandle",
    "OptionCandidate",
    "evaluate_entry",
]
