"""Configuration loading and validation.

Environment values come from the process environment, with a local ``.env``
file read through ``python-dotenv`` when present.  The API key is deliberately
excluded from ``repr`` output and is never logged by this module.
"""

from __future__ import annotations

import math
import os
import re
from dataclasses import dataclass, field, fields
from datetime import datetime, time, timedelta, timezone
from enum import Enum
from pathlib import Path
from typing import Any, Mapping

try:  # Asia/Kolkata is available from the stdlib on 3.9+.
    from zoneinfo import ZoneInfo

    IST = ZoneInfo("Asia/Kolkata")
except Exception:  # pragma: no cover - only reached on systems without tzdata.
    IST = timezone(timedelta(hours=5, minutes=30), name="Asia/Kolkata")


PROJECT_ROOT = Path(__file__).resolve().parent.parent
_PLACEHOLDER_KEYS = {
    "",
    "your_openalgo_api_key_here",
    "replace_me",
    "changeme",
}


class RunMode(str, Enum):
    """The three run modes.  DRY_RUN is always the default."""

    DRY_RUN = "DRY_RUN"
    ANALYZER = "ANALYZER"
    LIVE = "LIVE"

    @property
    def allows_orders(self) -> bool:
        return self in (RunMode.ANALYZER, RunMode.LIVE)


@dataclass(frozen=True)
class EnvConfig:
    """Connection and file-system settings."""

    api_key: str = field(repr=False)
    host: str
    ws_url: str
    strategy_name: str
    project_root: Path
    db_path: Path
    journal_path: Path
    log_path: Path
    live_ack_path: Path

    def __repr__(self) -> str:  # never show the key
        return (
            "EnvConfig("
            f"api_key='***', host={self.host!r}, ws_url={self.ws_url!r}, "
            f"strategy_name={self.strategy_name!r}, project_root={str(self.project_root)!r})"
        )


