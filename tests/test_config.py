from __future__ import annotations

from datetime import datetime, time
from pathlib import Path

import pytest

from src.config import (
    IST,
    RunMode,
    StrategyConfig,
    ensure_ist,
    load_config,
    parse_hhmm,
    safe_config_summary,
)


def _values(**overrides: str) -> dict[str, str]:
    values = {
        "OPENALGO_API_KEY": "test-key-never-log",
        "OPENALGO_HOST": "http://127.0.0.1:5000/",
        "OPENALGO_WS_URL": "ws://127.0.0.1:8765",
        "STRATEGY_NAME": "nifty-grid-buyer",
        "TOTAL_CAPITAL": "500000",
        "TRADE_CAPITAL_PCT": "0.25",
        "MAX_TRADES_PER_DAY": "3",
        "ENTRY_START": "10:20",
        "ENTRY_END": "13:30",
        "SQUAREOFF": "15:10",
        "MIN_ENTRY_IV": "0.10",
        "MAX_ENTRY_IV": "0.40",
    }
    values.update(overrides)
    return values


def _env_file(tmp_path: Path) -> Path:
    path = tmp_path / ".env"
    path.write_text(
        "\n".join(f"{key}={value}" for key, value in _values().items()) + "\n",
        encoding="utf-8",
    )
    return path


def test_load_config_builds_safe_defaults(tmp_path):
    env_file = _env_file(tmp_path)
    config = load_config(env_file, environ=_values())

    assert config.env.host == "http://127.0.0.1:5000"
    assert config.env.api_key == "test-key-never-log"
    assert config.strategy.total_capital == 500_000
    assert config.strategy.trade_capital_pct == 0.25
    assert config.strategy.max_trades_per_day == 3
    assert config.strategy.entry_start == time(10, 20, tzinfo=IST)
    assert config.strategy.entry_end == time(13, 30, tzinfo=IST)
    assert config.strategy.squareoff == time(15, 10, tzinfo=IST)
    assert config.strategy.min_entry_iv == 0.10
    assert config.strategy.max_entry_iv == 0.40
    assert config.strategy.validate() is None


def test_repr_and_summary_never_contain_the_api_key(tmp_path):
    config = load_config(_env_file(tmp_path), environ=_values())
    summary = safe_config_summary(config)

    assert "test-key-never-log" not in repr(config)
    assert "test-key-never-log" not in repr(config.env)
    assert "test-key-never-log" not in str(summary)


def test_default_times_and_capital_are_safe(tmp_path):
    config = load_config(_env_file(tmp_path), environ=_values())
    default = StrategyConfig()

    assert default.total_capital == 300_000
    assert default.trade_capital_pct == 0.30
    assert default.initial_sl_pct == 0.20
    assert default.skip_expiry_day is False
    assert default.oi_poll_seconds == 180
    assert default.entry_start == time(10, 15, tzinfo=IST)
    assert default.entry_end == time(14, 0, tzinfo=IST)
    assert default.expiry_day_entry_end == time(14, 0, tzinfo=IST)
    assert default.squareoff == time(14, 52, tzinfo=IST)
    assert default.pcr_ce_threshold == 1.10
    assert default.pcr_pe_threshold == 0.90
    assert default.normal_required_confirmation_score == 2
    assert default.caution_required_confirmation_score == 3
    assert default.iv_confirm_ratio == 0.95
    assert default.iv_crush_reject_ratio == 0.85
    assert default.vix_hard_crush_change_pct == -7.0
    assert default.vix_caution_change_pct == -3.0
    assert default.setup_validity_minutes == 10
    assert default.vwap_slope_observations == 2
    assert default.fallback_freeze_qty_nifty == 1800
    assert default.rest_quote_max_latency_seconds == 3.0
    assert default.record_market_data is True
    assert default.backtest_cost_per_order_rs == 25.0
    assert default.backtest_charges_pct == 0.001
    assert default.backtest_lot_size == 65
    assert config.env.db_path.name == "state.db"


