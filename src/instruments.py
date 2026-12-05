"""Instrument-master parsing and contract discovery.

Nothing in this module assumes a lot size, tick size, freeze quantity or
expiry.  Those values are always read from the OpenAlgo instrument master or
the OpenAlgo ``symbol`` endpoint.
"""

from __future__ import annotations

import math
import re
import statistics
from dataclasses import dataclass, replace
from datetime import date, datetime
from typing import Any, Iterable, Mapping, Sequence

from .config import IST


class InstrumentError(ValueError):
    """Raised when the instrument master is missing or inconsistent."""


@dataclass(frozen=True)
class InstrumentSpec:
    symbol: str
    exchange: str
    name: str
    instrument_type: str
    lot_size: int
    tick_size: float
    expiry: date | None = None
    strike: float | None = None
    freeze_qty: int | None = None
    token: str = ""

    @property
    def is_future(self) -> bool:
        return self.instrument_type.upper() in {"FUT", "FUTIDX"} or self.instrument_type.upper().startswith("FUT")

    @property
    def option_type(self) -> str | None:
        upper = self.instrument_type.upper()
        if upper in {"CE", "PE"}:
            return upper
        if self.symbol.upper().endswith("CE"):
            return "CE"
        if self.symbol.upper().endswith("PE"):
            return "PE"
        return None

    @property
    def is_option(self) -> bool:
        return self.option_type is not None and self.strike is not None

    def with_freeze_qty(self, freeze_qty: int) -> "InstrumentSpec":
        if freeze_qty <= 0:
            raise InstrumentError("freeze_qty must be positive")
        return replace(self, freeze_qty=int(freeze_qty))


@dataclass(frozen=True)
class ExpiryChoice:
    expiry: date | None
    is_expiry_day: bool
    skipped: bool
    rolled: bool
    reason: str