@dataclass(frozen=True)
class StrategyConfig:
    """Strategy defaults copied from ``.env.example``."""

    total_capital: float = 300_000.0
    trade_capital_pct: float = 0.30
    enable_vix_half_size: bool = False
    high_vix_trade_capital_pct: float = 0.15
    min_option_price: float = 50.0
    max_option_price: float = 190.0
    min_entry_iv: float = 0.05
    max_entry_iv: float = 0.50
    initial_sl_pct: float = 0.20
    t1_sl_buffer_pct: float = 0.00
    data_start: time = time(9, 15, tzinfo=IST)
    entry_start: time = time(10, 15, tzinfo=IST)
    entry_end: time = time(14, 0, tzinfo=IST)
    expiry_day_entry_end: time = time(14, 0, tzinfo=IST)
    squareoff: time = time(14, 52, tzinfo=IST)
    max_loss_trades: int = 1
    max_trades_per_day: int = 2
    max_trades_on_expiry_day: int = 1
    daily_max_loss_rs: float = 18_000.0
    spread_min_rs: float = 1.0
    spread_pct: float = 0.006
    stale_tick_seconds: float = 5.0
    limit_buffer_pct: float = 0.015
    max_modify_attempts: int = 3
    oi_poll_seconds: int = 180
    greeks_poll_seconds: int = 20
    entry_retry_cooldown_seconds: int = 180
    skip_expiry_day: bool = False
    allow_expiry_day_roll: bool = False
    interest_rate: float = 0.0
    rest_quote_max_latency_seconds: float = 3.0
    record_market_data: bool = True
    backtest_cost_per_order_rs: float = 25.0
    backtest_charges_pct: float = 0.001
    backtest_lot_size: int = 65
    # 3-layer entry engine settings (PCR gate -> confirmation score -> IV/VIX filter).
    pcr_ce_threshold: float = 1.10
    pcr_pe_threshold: float = 0.90
    normal_required_confirmation_score: int = 2
    caution_required_confirmation_score: int = 3
    iv_confirm_ratio: float = 0.95
    iv_crush_reject_ratio: float = 0.85
    vix_hard_crush_change_pct: float = -7.0
    vix_caution_change_pct: float = -3.0
    setup_validity_minutes: int = 10
    vwap_slope_observations: int = 2
    fallback_freeze_qty_nifty: int = 1800

    def validate(self) -> None:
        """Raise ``ValueError`` when a value is unsafe or nonsensical."""

        def require(condition: bool, message: str) -> None:
            if not condition:
                raise ValueError(message)

        require(_is_finite(self.total_capital) and self.total_capital > 0,
                "TOTAL_CAPITAL must be a positive number")
        require(0 < self.trade_capital_pct <= 1,
                "TRADE_CAPITAL_PCT must be greater than 0 and at most 1")
        require(0 < self.high_vix_trade_capital_pct <= 1,
                "HIGH_VIX_TRADE_CAPITAL_PCT must be greater than 0 and at most 1")
        require(self.min_option_price > 0,
                "MIN_OPTION_PRICE must be positive")
        require(self.max_option_price > self.min_option_price,
                "MAX_OPTION_PRICE must be greater than MIN_OPTION_PRICE")
        require(0 < self.min_entry_iv < self.max_entry_iv,
                "MIN_ENTRY_IV must be greater than 0 and below MAX_ENTRY_IV")
        require(0 < self.initial_sl_pct < 1,
                "INITIAL_SL_PCT must be between 0 and 1")
        require(0 <= self.t1_sl_buffer_pct < 1,
                "T1_SL_BUFFER_PCT must be between 0 and 1")
        require(isinstance(self.max_loss_trades, int) and self.max_loss_trades >= 1,
                "MAX_LOSS_TRADES must be an integer of at least 1")
        require(isinstance(self.max_trades_per_day, int) and self.max_trades_per_day >= 1,
                "MAX_TRADES_PER_DAY must be an integer of at least 1")
        require(isinstance(self.max_trades_on_expiry_day, int)
                and not isinstance(self.max_trades_on_expiry_day, bool)
                and self.max_trades_on_expiry_day >= 1,
                "MAX_TRADES_ON_EXPIRY_DAY must be an integer of at least 1")
        require(_is_finite(self.daily_max_loss_rs) and self.daily_max_loss_rs > 0,
                "DAILY_MAX_LOSS_RS must be a positive number")
        require(self.spread_min_rs >= 0, "SPREAD_MIN_RS cannot be negative")
        require(self.spread_pct >= 0, "SPREAD_PCT cannot be negative")
        require(self.stale_tick_seconds > 0, "STALE_TICK_SECONDS must be positive")
        require(0 < self.limit_buffer_pct <= 0.25,
                "LIMIT_BUFFER_PCT must be greater than 0 and at most 0.25")
        require(isinstance(self.max_modify_attempts, int) and self.max_modify_attempts >= 1,
                "MAX_MODIFY_ATTEMPTS must be an integer of at least 1")
        require(isinstance(self.oi_poll_seconds, int) and self.oi_poll_seconds >= 5,
                "OI_POLL_SECONDS must be an integer of at least 5")
        require(isinstance(self.greeks_poll_seconds, int) and self.greeks_poll_seconds >= 10,
                "GREEKS_POLL_SECONDS below 10 risks exceeding the option greeks rate limit")
        require(isinstance(self.entry_retry_cooldown_seconds, int)
                and self.entry_retry_cooldown_seconds >= 0,
                "ENTRY_RETRY_COOLDOWN_SECONDS must be a non-negative integer")
        for name in ("data_start", "entry_start", "entry_end", "expiry_day_entry_end", "squareoff"):
            value = getattr(self, name)
            require(isinstance(value, time), f"{name.upper()} must be a time")
            require(value.tzinfo is not None,
                    f"{name.upper()} must be timezone-aware (Asia/Kolkata)")
            require(_same_ist_offset(value), f"{name.upper()} must use Asia/Kolkata time")
        require(self.data_start <= self.entry_start,
                "DATA_START must be at or before ENTRY_START")
        require(self.entry_start < self.entry_end,
                "ENTRY_START must be before ENTRY_END")
        require(self.entry_end < self.squareoff,
                "ENTRY_END must be before SQUAREOFF")
        require(self.entry_start < self.expiry_day_entry_end,
                "EXPIRY_DAY_ENTRY_END must be after ENTRY_START")
        require(self.squareoff <= time(15, 30, tzinfo=IST),
                "SQUAREOFF must not be after the NSE close (15:30 IST)")
        require(self.interest_rate >= 0, "Interest rate cannot be negative")
        require(_is_finite(self.rest_quote_max_latency_seconds)
                and 0 < self.rest_quote_max_latency_seconds <= 10,
                "REST_QUOTE_MAX_LATENCY_SECONDS must be finite, positive and at most 10")
        require(_is_finite(self.backtest_cost_per_order_rs)
                and self.backtest_cost_per_order_rs >= 0,
                "BACKTEST_COST_PER_ORDER_RS must be a non-negative number")
        require(_is_finite(self.backtest_charges_pct)
                and 0 <= self.backtest_charges_pct < 1,
                "BACKTEST_CHARGES_PCT must be between 0 and 1")
        require(isinstance(self.backtest_lot_size, int)
                and not isinstance(self.backtest_lot_size, bool)
                and self.backtest_lot_size >= 1,
                "BACKTEST_LOT_SIZE must be a positive integer")
        require(_is_finite(self.pcr_ce_threshold) and _is_finite(self.pcr_pe_threshold)
                and 0 < self.pcr_pe_threshold < self.pcr_ce_threshold,
                "PCR_PE_THRESHOLD must be greater than 0 and below PCR_CE_THRESHOLD")
        require(isinstance(self.normal_required_confirmation_score, int)
                and 1 <= self.normal_required_confirmation_score <= 4,
                "NORMAL_REQUIRED_CONFIRMATION_SCORE must be an integer between 1 and 4")
        require(isinstance(self.caution_required_confirmation_score, int)
                and 1 <= self.caution_required_confirmation_score <= 4,
                "CAUTION_REQUIRED_CONFIRMATION_SCORE must be an integer between 1 and 4")
        require(self.caution_required_confirmation_score
                >= self.normal_required_confirmation_score,
                "CAUTION_REQUIRED_CONFIRMATION_SCORE must be at least "
                "NORMAL_REQUIRED_CONFIRMATION_SCORE")
        require(_is_finite(self.iv_confirm_ratio)
                and 0 < self.iv_confirm_ratio <= 1.0,
                "IV_CONFIRM_RATIO must be greater than 0 and at most 1")
        require(_is_finite(self.iv_crush_reject_ratio)
                and 0 < self.iv_crush_reject_ratio < self.iv_confirm_ratio,
                "IV_CRUSH_REJECT_RATIO must be greater than 0 and below IV_CONFIRM_RATIO")
        require(_is_finite(self.vix_hard_crush_change_pct)
                and _is_finite(self.vix_caution_change_pct)
                and self.vix_hard_crush_change_pct < self.vix_caution_change_pct < 0,
                "VIX_HARD_CRUSH_CHANGE_PCT must be below VIX_CAUTION_CHANGE_PCT and "
                "VIX_CAUTION_CHANGE_PCT must be below 0")
        require(isinstance(self.setup_validity_minutes, int)
                and 1 <= self.setup_validity_minutes <= 15,
                "SETUP_VALIDITY_MINUTES must be an integer between 1 and 15")
        require(self.vwap_slope_observations in {2, 3},
                "VWAP_SLOPE_OBSERVATIONS must be 2 or 3")
        require(isinstance(self.fallback_freeze_qty_nifty, int)
                and not isinstance(self.fallback_freeze_qty_nifty, bool)
                and self.fallback_freeze_qty_nifty > 0,
                "FALLBACK_FREEZE_QTY_NIFTY must be a positive integer")

    def entry_window_end(self, is_expiry_day: bool = False) -> time:
        if is_expiry_day:
            return min(self.entry_end, self.expiry_day_entry_end)
        return self.entry_end

    def is_entry_window(self, now_ist: datetime, is_expiry_day: bool = False) -> bool:
        local = ensure_ist(now_ist)
        return self.entry_start <= local.timetz() <= self.entry_window_end(is_expiry_day)

    def effective_max_trades(self, is_expiry_day: bool) -> int:
        """One central daily entry limit.

        Expiry day: ``min(MAX_TRADES_PER_DAY, MAX_TRADES_ON_EXPIRY_DAY)``.
        Any other day: ``MAX_TRADES_PER_DAY``.
        """

        if is_expiry_day:
            return min(int(self.max_trades_per_day), int(self.max_trades_on_expiry_day))
        return int(self.max_trades_per_day)

    def is_after_squareoff(self, now_ist: datetime) -> bool:
        local = ensure_ist(now_ist)
        return local.timetz() >= self.squareoff

    def is_data_window(self, now_ist: datetime) -> bool:
        local = ensure_ist(now_ist)
        return self.data_start <= local.timetz() <= time(15, 30, tzinfo=IST)