def test_entry_engine_values_load_from_env(tmp_path):
    values = _values(
        PCR_CE_THRESHOLD="1.25",
        PCR_PE_THRESHOLD="0.75",
        NORMAL_REQUIRED_CONFIRMATION_SCORE="1",
        CAUTION_REQUIRED_CONFIRMATION_SCORE="4",
        IV_CONFIRM_RATIO="0.90",
        IV_CRUSH_REJECT_RATIO="0.80",
        VIX_HARD_CRUSH_CHANGE_PCT="-9.5",
        VIX_CAUTION_CHANGE_PCT="-4.5",
        SETUP_VALIDITY_MINUTES="10",
        FALLBACK_FREEZE_QTY_NIFTY="900",
    )
    config = load_config(_env_file(tmp_path), environ=values)
    strategy = config.strategy

    assert strategy.pcr_ce_threshold == 1.25
    assert strategy.pcr_pe_threshold == 0.75
    assert strategy.normal_required_confirmation_score == 1
    assert strategy.caution_required_confirmation_score == 4
    assert strategy.iv_confirm_ratio == 0.90
    assert strategy.iv_crush_reject_ratio == 0.80
    assert strategy.vix_hard_crush_change_pct == -9.5
    assert strategy.vix_caution_change_pct == -4.5
    assert strategy.setup_validity_minutes == 10
    assert strategy.fallback_freeze_qty_nifty == 900
    assert strategy.validate() is None


def test_placeholder_api_key_is_rejected(tmp_path):
    values = _values(OPENALGO_API_KEY="your_openalgo_api_key_here")
    with pytest.raises(ValueError, match="example value"):
        load_config(_env_file(tmp_path), environ=values)


def test_missing_required_values_are_rejected(tmp_path):
    values = _values()
    values.pop("OPENALGO_HOST")
    empty_env = tmp_path / ".env"
    empty_env.write_text("", encoding="utf-8")
    with pytest.raises(ValueError, match="OPENALGO_HOST"):
        load_config(empty_env, environ=values)


@pytest.mark.parametrize(
    ("field", "value", "match"),
    [
        ("TOTAL_CAPITAL", "-1", "TOTAL_CAPITAL"),
        ("TRADE_CAPITAL_PCT", "1.5", "TRADE_CAPITAL_PCT"),
        ("MIN_ENTRY_IV", "0", "MIN_ENTRY_IV"),
        ("MAX_ENTRY_IV", "0.01", "MIN_ENTRY_IV"),
        ("INITIAL_SL_PCT", "1.2", "INITIAL_SL_PCT"),
        ("ENTRY_START", "09:00", "DATA_START"),
        ("ENTRY_END", "16:00", "ENTRY_END"),
        ("SQUAREOFF", "15:45", "SQUAREOFF"),
        ("OI_POLL_SECONDS", "1", "OI_POLL_SECONDS"),
        ("MAX_MODIFY_ATTEMPTS", "0", "MAX_MODIFY_ATTEMPTS"),
        ("LIMIT_BUFFER_PCT", "0", "LIMIT_BUFFER_PCT"),
        ("PCR_CE_THRESHOLD", "0.80", "PCR_PE_THRESHOLD"),
        ("PCR_CE_THRESHOLD", "0.85", "PCR_PE_THRESHOLD"),
        ("NORMAL_REQUIRED_CONFIRMATION_SCORE", "0", "NORMAL_REQUIRED_CONFIRMATION_SCORE"),
        ("NORMAL_REQUIRED_CONFIRMATION_SCORE", "5", "NORMAL_REQUIRED_CONFIRMATION_SCORE"),
        ("CAUTION_REQUIRED_CONFIRMATION_SCORE", "1", "CAUTION_REQUIRED_CONFIRMATION_SCORE"),
        ("IV_CONFIRM_RATIO", "0", "IV_CONFIRM_RATIO"),
        ("IV_CONFIRM_RATIO", "1.2", "IV_CONFIRM_RATIO"),
        ("IV_CONFIRM_RATIO", "0.80", "IV_CRUSH_REJECT_RATIO"),
        ("IV_CRUSH_REJECT_RATIO", "0.95", "IV_CRUSH_REJECT_RATIO"),
        ("VIX_HARD_CRUSH_CHANGE_PCT", "-2.0", "VIX_HARD_CRUSH_CHANGE_PCT"),
        ("SETUP_VALIDITY_MINUTES", "0", "SETUP_VALIDITY_MINUTES"),
        ("SETUP_VALIDITY_MINUTES", "31", "SETUP_VALIDITY_MINUTES"),
        ("GREEKS_POLL_SECONDS", "9", "GREEKS_POLL_SECONDS below 10"),
        ("FALLBACK_FREEZE_QTY_NIFTY", "0", "FALLBACK_FREEZE_QTY_NIFTY"),
        ("REST_QUOTE_MAX_LATENCY_SECONDS", "0", "REST_QUOTE_MAX_LATENCY_SECONDS"),
        ("REST_QUOTE_MAX_LATENCY_SECONDS", "-1", "REST_QUOTE_MAX_LATENCY_SECONDS"),
        ("REST_QUOTE_MAX_LATENCY_SECONDS", "10.5", "REST_QUOTE_MAX_LATENCY_SECONDS"),
    ],
)
def test_invalid_values_are_rejected(tmp_path, field, value, match):
    values = _values(**{field: value})
    with pytest.raises(ValueError, match=match):
        load_config(_env_file(tmp_path), environ=values)


