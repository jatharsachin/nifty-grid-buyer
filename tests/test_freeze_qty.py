from __future__ import annotations

from src.app import NiftyGridBuyerApp
from src.instruments import InstrumentSpec
from src.system_utils import chunk_quantity
from tests.helpers import settings


class FakeLogger:
    def __init__(self) -> None:
        self.events: list[tuple[str, str, str, dict]] = []

    def _record(self, level: str, category: str, message: str, **data) -> None:
        self.events.append((level, category, str(message), dict(data)))

    def info(self, category: str, message: str, **data) -> None:
        self._record("INFO", category, message, **data)

    def warning(self, category: str, message: str, **data) -> None:
        self._record("WARNING", category, message, **data)

    def error(self, category: str, message: str, **data) -> None:
        self._record("ERROR", category, message, **data)

    def critical(self, category: str, message: str, **data) -> None:
        self._record("CRITICAL", category, message, **data)


class FakeClient:
    def __init__(self, details: dict | None = None, rows: list | None = None) -> None:
        self.details = details or {}
        self.rows = rows or []

    def symbol_details(self, symbol: str, exchange: str) -> dict:
        return dict(self.details)

    def search(self, symbol: str, exchange: str) -> list:
        return list(self.rows)


def _app(client: FakeClient):
    app = NiftyGridBuyerApp.__new__(NiftyGridBuyerApp)
    app._freeze_cache = {}
    app._freeze_fallback_warned = False
    app.client = client
    app.logger = FakeLogger()
    app.settings = settings()
    return app


def _instrument(freeze: int | None = None) -> InstrumentSpec:
    return InstrumentSpec(
        symbol="NIFTY05JAN2620100CE",
        exchange="NFO",
        name="NIFTY",
        instrument_type="CE",
        lot_size=75,
        tick_size=0.05,
        freeze_qty=freeze,
    )


def test_freeze_qty_present_from_instrument_data():
    app = _app(FakeClient())
    assert app._freeze_for(_instrument(freeze=1200)) == 1200
    assert app._freeze_cache["NIFTY05JAN2620100CE"] == 1200
    assert app.logger.events == []


def test_missing_freeze_uses_fallback_warns_once_and_does_not_block():
    app = _app(FakeClient())
    instrument = _instrument()
    assert app._freeze_for(instrument) == 1800
    # A second lookup must not repeat the once-per-day warning.
    assert app._freeze_for(instrument) == 1800
    warnings = [event for event in app.logger.events if "using configured fallback" in event[2]]
    assert len(warnings) == 1
    # Slicing still works with the fallback: entry is not blocked by itself.
    assert chunk_quantity(9 * 75, 1800, 75) == [675]


def test_freeze_qty_from_symbol_details_when_master_is_missing():
    app = _app(FakeClient(details={"freeze_qty": 900}))
    assert app._freeze_for(_instrument()) == 900


def test_freeze_qty_from_search_rows_when_details_are_missing():
    app = _app(
        FakeClient(rows=[{"symbol": "NIFTY05JAN2620100CE", "freeze_qty": 600}])
    )
    assert app._freeze_for(_instrument()) == 600


def test_fallback_not_a_multiple_of_lot_size_is_rounded_down():
    app = _app(FakeClient())
    app.settings = settings(fallback_freeze_qty_nifty=1825)
    assert app._freeze_for(_instrument()) == 1800
    notes = [event for event in app.logger.events if "rounded down" in event[2]]
    assert len(notes) == 1