def normalize_run_mode(value: RunMode | str) -> RunMode:
    """Return the ``RunMode`` for an enum member or its exact string value.

    Raises ``ValueError`` for an unknown value; callers that read persisted
    rows must decide whether an unknown value is a mismatch or a hard error.
    """

    if isinstance(value, RunMode):
        return value
    text = str(value).strip().upper()
    try:
        return RunMode(text)
    except ValueError as exc:
        raise ValueError(f"Unknown run mode: {value!r}") from exc


@dataclass(frozen=True)
class AppConfig:
    env: EnvConfig
    strategy: StrategyConfig

    def __repr__(self) -> str:  # never show the key
        return f"AppConfig(env={self.env!r}, strategy={self.strategy!r})"


_ENV_NUMBERS = {
    "TOTAL_CAPITAL": ("total_capital", float),
    "TRADE_CAPITAL_PCT": ("trade_capital_pct", float),
    "HIGH_VIX_TRADE_CAPITAL_PCT": ("high_vix_trade_capital_pct", float),
    "MIN_OPTION_PRICE": ("min_option_price", float),
    "MAX_OPTION_PRICE": ("max_option_price", float),
    "MIN_ENTRY_IV": ("min_entry_iv", float),
    "MAX_ENTRY_IV": ("max_entry_iv", float),
    "INITIAL_SL_PCT": ("initial_sl_pct", float),
    "T1_SL_BUFFER_PCT": ("t1_sl_buffer_pct", float),
    "MAX_LOSS_TRADES": ("max_loss_trades", int),
    "MAX_TRADES_PER_DAY": ("max_trades_per_day", int),
    "MAX_TRADES_ON_EXPIRY_DAY": ("max_trades_on_expiry_day", int),
    "DAILY_MAX_LOSS_RS": ("daily_max_loss_rs", float),
    "SPREAD_MIN_RS": ("spread_min_rs", float),
    "SPREAD_PCT": ("spread_pct", float),
    "STALE_TICK_SECONDS": ("stale_tick_seconds", float),
    "LIMIT_BUFFER_PCT": ("limit_buffer_pct", float),
    "MAX_MODIFY_ATTEMPTS": ("max_modify_attempts", int),
    "OI_POLL_SECONDS": ("oi_poll_seconds", int),
    "GREEKS_POLL_SECONDS": ("greeks_poll_seconds", int),    "ENTRY_RETRY_COOLDOWN_SECONDS": ("entry_retry_cooldown_seconds", int),
    "INTEREST_RATE": ("interest_rate", float),
    "REST_QUOTE_MAX_LATENCY_SECONDS": ("rest_quote_max_latency_seconds", float),
    "BACKTEST_COST_PER_ORDER_RS": ("backtest_cost_per_order_rs", float),
    "BACKTEST_CHARGES_PCT": ("backtest_charges_pct", float),
    "BACKTEST_LOT_SIZE": ("backtest_lot_size", int),
    "PCR_CE_THRESHOLD": ("pcr_ce_threshold", float),
    "PCR_PE_THRESHOLD": ("pcr_pe_threshold", float),
    "NORMAL_REQUIRED_CONFIRMATION_SCORE": ("normal_required_confirmation_score", int),
    "CAUTION_REQUIRED_CONFIRMATION_SCORE": ("caution_required_confirmation_score", int),
    "IV_CONFIRM_RATIO": ("iv_confirm_ratio", float),
    "IV_CRUSH_REJECT_RATIO": ("iv_crush_reject_ratio", float),
    "VIX_HARD_CRUSH_CHANGE_PCT": ("vix_hard_crush_change_pct", float),
    "VIX_CAUTION_CHANGE_PCT": ("vix_caution_change_pct", float),
    "SETUP_VALIDITY_MINUTES": ("setup_validity_minutes", int),
    "VWAP_SLOPE_OBSERVATIONS": ("vwap_slope_observations", int),
    "FALLBACK_FREEZE_QTY_NIFTY": ("fallback_freeze_qty_nifty", int),
}
_ENV_BOOLS = {
    "ENABLE_VIX_HALF_SIZE": "enable_vix_half_size",
    "SKIP_EXPIRY_DAY": "skip_expiry_day",
    "ALLOW_EXPIRY_DAY_ROLL": "allow_expiry_day_roll",
    "RECORD_MARKET_DATA": "record_market_data",
}
_ENV_TIMES = {
    "DATA_START": "data_start",
    "ENTRY_START": "entry_start",
    "ENTRY_END": "entry_end",
    "EXPIRY_DAY_ENTRY_END": "expiry_day_entry_end",
    "SQUAREOFF": "squareoff",
}


