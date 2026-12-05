"""Black-76 option pricing, Greeks and implied volatility (pure Python).

The application uses the NIFTY current-month *futures* price as the forward,
so Black-76 is the appropriate model.  No scipy dependency is required.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import Literal

from .config import IST, ensure_ist

OptionType = Literal["CE", "PE"]
EXPIRY_TIME = time(15, 30, tzinfo=IST)
SECONDS_PER_YEAR = 365.0 * 24.0 * 60.0 * 60.0


class GreeksError(ValueError):
    """Raised when an option price or implied volatility cannot be solved."""


@dataclass(frozen=True)
class OptionGreeks:
    option_type: str
    forward_price: float
    strike: float
    option_price: float
    implied_volatility: float
    delta: float
    gamma: float
    theta: float
    vega: float
    rho: float
    time_to_expiry_years: float

    @property
    def iv_pct(self) -> float:
        return self.implied_volatility * 100.0

    @property
    def abs_delta(self) -> float:
        return abs(self.delta)


def norm_cdf(value: float) -> float:
    return 0.5 * (1.0 + math.erf(value / math.sqrt(2.0)))


def norm_pdf(value: float) -> float:
    return math.exp(-0.5 * value * value) / math.sqrt(2.0 * math.pi)


def time_to_expiry(
    now_ist: datetime,
    expiry: date | datetime | str,
    expiry_time: time = EXPIRY_TIME,
) -> float:
    """Calendar-year fraction from ``now_ist`` to the option expiry instant."""

    now = ensure_ist(now_ist)
    expiry_date = _coerce_expiry_date(expiry)
    if expiry_time.tzinfo is None:
        raise GreeksError("expiry_time must be timezone-aware")
    expiry_dt = datetime.combine(expiry_date, expiry_time).astimezone(IST)
    seconds = (expiry_dt - now).total_seconds()
    if seconds <= 0:
        raise GreeksError("Option expiry is not in the future")
    return seconds / SECONDS_PER_YEAR


def black76_price(
    forward_price: float,
    strike: float,
    time_years: float,
    rate: float,
    volatility: float,
    option_type: str,
) -> float:
    forward = _positive(forward_price, "forward_price")
    strike = _positive(strike, "strike")
    time_years = _positive(time_years, "time_years")
    volatility = _positive(volatility, "volatility")
    rate = _finite(rate, "rate")
    option_type = _option_type(option_type)
    discount = math.exp(-rate * time_years)
    sqrt_t = math.sqrt(time_years)
    d1 = (math.log(forward / strike) + 0.5 * volatility * volatility * time_years) / (
        volatility * sqrt_t
    )
    d2 = d1 - volatility * sqrt_t
    if option_type == "CE":
        return discount * (forward * norm_cdf(d1) - strike * norm_cdf(d2))
    return discount * (strike * norm_cdf(-d2) - forward * norm_cdf(-d1))


def black76_greeks(
    forward_price: float,
    strike: float,
    time_years: float,
    rate: float,
    volatility: float,
    option_type: str,
) -> dict[str, float]:
    forward = _positive(forward_price, "forward_price")
    strike = _positive(strike, "strike")
    time_years = _positive(time_years, "time_years")
    volatility = _positive(volatility, "volatility")
    rate = _finite(rate, "rate")
    option_type = _option_type(option_type)
    discount = math.exp(-rate * time_years)
    sqrt_t = math.sqrt(time_years)
    d1 = (math.log(forward / strike) + 0.5 * volatility * volatility * time_years) / (
        volatility * sqrt_t
    )
    d2 = d1 - volatility * sqrt_t
    pdf = norm_pdf(d1)

    if option_type == "CE":
        delta = discount * norm_cdf(d1)
        theta = (
            -forward * discount * pdf * volatility / (2.0 * sqrt_t)
            - rate * strike * discount * norm_cdf(d2)
        ) / 365.0
        rho = strike * time_years * discount * norm_cdf(d2) / 100.0
    else:
        delta = -discount * norm_cdf(-d1)
        theta = (
            -forward * discount * pdf * volatility / (2.0 * sqrt_t)
            + rate * strike * discount * norm_cdf(-d2)
        ) / 365.0
        rho = -strike * time_years * discount * norm_cdf(-d2) / 100.0

    gamma = discount * pdf / (forward * volatility * sqrt_t)
    vega = forward * discount * pdf * sqrt_t / 100.0
    return {
        "delta": delta,
        "gamma": gamma,
        "theta": theta,
        "vega": vega,
        "rho": rho,
    }


def implied_volatility(
    option_price: float,
    forward_price: float,
    strike: float,
    time_years: float,
    rate: float,
    option_type: str,
    *,
    low: float = 1e-4,
    high: float = 5.0,
    iterations: int = 120,
) -> float:
    """Solve Black-76 implied volatility with bisection."""

    price = _positive(option_price, "option_price")
    forward = _positive(forward_price, "forward_price")
    strike = _positive(strike, "strike")
    time_years = _positive(time_years, "time_years")
    rate = _finite(rate, "rate")
    option_type = _option_type(option_type)
    if high <= low or low <= 0:
        raise GreeksError("implied_volatility bounds are invalid")

    discount = math.exp(-rate * time_years)
    intrinsic = (
        max(0.0, discount * (forward - strike))
        if option_type == "CE"
        else max(0.0, discount * (strike - forward))
    )
    if price + 1e-9 < intrinsic:
        raise GreeksError("Option price is below its discounted intrinsic value")

    low_price = black76_price(forward, strike, time_years, rate, low, option_type)
    high_price = black76_price(forward, strike, time_years, rate, high, option_type)
    if price < low_price or price > high_price:
        raise GreeksError(
            "Option price is outside the volatility solver range; check the quote"
        )

    lo, hi = low, high
    for _ in range(iterations):
        mid = 0.5 * (lo + hi)
        mid_price = black76_price(forward, strike, time_years, rate, mid, option_type)
        if mid_price < price:
            lo = mid
        else:
            hi = mid
    result = 0.5 * (lo + hi)
    if not math.isfinite(result) or result <= 0:
        raise GreeksError("Implied volatility solver failed")
    return result


def compute_greeks(
    *,
    option_price: float,
    forward_price: float,
    strike: float,
    now_ist: datetime,
    expiry: date | datetime | str,
    option_type: str,
    interest_rate: float = 0.0,
    expiry_time: time = EXPIRY_TIME,
) -> OptionGreeks:
    option_type = _option_type(option_type)
    years = time_to_expiry(now_ist, expiry, expiry_time)
    iv = implied_volatility(
        option_price=option_price,
        forward_price=forward_price,
        strike=strike,
        time_years=years,
        rate=interest_rate,
        option_type=option_type,
    )
    greeks = black76_greeks(
        forward_price=forward_price,
        strike=strike,
        time_years=years,
        rate=interest_rate,
        volatility=iv,
        option_type=option_type,
    )
    return OptionGreeks(
        option_type=option_type,
        forward_price=float(forward_price),
        strike=float(strike),
        option_price=float(option_price),
        implied_volatility=iv,
        delta=greeks["delta"],
        gamma=greeks["gamma"],
        theta=greeks["theta"],
        vega=greeks["vega"],
        rho=greeks["rho"],
        time_to_expiry_years=years,
    )


def _coerce_expiry_date(value: date | datetime | str) -> date:
    if isinstance(value, datetime):
        return ensure_ist(value).date()
    if isinstance(value, date):
        return value
    text = str(value).strip()
    for fmt in ("%Y-%m-%d", "%d-%b-%y", "%d-%b-%Y", "%d%b%y", "%d%b%Y"):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    raise GreeksError(f"Unrecognised expiry date: {value!r}")


def _option_type(value: str) -> str:
    text = str(value).strip().upper()
    if text not in {"CE", "PE"}:
        raise GreeksError("option_type must be CE or PE")
    return text


def _finite(value: float, name: str) -> float:
    if isinstance(value, bool):
        raise GreeksError(f"{name} must be numeric")
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise GreeksError(f"{name} must be numeric") from exc
    if not math.isfinite(number):
        raise GreeksError(f"{name} must be finite")
    return number


def _positive(value: float, name: str) -> float:
    number = _finite(value, name)
    if number <= 0:
        raise GreeksError(f"{name} must be positive")
    return number


__all__ = [
    "EXPIRY_TIME",
    "GreeksError",
    "OptionGreeks",
    "black76_greeks",
    "black76_price",
    "compute_greeks",
    "implied_volatility",
    "norm_cdf",
    "norm_pdf",
    "time_to_expiry",
]