class InstrumentMaster:
    """Normalised view of the NFO instrument master."""

    def __init__(self, instruments: Iterable[InstrumentSpec]) -> None:
        seen: dict[tuple[str, str], InstrumentSpec] = {}
        for item in instruments:
            key = (item.exchange.upper(), item.symbol.upper())
            seen.setdefault(key, item)
        if not seen:
            raise InstrumentError("Instrument master is empty")
        self._instruments = tuple(seen.values())

    @classmethod
    def from_dataframe(cls, frame: Any) -> "InstrumentMaster":
        """Build from the pandas DataFrame returned by ``api.instruments``."""

        if frame is None:
            raise InstrumentError("Instrument master is unavailable")
        if isinstance(frame, Mapping):
            if frame.get("status") == "error":
                message = frame.get("message", "unknown error")
                raise InstrumentError(f"OpenAlgo instruments error: {message}")
            frame = frame.get("data")
        try:
            records = frame.to_dict("records")
        except AttributeError as exc:
            if isinstance(frame, Sequence) and not isinstance(frame, (str, bytes)):
                records = list(frame)
            else:
                raise InstrumentError("Instrument master must be a DataFrame or list of rows") from exc
        except Exception as exc:  # noqa: BLE001 - pandas raises several types.
            raise InstrumentError("Could not read the instrument master") from exc
        if not records:
            raise InstrumentError("Instrument master is empty")
        return cls(_row_to_spec(row) for row in records)

    @property
    def instruments(self) -> tuple[InstrumentSpec, ...]:
        return self._instruments

    def __len__(self) -> int:
        return len(self._instruments)

    def nifty_futures(self, today: date) -> list[InstrumentSpec]:
        result = [
            item for item in self._instruments
            if _is_nifty(item)
            and item.exchange.upper() == "NFO"
            and item.is_future
            and item.expiry is not None
            and item.expiry >= today
        ]
        result.sort(key=lambda item: (item.expiry, item.symbol))
        return result

    def nearest_future(self, today: date) -> InstrumentSpec:
        futures = self.nifty_futures(today)
        if not futures:
            raise InstrumentError("No unexpired NIFTY futures contract found in NFO")
        return futures[0]

    def option_expiries(self, today: date) -> list[date]:
        values = {
            item.expiry
            for item in self._instruments
            if _is_nifty(item)
            and item.exchange.upper() == "NFO"
            and item.is_option
            and item.expiry is not None
            and item.expiry >= today
        }
        return sorted(value for value in values if value is not None)

    def choose_option_expiry(
        self,
        today: date,
        *,
        skip_expiry_day: bool,
        allow_expiry_day_roll: bool,
    ) -> ExpiryChoice:
        expiries = self.option_expiries(today)
        if not expiries:
            return ExpiryChoice(
                expiry=None,
                is_expiry_day=False,
                skipped=True,
                rolled=False,
                reason="No unexpired NIFTY option expiry found",
            )
        nearest = expiries[0]
        if nearest != today or not skip_expiry_day:
            return ExpiryChoice(
                expiry=nearest,
                is_expiry_day=nearest == today,
                skipped=False,
                rolled=False,
                reason="Using the nearest unexpired option expiry",
            )
        if allow_expiry_day_roll and len(expiries) > 1:
            return ExpiryChoice(
                expiry=expiries[1],
                is_expiry_day=False,
                skipped=False,
                rolled=True,
                reason="Today is expiry day; rolled to the next option expiry",
            )
        return ExpiryChoice(
            expiry=nearest,
            is_expiry_day=True,
            skipped=True,
            rolled=False,
            reason="Today is expiry day and SKIP_EXPIRY_DAY is enabled",
        )

    def find_option(
        self,
        expiry: date,
        strike: float,
        option_type: str,
    ) -> InstrumentSpec:
        option_type = str(option_type).upper()
        if option_type not in {"CE", "PE"}:
            raise InstrumentError("option_type must be CE or PE")
        matches = [
            item for item in self._instruments
            if _is_nifty(item)
            and item.exchange.upper() == "NFO"
            and item.expiry == expiry
            and item.strike is not None
            and abs(item.strike - float(strike)) < 1e-6
            and item.option_type == option_type
        ]
        if not matches:
            raise InstrumentError(
                f"No NIFTY {option_type} found for expiry {expiry} and strike {strike}"
            )
        matches.sort(key=lambda item: item.symbol)
        return matches[0]

    def option_strikes(self, expiry: date) -> list[float]:
        values = {
            float(item.strike)
            for item in self._instruments
            if _is_nifty(item)
            and item.exchange.upper() == "NFO"
            and item.is_option
            and item.expiry == expiry
            and item.strike is not None
        }
        return sorted(values)

    def infer_strike_step(self, expiry: date, reference_strike: float | None = None) -> float:
        strikes = self.option_strikes(expiry)
        if len(strikes) < 2:
            raise InstrumentError("Not enough option strikes to infer the strike interval")
        differences = [
            round(strikes[index + 1] - strikes[index], 8)
            for index in range(len(strikes) - 1)
            if strikes[index + 1] > strikes[index]
        ]
        if not differences:
            raise InstrumentError("Could not infer the strike interval")
        if reference_strike is not None:
            nearby = sorted(sorted(strikes, key=lambda value: abs(value - float(reference_strike)))[:9])
            local_diffs = [
                round(nearby[index + 1] - nearby[index], 8)
                for index in range(len(nearby) - 1)
                if nearby[index + 1] > nearby[index]
            ]
            if local_diffs:
                differences = local_diffs
        step = float(statistics.median(differences))
        if not math.isfinite(step) or step <= 0:
            raise InstrumentError("Inferred strike interval is invalid")
        return step

    def find_by_symbol(self, symbol: str, exchange: str = "NFO") -> InstrumentSpec | None:
        target = (exchange.upper(), symbol.upper())
        for item in self._instruments:
            if (item.exchange.upper(), item.symbol.upper()) == target:
                return item
        return None


def parse_expiry(value: Any) -> date | None:
    """Parse the expiry formats used by OpenAlgo, pandas and brokers."""

    if value is None:
        return None
    if isinstance(value, datetime):
        return value.astimezone(IST).date() if value.tzinfo else value.date()
    if isinstance(value, date):
        return value
    text = str(value).strip()
    if not text or text.lower() in {"nan", "nat", "none", "null", "-"}:
        return None
    text = text.replace("/", "-").replace(".", "-")
    for fmt in (
        "%Y-%m-%d",
        "%d-%b-%y",
        "%d-%b-%Y",
        "%d%b%y",
        "%d%b%Y",
        "%d-%m-%Y",
        "%d-%m-%y",
        "%d %b %y",
        "%d %b %Y",
        "%Y%m%d",
    ):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    match = re.fullmatch(r"(\d{1,2})-?([A-Za-z]{3})-?(\d{2,4})", text)
    if match:
        day, month, year = match.groups()
        if len(year) == 2:
            year = "20" + year
        try:
            return datetime.strptime(f"{day}-{month}-{year}", "%d-%b-%Y").date()
        except ValueError:
            return None
    return None


def format_openalgo_expiry(value: date | datetime | str) -> str:
    expiry = parse_expiry(value)
    if expiry is None:
        raise InstrumentError(f"Invalid expiry date: {value!r}")
    return expiry.strftime("%d%b%y").upper()