def load_config(
    env_path: str | Path | None = None,
    *,
    environ: Mapping[str, str] | None = None,
) -> AppConfig:
    """Load and validate configuration.

    ``environ`` is an optional test seam.  Values in the process environment
    override values read from a ``.env`` file.
    """

    root = PROJECT_ROOT
    values: dict[str, str] = {}
    if env_path is None:
        candidate = root / ".env"
    else:
        candidate = Path(env_path).expanduser().resolve()
        if not candidate.exists():
            raise FileNotFoundError(f".env file not found: {candidate}")

    if candidate.exists():
        try:
            from dotenv import dotenv_values
        except ImportError as exc:  # pragma: no cover - dependency guard.
            raise RuntimeError(
                "python-dotenv is not installed. Run: pip install -r requirements.txt"
            ) from exc
        file_values = dotenv_values(candidate)
        values.update({str(k): str(v) for k, v in file_values.items() if v is not None})

    values.update(os.environ)
    if environ is not None:
        values.update({str(k): str(v) for k, v in environ.items()})

    api_key = _required(values, "OPENALGO_API_KEY").strip()
    if api_key.lower() in _PLACEHOLDER_KEYS:
        raise ValueError(
            "OPENALGO_API_KEY is still the example value. Put your real OpenAlgo key in .env"
        )
    host = _normalise_host(_required(values, "OPENALGO_HOST"))
    ws_url = _normalise_ws_url(_required(values, "OPENALGO_WS_URL"))
    strategy_name = _required(values, "STRATEGY_NAME").strip()
    if not strategy_name:
        raise ValueError("STRATEGY_NAME cannot be empty")

    strategy = _build_strategy(values)
    strategy.validate()

    runtime_dir = root / "runtime"
    env = EnvConfig(
        api_key=api_key,
        host=host,
        ws_url=ws_url,
        strategy_name=strategy_name,
        project_root=root,
        db_path=runtime_dir / "state.db",
        journal_path=runtime_dir / "journal.csv",
        log_path=runtime_dir / "logs" / "strategy.jsonl",
        live_ack_path=root / "LIVE_TRADING_ACK.txt",
    )
    return AppConfig(env=env, strategy=strategy)


