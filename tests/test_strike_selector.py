from __future__ import annotations

import pytest

from src.strike_selector import (
    OptionQuote,
    StrikeSelectionError,
    calculate_atm_strike,
    select_strike,
)


def test_atm_rounds_to_nearest_strike_with_half_up():
    assert calculate_atm_strike(20024.99, 50) == 20000
    assert calculate_atm_strike(20025.00, 50) == 20050
    assert calculate_atm_strike(20074.99, 50) == 20050
    assert calculate_atm_strike(20090, 100) == 20100


def test_atm_is_preferred_when_inside_the_premium_band():
    atm = OptionQuote("ATM", 20000, 120)
    itm = OptionQuote("ITM", 19950, 180)
    result = select_strike(20010, "CE", atm, itm, 50, 190)
    assert result.selected is True
    assert result.offset == "ATM"
    assert result.strike == 20000
    assert result.symbol == "ATM"


def test_one_itm_is_used_when_atm_premium_is_outside_band():
    atm = OptionQuote("ATM", 20000, 250)
    itm = OptionQuote("ITM", 19950, 160)
    result = select_strike(20010, "CE", atm, itm, 50, 190)
    assert result.selected is True
    assert result.offset == "ITM1"
    assert result.strike == 19950


def test_pe_itm_strike_is_above_atm():
    atm = OptionQuote("ATM", 20000, 250)
    itm = OptionQuote("ITM", 20050, 160)
    result = select_strike(20010, "PE", atm, itm, 50, 190)
    assert result.selected is True
    assert result.offset == "ITM1"
    assert result.strike == 20050


def test_skip_when_both_are_outside_band_or_missing():
    result = select_strike(
        20010,
        "CE",
        OptionQuote("ATM", 20000, 300),
        None,
        50,
        190,
    )
    assert result.selected is False
    assert result.reason
    assert "deeper" in result.reason


def test_quote_validation():
    with pytest.raises(StrikeSelectionError):
        select_strike(20010, "XX", None, None, 50, 190)
    with pytest.raises(StrikeSelectionError):
        select_strike(20010, "CE", OptionQuote("ATM", 20050, 120), None, 50, 190)
    with pytest.raises(StrikeSelectionError):
        select_strike(20010, "CE", OptionQuote("", 20000, 120), None, 50, 190)
    with pytest.raises(StrikeSelectionError):
        calculate_atm_strike(0, 50)
    with pytest.raises(StrikeSelectionError):
        calculate_atm_strike(20000, 0)
