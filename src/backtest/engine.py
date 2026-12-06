"""Offline backtest engine.

It replays cached minute data through the same pure modules as live:
``vwap``, ``vix_filter``, ``strike_selector``, ``oi_tracker``,
``entry_engine``, ``risk_manager`` and ``greeks``.  It never imports
``src.execution`` and never calls an order-mutating SDK method.
"""

from __future__ import annotations

import math
from collections import Counter
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import Any, Callable, Iterable, Sequence

import pandas as pd

from ..config import IST, StrategyConfig, ensure_ist
from ..entry_engine import (
    EntryAccount,
    EntryEngine,
    EntryMarket,
    FutCandle,
    OptionCandidate,
)
from ..greeks import GreeksError, black76_price, time_to_expiry
from ..oi_tracker import OITracker
from ..risk_manager import ActionType, PositionState, RiskAction, process_tick
from ..strike_selector import calculate_atm_strike
from ..system_utils import round_to_tick
from ..vix_filter import classify_vix
from ..vwap import VWAPError, build_futures_context, compute_session_vwap
from .models import (
    BacktestResult,
    DayData,
    DayResult,
    MinuteBar,
    TradeRecord,
    UnavailableOI,
)

EXIT_SLIPPAGE_PCT = 0.005


@dataclass
class BacktestOptions:
    lot_size: int = 65
    tick_size: float = 0.05
    strike_step: float = 50.0
    cost_per_order: float = 25.0
    charges_pct: float = 0.001
    entry_buffer_pct: float = 0.015
    # Lot size of the currently listed NIFTY options, when known from the
    # instrument master. Used only when a date has no lot size of its own.
    current_master_lot_size: int | None = None
    warn: Callable[[str], None] | None = None


def resolve_lot_size(
    *,
    date_master_lot: int | None,
    current_master_lot: int | None,
    fallback: int,
) -> tuple[int, str]:
    """Instrument master first, BACKTEST_LOT_SIZE only as the last resort."""

    if date_master_lot is not None and int(date_master_lot) > 0:
        return int(date_master_lot), "instrument_master_date"
    if current_master_lot is not None and int(current_master_lot) > 0:
        return int(current_master_lot), "instrument_master_current"
    return int(fallback), "BACKTEST_LOT_SIZE"


def run_backtest(
    days: Iterable[DayData],
    strategy: StrategyConfig,
    *,
    options: BacktestOptions | None = None,
    progress: Callable[[int, int, DayResult], None] | None = None,
) -> BacktestResult:
    opts = options or BacktestOptions()
    ordered = sorted(days, key=lambda item: item.trade_date)
    total = len(ordered)
    day_results: list[DayResult] = []
    trades: list[TradeRecord] = []
    sources: Counter[str] = Counter()
    lot_sources: Counter[str] = Counter()
    for index, day in enumerate(ordered, start=1):
        result = _run_day(day, strategy, opts)
        day_results.append(result)
        trades.extend(result.trades)
        if result.has_fut and result.lot_size_source:
            lot_sources[result.lot_size_source] += 1
        for trade in result.trades:
            sources[trade.premium_source] += 1
        if progress is not None:
            progress(index, total, result)
    summary = _summarise(trades, day_results)
    summary["lot_size_sources"] = dict(lot_sources)
    return BacktestResult(
        trades=trades,
        days=day_results,
        summary=summary,
        premium_sources=dict(sources),
    )


