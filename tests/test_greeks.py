from __future__ import annotations

import math
from datetime import date, datetime

import pytest

from src.config import IST
from src.greeks import (
    GreeksError,
    black76_greeks,
    black76_price,
    compute_greeks,
    implied_volatility,
    norm_cdf,
    time_to_expiry,
)

NOW = datetime(2026, 1, 5, 10, 0, tzinfo=IST)


def test_norm_cdf_known_values():
    assert norm_cdf(0.0) == pytest.approx(0.5)
    assert norm_cdf(1.96) == pytest.approx(0.975, abs=1e-3)


def test_black76_atm_price_and_put_call_symmetry():
    call = black76_price(100, 100, 0.25, 0.0, 0.2, "CE")
    put = black76_price(100, 100, 0.25, 0.0, 0.2, "PE")
    expected = 100 * (2 * norm_cdf(0.05) - 1)
    assert call == pytest.approx(expected, rel=1e-9)
    assert put == pytest.approx(call, rel=1e-9)


def test_black76_delta_signs_and_iv_round_trip():
    for option_type, sign in (("CE", 1), ("PE", -1)):
        price = black76_price(20100, 20000, 0.05, 0.0, 0.22, option_type)
        solved = implied_volatility(price, 20100, 20000, 0.05, 0.0, option_type)
        assert solved == pytest.approx(0.22, rel=1e-7)
        greeks = black76_greeks(20100, 20000, 0.05, 0.0, 0.22, option_type)
        assert math.copysign(1, greeks["delta"]) == sign


def test_compute_greeks_returns_consistent_values():
    expiry = date(2026, 1, 8)
    years = time_to_expiry(NOW, expiry)
    price = black76_price(20100, 20000, years, 0.0, 0.18, "CE")
    result = compute_greeks(
        option_price=price,
        forward_price=20100,
        strike=20000,
        now_ist=NOW,
        expiry=expiry,
        option_type="CE",
        interest_rate=0.0,
    )
    assert result.implied_volatility == pytest.approx(0.18, rel=1e-6)
    assert result.iv_pct == pytest.approx(18.0, rel=1e-6)
    assert 0 < result.delta < 1
    assert result.gamma > 0
    assert result.vega > 0
    assert result.time_to_expiry_years > 0


def test_time_to_expiry_and_invalid_inputs():
    years = time_to_expiry(NOW, date(2026, 1, 8))
    assert years > 0
    with pytest.raises(GreeksError):
        time_to_expiry(NOW, date(2026, 1, 1))
    with pytest.raises(GreeksError):
        black76_price(0, 100, 0.1, 0, 0.2, "CE")
    with pytest.raises(GreeksError):
        black76_price(100, 100, 0, 0, 0.2, "CE")
    with pytest.raises(GreeksError):
        black76_price(100, 100, 0.1, 0, 0.2, "XX")
    with pytest.raises(GreeksError):
        implied_volatility(1, 100, 90, 0.1, 0, "CE")


def test_price_below_intrinsic_is_rejected():
    with pytest.raises(GreeksError, match="intrinsic"):
        implied_volatility(
            option_price=1.0,
            forward_price=100,
            strike=90,
            time_years=0.1,
            rate=0.0,
            option_type="CE",
        )
    with pytest.raises(GreeksError, match="solver range"):
        implied_volatility(
            option_price=100.0,
            forward_price=100,
            strike=100,
            time_years=0.1,
            rate=0.0,
            option_type="CE",
        )