def resolve_freeze_qty(
    instrument_freeze: int | None,
    *,
    fallback: int,
    lot_size: int,
) -> tuple[int, str]:
    """Resolve the order freeze quantity.

    OpenAlgo instrument data wins when present and positive. Otherwise the
    configured fallback is used, rounded DOWN to a whole lot multiple. Returns
    ``(freeze_qty, adjustment_note)`` where the note is empty when no rounding
    was needed.
    """

    lot = int(lot_size)
    if lot <= 0:
        raise InstrumentError("lot_size must be positive")
    if instrument_freeze is not None:
        value = int(instrument_freeze)
        if value > 0:
            return value, ""
    configured = int(fallback)
    if configured <= 0:
        raise InstrumentError("FALLBACK_FREEZE_QTY_NIFTY must be positive")
    if configured % lot:
        adjusted = (configured // lot) * lot
        if adjusted < lot:
            raise InstrumentError(
                "FALLBACK_FREEZE_QTY_NIFTY is smaller than one lot after rounding"
            )
        return adjusted, (
            f"FALLBACK_FREEZE_QTY_NIFTY {configured} is not a multiple of lot size "
            f"{lot}; rounded down to {adjusted}"
        )
    return configured, ""


def _row_to_spec(row: Any) -> InstrumentSpec:
    data = _lower_keys(row)
    symbol = _text(_pick(data, "symbol", "tradingsymbol", "trading_symbol"))
    exchange = _text(_pick(data, "exchange", "exch"), default="NFO").upper()
    name = _text(_pick(data, "name", "underlying", "symbol_name"), default="")
    instrument_type = _text(
        _pick(data, "instrumenttype", "instrument_type", "type"),
        default="",
    ).upper()
    lot_size = _positive_int(_pick(data, "lotsize", "lot_size", "lot"), "lot_size")
    tick_size = _positive_float(_pick(data, "tick_size", "ticksize", "tick"), "tick_size")
    expiry = parse_expiry(_pick(data, "expiry", "expiry_date", "expirydate"))
    strike_raw = _pick(data, "strike", "strikeprice", "strike_price")
    strike = None
    if strike_raw is not None and str(strike_raw).strip().lower() not in {"", "0", "nan", "none", "nat"}:
        strike = _positive_float(strike_raw, "strike")
    freeze_raw = _pick(data, "freeze_qty", "freezeqty", "freeze_quantity")
    freeze_qty = None
    if freeze_raw is not None and str(freeze_raw).strip().lower() not in {"", "0", "nan", "none"}:
        freeze_qty = _positive_int(freeze_raw, "freeze_qty")
    token = _text(_pick(data, "token", "instrument_token"), default="")
    if not symbol:
        raise InstrumentError("Instrument row has no symbol")
    if instrument_type in {"OPTIDX", "OPT"} and not instrument_type.endswith("CE"):
        # Some masters use OPTIDX for both legs; the symbol suffix wins.
        upper_symbol = symbol.upper()
        if upper_symbol.endswith("CE"):
            instrument_type = "CE"
        elif upper_symbol.endswith("PE"):
            instrument_type = "PE"
    return InstrumentSpec(
        symbol=symbol,
        exchange=exchange,
        name=name,
        instrument_type=instrument_type,
        lot_size=lot_size,
        tick_size=tick_size,
        expiry=expiry,
        strike=strike,
        freeze_qty=freeze_qty,
        token=token,
    )


def _lower_keys(row: Any) -> dict[str, Any]:
    if isinstance(row, Mapping):
        return {str(key).lower(): value for key, value in row.items()}
    if hasattr(row, "to_dict"):
        return {str(key).lower(): value for key, value in row.to_dict().items()}
    raise InstrumentError("Instrument row must be a mapping")


def _pick(data: Mapping[str, Any], *names: str) -> Any:
    for name in names:
        if name in data:
            return data[name]
    return None


def _text(value: Any, default: str = "") -> str:
    if value is None:
        return default
    text = str(value).strip()
    if not text or text.lower() in {"nan", "none", "nat"}:
        return default
    return text


def _positive_int(value: Any, name: str) -> int:
    number = _positive_float(value, name)
    rounded = int(round(number))
    if abs(number - rounded) > 1e-6:
        raise InstrumentError(f"{name} must be a whole number")
    return rounded


def _positive_float(value: Any, name: str) -> float:
    if value is None or isinstance(value, bool):
        raise InstrumentError(f"{name} is missing or not numeric")
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise InstrumentError(f"{name} is missing or not numeric") from exc
    if not math.isfinite(number) or number <= 0:
        raise InstrumentError(f"{name} must be positive and finite")
    return number


def _is_nifty(item: InstrumentSpec) -> bool:
    name = item.name.upper().strip()
    symbol = item.symbol.upper().strip()
    return name == "NIFTY" or name.startswith("NIFTY ") or symbol.startswith("NIFTY")


__all__ = [
    "ExpiryChoice",
    "InstrumentError",
    "InstrumentMaster",
    "InstrumentSpec",
    "format_openalgo_expiry",
    "parse_expiry",
]