def _run_day(day: DayData, strategy: StrategyConfig, opts: BacktestOptions) -> DayResult:
    result = DayResult(
        trade_date=day.trade_date, has_fut=day.has_data, fut_proxy=day.fut_proxy
    )
    fut = sorted(day.fut, key=lambda bar: bar.timestamp)
    if not fut:
        return result
    expiry = day.option_expiry or (day.trade_date + timedelta(days=2))
    is_expiry_day = expiry == day.trade_date
    lot_size, lot_source = resolve_lot_size(
        date_master_lot=day.lot_size,
        current_master_lot=opts.current_master_lot_size,
        fallback=opts.lot_size,
    )
    result.lot_size_source = lot_source
    if lot_source == "BACKTEST_LOT_SIZE" and opts.warn is not None:
        opts.warn(
            f"lot size unknown for {day.trade_date}; using BACKTEST_LOT_SIZE={lot_size}"
        )
    engine = EntryEngine(strategy)
    oi: Any = UnavailableOI()
    oi_index = 0
    if day.oi_polls:
        oi = OITracker()
    iv_index = 0
    spot = sorted(day.spot, key=lambda bar: bar.timestamp)
    vix = sorted(day.vix, key=lambda bar: bar.timestamp)
    session_start = datetime.combine(day.trade_date, time(9, 15)).astimezone(IST)
    synthetic_history: dict[tuple[float, str], list[float]] = {}

    state: PositionState | None = None
    entry_meta: dict[str, Any] | None = None
    day_trades = 0
    day_losses = 0
    day_realized = 0.0
    day_kill = False

    for index, bar in enumerate(fut):
        now = bar.timestamp
        while oi_index < len(day.oi_polls) and day.oi_polls[oi_index][0] <= now:
            poll_at, strikes, oi_spot = day.oi_polls[oi_index]
            oi.add_snapshot(list(strikes), oi_spot, poll_at)
            oi_index += 1
        while iv_index < len(day.iv_samples) and day.iv_samples[iv_index][0] <= now:
            sample_at, symbol, value = day.iv_samples[iv_index]
            engine.observe_iv(symbol, value, sample_at)
            iv_index += 1

        frame = _fut_frame(fut[: index + 1])
        try:
            context = build_futures_context(frame, session_start=session_start, now=now)
        except VWAPError:
            continue
        vix_bar = _last_at(vix, now)
        spot_bar = _last_at(spot, now)
        fut_close = float(bar.close)
        vix_value = float(vix_bar.close) if vix_bar is not None else None
        spot_value = float(spot_bar.close) if spot_bar is not None else 0.0

        if state is not None and entry_meta is not None:
            state, closed = _manage(
                state,
                entry_meta,
                day,
                now,
                expiry,
                vix_value,
                strategy,
                synthetic_history,
            )
            if closed is not None:
                trade = _build_trade(
                    state, entry_meta, closed, strategy, opts, day.trade_date
                )
                result.trades.append(trade)
                day_realized += trade.gross_pnl
                if trade.gross_pnl < 0:
                    day_losses += 1
                if state.kill_switch:
                    day_kill = True
                state = None
                entry_meta = None
                if day_kill or day_losses >= int(strategy.max_loss_trades):
                    break

        if state is not None:
            continue
        if day_kill or day_trades >= strategy.effective_max_trades(is_expiry_day):
            continue

        decision = _evaluate_entry(
            engine=engine,
            strategy=strategy,
            day=day,
            now=now,
            fut_close=fut_close,
            spot_value=spot_value,
            vix_bar=vix_bar,
            vix_value=vix_value,
            context=context,
            oi=oi,
            expiry=expiry,
            synthetic_history=synthetic_history,
            trades_today=day_trades,
            losses_today=day_losses,
            realized_today=day_realized,
            kill_switch=day_kill,
            candles_1m=index + 1,
            lot_size=lot_size,
            tick_size=opts.tick_size,
            strike_step=opts.strike_step,
        )
        result.evaluations += 1
        if decision is None:
            continue
        if not decision.allowed:
            _record_reject(result, decision)
            continue
        candidate = decision.candidate
        if candidate is None or candidate.ltp <= 0:
            continue
        fill = candidate.ltp * (1.0 + float(strategy.limit_buffer_pct))
        lots = int(decision.lots)
        if lots < 1:
            continue
        active_sl = round_to_tick(
            fill * (1.0 - float(strategy.initial_sl_pct)), opts.tick_size
        )
        state = PositionState(
            symbol=candidate.symbol,
            direction=decision.direction,
            entry_price=fill,
            initial_lots=lots,
            remaining_lots=lots,
            lot_size=lot_size,
            entry_time=now,
            active_sl=max(opts.tick_size, active_sl),
            day_pnl_offset=day_realized,
            status="OPEN",
            position_id=f"bt-{day.trade_date.isoformat()}-{day_trades + 1}",
        )
        entry_meta = {
            "key": (float(candidate.strike), decision.direction),
            "premium_source": _premium_source(
                day, (float(candidate.strike), decision.direction)
            ),
            "entry_time": now,
            "entry_price": fill,
            "score": int(decision.confirmation_score),
            "points": dict(decision.confirmation_details),
            "assumed_spread": _assumed_spread(
                day, (float(candidate.strike), decision.direction)
            ),
            "exit_price": fill,
            "last_price": fill,
            "exit_time": None,
            "orders": 1,
            "turnover": fill * lots * lot_size,
            "exit_actions": [],
        }
        day_trades += 1
        if is_expiry_day and day_trades >= strategy.effective_max_trades(True):
            engine.reset_setup()

    if state is not None and entry_meta is not None:
        # End of data: close at the last available premium so no trade is lost.
        last_price = float(entry_meta.get("last_price") or entry_meta["exit_price"])
        state.realized_pnl += (
            (last_price - state.entry_price) * state.remaining_lots * state.lot_size
        )
        entry_meta["orders"] += 1
        entry_meta["turnover"] += last_price * state.remaining_lots * state.lot_size
        entry_meta["exit_price"] = last_price
        entry_meta["exit_time"] = fut[-1].timestamp
        state.remaining_lots = 0
        state.status = "CLOSED"
        state.exit_reason = state.exit_reason or "day_end"
        trade = _build_trade(
            state, entry_meta, last_price, strategy, opts, day.trade_date
        )
        result.trades.append(trade)

    result.counters = engine.setup_counters
    return result


