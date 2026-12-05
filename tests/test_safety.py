from __future__ import annotations

from datetime import date
from pathlib import Path

import pytest

from src.config import RunMode
from src.safety import (
    SafetyError,
    parse_analyzer_status,
    resolve_run_mode,
    validate_live_ack,
    verify_analyzer_for_mode,
)


def _ack(path: Path, *, day: str = "2026-01-05", strategy: str = "nifty-grid-buyer", capital: str = "300000") -> Path:
    path.write_text(
        "\n".join(
            [
                "# Live trading acknowledgement",
                f"Date: {day}",
                f"Strategy: {strategy}",
                "Trader: Test User",
                f"Capital: {capital}",
                "",
            ]
        ),
        encoding="utf-8",
    )
    return path


def test_run_mode_resolution_is_explicit():
    assert resolve_run_mode() is RunMode.DRY_RUN
    assert resolve_run_mode(dry_run=True) is RunMode.DRY_RUN
    assert resolve_run_mode(analyzer_confirmed=True) is RunMode.ANALYZER
    assert resolve_run_mode(live_confirm=True) is RunMode.LIVE
    with pytest.raises(SafetyError):
        resolve_run_mode(analyzer_confirmed=True, live_confirm=True)
    with pytest.raises(SafetyError):
        resolve_run_mode(dry_run=False)


def test_analyzer_status_parsing_accepts_bool_and_mode():
    on = parse_analyzer_status(
        {"status": "success", "data": {"analyze_mode": True, "mode": "analyze"}}
    )
    assert on.is_analyzer is True
    assert on.is_live is False

    off = parse_analyzer_status(
        {"status": "success", "data": {"analyze_mode": False, "mode": "live"}}
    )
    assert off.is_live is True

    from_mode = parse_analyzer_status({"status": "success", "data": {"mode": "analyze"}})
    assert from_mode.is_analyzer is True

    with pytest.raises(SafetyError):
        parse_analyzer_status({"status": "error", "message": "bad key"})
    with pytest.raises(SafetyError):
        parse_analyzer_status({"status": "success", "data": {"mode": "weird"}})


def test_mode_verification_blocks_the_wrong_analyzer_state():
    analyzer_on = parse_analyzer_status({"data": {"analyze_mode": True}})
    analyzer_off = parse_analyzer_status({"data": {"analyze_mode": False}})

    verify_analyzer_for_mode(analyzer_on, RunMode.ANALYZER)
    verify_analyzer_for_mode(analyzer_off, RunMode.LIVE)
    verify_analyzer_for_mode(analyzer_on, RunMode.DRY_RUN)

    with pytest.raises(SafetyError, match="OFF"):
        verify_analyzer_for_mode(analyzer_off, RunMode.ANALYZER)
    with pytest.raises(SafetyError, match="ON"):
        verify_analyzer_for_mode(analyzer_on, RunMode.LIVE)


def test_live_ack_requires_today_and_matching_strategy(tmp_path):
    today = date(2026, 1, 5)
    good = _ack(tmp_path / "good.txt")
    result = validate_live_ack(good, today=today, strategy_name="nifty-grid-buyer")
    assert result.ok is True
    assert result.ack_date == today
    assert result.capital == 300000

    old = _ack(tmp_path / "old.txt", day="2026-01-04")
    assert validate_live_ack(old, today=today, strategy_name="nifty-grid-buyer").ok is False

    wrong = _ack(tmp_path / "wrong.txt", strategy="other-strategy")
    assert validate_live_ack(wrong, today=today, strategy_name="nifty-grid-buyer").ok is False

    missing = validate_live_ack(
        tmp_path / "missing.txt",
        today=today,
        strategy_name="nifty-grid-buyer",
    )
    assert missing.ok is False
    assert "not found" in missing.reason


def test_live_ack_rejects_bad_format_and_capital(tmp_path):
    today = date(2026, 1, 5)
    bad_format = tmp_path / "bad.txt"
    bad_format.write_text("Date 2026-01-05\n", encoding="utf-8")
    assert validate_live_ack(bad_format, today=today, strategy_name="s").ok is False

    bad_date = tmp_path / "baddate.txt"
    bad_date.write_text("Date: 05/01/2026\nStrategy: s\n", encoding="utf-8")
    assert validate_live_ack(bad_date, today=today, strategy_name="s").ok is False

    bad_capital = _ack(tmp_path / "badcap.txt", strategy="s", capital="abc")
    assert validate_live_ack(bad_capital, today=today, strategy_name="s").ok is False

    negative = _ack(tmp_path / "negcap.txt", strategy="s", capital="-5")
    assert validate_live_ack(negative, today=today, strategy_name="s").ok is False
