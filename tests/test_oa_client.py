from __future__ import annotations

from types import SimpleNamespace

import pandas as pd
import pytest

from src.config import AppConfig, EnvConfig, RunMode, StrategyConfig
from src.main import build_pre_order_check
from src.oa_client import (
    AnalyzerStatusUnavailable,
    OpenAlgoClient,
    OpenAlgoError,
)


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


class FakeApi:
    """A stand-in SDK object with only the methods a test provides."""

    def __init__(self, **methods) -> None:
        for name, value in methods.items():
            setattr(self, name, value)


def _client(api: FakeApi, *, sleep=None) -> OpenAlgoClient:
    return OpenAlgoClient(
        api_key="test-secret-key",
        host="http://127.0.0.1:5000",
        ws_url="ws://127.0.0.1:8765",
        strategy_name="TEST",
        logger=FakeLogger(),
        sdk_api=api,
        sleep=sleep,
    )


def _config(tmp_path) -> AppConfig:
    env = EnvConfig(
        api_key="test-secret-key",
        host="http://127.0.0.1:5000",
        ws_url="ws://127.0.0.1:8765",
        strategy_name="TEST",
        project_root=tmp_path,
        db_path=tmp_path / "state.db",
        journal_path=tmp_path / "journal.csv",
        log_path=tmp_path / "log.jsonl",
        live_ack_path=tmp_path / "LIVE_TRADING_ACK.txt",
    )
    return AppConfig(env=env, strategy=StrategyConfig())


# ------------------------------------------------------------- analyzer status
def test_analyzer_resolver_reads_on_and_off():
    on = _client(FakeApi(analyzerstatus=lambda: {"status": "success", "data": {"analyze_mode": True}}))
    off = _client(FakeApi(analyzerstatus=lambda: {"status": "success", "data": {"analyze_mode": False}}))

    assert on.get_analyzer_mode().is_analyzer_on is True
    assert off.get_analyzer_mode().is_analyzer_on is False
    assert off.get_analyzer_mode().raw_keys == ("data", "status")


def test_analyzer_resolver_accepts_mode_strings_and_numeric_flags():
    for payload, expected in (
        ({"data": {"mode": "analyze"}}, True),
        ({"data": {"mode": "live"}}, False),
        ({"data": {"analyze_mode": "ON"}}, True),
        ({"data": {"analyze_mode": "OFF"}}, False),
        ({"data": {"analyze_mode": 1}}, True),
        ({"data": {"analyze_mode": 0}}, False),
        ({"analyzer": "true"}, True),
        ({"analyzer": "false"}, False),
    ):
        status = _client(FakeApi(analyzer=lambda: payload)).get_analyzer_mode()
        assert status.is_analyzer_on is expected, payload


def test_analyzer_resolver_uses_the_first_available_method():
    api = FakeApi(
        analyzer=lambda: {"data": {"analyze_mode": True}},
        analyzerstatus=lambda: {"data": {"analyze_mode": False}},
    )
    assert _client(api).get_analyzer_mode().is_analyzer_on is True


def test_missing_analyzer_method_raises():
    with pytest.raises(AnalyzerStatusUnavailable):
        _client(FakeApi()).get_analyzer_mode()


def test_unparseable_analyzer_payload_raises_with_safe_keys_only():
    client = _client(FakeApi(analyzerstatus=lambda: {"status": "success", "data": {"mode": "weird"}}))
    with pytest.raises(AnalyzerStatusUnavailable) as excinfo:
        client.get_analyzer_mode()
    message = str(excinfo.value)
    assert "data" in message and "status" in message
    assert "weird" not in message
    assert "test-secret-key" not in message


@pytest.mark.parametrize("mode", [RunMode.ANALYZER, RunMode.LIVE])
def test_pre_order_check_blocks_when_analyzer_status_is_unavailable(tmp_path, mode):
    client = _client(FakeApi())
    check = build_pre_order_check(config=_config(tmp_path), mode=mode, client=client)

    with pytest.raises(AnalyzerStatusUnavailable):
        check(SimpleNamespace(purpose="ENTRY"))


@pytest.mark.parametrize("mode", [RunMode.ANALYZER, RunMode.LIVE])
def test_pre_order_check_blocks_on_unparseable_payload(tmp_path, mode):
    client = _client(FakeApi(analyzerstatus=lambda: {"status": "success", "data": {"mode": "weird"}}))
    check = build_pre_order_check(config=_config(tmp_path), mode=mode, client=client)

    with pytest.raises(AnalyzerStatusUnavailable):
        check(SimpleNamespace(purpose="ENTRY"))


