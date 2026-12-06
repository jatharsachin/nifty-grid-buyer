from __future__ import annotations

from datetime import date

import pandas as pd

from src.backtest.download import download_range
from src.backtest.models import DayData, MinuteBar
from src.backtest.recorder import MarketDataRecorder
from src.backtest.replay import load_recording_day
from src.backtest.engine import BacktestOptions, run_backtest
from src.config import IST
from src.instruments import ExpiryChoice, InstrumentSpec
from tests.helpers import settings
from tests.test_backtest import DAY, EXPIRY, _trading_day, _ts


class FakeLogger:
    def __init__(self) -> None:
        self.events: list[tuple[str, str, str, dict]] = []

    def warning(self, category: str, message: str, **data) -> None:
        self.events.append(("WARNING", category, str(message), dict(data)))

    def info(self, category: str, message: str, **data) -> None:
        self.events.append(("INFO", category, str(message), dict(data)))


# ------------------------------------------------------------------ recorder
def _record_day(recorder: MarketDataRecorder, day: DayData) -> None:
    for bar in day.fut:
        recorder.record_tick(
            symbol="NIFTY05JAN26FUT", exchange="NFO", ltp=bar.close,
            timestamp=bar.timestamp, kind="fut", source="ws",
        )
    for bar in day.spot:
        recorder.record_tick(
            symbol="NIFTY", exchange="NSE_INDEX", ltp=bar.close,
            timestamp=bar.timestamp, kind="spot", source="ws",
        )
    for bar in day.vix:
        recorder.record_tick(
            symbol="INDIAVIX", exchange="NSE_INDEX", ltp=bar.close,
            timestamp=bar.timestamp, kind="vix", source="rest",
        )
    for (strike, option_type), bars in day.options.items():
        for bar in bars:
            recorder.record_tick(
                symbol=f"NIFTY08JAN26{int(strike)}{option_type}",
                exchange="NFO",
                ltp=bar.close,
                timestamp=bar.timestamp,
                kind="option",
                strike=strike,
                option_type=option_type,
                bid=bar.bid,
                ask=bar.ask,
                source="chain",
            )


def test_recorder_writes_ticks_oi_and_iv(tmp_path):
    recorder = MarketDataRecorder(tmp_path / "recordings", logger=FakeLogger())
    recorder.record_tick(
        symbol="NIFTY05JAN26FUT", exchange="NFO", ltp=20010.0,
        timestamp=_ts(0), kind="fut", source="ws", bid=20009.5, ask=20010.5,
    )
    recorder.record_iv("NIFTY08JAN2620100CE", 0.14, at=_ts(0))

    directory = tmp_path / "recordings" / DAY.isoformat()
    ticks = (directory / "ticks.csv").read_text(encoding="utf-8").splitlines()
    assert ticks[0].startswith("timestamp,symbol,exchange")
    assert "NIFTY05JAN26FUT" in ticks[1]
    iv = (directory / "iv.csv").read_text(encoding="utf-8").splitlines()
    assert "NIFTY08JAN2620100CE" in iv[1]


def test_recorder_write_failure_does_not_raise(tmp_path):
    blocker = tmp_path / "blocked"
    blocker.write_text("not a directory", encoding="utf-8")
    logger = FakeLogger()
    recorder = MarketDataRecorder(blocker / "recordings", logger=logger)

    recorder.record_tick(symbol="NIFTY05JAN26FUT", exchange="NFO", ltp=20000.0)
    recorder.record_iv("NIFTY08JAN2620100CE", 0.14)

    assert any(event[2].startswith("Market-data recording failed") for event in logger.events)


# -------------------------------------------------------------------- replay
def test_replay_round_trip_reproduces_the_live_decisions(tmp_path):
    day = _trading_day()
    recorder = MarketDataRecorder(tmp_path / "recordings", logger=FakeLogger())
    _record_day(recorder, day)

    loaded = load_recording_day(tmp_path / "recordings", DAY)

    assert loaded is not None
    assert loaded.option_expiry == EXPIRY
    assert [bar.close for bar in loaded.fut] == [bar.close for bar in day.fut]
    assert [bar.close for bar in loaded.spot] == [bar.close for bar in day.spot]
    assert loaded.options.keys() == day.options.keys()
    assert [bar.close for bar in loaded.options[(20100.0, "CE")]] == [
        bar.close for bar in day.options[(20100.0, "CE")]
    ]

    original = run_backtest([day], settings())
    # Recordings carry no lot size; supply the current master value so both
    # runs use the same contract size and the comparison stays about replay.
    replayed = run_backtest(
        [loaded], settings(), options=BacktestOptions(current_master_lot_size=75)
    )

    assert len(original.trades) == len(replayed.trades) == 1
    first, second = original.trades[0], replayed.trades[0]
    assert (first.direction, first.entry_time, first.exit_time, first.exit_reason) == (
        second.direction, second.entry_time, second.exit_time, second.exit_reason
    )
    assert first.stages == second.stages
    assert first.net_pnl == second.net_pnl


