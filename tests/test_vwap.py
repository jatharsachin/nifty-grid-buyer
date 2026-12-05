from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path

import pandas as pd
import pytest

from src.config import IST
from src.vwap import (
    Candle,
    FuturesContext,
    SessionVWAP,
    VWAPError,
    build_futures_context,
    compute_session_vwap,
    compute_session_vwap_from_frame,
    compute_vwap_from_records,
)

DATA_FILE = Path(__file__).parent / "data" / "futures_1m.csv"


def _records():
    frame = pd.read_csv(DATA_FILE)
    frame["timestamp"] = pd.to_datetime(frame["timestamp"], utc=True).dt.tz_convert("Asia/Kolkata")
    return frame


def _expected(frame: pd.DataFrame) -> float:
    typical = (frame["high"] + frame["low"] + frame["close"]) / 3.0
    return float((typical * frame["volume"]).sum() / frame["volume"].sum())


def test_compute_session_vwap_from_sample_csv():
    frame = _records()
    records = frame.drop(columns=["timestamp"]).to_dict("records")
    expected = _expected(frame)
    assert compute_session_vwap(records) == pytest.approx(expected)
    assert compute_vwap_from_records(records) == pytest.approx(expected)


def test_compute_session_vwap_from_dataframe_filters_session_and_future():
    frame = _records().set_index("timestamp")
    start = datetime(2026, 1, 5, 9, 15, tzinfo=IST)
    now = datetime(2026, 1, 5, 9, 17, 30, tzinfo=IST)
    value, count = compute_session_vwap_from_frame(frame, session_start=start, now=now)
    expected = _expected(frame.iloc[:3])
    assert count == 3
    assert value == pytest.approx(expected)


def test_dataframe_rejects_naive_timestamps():
    frame = pd.DataFrame(
        {
            "open": [100.0],
            "high": [101.0],
            "low": [99.0],
            "close": [100.0],
            "volume": [10.0],
        },
        index=[pd.Timestamp("2026-01-05 09:15:00")],
    )
    with pytest.raises(VWAPError, match="timezone-aware"):
        compute_session_vwap_from_frame(
            frame,
            session_start=datetime(2026, 1, 5, 9, 15, tzinfo=IST),
            now=datetime(2026, 1, 5, 9, 20, tzinfo=IST),
        )


def test_empty_or_incomplete_candles_are_rejected():
    with pytest.raises(VWAPError):
        compute_session_vwap([])
    with pytest.raises(VWAPError, match="volume"):
        compute_session_vwap([{"open": 1, "high": 2, "low": 1, "close": 2, "volume": 0}])
    with pytest.raises(VWAPError, match="close"):
        compute_session_vwap([Candle(1, 2, 1, 3, 10)])
    with pytest.raises(VWAPError, match="missing"):
        compute_session_vwap([{"open": 1, "high": 2, "low": 1, "volume": 10}])


def test_incremental_session_vwap_matches_batch():
    candles = [
        Candle(100, 102, 99, 101, 10),
        Candle(101, 103, 100, 102, 20),
        Candle(102, 104, 101, 103, 30),
    ]
    incremental = SessionVWAP()
    for candle in candles:
        incremental.add_candle(candle)
    assert incremental.value == pytest.approx(compute_session_vwap(candles))
    assert incremental.candle_count == 3
    assert incremental.total_volume == 60

    incremental.reset()
    with pytest.raises(VWAPError):
        _ = incremental.value


def _minute_frame(start: datetime, count: int, *, base: float = 100.0) -> pd.DataFrame:
    """Build a simple, strictly positive-volume 1-minute futures frame."""

    timestamps = [start + timedelta(minutes=i) for i in range(count)]
    opens = [base + i for i in range(count)]
    return pd.DataFrame(
        {
            "open": opens,
            "high": [value + 2.0 for value in opens],
            "low": [value - 1.0 for value in opens],
            "close": [value + 1.0 for value in opens],
            "volume": [100.0 + i for i in range(count)],
        },
        index=pd.DatetimeIndex(timestamps),
    )


def test_futures_context_aggregates_completed_five_minute_buckets():
    start = datetime(2026, 1, 5, 10, 15, tzinfo=IST)
    frame = _minute_frame(start, 15)
    now = datetime(2026, 1, 5, 10, 30, tzinfo=IST)

    context = build_futures_context(frame, session_start=start, now=now)

    assert isinstance(context, FuturesContext)
    assert context.candles_1m == 15
    assert context.vwap_candles == 15
    assert context.candles_5m == 3
    assert context.last_closed_5m is not None
    assert context.last_closed_5m.timestamp == pd.Timestamp(
        "2026-01-05 10:25", tz="Asia/Kolkata"
    )
    assert context.last_closed_5m.close == pytest.approx(float(frame.iloc[-1]["close"]))
    assert context.last_closed_5m.open == pytest.approx(float(frame.iloc[10]["open"]))
    assert context.last_closed_5m.high == pytest.approx(float(frame.iloc[10:]["high"].max()))
    assert context.last_closed_5m.low == pytest.approx(float(frame.iloc[10:]["low"].min()))
    assert context.last_closed_5m.volume == pytest.approx(float(frame.iloc[10:]["volume"].sum()))
    assert len(context.vwap_5m_history) == 3
    expected = tuple(
        compute_session_vwap(frame.iloc[:count].to_dict("records"))
        for count in (5, 10, 15)
    )
    assert context.vwap_5m_history == pytest.approx(expected)