def test_parse_hhmm_and_naive_datetime_guard():
    value = parse_hhmm("09:15", "DATA_START")
    assert value.hour == 9 and value.minute == 15
    assert value.tzinfo is not None

    with pytest.raises(ValueError):
        parse_hhmm("25:00")
    with pytest.raises(ValueError):
        parse_hhmm("9:5")
    with pytest.raises(ValueError):
        ensure_ist(__import__("datetime").datetime(2026, 1, 5, 10, 0))


def test_run_mode_contract():
    assert RunMode.DRY_RUN.allows_orders is False
    assert RunMode.ANALYZER.allows_orders is True
    assert RunMode.LIVE.allows_orders is True

def test_effective_max_trades_one_central_limit():
    default = StrategyConfig()
    assert default.effective_max_trades(True) == 1
    assert default.effective_max_trades(False) == 2

    wider = StrategyConfig(max_trades_per_day=3, max_trades_on_expiry_day=2)
    assert wider.effective_max_trades(True) == 2
    assert wider.effective_max_trades(False) == 3

    tighter = StrategyConfig(max_trades_per_day=2, max_trades_on_expiry_day=5)
    assert tighter.effective_max_trades(True) == 2

def test_setup_validity_upper_bound_is_fifteen(tmp_path):
    with pytest.raises(ValueError, match="SETUP_VALIDITY_MINUTES"):
        load_config(_env_file(tmp_path), environ=_values(SETUP_VALIDITY_MINUTES="20"))


def test_vwap_slope_observations_must_be_two_or_three(tmp_path):
    with pytest.raises(ValueError, match="VWAP_SLOPE_OBSERVATIONS"):
        load_config(_env_file(tmp_path), environ=_values(VWAP_SLOPE_OBSERVATIONS="4"))
    config = load_config(_env_file(tmp_path), environ=_values(VWAP_SLOPE_OBSERVATIONS="3"))
    assert config.strategy.vwap_slope_observations == 3


def test_pcr_pe_threshold_must_be_below_pcr_ce(tmp_path):
    with pytest.raises(ValueError, match="PCR_PE_THRESHOLD"):
        load_config(
            _env_file(tmp_path),
            environ=_values(PCR_CE_THRESHOLD="0.90", PCR_PE_THRESHOLD="0.95"),
        )


def test_entry_window_ends_at_fourteen_hundred_inclusive():
    config = StrategyConfig()
    moment = datetime(2026, 1, 5, tzinfo=IST)
    assert config.is_entry_window(moment.replace(hour=13, minute=55)) is True
    assert config.is_entry_window(moment.replace(hour=14, minute=0)) is True
    assert config.is_entry_window(moment.replace(hour=14, minute=1)) is False


def test_expiry_day_entry_window_uses_the_earlier_end():
    config = StrategyConfig()
    moment = datetime(2026, 1, 5, 13, 55, tzinfo=IST)
    assert config.is_entry_window(moment, is_expiry_day=True) is True

    early = StrategyConfig(expiry_day_entry_end=time(13, 30, tzinfo=IST))
    later = datetime(2026, 1, 5, 13, 40, tzinfo=IST)
    assert early.is_entry_window(later, is_expiry_day=True) is False
    assert early.is_entry_window(later) is True