def test_replay_recovers_oi_and_iv_samples(tmp_path):
    from src.oi_tracker import StrikeOI
    from src.oi_tracker import OISnapshot

    recorder = MarketDataRecorder(tmp_path / "recordings", logger=FakeLogger())
    recorder.record_tick(
        symbol="NIFTY05JAN26FUT", exchange="NFO", ltp=20000.0, timestamp=_ts(0),
        kind="fut", source="ws",
    )
    snapshot = OISnapshot(
        timestamp=_ts(0),
        atm_strike=20000.0,
        strikes=(StrikeOI(20000.0, 1200.0, 900.0),),
        total_ce_oi=1200.0,
        total_pe_oi=900.0,
    )
    recorder.record_oi(snapshot)
    recorder.record_iv("NIFTY08JAN2620100CE", 0.13, at=_ts(0))

    loaded = load_recording_day(tmp_path / "recordings", DAY)

    assert loaded is not None
    assert len(loaded.oi_polls) == 1
    moment, strikes, atm = loaded.oi_polls[0]
    assert moment == _ts(0)
    assert atm == 20000.0
    assert strikes[0].ce_oi == 1200.0 and strikes[0].pe_oi == 900.0
    assert loaded.iv_samples == [(_ts(0), "NIFTY08JAN2620100CE", 0.13)]


# ---------------------------------------------------------------- downloader
class FakeHistoryClient:
    def __init__(self, frames: dict) -> None:
        self.frames = frames
        self.calls: list[tuple[str, str]] = []

    def history(self, *, symbol, exchange, interval, start_date, end_date):
        self.calls.append((symbol, exchange))
        value = self.frames.get((symbol, exchange))
        if value is None:
            raise RuntimeError("no data for expired contract")
        if isinstance(value, Exception):
            raise value
        return value


class FakeMaster:
    def nearest_future(self, trade_date):
        return InstrumentSpec(
            symbol="NIFTY05JAN26FUT", exchange="NFO", name="NIFTY",
            instrument_type="FUT", lot_size=75, tick_size=0.05,
        )

    def choose_option_expiry(self, trade_date, *, skip_expiry_day, allow_expiry_day_roll):
        return ExpiryChoice(EXPIRY, False, False, False, "")

    def infer_strike_step(self, expiry, reference):
        return 50.0

    def find_option(self, expiry, strike, option_type):
        return InstrumentSpec(
            symbol=f"NIFTY08JAN26{int(strike)}{option_type}", exchange="NFO",
            name="NIFTY", instrument_type=option_type, lot_size=75,
            tick_size=0.05, expiry=expiry, strike=strike,
        )


def _frame() -> pd.DataFrame:
    index = pd.DatetimeIndex(
        [pd.Timestamp("2026-01-05 09:15:00+05:30"), pd.Timestamp("2026-01-05 09:16:00+05:30")]
    )
    return pd.DataFrame(
        {
            "open": [100.0, 101.0],
            "high": [101.0, 102.0],
            "low": [99.0, 100.0],
            "close": [100.5, 101.5],
            "volume": [1000.0, 1200.0],
        },
        index=index,
    )


def test_downloader_caches_series_records_missing_options_and_skips_cached(tmp_path):
    client = FakeHistoryClient(
        {
            ("NIFTY05JAN26FUT", "NFO"): _frame(),
            ("NIFTY", "NSE_INDEX"): _frame(),
            ("INDIAVIX", "NSE_INDEX"): _frame(),
        }
    )
    data_dir = tmp_path / "data"

    coverage = download_range(
        client=client,
        master=FakeMaster(),
        start=DAY,
        end=DAY,
        data_dir=data_dir,
        sleep=lambda seconds: None,
    )

    directory = data_dir / DAY.isoformat()
    assert (directory / "fut.csv").exists()
    assert (directory / "spot.csv").exists()
    assert (directory / "vix.csv").exists()
    assert coverage[DAY.isoformat()]["series"]["options"] == "option_history_unavailable"
    calls = len(client.calls)

    download_range(
        client=client,
        master=FakeMaster(),
        start=DAY,
        end=DAY,
        data_dir=data_dir,
        sleep=lambda seconds: None,
    )
    assert len(client.calls) == calls  # cached date was skipped


def test_downloader_retries_with_backoff(tmp_path):
    sleeps: list[float] = []
    attempts = {"count": 0}

    class FlakyClient(FakeHistoryClient):
        def history(self, *, symbol, exchange, interval, start_date, end_date):
            attempts["count"] += 1
            if attempts["count"] == 1:
                raise RuntimeError("temporary")
            return _frame()

    client = FlakyClient({("NIFTY05JAN26FUT", "NFO"): _frame()})
    download_range(
        client=client,
        master=FakeMaster(),
        start=DAY,
        end=DAY,
        data_dir=tmp_path / "data",
        sleep=sleeps.append,
    )

    assert attempts["count"] >= 2
    assert sleeps == [2.0]