def _build_strategy(values: Mapping[str, str]) -> StrategyConfig:
    base = StrategyConfig()
    updates: dict[str, Any] = {}
    for env_name, (attr, converter) in _ENV_NUMBERS.items():
        raw = values.get(env_name)
        if raw is None or str(raw).strip() == "":
            continue
        try:
            number = converter(str(raw).strip())
        except (TypeError, ValueError) as exc:
            raise ValueError(f"{env_name} must be a valid {converter.__name__}") from exc
        if converter is float and not math.isfinite(number):
            raise ValueError(f"{env_name} must be finite")
        updates[attr] = number
    for env_name, attr in _ENV_BOOLS.items():
        raw = values.get(env_name)
        if raw is not None and str(raw).strip() != "":
            updates[attr] = _parse_bool(str(raw), env_name)
    for env_name, attr in _ENV_TIMES.items():
        raw = values.get(env_name)
        if raw is not None and str(raw).strip() != "":
            updates[attr] = parse_hhmm(str(raw), env_name)
    return StrategyConfig(**updates)


def parse_hhmm(value: str, name: str = "time") -> time:
    """Parse ``HH:MM`` into an Asia/Kolkata-aware ``time``."""

    text = str(value).strip()
    match = re.fullmatch(r"(\d{1,2}):(\d{2})", text)
    if not match:
        raise ValueError(f"{name} must use HH:MM format, got {value!r}")
    hour, minute = int(match.group(1)), int(match.group(2))
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ValueError(f"{name} has an out-of-range time: {value!r}")
    return time(hour, minute, tzinfo=IST)


