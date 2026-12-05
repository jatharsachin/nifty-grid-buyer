from __future__ import annotations

from src.config import RunMode, normalize_run_mode
from src.reconciliation import _intent_matches_mode, reconcile_startup
from tests.helpers import trade_date


class FakeLogger:
    def critical(self, category: str, message: str, **data) -> None:
        pass

    def info(self, category: str, message: str, **data) -> None:
        pass


class FakeStore:
    def __init__(self) -> None:
        self.recorded: list[tuple[str, dict]] = []

    def load_positions(self, open_only: bool = False) -> list:
        return []

    def record_reconciliation(self, status: str, details: dict) -> None:
        self.recorded.append((str(status), dict(details)))


def _reconcile(mode):
    store = FakeStore()
    report = reconcile_startup(
        store=store,
        broker=None,
        execution=None,
        mode=mode,
        trade_date=trade_date(),
        strategy_name="TEST",
        logger=FakeLogger(),
    )
    return store, report


def test_normalize_run_mode_accepts_enum_and_string():
    assert normalize_run_mode(RunMode.LIVE) is RunMode.LIVE
    assert normalize_run_mode("live") is RunMode.LIVE
    assert normalize_run_mode(" Analyzer ") is RunMode.ANALYZER
    assert normalize_run_mode(RunMode.DRY_RUN.value) is RunMode.DRY_RUN


def test_normalize_run_mode_rejects_unknown_values():
    for value in ("paper", "", "LIVE_TRADING", None):
        try:
            normalize_run_mode(value)
        except ValueError as exc:
            assert "Unknown run mode" in str(exc)
        else:  # pragma: no cover - the assertion below is the point
            raise AssertionError(f"{value!r} should be rejected")


def test_reconcile_startup_accepts_a_run_mode_enum():
    store, report = _reconcile(RunMode.DRY_RUN)

    assert report.safe_mode is False
    assert report.details["dry_run"] is True
    assert store.recorded[0][0] == "OK"


def test_reconcile_startup_normalises_the_mode_string():
    _, report = _reconcile("dry_run")

    assert report.details["dry_run"] is True


def test_reconcile_startup_rejects_an_unknown_mode():
    try:
        _reconcile("paper")
    except ValueError as exc:
        assert "Unknown run mode" in str(exc)
    else:  # pragma: no cover
        raise AssertionError("an unknown mode must be rejected consistently")


def test_persisted_intent_mode_compares_against_the_enum():
    assert _intent_matches_mode("live", RunMode.LIVE) is True
    assert _intent_matches_mode(RunMode.ANALYZER, RunMode.ANALYZER) is True
    assert _intent_matches_mode("DRY_RUN", RunMode.LIVE) is False
    # An unknown persisted value is never silently treated as a match.
    assert _intent_matches_mode("garbage", RunMode.LIVE) is False