# ---------------------------------------------- downloader error handling
class NoDataClient:
    def __init__(self, message: str = "No data available for the specified period") -> None:
        self.message = message
        self.calls = 0

    def history(self, **kwargs):
        self.calls += 1
        raise RuntimeError(self.message)


def _download(client, master, tmp_path, sleep_list=None, start=DAY):
    return download_range(
        client=client,
        master=master,
        start=start,
        end=start,
        data_dir=tmp_path / "data",
        sleep=(sleep_list.append if sleep_list is not None else (lambda seconds: None)),
    )


def test_weekend_dates_make_no_history_call(tmp_path):
    client = FakeHistoryClient({})

    coverage = download_range(
        client=client,
        master=FakeMaster(),
        start=date(2026, 12, 5),
        end=date(2026, 12, 6),
        data_dir=tmp_path / "data",
        sleep=lambda seconds: None,
    )

    assert client.calls == []
    assert set(coverage) == {"2026-12-05", "2026-12-06"}
    assert all(entry.get("market_closed") for entry in coverage.values())


def test_no_data_is_not_retried(tmp_path):
    client = NoDataClient()
    sleeps: list[float] = []

    coverage = _download(client, FakeMaster(), tmp_path, sleeps)

    assert sleeps == []
    assert client.calls == 3  # fut, spot, vix - each once, options have no spot
    entry = coverage[DAY.isoformat()]
    assert entry["market_closed"] is True
    assert "No data available" in " ".join(entry["notes"])


def test_non_retryable_broker_errors_are_not_retried(tmp_path):
    client = NoDataClient("Invalid symbol")
    sleeps: list[float] = []

    coverage = _download(client, FakeMaster(), tmp_path, sleeps)

    assert sleeps == []
    assert client.calls == 3
    entry = coverage[DAY.isoformat()]
    assert entry["series"]["fut"] == "fut_unavailable"
    assert "Invalid symbol" in " ".join(entry["notes"])


def test_retryable_errors_back_off_at_most_three_tries(tmp_path):
    class Flaky:
        def __init__(self):
            self.calls = 0

        def history(self, **kwargs):
            self.calls += 1
            raise RuntimeError("connection timeout")

    client = Flaky()
    sleeps: list[float] = []

    _download(client, FakeMaster(), tmp_path, sleeps)

    # 3 tries for fut, spot and vix: two backoff sleeps each (2s, 4s).
    assert sleeps == [2.0, 4.0, 2.0, 4.0, 2.0, 4.0]


def test_proxy_fut_is_used_when_the_nearest_contract_has_no_history(tmp_path):
    def contract(symbol):
        return InstrumentSpec(
            symbol=symbol, exchange="NFO", name=f"NIFTY {symbol}", instrument_type="FUT",
            lot_size=65, tick_size=0.1,
        )

    class ProxyMaster(FakeMaster):
        def nearest_future(self, trade_date):
            return contract("NIFTY01JAN26FUT")

        def nifty_futures(self, today):
            return [contract("NIFTY01JAN26FUT"), contract("NIFTY05FEB26FUT")]

    class ProxyClient(FakeHistoryClient):
        def history(self, *, symbol, exchange, interval, start_date, end_date):
            self.calls.append((symbol, exchange))
            if symbol == "NIFTY01JAN26FUT":
                raise RuntimeError("No data available for the specified period")
            return _frame()

    coverage = _download(ProxyClient({}), ProxyMaster(), tmp_path)

    entry = coverage[DAY.isoformat()]
    assert entry["series"]["fut"] == "ok"
    assert entry["fut_proxy"] == "NIFTY05FEB26FUT"
    assert (tmp_path / "data" / DAY.isoformat() / "fut.csv").exists()


def test_backtest_summary_counts_proxy_and_missing_fut_days(tmp_path):
    from src.backtest.engine import run_backtest
    from src.backtest.report import write_report

    proxy_day = _trading_day()
    proxy_day.fut_proxy = "NIFTY05FEB26FUT"
    missing_day = DayData(trade_date=DAY.replace(day=6))
    result = run_backtest([proxy_day, missing_day], settings())

    assert result.summary["fut_proxy_days"] == 1
    assert result.summary["no_fut_days"] == 1
    assert "by_premium_source" in result.summary  # real/synthetic split kept

    _, md_path = write_report(
        result, start=DAY, end=DAY, output_dir=tmp_path / "report"
    )
    markdown = md_path.read_text(encoding="utf-8")
    assert "fut_proxy_days" in markdown
    assert "no_fut_days" in markdown
    assert "PCR and writer-trap not tested" in markdown