def ensure_ist(value: datetime) -> datetime:
    """Return a timezone-aware value converted to IST; reject naive input."""

    if not isinstance(value, datetime):
        raise TypeError("Expected a datetime")
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("Naive datetimes are not allowed; use Asia/Kolkata-aware values")
    return value.astimezone(IST)


def now_ist() -> datetime:
    """Current timezone-aware Asia/Kolkata time."""

    return datetime.now(tz=IST)


def _required(values: Mapping[str, str], name: str) -> str:
    raw = values.get(name)
    if raw is None or str(raw).strip() == "":
        raise ValueError(f"Missing required environment value: {name}")
    return str(raw).strip()


def _normalise_host(value: str) -> str:
    host = value.strip().rstrip("/")
    if not re.match(r"^https?://[^/\s]+$", host):
        raise ValueError("OPENALGO_HOST must look like http://127.0.0.1:5000")
    return host


def _normalise_ws_url(value: str) -> str:
    ws = value.strip()
    if not re.match(r"^wss?://[^/\s]+", ws):
        raise ValueError("OPENALGO_WS_URL must look like ws://127.0.0.1:8765")
    return ws


def _parse_bool(value: str, name: str) -> bool:
    text = value.strip().lower()
    if text in {"true", "1", "yes", "y", "on"}:
        return True
    if text in {"false", "0", "no", "n", "off"}:
        return False
    raise ValueError(f"{name} must be true or false, got {value!r}")


def _is_finite(value: float) -> bool:
    return isinstance(value, (int, float)) and math.isfinite(float(value))


def _same_ist_offset(value: time) -> bool:
    if value.tzinfo is None:
        return False
    probe = datetime(2026, 1, 1, value.hour, value.minute, tzinfo=value.tzinfo)
    return probe.utcoffset() == timedelta(hours=5, minutes=30)


def safe_config_summary(config: AppConfig) -> dict[str, Any]:
    """A loggable summary that never contains the API key."""

    strategy_values = {f.name: getattr(config.strategy, f.name) for f in fields(StrategyConfig)}
    summary = {
        "host": config.env.host,
        "ws_url": config.env.ws_url,
        "strategy_name": config.env.strategy_name,
        "strategy": {
            key: (value.isoformat() if isinstance(value, time) else value)
            for key, value in strategy_values.items()
        },
    }
    return summary
