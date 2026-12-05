"""Run-mode guards: live acknowledgement and Analyzer verification."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Any, Mapping

from .config import IST, RunMode


class SafetyError(RuntimeError):
    """Raised when a requested order mode is not verifiably safe."""


@dataclass(frozen=True)
class AckValidation:
    ok: bool
    reason: str
    ack_date: date | None = None
    strategy: str | None = None
    capital: float | None = None


@dataclass(frozen=True)
class AnalyzerStatus:
    analyze_mode: bool
    mode: str
    raw_mode: str
    raw_keys: tuple[str, ...] = ()

    @property
    def is_analyzer(self) -> bool:
        return self.analyze_mode

    @property
    def is_analyzer_on(self) -> bool:
        return self.analyze_mode

    @property
    def is_live(self) -> bool:
        return not self.analyze_mode


def resolve_run_mode(
    *,
    dry_run: bool = True,
    analyzer_confirmed: bool = False,
    live_confirm: bool = False,
) -> RunMode:
    if analyzer_confirmed and live_confirm:
        raise SafetyError("Choose either --analyzer-confirmed or --live-confirm, not both")
    if live_confirm:
        return RunMode.LIVE
    if analyzer_confirmed:
        return RunMode.ANALYZER
    if dry_run:
        return RunMode.DRY_RUN
    raise SafetyError(
        "Orders are disabled. Use --analyzer-confirmed or --live-confirm explicitly."
    )


_MODE_TRUE = {"true", "1", "on", "yes", "analyze", "analyzer", "paper"}
_MODE_FALSE = {"false", "0", "off", "no", "live", "real"}
_MODE_KEYS = ("analyze_mode", "analyzer_mode", "mode", "analyzer", "status")


def _parse_mode_value(value: Any) -> bool | None:
    """Return the analyzer flag for a recognised value, else ``None``."""

    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        if value == 1:
            return True
        if value == 0:
            return False
        return None
    text = str(value).strip().lower()
    if text in _MODE_TRUE:
        return True
    if text in _MODE_FALSE:
        return False
    return None


def parse_analyzer_status(payload: Any) -> AnalyzerStatus:
    if not isinstance(payload, Mapping):
        raise SafetyError("Analyzer status response is not an object")
    if str(payload.get("status", "")).lower() == "error":
        raise SafetyError(f"Analyzer status error: {payload.get('message', 'unknown error')}")
    data = payload.get("data", payload)
    if not isinstance(data, Mapping):
        raise SafetyError("Analyzer status response has no data object")
    raw_keys = tuple(sorted(str(key) for key in payload.keys()))
    for key in _MODE_KEYS:
        for container in (payload, data):
            if key not in container:
                continue
            parsed = _parse_mode_value(container[key])
            if parsed is None:
                continue
            raw_mode = str(container[key]).strip().lower()
            return AnalyzerStatus(
                analyze_mode=parsed,
                mode="analyze" if parsed else "live",
                raw_mode=raw_mode,
                raw_keys=raw_keys,
            )
    raise SafetyError(
        "Analyzer status did not contain a recognisable analyze_mode or mode field"
    )


def verify_analyzer_for_mode(status: AnalyzerStatus, mode: RunMode) -> None:
    if mode is RunMode.ANALYZER and not status.is_analyzer:
        raise SafetyError(
            "Analyzer Mode is OFF. Turn it ON in OpenAlgo before using --analyzer-confirmed."
        )
    if mode is RunMode.LIVE and status.is_analyzer:
        raise SafetyError(
            "Analyzer Mode is ON. --live-confirm requires Analyzer Mode to be OFF."
        )


def validate_live_ack(
    path: str | Path,
    *,
    today: date,
    strategy_name: str,
) -> AckValidation:
    ack_path = Path(path)
    if not ack_path.exists():
        return AckValidation(
            ok=False,
            reason=f"Live acknowledgement file not found: {ack_path}",
        )
    try:
        text = ack_path.read_text(encoding="utf-8-sig")
    except OSError as exc:
        return AckValidation(ok=False, reason=f"Could not read live acknowledgement file: {exc}")

    fields: dict[str, str] = {}
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if ":" not in line:
            return AckValidation(
                ok=False,
                reason="Live acknowledgement file must use 'Key: Value' lines",
            )
        key, value = line.split(":", 1)
        fields[key.strip().lower()] = value.strip()

    raw_date = fields.get("date", "")
    try:
        ack_date = datetime.strptime(raw_date, "%Y-%m-%d").date()
    except ValueError:
        return AckValidation(
            ok=False,
            reason="Live acknowledgement file needs a Date: YYYY-MM-DD line",
        )
    if ack_date != today:
        return AckValidation(
            ok=False,
            reason=f"Live acknowledgement date {ack_date} is not today ({today})",
            ack_date=ack_date,
        )

    ack_strategy = fields.get("strategy", "")
    if ack_strategy.strip().upper() != strategy_name.strip().upper():
        return AckValidation(
            ok=False,
            reason=(
                "Live acknowledgement strategy does not match STRATEGY_NAME "
                f"({strategy_name})"
            ),
            ack_date=ack_date,
            strategy=ack_strategy,
        )

    capital: float | None = None
    if "capital" in fields:
        try:
            capital = float(fields["capital"].replace(",", "").replace("₹", "").strip())
        except ValueError:
            return AckValidation(
                ok=False,
                reason="Capital in the live acknowledgement file must be numeric",
                ack_date=ack_date,
                strategy=ack_strategy,
            )
        if capital <= 0:
            return AckValidation(
                ok=False,
                reason="Capital in the live acknowledgement file must be positive",
                ack_date=ack_date,
                strategy=ack_strategy,
                capital=capital,
            )

    return AckValidation(
        ok=True,
        reason="Live acknowledgement is valid for today",
        ack_date=ack_date,
        strategy=ack_strategy,
        capital=capital,
    )


def today_ist() -> date:
    return datetime.now(tz=IST).date()


__all__ = [
    "AckValidation",
    "AnalyzerStatus",
    "SafetyError",
    "parse_analyzer_status",
    "resolve_run_mode",
    "today_ist",
    "validate_live_ack",
    "verify_analyzer_for_mode",
]