# --------------------------------------------------------------------- inputs
def _fut_frame(bars: Sequence[MinuteBar]) -> pd.DataFrame:
    rows = [
        {
            "open": bar.open,
            "high": bar.high,
            "low": bar.low,
            "close": bar.close,
            "volume": bar.volume,
        }
        for bar in bars
    ]
    return pd.DataFrame(rows, index=pd.DatetimeIndex([bar.timestamp for bar in bars]))


def _last_at(bars: Sequence[MinuteBar], now: datetime) -> MinuteBar | None:
    found: MinuteBar | None = None
    for bar in bars:
        if bar.timestamp > now:
            break
        found = bar
    return found


def _bars_until(
    bars: Sequence[MinuteBar], now: datetime
) -> list[MinuteBar]:
    return [bar for bar in bars if bar.timestamp <= now]


def _to_fut_candle(candle: Any) -> FutCandle:
    return FutCandle(
        timestamp=candle.timestamp,
        open=float(candle.open),
        high=float(candle.high),
        low=float(candle.low),
        close=float(candle.close),
        volume=float(candle.volume),
    )


def _symbol(expiry: date, strike: float, option_type: str) -> str:
    return f"NIFTY{expiry.strftime('%d%b%y').upper()}{int(strike)}{option_type}"


def _premium(
    day: DayData,
    key: tuple[float, str],
    now: datetime,
    fut_close: float,
    vix_value: float | None,
    expiry: date,
    synthetic_history: dict[tuple[float, str], list[float]],
) -> tuple[float, str, float | None, float | None, float] | None:
    """Return (ltp, source, bid, ask, option_vwap) for one candidate."""

    bars = _bars_until(day.options.get(key, []), now)
    if bars and bars[-1].close > 0:
        latest = bars[-1]
        ltp = float(latest.close)
        try:
            vwap = compute_session_vwap(
                [
                    {
                        "open": bar.open,
                        "high": bar.high,
                        "low": bar.low,
                        "close": bar.close,
                        "volume": bar.volume,
                    }
                    for bar in bars
                ]
            )
        except Exception:  # noqa: BLE001 - zero volume falls back to the mean.
            vwap = sum(bar.close for bar in bars) / len(bars)
        return ltp, "real", latest.bid, latest.ask, vwap
    if vix_value is None or not math.isfinite(vix_value) or vix_value <= 0:
        return None
    try:
        years = time_to_expiry(now, expiry)
        price = black76_price(
            fut_close, key[0], years, 0.0, vix_value / 100.0, key[1]
        )
    except GreeksError:
        return None
    if not math.isfinite(price) or price <= 0:
        return None
    history = synthetic_history.setdefault(key, [])
    if not history or history[-1][0] != now:
        history.append((now, price))
    vwap = sum(value for _, value in history) / len(history)
    return price, "synthetic", None, None, vwap


