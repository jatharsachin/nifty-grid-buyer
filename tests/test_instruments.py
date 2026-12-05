from __future__ import annotations

from datetime import date, datetime

import pytest

from src.config import IST
from src.instruments import (
    InstrumentError,
    InstrumentMaster,
    format_openalgo_expiry,
    parse_expiry,
    resolve_freeze_qty,
)

TODAY = date(2026, 1, 5)
EXPIRY_1 = date(2026, 1, 8)
EXPIRY_2 = date(2026, 1, 15)
STRIKES = (19900.0, 19950.0, 20000.0, 20050.0, 20100.0)


def _rows() -> list[dict]:
    rows = [
        {
            "symbol": "NIFTY29JAN26FUT",
            "name": "NIFTY",
            "exchange": "NFO",
            "instrumenttype": "FUT",
            "lotsize": 75,
            "tick_size": 0.05,
            "expiry": "29-JAN-26",
            "strike": 0,
        },
        {
            "symbol": "NIFTY26FEB26FUT",
            "name": "NIFTY",
            "exchange": "NFO",
            "instrumenttype": "FUT",
            "lotsize": 75,
            "tick_size": 0.05,
            "expiry": "26-FEB-26",
            "strike": 0,
        },
    ]
    for expiry in (EXPIRY_1, EXPIRY_2):
        for strike in STRIKES:
            for option_type in ("CE", "PE"):
                rows.append(
                    {
                        "symbol": f"NIFTY{expiry.strftime('%d%b%y').upper()}{int(strike)}{option_type}",
                        "name": "NIFTY",
                        "exchange": "NFO",
                        "instrumenttype": option_type,
                        "lotsize": 75,
                        "tick_size": 0.05,
                        "expiry": expiry.isoformat(),
                        "strike": strike,
                    }
                )
    return rows


def _master() -> InstrumentMaster:
    return InstrumentMaster.from_dataframe(_rows())


def test_instrument_master_discovers_futures_and_options():
    master = _master()
    assert len(master) == len(_rows())

    future = master.nearest_future(TODAY)
    assert future.symbol == "NIFTY29JAN26FUT"
    assert future.expiry == date(2026, 1, 29)
    assert future.lot_size == 75
    assert future.tick_size == 0.05
    assert future.is_future is True

    assert master.option_expiries(TODAY) == [EXPIRY_1, EXPIRY_2]
    assert master.option_strikes(EXPIRY_1) == list(STRIKES)
    assert master.infer_strike_step(EXPIRY_1, 20000) == 50.0

    option = master.find_option(EXPIRY_1, 20000, "CE")
    assert option.symbol.endswith("20000CE")
    assert option.option_type == "CE"
    assert option.strike == 20000
    assert master.find_by_symbol(option.symbol) == option


def test_expiry_day_rules():
    master = _master()
    skip = master.choose_option_expiry(
        EXPIRY_1,
        skip_expiry_day=True,
        allow_expiry_day_roll=False,
    )
    assert skip.expiry == EXPIRY_1
    assert skip.is_expiry_day is True
    assert skip.skipped is True

    rolled = master.choose_option_expiry(
        EXPIRY_1,
        skip_expiry_day=True,
        allow_expiry_day_roll=True,
    )
    assert rolled.expiry == EXPIRY_2
    assert rolled.rolled is True
    assert rolled.skipped is False

    allowed = master.choose_option_expiry(
        EXPIRY_1,
        skip_expiry_day=False,
        allow_expiry_day_roll=False,
    )
    assert allowed.expiry == EXPIRY_1
    assert allowed.is_expiry_day is True
    assert allowed.skipped is False

    normal = master.choose_option_expiry(
        TODAY,
        skip_expiry_day=True,
        allow_expiry_day_roll=False,
    )
    assert normal.expiry == EXPIRY_1
    assert normal.is_expiry_day is False
    assert normal.skipped is False


def test_missing_contracts_raise_clear_errors():
    master = _master()
    with pytest.raises(InstrumentError, match="No NIFTY"):
        master.find_option(EXPIRY_1, 12345, "CE")
    with pytest.raises(InstrumentError):
        master.find_option(EXPIRY_1, 20000, "XX")
    with pytest.raises(InstrumentError):
        InstrumentMaster.from_dataframe([])
    with pytest.raises(InstrumentError):
        InstrumentMaster.from_dataframe(None)
    with pytest.raises(InstrumentError, match="instruments error"):
        InstrumentMaster.from_dataframe({"status": "error", "message": "boom"})


def test_parse_expiry_formats():
    assert parse_expiry("10-JUL-25") == date(2025, 7, 10)
    assert parse_expiry("10JUL25") == date(2025, 7, 10)
    assert parse_expiry("2025-07-10") == date(2025, 7, 10)
    assert parse_expiry("10/07/2025") == date(2025, 7, 10)
    assert parse_expiry(datetime(2025, 7, 10, 15, 30, tzinfo=IST)) == date(2025, 7, 10)
    assert parse_expiry("nan") is None
    assert parse_expiry("") is None
    assert parse_expiry(None) is None


def test_openalgo_expiry_format():
    assert format_openalgo_expiry(date(2026, 1, 8)) == "08JAN26"
    assert format_openalgo_expiry("08-JAN-2026") == "08JAN26"
    with pytest.raises(InstrumentError):
        format_openalgo_expiry("not-a-date")


def test_instrument_spec_lines_with_missing_lot_size_are_rejected():
    rows = _rows()
    del rows[0]["lotsize"]
    with pytest.raises(InstrumentError, match="lot_size"):
        InstrumentMaster.from_dataframe(rows)

def test_resolve_freeze_qty_prefers_openalgo_value():
    assert resolve_freeze_qty(1200, fallback=1800, lot_size=75) == (1200, "")


def test_resolve_freeze_qty_falls_back_when_missing():
    assert resolve_freeze_qty(None, fallback=1800, lot_size=75) == (1800, "")
    assert resolve_freeze_qty(0, fallback=1800, lot_size=75) == (1800, "")


def test_resolve_freeze_qty_rounds_fallback_down_to_lot_multiple():
    freeze, note = resolve_freeze_qty(None, fallback=1825, lot_size=75)
    assert freeze == 1800
    assert "rounded down" in note


def test_resolve_freeze_qty_rejects_fallback_smaller_than_one_lot():
    with pytest.raises(InstrumentError):
        resolve_freeze_qty(None, fallback=50, lot_size=75)
