"""ATM / 1-ITM option strike selection (pure logic)."""

from __future__ import annotations

import math
from dataclasses import dataclass
from decimal import Decimal, ROUND_HALF_UP

DEFAULT_STRIKE_STEP = 50.0


class StrikeSelectionError(ValueError):
    """Raised for invalid strike-selection input."""


@dataclass(frozen=True)
class OptionQuote:
    symbol: str
    strike: float
    ltp: float
    bid: float = 0.0
    ask: float = 0.0


@dataclass(frozen=True)
class StrikeSelection:
    selected: bool
    direction: str
    strike: float | None
    offset: str | None
    symbol: str | None
    ltp: float | None
    reason: str


def calculate_atm_strike(spot: float, step: float = DEFAULT_STRIKE_STEP) -> float:
    """Round spot to the nearest strike interval, with .5 rounded up."""

    _require_positive(spot, "spot")
    _require_positive(step, "step")
    units = (Decimal(str(spot)) / Decimal(str(step))).quantize(
        Decimal("1"), rounding=ROUND_HALF_UP
    )
    return float(units * Decimal(str(step)))


def select_strike(
    spot: float,
    direction: str,
    atm_quote: OptionQuote | None,
    itm_quote: OptionQuote | None,
    min_price: float,
    max_price: float,
    step: float = DEFAULT_STRIKE_STEP,
) -> StrikeSelection:
    """Select ATM, then 1-ITM, otherwise SKIP.

    Only the ATM strike and the first in-the-money strike are ever eligible.
    OTM and deeper ITM options are never selected.
    """

    direction = str(direction).upper()
    if direction not in {"CE", "PE"}:
        raise StrikeSelectionError("direction must be CE or PE")
    _require_positive(min_price, "min_price")
    _require_positive(max_price, "max_price")
    if max_price < min_price:
        raise StrikeSelectionError("max_price cannot be below min_price")
    atm_strike = calculate_atm_strike(spot, step)
    itm_strike = atm_strike - step if direction == "CE" else atm_strike + step

    if atm_quote is not None:
        _validate_quote(atm_quote, "ATM")
        if not _same_strike(atm_quote.strike, atm_strike):
            raise StrikeSelectionError("ATM quote strike does not match the ATM strike")
        if _price_in_range(atm_quote.ltp, min_price, max_price):
            return StrikeSelection(
                selected=True,
                direction=direction,
                strike=atm_strike,
                offset="ATM",
                symbol=atm_quote.symbol,
                ltp=atm_quote.ltp,
                reason=f"ATM premium {atm_quote.ltp:.2f} is inside the allowed band",
            )

    if itm_quote is not None:
        _validate_quote(itm_quote, "ITM")
        if not _same_strike(itm_quote.strike, itm_strike):
            raise StrikeSelectionError("ITM quote strike does not match the 1-ITM strike")
        if _price_in_range(itm_quote.ltp, min_price, max_price):
            return StrikeSelection(
                selected=True,
                direction=direction,
                strike=itm_strike,
                offset="ITM1",
                symbol=itm_quote.symbol,
                ltp=itm_quote.ltp,
                reason=f"1-ITM premium {itm_quote.ltp:.2f} is inside the allowed band",
            )

    atm_text = "missing" if atm_quote is None else f"{atm_quote.ltp:.2f}"
    itm_text = "missing" if itm_quote is None else f"{itm_quote.ltp:.2f}"
    return StrikeSelection(
        selected=False,
        direction=direction,
        strike=None,
        offset=None,
        symbol=None,
        ltp=None,
        reason=(
            f"ATM {atm_text} and 1-ITM {itm_text} are outside "
            f"{min_price:.2f}-{max_price:.2f}; deeper ITM/OTM is not allowed"
        ),
    )


def _validate_quote(quote: OptionQuote, label: str) -> None:
    if not quote.symbol:
        raise StrikeSelectionError(f"{label} quote has no symbol")
    _require_positive(quote.strike, f"{label} strike")
    _require_positive(quote.ltp, f"{label} LTP")
    if quote.bid < 0 or quote.ask < 0:
        raise StrikeSelectionError(f"{label} bid/ask cannot be negative")


def _price_in_range(price: float, minimum: float, maximum: float) -> bool:
    return minimum <= price <= maximum


def _same_strike(left: float, right: float) -> bool:
    return abs(float(left) - float(right)) < 1e-6


def _require_positive(value: float, name: str) -> None:
    if isinstance(value, bool):
        raise StrikeSelectionError(f"{name} must be numeric")
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise StrikeSelectionError(f"{name} must be numeric") from exc
    if not math.isfinite(number) or number <= 0:
        raise StrikeSelectionError(f"{name} must be positive and finite")