def _premium_source(day: DayData, key: tuple[float, str]) -> str:
    return "real" if day.options.get(key) else "synthetic"


def _assumed_spread(day: DayData, key: tuple[float, str]) -> bool:
    bars = day.options.get(key)
    return not bars or bars[-1].bid is None or bars[-1].ask is None


def _evaluate_entry(
    *,
    engine: EntryEngine,
    strategy: StrategyConfig,
    day: DayData,
    now: datetime,
    fut_close: float,
    spot_value: float,
    vix_bar: MinuteBar | None,
    vix_value: float | None,
    context: Any,
    oi: Any,
    expiry: date,
    synthetic_history: dict[tuple[float, str], list[float]],
    trades_today: int,
    losses_today: int,
    realized_today: float,
    kill_switch: bool,
    candles_1m: int,
    lot_size: int,
    tick_size: float,
    strike_step: float,
):
    if vix_bar is None or vix_value is None:
        vix = None
    else:
        vix = classify_vix(
            vix_value,
            float(vix_bar.open or vix_value),
            hard_crush_pct=float(strategy.vix_hard_crush_change_pct),
            caution_pct=float(strategy.vix_caution_change_pct),
        )
    atm = (
        calculate_atm_strike(spot_value, strike_step)
        if spot_value > 0
        else 0.0
    )
    if atm <= 0:
        atm = calculate_atm_strike(fut_close, strike_step)
    candidates: dict[tuple[float, str], OptionCandidate] = {}
    for strike, option_type in (
        (atm, "CE"),
        (atm - strike_step, "CE"),
        (atm, "PE"),
        (atm + strike_step, "PE"),
    ):
        key = (round(float(strike), 6), option_type)
        values = _premium(
            day, key, now, fut_close, vix_value, expiry, synthetic_history
        )
        if values is None:
            continue
        ltp, _source, bid, ask, option_vwap = values
        spread = max(float(strategy.spread_min_rs), ltp * float(strategy.spread_pct))
        bid = float(bid) if bid is not None and bid > 0 else max(tick_size, ltp - spread / 2.0)
        ask = float(ask) if ask is not None and ask > 0 else ltp + spread / 2.0
        candidates[key] = OptionCandidate(
            symbol=_symbol(expiry, strike, option_type),
            strike=float(strike),
            option_type=option_type,
            ltp=ltp,
            bid=bid,
            ask=ask,
            iv=(vix_value / 100.0) if vix_value else None,
            delta=None,
            lot_size=lot_size,
            tick_size=tick_size,
            option_vwap=option_vwap,
            ltp_move_10s_pct=0.0,
        )
    market = EntryMarket(
        futures_ltp=fut_close,
        vwap=context.vwap,
        spot_ltp=spot_value,
        strike_step=strike_step,
        candidates=candidates,
        is_expiry_day=expiry == day.trade_date,
        feed_ok=True,
        vix=vix,
        oi=oi,
        available_funds=None,
        has_open_position=False,
        fut_1m_candles=candles_1m,
        fut_5m_candles=context.candles_5m,
        vwap_candles=context.vwap_candles,
        last_closed_5m=(
            _to_fut_candle(context.last_closed_5m)
            if context.last_closed_5m is not None
            else None
        ),
        vwap_5m_history=context.vwap_5m_history,
        spot_move_5s_pct=0.0,
        option_expiry=expiry,
    )
    return engine.evaluate(
        now_ist=now,
        market=market,
        account=EntryAccount(
            trades_today=trades_today,
            loss_trades=losses_today,
            realized_pnl_today=realized_today,
            kill_switch=kill_switch,
        ),
        expiry_skipped=False,
        require_funds=False,
    )