def test_pre_order_check_passes_in_analyzer_mode_when_analyzer_is_on(tmp_path):
    client = _client(FakeApi(analyzerstatus=lambda: {"data": {"analyze_mode": True}}))
    check = build_pre_order_check(
        config=_config(tmp_path), mode=RunMode.ANALYZER, client=client
    )
    check(SimpleNamespace(purpose="ENTRY"))


# ---------------------------------------------------------------- rate limits
def test_rate_limited_read_call_backs_off_and_marks_data_stale():
    calls = {"count": 0}
    sleeps: list[float] = []

    def quotes(*, symbol, exchange):
        calls["count"] += 1
        if calls["count"] <= 2:
            raise RuntimeError("429 Too Many Requests")
        return {"status": "success", "data": {"ltp": 100.0}}

    client = _client(FakeApi(quotes=quotes), sleep=sleeps.append)

    response = client._call("quotes", symbol="NIFTY", exchange="NSE_INDEX")

    assert response["status"] == "success"
    assert sleeps == [2.0, 4.0]
    assert any("data stays stale" in event[2] for event in client.logger.events)


def test_rate_limited_error_payload_retries_then_raises():
    sleeps: list[float] = []

    def quotes(*, symbol, exchange):
        return {"status": "error", "message": "Rate limit exceeded", "error_type": "rate_limit"}

    client = _client(FakeApi(quotes=quotes), sleep=sleeps.append)

    with pytest.raises(OpenAlgoError):
        client._call("quotes", symbol="NIFTY", exchange="NSE_INDEX")

    assert sleeps == [2.0, 4.0, 8.0]


def test_order_mutating_call_is_never_retried_after_rate_limit():
    sleeps: list[float] = []
    calls = {"count": 0}

    def placeorder(**kwargs):
        calls["count"] += 1
        raise RuntimeError("429 Too Many Requests")

    client = _client(FakeApi(placeorder=placeorder), sleep=sleeps.append)

    with pytest.raises(OpenAlgoError):
        client._call(
            "placeorder",
            symbol="NIFTY05JAN2620100CE",
            action="BUY",
            exchange="NFO",
            quantity=75,
            price_type="LIMIT",
            product="MIS",
            price="120.5",
        )

    assert sleeps == []
    assert calls["count"] == 1

# ------------------------------------------------- SDK response shapes
_ROWS = [{"symbol": "NIFTY05JAN26FUT", "lotsize": 75}]
_FRAME = pd.DataFrame(_ROWS)
_CSV = "symbol,lotsize\nNIFTY05JAN26FUT,75\n"


def _instruments(result):
    return _client(FakeApi(instruments=lambda **kwargs: result)).instruments("NFO")


def _history(result):
    client = _client(FakeApi(history=lambda **kwargs: result))
    return client.history("NIFTY05JAN26FUT", "NFO", "1m", "2026-01-05", "2026-01-05")


@pytest.mark.parametrize("result", [_FRAME, _ROWS, {"status": "success", "data": _ROWS}, _CSV])
def test_instruments_returns_a_dataframe_for_every_shape(result):
    frame = _instruments(result)
    assert isinstance(frame, pd.DataFrame)
    assert list(frame["symbol"]) == ["NIFTY05JAN26FUT"]
    assert int(frame["lotsize"].iloc[0]) == 75


@pytest.mark.parametrize("result", [_FRAME, _ROWS, {"status": "success", "data": _ROWS}, _CSV])
def test_history_returns_a_dataframe_for_every_shape(result):
    frame = _history(result)
    assert isinstance(frame, pd.DataFrame)
    assert list(frame["symbol"]) == ["NIFTY05JAN26FUT"]


def test_instruments_error_dict_raises_with_safe_information_only():
    with pytest.raises(OpenAlgoError) as excinfo:
        _instruments(
            {"status": "error", "message": "Invalid API key", "error_type": "auth"}
        )
    message = str(excinfo.value)
    assert "Invalid API key" in message
    assert "test-secret-key" not in message


def test_instruments_none_and_empty_raise():
    with pytest.raises(OpenAlgoError):
        _instruments(None)
    with pytest.raises(OpenAlgoError):
        _instruments(pd.DataFrame())


def test_history_error_dict_raises():
    with pytest.raises(OpenAlgoError):
        _history({"status": "error", "message": "No data", "error_type": "no_data"})


def test_history_none_raises():
    with pytest.raises(OpenAlgoError):
        _history(None)
