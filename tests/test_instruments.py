from __future__ import annotations

from datetime import date, datetime
from pathlib import Path

import pytest

from src.config import IST
from src.instruments import (
    InstrumentError,
    InstrumentMaster,
    check_instruments,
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
    for row in rows:
        if str(row["symbol"]).endswith(("CE", "PE")):
            del row["lotsize"]
    with pytest.raises(InstrumentError, match="No usable NIFTY option"):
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

# ------------------------------------------- real OpenAlgo NFO master shapes
def _real_rows(*, scale_strikes: bool = False, drop_option_lots: bool = False) -> list[dict]:
    """Mimics the real NFO master: display names, FUT strike -1/0/NaN."""

    rows: list[dict] = [
        {
            "brexchange": "NFO", "brsymbol": "NSE:NIFTY26DECFUT", "exchange": "NFO",
            "expiry": "29-DEC-26", "instrumenttype": "FUT", "lotsize": 65,
            "name": "NIFTY 29 Dec 26 FUT", "strike": -1.0,
            "symbol": "NIFTY29DEC26FUT", "tick_size": 0.1, "token": "1",
        },
        {
            "brexchange": "NFO", "brsymbol": "NSE:NIFTY27JANFUT", "exchange": "NFO",
            "expiry": "25-JAN-27", "instrumenttype": "FUT", "lotsize": 65,
            "name": "NIFTY 25 Jan 27 FUT", "strike": 0,
            "symbol": "NIFTY25JAN27FUT", "tick_size": 0.1, "token": "2",
        },
        {
            "brexchange": "NFO", "brsymbol": "NSE:NIFTY27FEBFUT", "exchange": "NFO",
            "expiry": "25-JAN-27", "instrumenttype": "FUT", "lotsize": 65,
            "name": "NIFTY 23 Feb 27 FUT", "strike": float("nan"),
            "symbol": "NIFTY23FEB27FUT", "tick_size": 0.1, "token": "3",
        },
        {
            "brexchange": "NFO", "brsymbol": "NSE:BANKNIFTY26DECFUT", "exchange": "NFO",
            "expiry": "29-DEC-26", "instrumenttype": "FUT", "lotsize": 35,
            "name": "BANKNIFTY 29 Dec 26 FUT", "strike": -1.0,
            "symbol": "BANKNIFTY29DEC26FUT", "tick_size": 0.05, "token": "4",
        },
        {
            "brexchange": "NFO", "brsymbol": "NSE:GRASIM26DECFUT", "exchange": "NFO",
            "expiry": "29-DEC-26", "instrumenttype": "FUT", "lotsize": 500,
            "name": "GRASIM 29 Dec 26 FUT", "strike": -1.0,
            "symbol": "GRASIM29DEC26FUT", "tick_size": 0.05, "token": "5",
        },
    ]
    for strike in (20000.0, 20050.0, 20100.0):
        for option_type in ("CE", "PE"):
            raw_strike = strike * 100 if scale_strikes else strike
            rows.append(
                {
                    "brexchange": "NFO",
                    "brsymbol": f"NSE:NIFTY26D08{int(strike)}{option_type}",
                    "exchange": "NFO",
                    "expiry": "08-DEC-26",
                    "instrumenttype": option_type,
                    "lotsize": float("nan") if drop_option_lots else 65,
                    "name": f"NIFTY 08 Dec 26 {int(strike)} {option_type}",
                    "strike": raw_strike,
                    "symbol": f"NIFTY08DEC26{int(strike)}{option_type}",
                    "tick_size": 0.05,
                    "token": f"1{int(strike)}{option_type}",
                }
            )
    rows.append(
        {
            "brexchange": "NFO", "brsymbol": "NSE:NIFTYBAD", "exchange": "NFO",
            "expiry": "08-DEC-26", "instrumenttype": "CE", "lotsize": 65,
            "name": "NIFTY 08 Dec 26 99999 CE", "strike": -5,
            "symbol": "NIFTY08DEC2699999CE", "tick_size": 0.05, "token": "bad1",
        }
    )
    rows.append(
        {
            "brexchange": "NFO", "brsymbol": "NSE:NIFTYBADE", "exchange": "NFO",
            "expiry": "not-a-date", "instrumenttype": "CE", "lotsize": 65,
            "name": "NIFTY 08 Dec 26 88888 CE", "strike": 88888,
            "symbol": "NIFTY08DEC2688888CE", "tick_size": 0.05, "token": "bad2",
        }
    )
    return rows


def test_real_shaped_master_filters_nifty_and_tolerates_bad_rows():
    master = InstrumentMaster.from_dataframe(_real_rows(), today=date(2026, 12, 1))

    symbols = {item.symbol for item in master.instruments}
    assert symbols
    assert all(symbol.startswith("NIFTY") for symbol in symbols)
    assert not any("BANKNIFTY" in symbol or "GRASIM" in symbol for symbol in symbols)

    futures = [item for item in master.instruments if item.is_future]
    assert {item.symbol for item in futures} == {
        "NIFTY29DEC26FUT",
        "NIFTY25JAN27FUT",
        "NIFTY23FEB27FUT",
    }
    assert all(item.strike is None for item in futures)

    stats = master.load_stats
    assert stats.skipped.get("bad strike") == 1
    assert stats.skipped.get("bad expiry") == 1
    assert "kept" in stats.summary()


def test_scaled_strikes_are_detected_and_corrected():
    master = InstrumentMaster.from_dataframe(
        _real_rows(scale_strikes=True), today=date(2026, 12, 1)
    )

    assert master.load_stats.scaled_strikes is True
    strikes = master.option_strikes(date(2026, 12, 8))
    assert 20000.0 in strikes and 20100.0 in strikes
    assert max(strikes) < 100000


def test_zero_nifty_option_rows_raises():
    rows = [row for row in _real_rows() if not str(row["symbol"]).startswith("NIFTY08DEC26")]
    with pytest.raises(InstrumentError, match="No usable NIFTY option"):
        InstrumentMaster.from_dataframe(rows)


def test_missing_lot_size_for_nifty_options_raises():
    with pytest.raises(InstrumentError, match="No usable NIFTY option"):
        InstrumentMaster.from_dataframe(
            _real_rows(drop_option_lots=True), today=date(2026, 12, 1)
        )


def test_no_unexpired_expiry_raises_when_today_is_given():
    with pytest.raises(InstrumentError, match="No unexpired NIFTY option expiry"):
        InstrumentMaster.from_dataframe(_real_rows(), today=date(2027, 6, 1))


def test_live_startup_and_downloader_share_the_loader():
    root = Path(__file__).resolve().parents[1] / "src"
    for relative in ("app.py", "backtest/download.py"):
        text = (root / relative).read_text(encoding="utf-8")
        assert "InstrumentMaster.from_dataframe(" in text, relative
        assert "today=" in text, relative


class _FakeInstrumentsClient:
    def __init__(self, rows) -> None:
        self.rows = rows

    def instruments(self, exchange: str):
        return self.rows


def test_instrument_check_prints_ok_with_fake_client():
    lines: list[str] = []
    code = check_instruments(
        _FakeInstrumentsClient(_real_rows()),
        today=date(2026, 12, 1),
        print_fn=lines.append,
    )

    assert code == 0
    assert any("INSTRUMENT CHECK: OK" in line for line in lines)
    assert any("lot size" in line and "tick size" in line for line in lines)
    assert any("configured fallback" in line for line in lines)
    assert any("Strike step" in line for line in lines)
    assert any("Nearest option expiry: 2026-12-08" in line for line in lines)
