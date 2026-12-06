from __future__ import annotations

import sys
from datetime import date, datetime, timedelta

import pytest

from src.backtest.engine import BacktestOptions, _manage, _premium, run_backtest
from src.backtest.models import DayData, MinuteBar
from src.config import IST, StrategyConfig
from src.risk_manager import PositionState
from tests.helpers import settings

DAY = date(2026, 1, 5)
EXPIRY = date(2026, 1, 8)
BASE = datetime(2026, 1, 5, 9, 15, tzinfo=IST)


def _ts(index: int) -> datetime:
    return BASE + timedelta(minutes=index)


def _flat(index: int, price: float, volume: float = 1.0) -> MinuteBar:
    moment = _ts(index)
    return MinuteBar(moment, price, price, price, price, volume)


def _fut_price(index: int) -> float:
    if index < 70:
        return 20000.0
    if index < 75:
        return 20000.0 + 2.0 * (index - 69)  # 10:25-10:29: 20022..20030
    if index == 75:
        return 20010.0  # pullback below the signal candle high
    return 20010.0 + 10.0 * (index - 75)  # crosses 20030 at 10:32


def _option_price(index: int) -> float:
    if index <= 76:
        return 90.0 + 0.1 * index
    if index == 77:
        return 100.0  # entry
    if index == 78:
        return 130.0  # T1
    return 90.0  # trailing stop


def _trading_day() -> DayData:
    day = DayData(trade_date=DAY, option_expiry=EXPIRY, lot_size=75)
    for index in range(0, 90):
        day.fut.append(_flat(index, _fut_price(index), volume=1000.0))
        day.spot.append(_flat(index, 20090.0))
        day.vix.append(_flat(index, 13.0))
        day.options.setdefault((20100.0, "CE"), []).append(
            _flat(index, _option_price(index))
        )
    return day


def _quiet_day() -> DayData:
    day = DayData(trade_date=DAY, option_expiry=EXPIRY, lot_size=75)
    for index in range(0, 90):
        day.fut.append(_flat(index, 20000.0, volume=1000.0))
        day.spot.append(_flat(index, 20090.0))
        day.vix.append(_flat(index, 13.0))
        day.options.setdefault((20100.0, "CE"), []).append(_flat(index, 100.0))
    return day


def test_tiny_day_arms_breaks_out_hits_t1_then_trailing_sl():
    result = run_backtest([_trading_day()], settings())

    assert len(result.trades) == 1
    trade = result.trades[0]
    assert trade.direction == "CE"
    assert trade.strike == 20100.0
    assert trade.premium_source == "real"
    assert "T1" in trade.stages
    assert trade.exit_reason == "stop_loss"
    assert trade.entry_time == _ts(76)
    assert trade.exit_time == _ts(79)
    assert trade.gross_pnl > 0  # T1 profit outweighed the runner loss
    assert trade.net_pnl < trade.gross_pnl  # costs were applied
    assert trade.costs == pytest.approx(25.0 * 3)  # entry + T1 + trailing SL
    assert trade.charges > 0
    assert result.days[0].trades[0].score >= 2


def test_no_setup_day_has_no_trades():
    result = run_backtest([_quiet_day()], settings())

    assert result.trades == []
    assert result.summary["zero_trade_days"] == 1
    assert result.summary["trades"] == 0


def test_synthetic_premium_is_positive_and_finite():
    day = DayData(trade_date=DAY, option_expiry=EXPIRY, lot_size=75)
    history: dict[tuple[float, str], list] = {}
    values = _premium(day, (20100.0, "CE"), _ts(30), 20100.0, 13.0, EXPIRY, history)
    assert values is not None
    ltp, source, bid, ask, vwap = values
    assert source == "synthetic"
    assert ltp > 0 and ltp == ltp and ltp != float("inf")
    assert vwap > 0 and vwap == vwap and vwap != float("inf")
    assert bid is None and ask is None


def test_sl_wins_over_target_inside_one_candle():
    day = DayData(trade_date=DAY, option_expiry=EXPIRY, lot_size=75)
    index = 10
    day.options[(20100.0, "CE")] = [
        MinuteBar(_ts(index), 100.0, 130.0, 79.0, 120.0, 1.0)
    ]
    state = PositionState(
        symbol="NIFTY08JAN2620100CE",
        direction="CE",
        entry_price=100.0,
        initial_lots=4,
        remaining_lots=4,
        lot_size=75,
        entry_time=_ts(0),
        active_sl=80.0,
        status="OPEN",
    )
    meta = {
        "key": (20100.0, "CE"),
        "premium_source": "real",
        "entry_time": _ts(0),
        "entry_price": 100.0,
        "score": 2,
        "points": {},
        "assumed_spread": False,
        "exit_price": 100.0,
        "last_price": 100.0,
        "exit_time": None,
        "orders": 1,
        "turnover": 400 * 100.0,
        "exit_actions": [],
    }

    planned, exit_price = _manage(
        state, meta, day, _ts(index), EXPIRY, 13.0, settings(), {}
    )

    assert exit_price is not None
    assert planned.exit_reason == "stop_loss"
    assert planned.t1_done is False  # the target was never processed
    assert [action.stage for action in meta["exit_actions"]] == ["SL"]


def test_backtest_never_imports_execution():
    import subprocess
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    script = (
        "import src.backtest.engine, src.backtest.run, src.backtest.replay, "
        "src.backtest.download; import sys; "
        "print('src.execution' in sys.modules or 'execution' in sys.modules)"
    )
    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=root,
        capture_output=True,
        text=True,
        check=True,
    )
    assert result.stdout.strip() == "False"


def test_expiry_day_uses_the_one_trade_limit():
    day = _trading_day()
    day.option_expiry = DAY  # selected option expires today
    config = StrategyConfig(skip_expiry_day=False)

    result = run_backtest([day], config)

    assert len(result.trades) == 1
    assert result.summary["trading_days"] == 1