# ------------------------------------------------------------------ position
def _manage(
    state: PositionState,
    meta: dict[str, Any],
    day: DayData,
    now: datetime,
    expiry: date,
    vix_value: float | None,
    strategy: StrategyConfig,
    synthetic_history: dict[tuple[float, str], list[float]],
) -> tuple[PositionState, float | None]:
    """Apply one minute candle and return (state, exit_price or None)."""

    key = meta["key"]
    bars = _bars_until(day.options.get(key, []), now)
    fut_close = 0.0
    if bars:
        latest = bars[-1]
        low, high, close = latest.low, latest.high, latest.close
    else:
        fut_bar = _last_at(sorted(day.fut, key=lambda bar: bar.timestamp), now)
        fut_close = float(fut_bar.close) if fut_bar is not None else 0.0
        values = _premium(day, key, now, fut_close, vix_value, expiry, synthetic_history)
        if values is None:
            return state, None
        low = high = close = values[0]

    # Track the last traded premium for an end-of-data close.
    meta["last_price"] = close

    exit_actions: list[RiskAction] = []
    # Conservative: the worst price is checked first, so an SL wins over a
    # target when both are inside the same candle.
    state, actions = process_tick(state, low, now, strategy)
    exit_actions.extend(actions)
    if state.is_open:
        state, actions = process_tick(state, high, now, strategy)
        exit_actions.extend(actions)
    if state.is_open:
        state, actions = process_tick(state, close, now, strategy)
        exit_actions.extend(actions)

    for action in exit_actions:
        if action.action_type in (ActionType.SELL_PARTIAL, ActionType.EXIT_ALL):
            meta["exit_actions"].append(action)
            meta["exit_price"] = float(action.price_reference or close)
            meta["orders"] += 1
            meta["turnover"] += (
                float(action.price_reference or close)
                * int(action.lots)
                * state.lot_size
            )
    if state.is_open:
        return state, None
    meta["exit_time"] = now
    meta["last_price"] = close
    return state, float(meta["exit_price"])


def _build_trade(
    state: PositionState,
    meta: dict[str, Any],
    exit_price: float,
    strategy: StrategyConfig,
    opts: BacktestOptions,
    trade_date: date,
) -> TradeRecord:
    stages: list[str] = []
    if state.t1_done:
        stages.append("T1")
    if state.t2_done:
        stages.append("T2")
    if state.t3_done:
        stages.append("T3")
    if state.runner_sl_stepped:
        stages.append("runner")
    gross = float(state.realized_pnl)
    costs = float(opts.cost_per_order) * int(meta["orders"])
    charges = float(opts.charges_pct) * float(meta["turnover"])
    return TradeRecord(
        trade_date=trade_date,
        direction=state.direction,
        strike=float(meta["key"][0]),
        premium_source=str(meta["premium_source"]),
        entry_time=meta["entry_time"],
        entry_price=float(meta["entry_price"]),
        exit_time=meta.get("exit_time") or _last_exit_time(meta),
        exit_price=exit_price,
        lots=int(state.initial_lots),
        stages=tuple(stages),
        exit_reason=state.exit_reason or "closed",
        gross_pnl=gross,
        net_pnl=gross - costs - charges,
        costs=costs,
        charges=charges,
        score=int(meta["score"]),
        points=dict(meta["points"]),
        assumed_spread=bool(meta["assumed_spread"]),
    )


def _last_exit_time(meta: dict[str, Any]) -> datetime:
    return meta.get("exit_time") or meta["entry_time"]


