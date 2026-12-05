from __future__ import annotations

import json
from datetime import datetime, timedelta

import pytest

from src.config import IST
from src.system_utils import (
    JsonlLogger,
    age_seconds,
    chunk_quantity,
    format_ist,
    is_fresh,
    parse_ist_datetime,
    redact_mapping,
    round_down_to_tick,
    round_to_tick,
    round_up_to_tick,
    safe_float,
    safe_int,
    sanitize_text,
    timestamp_from_millis,
)


def test_tick_rounding_uses_the_fetched_tick_size():
    assert round_to_tick(100.024, 0.05) == 100.0
    assert round_to_tick(100.025, 0.05) == 100.05
    assert round_up_to_tick(100.01, 0.05) == 100.05
    assert round_down_to_tick(100.09, 0.05) == 100.05
    assert round_to_tick(75.0, 0.05) == 75.0
    with pytest.raises(ValueError):
        round_to_tick(100.0, 0)
    with pytest.raises(ValueError):
        round_up_to_tick(0, 0.05)


def test_chunk_quantity_respects_freeze_and_lot_size():
    assert chunk_quantity(150, 1800, 75) == [150]
    assert chunk_quantity(4500, 1800, 75) == [1800, 1800, 900]
    assert chunk_quantity(300, 300, 75) == [300]
    with pytest.raises(ValueError):
        chunk_quantity(300, 50, 75)
    with pytest.raises(ValueError):
        chunk_quantity(301, 300, 75)
    with pytest.raises(ValueError):
        chunk_quantity(0, 300, 75)


def test_slicing_below_and_above_freeze():
    # Below or at freeze: exactly one order.
    assert chunk_quantity(675, 1800, 75) == [675]
    assert chunk_quantity(1800, 1800, 75) == [1800]
    # Above freeze: every slice is a whole-lot multiple and none exceeds freeze.
    slices = chunk_quantity(675 * 5, 1800, 75)
    assert slices == [1800, 1575]
    assert sum(slices) == 675 * 5
    assert all(slice_qty % 75 == 0 for slice_qty in slices)
    assert all(slice_qty <= 1800 for slice_qty in slices)


def test_freshness_is_timezone_aware():
    now = datetime(2026, 1, 5, 10, 0, tzinfo=IST)
    assert is_fresh(now - timedelta(seconds=2), now, 5) is True
    assert is_fresh(now - timedelta(seconds=6), now, 5) is False
    assert is_fresh(now.replace(tzinfo=None), now, 5) is False
    assert age_seconds(now - timedelta(seconds=3), now) == 3
    assert age_seconds(None, now) is None


def test_timestamp_from_millis_accepts_millis_and_seconds():
    from_ms = timestamp_from_millis(1_767_600_000_000)
    from_s = timestamp_from_millis(1_767_600_000)
    assert from_ms is not None and from_ms.tzinfo is not None
    assert from_s == from_ms
    fallback = datetime(2026, 1, 5, 10, 0, tzinfo=IST)
    assert timestamp_from_millis(None, fallback=fallback) == fallback
    assert timestamp_from_millis("bad", fallback=fallback) == fallback


def test_safe_numbers():
    assert safe_float("1.25") == 1.25
    assert safe_float("bad") is None
    assert safe_float(True) is None
    assert safe_int("75") == 75
    assert safe_int("75.9") == 75


def test_text_redaction_and_secret_mapping():
    assert sanitize_text("key=abc123", ("abc123",)) == "key=***REDACTED***"
    redacted = redact_mapping(
        {
            "api_key": "abc123",
            "nested": {"password": "p", "note": "abc123"},
            "items": [{"token": "t"}, "abc123"],
        },
        ("abc123",),
    )
    assert redacted["api_key"] == "***REDACTED***"
    assert redacted["nested"]["password"] == "***REDACTED***"
    assert redacted["nested"]["note"] == "***REDACTED***"
    assert redacted["items"][0]["token"] == "***REDACTED***"
    assert redacted["items"][1] == "***REDACTED***"


def test_jsonl_logger_redacts_secrets(tmp_path):
    path = tmp_path / "logs" / "strategy.jsonl"
    logger = JsonlLogger(path, secrets=("super-secret",), clock=lambda: datetime(2026, 1, 5, 10, 0, tzinfo=IST))
    logger.info("TEST", "hello super-secret", api_key="super-secret", note="fine")
    logger.warning("TEST", "second")

    lines = path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2
    first = json.loads(lines[0])
    assert first["level"] == "INFO"
    assert first["message"] == "hello ***REDACTED***"
    assert first["data"]["api_key"] == "***REDACTED***"
    assert "super-secret" not in lines[0] + lines[1]


def test_datetime_helpers():
    value = datetime(2026, 1, 5, 10, 0, tzinfo=IST)
    assert "2026-01-05T10:00:00" in format_ist(value)
    assert parse_ist_datetime("2026-01-05T10:00:00+05:30") == value
    with pytest.raises(ValueError):
        parse_ist_datetime("2026-01-05T10:00:00")
