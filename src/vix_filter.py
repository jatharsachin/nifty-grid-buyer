"""India VIX regime classification and direction confirmation (pure logic).

The regime is based on the intraday move from the day's open:

* ``HARD_NO_TRADE`` when the intraday change is at or below
  ``hard_crush_pct`` (default -7.0%), or when the current/day-open VIX is
  unusable (zero or negative).
* ``CAUTION`` when VIX is below ``caution_vix_level`` (default 11.0), or when
  the intraday change is strictly inside
  ``(hard_crush_pct, caution_pct)`` (default -7.0% to -3.0%).
* ``NORMAL`` otherwise.

CAUTION never reduces position size: sizing is handled outside this module.
It only affects direction confirmation. CE needs the intraday change to be at
or above ``caution_pct``; PE needs current VIX at or above the day-open VIX.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from enum import Enum

_DEFAULT_HARD_CRUSH_PCT = -7.0
_DEFAULT_CAUTION_PCT = -3.0
_DEFAULT_CAUTION_VIX_LEVEL = 11.0

# India VIX is published with two decimals, so this only removes binary
# floating-point noise at the exact -7.0% and -3.0% boundaries.
_PCT_DECIMALS = 10


class VixMode(str, Enum):
    HARD_NO_TRADE = "HARD_NO_TRADE"
    CAUTION = "CAUTION"
    NORMAL = "NORMAL"


@dataclass(frozen=True)
class VixAssessment:
    """Result of VIX regime classification.

    The five dataclass fields are the public schema. Custom thresholds are kept
    as private, non-field context by ``classify_vix`` so the confirmation
    properties remain accurate without widening the public schema.
    """

    mode: VixMode
    current_vix: float
    day_open_vix: float
    intraday_pct_change: float
    reasons: tuple[str, ...]

    def __post_init__(self) -> None:
        object.__setattr__(self, "_hard_crush_pct", _DEFAULT_HARD_CRUSH_PCT)
        object.__setattr__(self, "_caution_pct", _DEFAULT_CAUTION_PCT)

    @property
    def hard_no_trade(self) -> bool:
        return self.mode is VixMode.HARD_NO_TRADE

    @property
    def caution(self) -> bool:
        return self.mode is VixMode.CAUTION

    @property
    def ce_confirmation(self) -> bool:
        """CE is confirmed outside HARD_NO_TRADE when the drop is modest."""
        return (
            not self.hard_no_trade
            and self.intraday_pct_change >= self._caution_pct
        )

    @property
    def pe_confirmation(self) -> bool:
        """PE is confirmed outside HARD_NO_TRADE when VIX is not falling."""
        return not self.hard_no_trade and self.current_vix >= self.day_open_vix

    # Compatibility aliases for callers written against the old regime.
    @property
    def no_trade(self) -> bool:
        return self.hard_no_trade

    @property
    def high(self) -> bool:
        # There is no high-VIX half-size regime anymore.
        return False

    @property
    def allow_ce(self) -> bool:
        return self.ce_confirmation

    @property
    def allow_pe(self) -> bool:
        return self.pe_confirmation


def _finite_float(value: object, name: str) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} must be numeric") from exc
    if not math.isfinite(number):
        raise ValueError(f"{name} must be finite")
    return number


def _make_assessment(
    *,
    mode: VixMode,
    current: float,
    open_vix: float,
    pct_change: float,
    reasons: tuple[str, ...],
    hard_crush_pct: float,
    caution_pct: float,
) -> VixAssessment:
    assessment = VixAssessment(
        mode=mode,
        current_vix=current,
        day_open_vix=open_vix,
        intraday_pct_change=pct_change,
        reasons=reasons,
    )
    object.__setattr__(assessment, "_hard_crush_pct", hard_crush_pct)
    object.__setattr__(assessment, "_caution_pct", caution_pct)
    return assessment


def _hard_no_trade(
    current: float,
    open_vix: float,
    reason: str,
    hard_crush_pct: float,
    caution_pct: float,
) -> VixAssessment:
    return _make_assessment(
        mode=VixMode.HARD_NO_TRADE,
        current=current,
        open_vix=open_vix,
        pct_change=0.0,
        reasons=(reason,),
        hard_crush_pct=hard_crush_pct,
        caution_pct=caution_pct,
    )


def classify_vix(
    current_vix: float,
    day_open_vix: float,
    *,
    hard_crush_pct: float = _DEFAULT_HARD_CRUSH_PCT,
    caution_pct: float = _DEFAULT_CAUTION_PCT,
    caution_vix_level: float = _DEFAULT_CAUTION_VIX_LEVEL,
) -> VixAssessment:
    """Classify the VIX regime and compute CE/PE direction confirmation.

    Non-numeric or non-finite inputs raise ``ValueError``. Zero or negative
    current/day-open values return a safe ``HARD_NO_TRADE`` assessment instead
    of raising, because a missing quote must never allow a trade.
    """

    hard_crush = _finite_float(hard_crush_pct, "hard_crush_pct")
    caution = _finite_float(caution_pct, "caution_pct")
    caution_level = _finite_float(caution_vix_level, "caution_vix_level")

    if not hard_crush < caution < 0.0:
        raise ValueError(
            "hard_crush_pct must be below caution_pct, and caution_pct "
            "must be negative"
        )
    if caution_level <= 0.0:
        raise ValueError("caution_vix_level must be positive")

    current = _finite_float(current_vix, "current_vix")
    open_vix = _finite_float(day_open_vix, "day_open_vix")

    if current <= 0.0:
        return _hard_no_trade(
            current,
            open_vix,
            f"current VIX is zero or negative ({current:g}); "
            "treating as HARD_NO_TRADE",
            hard_crush,
            caution,
        )
    if open_vix <= 0.0:
        return _hard_no_trade(
            current,
            open_vix,
            f"day-open VIX is zero or negative ({open_vix:g}); "
            "treating as HARD_NO_TRADE",
            hard_crush,
            caution,
        )

    pct_change = round(
        (current - open_vix) / open_vix * 100.0, _PCT_DECIMALS
    )
    reasons: list[str] = []

    if pct_change <= hard_crush:
        mode = VixMode.HARD_NO_TRADE
        reasons.append(
            f"VIX intraday change {pct_change:.2f}% is at or below the "
            f"{hard_crush:g}% hard-crush threshold"
        )
    else:
        if current < caution_level:
            reasons.append(
                f"VIX {current:.2f} is below {caution_level:g} "
                "(caution level)"
            )
        if pct_change < caution:
            reasons.append(
                f"VIX intraday change {pct_change:.2f}% is inside the "
                f"caution band ({hard_crush:g}%, {caution:g}%)"
            )
        mode = VixMode.CAUTION if reasons else VixMode.NORMAL

    if current < open_vix:
        reasons.append(
            "PE confirmation requires current VIX at or above day-open VIX"
        )

    return _make_assessment(
        mode=mode,
        current=current,
        open_vix=open_vix,
        pct_change=pct_change,
        reasons=tuple(reasons),
        hard_crush_pct=hard_crush,
        caution_pct=caution,
    )