# -------------------------------------------------------------------- summary
def _record_reject(result: DayResult, decision: Any) -> None:
    if decision.hard_gate_results:
        failed = [
            name
            for name, text in decision.hard_gate_results.items()
            if str(text).startswith("FAIL")
        ]
        label = f"hard:{failed[0]}" if failed else "hard:other"
    elif str(decision.breakout_status).startswith(("WAITING", "REJECTED")):
        label = str(decision.breakout_status).split(":", 1)[0]
    elif str(decision.breakout_status).startswith("ARMED"):
        label = "armed"
    elif decision.armed_setup is None:
        label = "no_setup"
    else:
        label = "score"
    result.reject_reasons[label] = result.reject_reasons.get(label, 0) + 1


def _summarise(trades: list[TradeRecord], days: list[DayResult]) -> dict[str, Any]:
    total = len(trades)
    wins = [trade for trade in trades if trade.net_pnl > 0]
    losses = [trade for trade in trades if trade.net_pnl < 0]
    t1_trades = [trade for trade in trades if "T1" in trade.stages]
    t2_from_t1 = [trade for trade in t1_trades if "T2" in trade.stages]
    t3_from_t1 = [trade for trade in t1_trades if "T3" in trade.stages]
    initial_sl = [
        trade for trade in trades if not trade.stages and trade.exit_reason == "stop_loss"
    ]
    counters: Counter[str] = Counter()
    reasons: Counter[str] = Counter()
    for day in days:
        counters.update(day.counters)
        reasons.update(day.reject_reasons)
    equity = 0.0
    peak = 0.0
    max_dd = 0.0
    streak = 0
    longest = 0
    for trade in sorted(trades, key=lambda item: item.exit_time):
        equity += trade.net_pnl
        peak = max(peak, equity)
        max_dd = max(max_dd, peak - equity)
        if trade.net_pnl < 0:
            streak += 1
            longest = max(longest, streak)
        else:
            streak = 0
    day_pnl = {day.trade_date: day.net_pnl for day in days}
    worst_day = min(day_pnl.items(), key=lambda item: item[1]) if day_pnl else None
    by_source: dict[str, dict[str, float]] = {}
    for trade in trades:
        bucket = by_source.setdefault(
            trade.premium_source, {"trades": 0, "net_pnl": 0.0}
        )
        bucket["trades"] += 1
        bucket["net_pnl"] += trade.net_pnl
    return {
        "trading_days": len(days),
        "zero_trade_days": sum(1 for day in days if not day.trades),
        "fut_proxy_days": sum(1 for day in days if day.fut_proxy and day.has_fut),
        "no_fut_days": sum(1 for day in days if not day.has_fut),
        "setups_armed": counters.get("setups_armed_today", 0),
        "setups_expired_unused": counters.get("setups_expired_unused_today", 0),
        "anti_chase_blocks": counters.get("setups_blocked_by_anti_chase_today", 0),
        "breakouts": counters.get("breakouts_triggered_today", 0),
        "entries": counters.get("entries_taken_today", 0),
        "trades": total,
        "win_rate": (len(wins) / total) if total else 0.0,
        "t1_to_t2_pct": (len(t2_from_t1) / len(t1_trades)) if t1_trades else 0.0,
        "t1_to_t3_pct": (len(t3_from_t1) / len(t1_trades)) if t1_trades else 0.0,
        "initial_sl_rate": (len(initial_sl) / total) if total else 0.0,
        "average_win": (sum(t.net_pnl for t in wins) / len(wins)) if wins else 0.0,
        "average_loss": (sum(t.net_pnl for t in losses) / len(losses)) if losses else 0.0,
        "gross_pnl": sum(t.gross_pnl for t in trades),
        "net_pnl": sum(t.net_pnl for t in trades),
        "max_drawdown": max_dd,
        "worst_day": (
            {"date": worst_day[0].isoformat(), "net_pnl": worst_day[1]}
            if worst_day
            else None
        ),
        "longest_losing_streak": longest,
        "by_premium_source": by_source,
        "top_reject_reasons": reasons.most_common(5),
    }