def test_partial_five_minute_bucket_is_not_completed():
    start = datetime(2026, 1, 5, 10, 15, tzinfo=IST)
    frame = _minute_frame(start, 15)
    now = datetime(2026, 1, 5, 10, 29, 59, tzinfo=IST)

    context = build_futures_context(frame, session_start=start, now=now)

    assert context.candles_1m == 15
    assert context.candles_5m == 2
    assert context.last_closed_5m is not None
    assert context.last_closed_5m.timestamp == pd.Timestamp(
        "2026-01-05 10:20", tz="Asia/Kolkata"
    )
    assert context.last_closed_5m.close == pytest.approx(float(frame.iloc[9]["close"]))
    assert len(context.vwap_5m_history) == 2


def test_zero_volume_rows_are_ignored_and_do_not_create_buckets():
    start = datetime(2026, 1, 5, 10, 15, tzinfo=IST)
    frame = _minute_frame(start, 5)
    frame.iloc[2, frame.columns.get_loc("high")] = 999.0
    frame.iloc[2, frame.columns.get_loc("volume")] = 0.0
    phantom = _minute_frame(datetime(2026, 1, 5, 10, 25, tzinfo=IST), 5)
    phantom["volume"] = 0.0
    frame = pd.concat([frame, phantom])
    now = datetime(2026, 1, 5, 10, 30, tzinfo=IST)

    context = build_futures_context(frame, session_start=start, now=now)

    assert context.candles_1m == 4
    assert context.vwap_candles == 4
    assert context.candles_5m == 1
    assert context.last_closed_5m is not None
    assert context.last_closed_5m.timestamp == pd.Timestamp(
        "2026-01-05 10:15", tz="Asia/Kolkata"
    )
    assert context.last_closed_5m.high == pytest.approx(106.0)
    assert len(context.vwap_5m_history) == 1
    expected, count = compute_session_vwap_from_frame(frame, session_start=start, now=now)
    assert count == 4
    assert context.vwap == pytest.approx(expected)


def test_futures_context_requires_usable_candles():
    start = datetime(2026, 1, 5, 10, 15, tzinfo=IST)
    frame = _minute_frame(start, 3)
    frame["volume"] = 0.0
    now = datetime(2026, 1, 5, 10, 30, tzinfo=IST)

    with pytest.raises(VWAPError, match="positive-volume"):
        build_futures_context(frame, session_start=start, now=now)
    with pytest.raises(VWAPError, match="positive-volume"):
        build_futures_context(frame.iloc[0:0], session_start=start, now=now)


def test_futures_context_rejects_naive_timestamps():
    frame = pd.DataFrame(
        {
            "open": [100.0],
            "high": [101.0],
            "low": [99.0],
            "close": [100.0],
            "volume": [10.0],
        },
        index=[pd.Timestamp("2026-01-05 10:15:00")],
    )

    with pytest.raises(VWAPError, match="timezone-aware"):
        build_futures_context(
            frame,
            session_start=datetime(2026, 1, 5, 9, 15, tzinfo=IST),
            now=datetime(2026, 1, 5, 10, 30, tzinfo=IST),
        )


@pytest.mark.parametrize("frame", [None, [], {"open": [100.0]}])
def test_futures_context_rejects_non_dataframe_input(frame):
    with pytest.raises(VWAPError, match="DataFrame-like"):
        build_futures_context(
            frame,
            session_start=datetime(2026, 1, 5, 9, 15, tzinfo=IST),
            now=datetime(2026, 1, 5, 10, 30, tzinfo=IST),
        )


def test_futures_context_filters_previous_day_and_pre_session_candles():
    frame = pd.DataFrame(
        {
            "open": [100.0, 200.0, 300.0, 400.0],
            "high": [102.0, 202.0, 302.0, 402.0],
            "low": [99.0, 199.0, 299.0, 399.0],
            "close": [101.0, 201.0, 301.0, 401.0],
            "volume": [10.0, 10.0, 10.0, 10.0],
        },
        index=pd.DatetimeIndex(
            [
                datetime(2026, 1, 2, 14, 0, tzinfo=IST),
                datetime(2026, 1, 5, 9, 14, tzinfo=IST),
                datetime(2026, 1, 5, 10, 15, tzinfo=IST),
                datetime(2026, 1, 5, 10, 35, tzinfo=IST),
            ]
        ),
    )

    context = build_futures_context(
        frame,
        session_start=datetime(2026, 1, 5, 9, 15, tzinfo=IST),
        now=datetime(2026, 1, 5, 10, 30, tzinfo=IST),
    )

    assert context.candles_1m == 1
    assert context.vwap_candles == 1
    assert context.vwap == pytest.approx((302.0 + 299.0 + 301.0) / 3.0)
    assert context.candles_5m == 1
    assert context.last_closed_5m is not None
    assert context.last_closed_5m.timestamp == pd.Timestamp(
        "2026-01-05 10:15", tz="Asia/Kolkata"
    )
    assert context.last_closed_5m.close == pytest.approx(301.0)
    assert context.vwap_5m_history == pytest.approx((context.vwap,))


def test_futures_context_vwap_matches_frame_vwap_helper():
    start = datetime(2026, 1, 5, 10, 15, tzinfo=IST)
    frame = _minute_frame(start, 15)

    for now in (
        datetime(2026, 1, 5, 10, 22, 30, tzinfo=IST),
        datetime(2026, 1, 5, 10, 30, tzinfo=IST),
    ):
        expected, count = compute_session_vwap_from_frame(
            frame, session_start=start, now=now
        )
        context = build_futures_context(frame, session_start=start, now=now)
        assert context.vwap == pytest.approx(expected)
        assert context.vwap_candles == count
