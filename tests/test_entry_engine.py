from __future__ import annotations

from dataclasses import replace
from datetime import date, timedelta

import pytest

from src.config import IST
from src.entry_engine import (
    EntryAccount,
    EntryEngine,
    EntryMarket,
    FutCandle,
)
from src.oi_tracker import OITracker, StrikeOI
from src.vix_filter import VixMode, classify_vix
from tests.helpers import (
    add_bearish_polls,
    add_bullish_polls,
    candidate,
    flat_oi_polls,
    ist,
    settings,
)

NOW = ist(hour=10, minute=30)
EXPIRY = date(2026, 1, 8)


def _account(**overrides) -> EntryAccount:
    values = {
        "trades_today": 0,
        "loss_trades": 0,
        "realized_pnl_today": 0.0,
        "kill_switch": False,
        "cooldown_until": None,
    }
    values.update(overrides)
    return EntryAccount(**values)


def _ce_candidates(*, iv: float | None = 0.20) -> dict[tuple[float, str], object]:
    return {
        (20100.0, "CE"): candidate(
            strike=20100,
            option_type="CE",
            ltp=120,
            bid=119.5,
            ask=120.5,
            iv=iv,
            option_vwap=110,
        ),
        (20050.0, "CE"): candidate(
            strike=20050,
            option_type="CE",
            ltp=160,
            bid=159.5,
            ask=160.5,
            iv=iv,
            option_vwap=150,
        ),
    }


def _pe_candidates(*, iv: float | None = 0.20) -> dict[tuple[float, str], object]:
    return {
        (20000.0, "PE"): candidate(
            strike=20000,
            option_type="PE",
            ltp=120,
            bid=119.5,
            ask=120.5,
            iv=iv,
            option_vwap=110,
        ),
        (20050.0, "PE"): candidate(
            strike=20050,
            option_type="PE",
            ltp=160,
            bid=159.5,
            ask=160.5,
            iv=iv,
            option_vwap=150,
        ),
    }


def _ce_candle(*, now: datetime = NOW) -> FutCandle:
    return FutCandle(
        timestamp=now - timedelta(minutes=5),
        open=20070,
        high=20150,
        low=20060,
        close=20110,
        volume=10_000,
    )


def _pe_candle(*, now: datetime = NOW) -> FutCandle:
    return FutCandle(
        timestamp=now - timedelta(minutes=5),
        open=20020,
        high=20050,
        low=19950,
        close=19990,
        volume=10_000,
    )


def _ce_market(**overrides) -> EntryMarket:
    values = {
        "futures_ltp": 20120.0,
        "vwap": 20080.0,
        "spot_ltp": 20090.0,
        "strike_step": 50.0,
        "candidates": _ce_candidates(),
        "is_expiry_day": False,
        "feed_ok": True,
        "vix": classify_vix(13.0, 12.5),
        "oi": flat_oi_polls(3, start=NOW - timedelta(minutes=2)),
        "available_funds": 500_000.0,
        "has_open_position": False,
        "fut_1m_candles": 20,
        "fut_5m_candles": 3,
        "vwap_candles": 20,
        "last_closed_5m": _ce_candle(),
        "vwap_5m_history": (20060.0, 20070.0, 20080.0),
        "spot_move_5s_pct": 0.1,
        "option_expiry": EXPIRY,
    }
    values.update(overrides)
    return EntryMarket(**values)


def _pe_market(**overrides) -> EntryMarket:
    values = {
        "futures_ltp": 19960.0,
        "vwap": 20000.0,
        "spot_ltp": 20000.0,
        "strike_step": 50.0,
        "candidates": _pe_candidates(),
        "is_expiry_day": False,
        "feed_ok": True,
        "vix": classify_vix(13.0, 12.5),
        "oi": flat_oi_polls(3, start=NOW - timedelta(minutes=2)),
        "available_funds": 500_000.0,
        "has_open_position": False,
        "fut_1m_candles": 20,
        "fut_5m_candles": 3,
        "vwap_candles": 20,
        "last_closed_5m": _pe_candle(),
        "vwap_5m_history": (20030.0, 20010.0, 20000.0),
        "spot_move_5s_pct": 0.1,
        "option_expiry": EXPIRY,
    }
    values.update(overrides)
    return EntryMarket(**values)


def _seed_iv(
    engine: EntryEngine,
    symbol: str,
    *,
    iv: float = 0.20,
    count: int = 5,
    now: datetime = NOW,
) -> None:
    for index in range(count):
        engine.observe_iv(symbol, iv, now - timedelta(minutes=count - index))


def _armed_ce_engine() -> tuple[EntryEngine, EntryMarket]:
    market = _ce_market()
    engine = EntryEngine(settings())
    _seed_iv(engine, market.candidates[(20100.0, "CE")].symbol)
    decision = engine.evaluate(now_ist=NOW, market=market, account=_account())
    assert decision.allowed is False
    assert engine.armed_setup is not None
    return engine, market


def _armed_pe_engine() -> tuple[EntryEngine, EntryMarket]:
    market = _pe_market()
    engine = EntryEngine(settings())
    _seed_iv(engine, market.candidates[(20000.0, "PE")].symbol)
    decision = engine.evaluate(now_ist=NOW, market=market, account=_account())
    assert decision.allowed is False
    assert engine.armed_setup is not None
    return engine, market


# --------------------------------------------------------------------------- CE
def test_ce_core_setup_arms_but_does_not_enter_before_breakout():
    market = _ce_market()
    engine = EntryEngine(settings())
    _seed_iv(engine, market.candidates[(20100.0, "CE")].symbol)

    decision = engine.evaluate(now_ist=NOW, market=market, account=_account())

    assert decision.allowed is False
    assert decision.direction == "CE"
    assert engine.armed_setup is not None
    assert engine.armed_setup.direction == "CE"
    assert engine.armed_setup.used is False
    assert engine.armed_setup.signal_candle_timestamp == _ce_candle().timestamp
    assert engine.armed_setup.signal_candle_high == _ce_candle().high
    assert engine.armed_setup.signal_candle_low == _ce_candle().low
    assert engine.armed_setup.candidate_symbol == "NIFTY05JAN2620100CE"
    assert engine.armed_setup.strike == 20100
    assert engine.armed_setup.expiry == EXPIRY
    assert engine.armed_setup.expires_at > NOW
    assert decision.breakout_status.startswith("ARMED")
    assert decision.core_setup_results["last_closed_5m"].startswith("PASS")
    assert decision.core_setup_results["vwap_slope"].startswith("PASS")
    assert decision.core_setup_results["option_vs_vwap"].startswith("PASS")


def test_ce_breakout_enters_with_two_of_four_in_normal():
    engine, market = _armed_ce_engine()

    breakout = replace(market, futures_ltp=20160.0)
    decision = engine.evaluate(
        now_ist=NOW + timedelta(minutes=1),
        market=breakout,
        account=_account(),
    )

    assert decision.allowed is True
    assert decision.direction == "CE"
    assert decision.vix_regime == VixMode.NORMAL.value
    assert decision.confirmation_score == 2
    assert decision.required_score == 2
    assert decision.confirmation_details == {
        "pcr": False,
        "writer_trap": False,
        "iv": True,
        "vix": True,
    }
    assert decision.offset == "ATM"
    assert decision.strike == 20100
    assert decision.candidate is not None
    assert decision.lots == 9
    assert decision.quantity == 9 * 75
    assert decision.quantity == decision.lots * decision.candidate.lot_size
    assert decision.risk_budget == pytest.approx(90_000)
    assert decision.breakout_status.startswith("TRIGGERED")
    assert any("Hard gates passed" in reason for reason in decision.reasons)


def test_ce_rejects_when_score_is_one_of_four_in_normal():
    engine, market = _armed_ce_engine()

    candidates = _ce_candidates(iv=0.18)
    breakout = replace(market, futures_ltp=20160.0, candidates=candidates)
    decision = engine.evaluate(
        now_ist=NOW + timedelta(minutes=1),
        market=breakout,
        account=_account(),
    )

    assert decision.allowed is False
    assert decision.confirmation_details["iv"] is False
    assert decision.confirmation_score == 1
    assert decision.required_score == 2
    assert any("Confirmation score 1/4" in reason for reason in decision.reasons)
    assert decision.hard_gate_results["iv_crush"].startswith("PASS")


# --------------------------------------------------------------------------- PE
def test_pe_core_setup_arms_but_does_not_enter_before_breakdown():
    market = _pe_market()
    engine = EntryEngine(settings())
    _seed_iv(engine, market.candidates[(20000.0, "PE")].symbol)

    decision = engine.evaluate(now_ist=NOW, market=market, account=_account())

    assert decision.allowed is False
    assert decision.direction == "PE"
    assert engine.armed_setup is not None
    assert engine.armed_setup.direction == "PE"
    assert engine.armed_setup.used is False
    assert engine.armed_setup.signal_candle_timestamp == _pe_candle().timestamp
    assert engine.armed_setup.signal_candle_high == _pe_candle().high
    assert engine.armed_setup.signal_candle_low == _pe_candle().low
    assert engine.armed_setup.candidate_symbol == "NIFTY05JAN2620000PE"
    assert engine.armed_setup.strike == 20000
    assert engine.armed_setup.expiry == EXPIRY
    assert engine.armed_setup.expires_at > NOW
    assert decision.breakout_status.startswith("ARMED")
    assert decision.core_setup_results["last_closed_5m"].startswith("PASS")
    assert decision.core_setup_results["vwap_slope"].startswith("PASS")
    assert decision.core_setup_results["option_vs_vwap"].startswith("PASS")


def test_pe_breakdown_enters_with_two_of_four_in_normal():
    engine, market = _armed_pe_engine()

    breakdown = replace(market, futures_ltp=19940.0)
    decision = engine.evaluate(
        now_ist=NOW + timedelta(minutes=1),
        market=breakdown,
        account=_account(),
    )

    assert decision.allowed is True
    assert decision.direction == "PE"
    assert decision.vix_regime == VixMode.NORMAL.value
    assert decision.confirmation_score == 2
    assert decision.required_score == 2
    assert decision.symbol == "NIFTY05JAN2620000PE"
    assert decision.strike == 20000
    assert decision.quantity == decision.lots * 75
    assert decision.breakout_status.startswith("TRIGGERED")


# ------------------------------------------------------------------------ expiry
def test_setup_expires_after_the_validity_window():
    engine, market = _armed_ce_engine()

    decision = engine.evaluate(
        now_ist=NOW + timedelta(minutes=10),
        market=market,
        account=_account(),
    )

    assert decision.allowed is False
    assert engine.armed_setup is None
    assert decision.breakout_status.startswith("EXPIRED")
    assert decision.core_setup_results["armed_setup"].startswith("FAIL")
    assert any("expired" in reason.lower() for reason in decision.reasons)
    assert any("cannot be re-armed" in reason for reason in decision.reasons)


def test_expired_setup_cannot_enter_even_after_a_breakout():
    engine, market = _armed_ce_engine()

    late_breakout = replace(market, futures_ltp=20160.0)
    decision = engine.evaluate(
        now_ist=NOW + timedelta(minutes=10),
        market=late_breakout,
        account=_account(),
    )

    assert decision.allowed is False
    assert engine.armed_setup is None
    assert decision.breakout_status.startswith("EXPIRED")
    assert any("expired" in reason.lower() for reason in decision.reasons)


def test_same_setup_cannot_trigger_a_duplicate_entry():
    engine, market = _armed_ce_engine()
    first = engine.evaluate(
        now_ist=NOW + timedelta(minutes=1),
        market=replace(market, futures_ltp=20160.0),
        account=_account(),
    )
    assert first.allowed is True
    assert first.armed_setup is not None
    assert first.armed_setup.used is True

    second = engine.evaluate(
        now_ist=NOW + timedelta(minutes=2),
        market=replace(market, futures_ltp=20170.0),
        account=_account(),
    )

    assert second.allowed is False
    assert second.breakout_status.startswith("USED")
    assert any("already produced an entry" in reason for reason in second.reasons)


# ----------------------------------------------------------------------- caution
def test_caution_mode_enters_with_three_of_four():
    market = _ce_market(
        vix=classify_vix(10.8, 10.9),
        oi=add_bullish_polls(OITracker(), 4, start=NOW - timedelta(minutes=3)),
    )
    engine = EntryEngine(settings())
    _seed_iv(engine, market.candidates[(20100.0, "CE")].symbol)
    armed = engine.evaluate(now_ist=NOW, market=market, account=_account())
    assert armed.allowed is False
    assert engine.armed_setup is not None

    decision = engine.evaluate(
        now_ist=NOW + timedelta(minutes=1),
        market=replace(market, futures_ltp=20160.0),
        account=_account(),
    )

    assert decision.allowed is True
    assert decision.vix_regime == VixMode.CAUTION.value
    assert decision.confirmation_score == 3
    assert decision.required_score == 3
    # CAUTION affects only the score threshold, never the fixed 30% budget.
    assert decision.risk_budget == pytest.approx(90_000)
    assert decision.lots == 9
    assert decision.quantity == 9 * 75


def test_caution_mode_rejects_two_of_four():
    market = _ce_market(vix=classify_vix(10.8, 10.9))
    engine = EntryEngine(settings())
    _seed_iv(engine, market.candidates[(20100.0, "CE")].symbol)
    engine.evaluate(now_ist=NOW, market=market, account=_account())

    decision = engine.evaluate(
        now_ist=NOW + timedelta(minutes=1),
        market=replace(market, futures_ltp=20160.0),
        account=_account(),
    )

    assert decision.allowed is False
    assert decision.vix_regime == VixMode.CAUTION.value
    assert decision.confirmation_score == 2
    assert decision.required_score == 3
    assert any("below required 3" in reason for reason in decision.reasons)


def test_hard_vix_rejection_blocks_entry_completely():
    market = _ce_market(vix=classify_vix(12.0, 13.0))
    engine = EntryEngine(settings())
    _seed_iv(engine, market.candidates[(20100.0, "CE")].symbol)

    decision = engine.evaluate(now_ist=NOW, market=market, account=_account())

    assert decision.allowed is False
    assert decision.vix_regime == VixMode.HARD_NO_TRADE.value
    assert decision.required_score == 2  # diagnostic only; entry stays blocked
    assert set(decision.confirmation_details) == {"pcr", "writer_trap", "iv", "vix"}
    assert decision.hard_gate_results["vix_hard_reject"].startswith("FAIL")
    assert any("VIX" in reason for reason in decision.reasons)
    assert engine.armed_setup is None


def test_unavailable_vix_reports_diagnostic_required_score_but_blocks_entry():
    market = _ce_market(vix=None)
    engine = EntryEngine(settings())
    _seed_iv(engine, market.candidates[(20100.0, "CE")].symbol)

    decision = engine.evaluate(now_ist=NOW, market=market, account=_account())

    assert decision.allowed is False
    assert decision.vix_regime == "UNAVAILABLE"
    assert decision.required_score == 2  # diagnostic only; entry stays blocked
    assert decision.hard_gate_results["vix_available"].startswith("FAIL")
    assert engine.armed_setup is None


# ---------------------------------------------------------------------------- IV
def test_iv_confirmation_passes_at_ninety_five_percent_of_average():
    engine, market = _armed_ce_engine()

    candidates = _ce_candidates(iv=0.19)
    decision = engine.evaluate(
        now_ist=NOW + timedelta(minutes=1),
        market=replace(market, futures_ltp=20160.0, candidates=candidates),
        account=_account(),
    )

    assert decision.allowed is True
    assert decision.confirmation_details["iv"] is True
    assert decision.hard_gate_results["iv_crush"].startswith("PASS")


def test_iv_crush_below_eighty_five_percent_is_a_hard_reject():
    engine, market = _armed_ce_engine()

    candidates = _ce_candidates(iv=0.16)
    decision = engine.evaluate(
        now_ist=NOW + timedelta(minutes=1),
        market=replace(market, futures_ltp=20160.0, candidates=candidates),
        account=_account(),
    )

    assert decision.allowed is False
    assert decision.hard_gate_results["iv_crush"].startswith("FAIL")
    assert any("IV crush" in reason for reason in decision.reasons)


def test_missing_iv_is_a_hard_reject_with_a_clear_reason():
    engine, market = _armed_ce_engine()

    candidates = _ce_candidates(iv=None)
    decision = engine.evaluate(
        now_ist=NOW + timedelta(minutes=1),
        market=replace(market, futures_ltp=20160.0, candidates=candidates),
        account=_account(),
    )

    assert decision.allowed is False
    assert decision.hard_gate_results["iv_available"].startswith("FAIL")
    assert any("IV unavailable or invalid" in reason for reason in decision.reasons)


# -------------------------------------------------------------------- hard gates
def test_hard_gate_failure_returns_every_failed_reason():
    market = _ce_market(
        futures_ltp=0.0,
        vwap=0.0,
        spot_ltp=0.0,
        strike_step=0.0,
        feed_ok=False,
        vix=None,
        oi=None,
        fut_1m_candles=5,
        fut_5m_candles=1,
        vwap_candles=0,
        last_closed_5m=None,
        vwap_5m_history=(),
        spot_move_5s_pct=2.0,
        has_open_position=True,
    )
    account = _account(
        trades_today=2,
        loss_trades=1,
        realized_pnl_today=-20_000,
        kill_switch=True,
    )
    engine = EntryEngine(settings())

    decision = engine.evaluate(
        now_ist=ist(hour=9, minute=30),
        market=market,
        account=account,
        expiry_skipped=True,
    )

    assert decision.allowed is False
    expected_failures = (
        "kill_switch",
        "max_trades",
        "max_loss_trades",
        "daily_loss_limit",
        "entry_window",
        "expiry_day",
        "open_position",
        "feed_fresh",
        "futures_ltp",
        "futures_vwap",
        "spot_ltp",
        "strike_step",
        "warmup_1m_candles",
        "warmup_5m_candles",
        "vwap_candles",
        "vix_available",
        "oi_available",
        "oi_polls",
        "oi_freshness",
        "spot_bad_tick",
    )
    for name in expected_failures:
        assert decision.hard_gate_results[name].startswith("FAIL"), name
        detail = decision.hard_gate_results[name].split("FAIL: ", 1)[1]
        assert detail in decision.reason, name
    assert engine.armed_setup is None


def test_strike_rule_allows_atm_or_one_itm_only():
    candidates = _ce_candidates()
    candidates[(20100.0, "CE")] = candidate(
        strike=20100,
        option_type="CE",
        ltp=250,
        bid=249.5,
        ask=250.5,
        iv=0.20,
        option_vwap=240,
    )
    candidates[(20000.0, "CE")] = candidate(
        strike=20000,
        option_type="CE",
        ltp=120,
        bid=119.5,
        ask=120.5,
        iv=0.20,
        option_vwap=110,
    )
    market = _ce_market(candidates=candidates)
    engine = EntryEngine(settings())
    _seed_iv(engine, candidates[(20050.0, "CE")].symbol)

    decision = engine.evaluate(now_ist=NOW, market=market, account=_account())

    assert decision.candidate is not None
    assert decision.candidate.strike == 20050
    assert decision.offset == "ITM1"
    assert decision.strike != 20000

    out_of_band = {
        (20100.0, "CE"): candidate(
            strike=20100, option_type="CE", ltp=250, bid=249.5, ask=250.5
        ),
        (20050.0, "CE"): candidate(
            strike=20050, option_type="CE", ltp=250, bid=249.5, ask=250.5
        ),
        (20000.0, "CE"): candidate(
            strike=20000, option_type="CE", ltp=120, bid=119.5, ask=120.5
        ),
    }
    blocked = engine.evaluate(
        now_ist=NOW + timedelta(minutes=1),
        market=replace(market, candidates=out_of_band),
        account=_account(),
    )
    assert blocked.allowed is False
    assert blocked.candidate is not None
    assert blocked.candidate.strike in {20100.0, 20050.0}
    assert blocked.candidate.strike != 20000.0
    assert blocked.hard_gate_results["premium_band"].startswith("FAIL")


def test_position_sizing_is_fixed_thirty_percent_even_with_legacy_vix_flag():
    config = settings(
        total_capital=300_000,
        trade_capital_pct=0.30,
        enable_vix_half_size=True,
        high_vix_trade_capital_pct=0.15,
    )
    market = _ce_market()
    engine = EntryEngine(config)
    _seed_iv(engine, market.candidates[(20100.0, "CE")].symbol)
    engine.evaluate(now_ist=NOW, market=market, account=_account())

    decision = engine.evaluate(
        now_ist=NOW + timedelta(minutes=1),
        market=replace(market, futures_ltp=20160.0),
        account=_account(),
    )

    assert decision.allowed is True
    assert decision.risk_budget == pytest.approx(90_000)
    assert decision.lots == 9
    assert decision.quantity == 675


# ----------------------------------------------------------------- edge details
def test_pe_writer_trap_and_pcr_can_complete_the_score():
    market = _pe_market(
        vix=classify_vix(13.0, 12.5),
        oi=add_bearish_polls(OITracker(), 4, start=NOW - timedelta(minutes=3)),
    )
    engine = EntryEngine(settings())
    _seed_iv(engine, market.candidates[(20000.0, "PE")].symbol)
    engine.evaluate(now_ist=NOW, market=market, account=_account())

    decision = engine.evaluate(
        now_ist=NOW + timedelta(minutes=1),
        market=replace(market, futures_ltp=19940.0),
        account=_account(),
    )

    assert decision.allowed is True
    assert decision.confirmation_details["pcr"] is True
    assert decision.confirmation_details["vix"] is True
    assert decision.confirmation_score >= 2


def test_unauthorised_expiry_roll_is_a_hard_gate_failure():
    market = _ce_market(expiry_rolled=True)
    engine = EntryEngine(settings())
    _seed_iv(engine, market.candidates[(20100.0, "CE")].symbol)

    decision = engine.evaluate(now_ist=NOW, market=market, account=_account())

    assert decision.allowed is False
    assert decision.hard_gate_results["expiry_roll"].startswith("FAIL")
    assert engine.armed_setup is None


def test_authorised_expiry_roll_passes_the_gate():
    market = _ce_market(expiry_rolled=True)
    engine = EntryEngine(settings(allow_expiry_day_roll=True))
    _seed_iv(engine, market.candidates[(20100.0, "CE")].symbol)

    decision = engine.evaluate(now_ist=NOW, market=market, account=_account())

    assert decision.allowed is False
    assert decision.hard_gate_results["expiry_roll"].startswith("PASS")
    assert engine.armed_setup is not None


def test_arming_is_blocked_when_a_hard_gate_fails():
    market = _ce_market(feed_ok=False)
    engine = EntryEngine(settings())
    _seed_iv(engine, market.candidates[(20100.0, "CE")].symbol)

    decision = engine.evaluate(now_ist=NOW, market=market, account=_account())

    assert decision.allowed is False
    assert engine.armed_setup is None
    assert decision.hard_gate_results["feed_fresh"].startswith("FAIL")
    assert decision.core_setup_results["armed_setup"].startswith("FAIL")


def test_setup_expiry_is_capped_by_signal_candle_plus_fifteen():
    late = NOW + timedelta(minutes=4)
    market = _ce_market(
        last_closed_5m=_ce_candle(),
        oi=flat_oi_polls(3, start=late - timedelta(minutes=3)),
    )
    # The validity window is longer than the 15-minute signal-candle cap.
    engine = EntryEngine(settings(setup_validity_minutes=15))
    _seed_iv(engine, market.candidates[(20100.0, "CE")].symbol)

    decision = engine.evaluate(now_ist=late, market=market, account=_account())

    assert decision.allowed is False
    assert engine.armed_setup is not None
    # The 10:25 signal bucket is capped 15 minutes later, at 10:40.
    assert engine.armed_setup.expires_at == NOW + timedelta(minutes=10)
    assert engine.armed_setup.expires_at < late + timedelta(
        minutes=engine.settings.setup_validity_minutes
    )


def test_expired_signal_candle_cannot_rearm_in_the_opposite_direction():
    engine, _ = _armed_ce_engine()
    later = NOW + timedelta(minutes=11)
    same_candle = _ce_candle()
    pe_market = _pe_market(
        vwap=20200.0,
        last_closed_5m=same_candle,
        oi=flat_oi_polls(3, start=later - timedelta(minutes=3)),
    )
    _seed_iv(engine, pe_market.candidates[(20000.0, "PE")].symbol)

    decision = engine.evaluate(now_ist=later, market=pe_market, account=_account())

    assert decision.allowed is False
    assert decision.direction == "PE"
    assert engine.armed_setup is None
    assert decision.core_setup_results["armed_setup"].startswith("FAIL")
    assert "already expired" in decision.core_setup_results["armed_setup"]
    assert any("cannot be re-armed" in reason for reason in decision.reasons)

# ------------------------------------------------- required score (all regimes)
def test_required_score_is_an_integer_in_all_four_vix_states():
    cases = (
        (classify_vix(13.0, 12.5), VixMode.NORMAL.value, 2),
        (classify_vix(10.8, 10.9), VixMode.CAUTION.value, 3),
        (classify_vix(12.0, 13.0), VixMode.HARD_NO_TRADE.value, 2),
        (None, "UNAVAILABLE", 2),
    )
    for vix, regime, expected in cases:
        market = _ce_market(vix=vix)
        engine = EntryEngine(settings())
        _seed_iv(engine, market.candidates[(20100.0, "CE")].symbol)
        decision = engine.evaluate(now_ist=NOW, market=market, account=_account())
        assert decision.vix_regime == regime
        assert isinstance(decision.required_score, int)
        assert decision.required_score == expected
        assert decision.allowed is False


# ------------------------------------------------------- setup counters
def test_setup_counters_track_arming_and_entry():
    engine, market = _armed_ce_engine()
    assert engine.setup_counters["setups_armed_today"] == 1

    decision = engine.evaluate(
        now_ist=NOW + timedelta(minutes=1),
        market=replace(market, futures_ltp=20160.0),
        account=_account(),
    )

    assert decision.allowed is True
    counters = engine.setup_counters
    assert counters["breakouts_triggered_today"] == 1
    assert counters["entries_taken_today"] == 1
    assert counters["setups_expired_unused_today"] == 0


def test_setup_counters_track_unused_expiry():
    engine, _ = _armed_ce_engine()

    engine.evaluate(
        now_ist=NOW + timedelta(minutes=10),
        market=_ce_market(last_closed_5m=_ce_candle()),
        account=_account(),
    )

    assert engine.setup_counters["setups_expired_unused_today"] == 1


def test_anti_chase_counter_when_price_is_already_beyond_signal_level():
    market = _ce_market(futures_ltp=20160.0)
    engine = EntryEngine(settings())
    _seed_iv(engine, market.candidates[(20100.0, "CE")].symbol)

    decision = engine.evaluate(now_ist=NOW, market=market, account=_account())

    assert engine.armed_setup is not None
    assert engine.setup_counters["setups_blocked_by_anti_chase_today"] == 1
    assert decision.allowed is False

    later = engine.evaluate(
        now_ist=NOW + timedelta(minutes=1),
        market=replace(market, futures_ltp=20170.0),
        account=_account(),
    )
    assert later.allowed is False
    assert later.breakout_status.startswith("WAITING")

# ---------------------------------------------------- expiry-day trade limit
def _expiry_settings(**overrides):
    return settings(skip_expiry_day=False, **overrides)


def test_expiry_day_first_trade_gate_passes_and_entry_can_proceed():
    market = _ce_market(is_expiry_day=True)
    engine = EntryEngine(_expiry_settings())
    _seed_iv(engine, market.candidates[(20100.0, "CE")].symbol)

    armed = engine.evaluate(now_ist=NOW, market=market, account=_account())

    assert armed.allowed is False
    assert armed.hard_gate_results["max_trades"] == (
        "PASS: expiry-day trade limit available, 0/1 trades used"
    )
    assert armed.is_expiry_day is True
    assert armed.trades_today == 0
    assert armed.effective_max_trades == 1
    assert armed.expiry_day_trade_used is False

    decision = engine.evaluate(
        now_ist=NOW + timedelta(minutes=1),
        market=replace(market, futures_ltp=20160.0),
        account=_account(),
    )
    assert decision.allowed is True


def test_expiry_day_second_trade_is_blocked_with_exact_reason():
    market = _ce_market(is_expiry_day=True)
    engine = EntryEngine(_expiry_settings())
    _seed_iv(engine, market.candidates[(20100.0, "CE")].symbol)
    engine.evaluate(now_ist=NOW, market=market, account=_account())

    decision = engine.evaluate(
        now_ist=NOW + timedelta(minutes=1),
        market=replace(market, futures_ltp=20160.0),
        account=_account(trades_today=1),
    )

    assert decision.allowed is False
    assert decision.hard_gate_results["max_trades"] == (
        "FAIL: expiry-day maximum of 1 trade already used"
    )
    assert any(
        "expiry-day maximum of 1 trade already used" in reason
        for reason in decision.reasons
    )
    assert decision.expiry_day_trade_used is True
    assert engine.armed_setup is None


def test_non_expiry_day_keeps_two_trade_limit():
    market = _ce_market()
    engine = EntryEngine(settings())
    _seed_iv(engine, market.candidates[(20100.0, "CE")].symbol)

    first = engine.evaluate(
        now_ist=NOW, market=market, account=_account(trades_today=1)
    )
    assert first.hard_gate_results["max_trades"] == "PASS: 1/2 trades used"
    assert first.effective_max_trades == 2

    second = engine.evaluate(
        now_ist=NOW, market=market, account=_account(trades_today=2)
    )
    assert second.hard_gate_results["max_trades"] == "FAIL: 2/2 trades used"


def test_expiry_day_no_second_entry_after_first_trade_exits():
    market = _ce_market(is_expiry_day=True)
    engine = EntryEngine(_expiry_settings())
    _seed_iv(engine, market.candidates[(20100.0, "CE")].symbol)
    engine.evaluate(now_ist=NOW, market=market, account=_account())
    entered = engine.evaluate(
        now_ist=NOW + timedelta(minutes=1),
        market=replace(market, futures_ltp=20160.0),
        account=_account(),
    )
    assert entered.allowed is True

    # The position later exits at T1, the initial SL (kill switch on) or
    # square-off: the day is flat again but one trade is already used.
    for exit_name, account in (
        ("T1", _account(trades_today=1)),
        ("SL", _account(trades_today=1, kill_switch=True)),
        ("SQUAREOFF", _account(trades_today=1)),
    ):
        decision = engine.evaluate(
            now_ist=NOW + timedelta(minutes=2),
            market=market,
            account=account,
        )
        assert decision.allowed is False, exit_name
        assert "expiry-day maximum of 1 trade already used" in decision.reason


def test_expiry_day_without_signal_has_zero_trades_and_no_entry():
    market = _ce_market(is_expiry_day=True, last_closed_5m=None, vwap_5m_history=())
    engine = EntryEngine(_expiry_settings())
    _seed_iv(engine, market.candidates[(20100.0, "CE")].symbol)

    decision = engine.evaluate(now_ist=NOW, market=market, account=_account())

    assert decision.allowed is False
    assert decision.trades_today == 0
    assert engine.setup_counters["entries_taken_today"] == 0

def test_expiry_day_limit_blocks_entries_regardless_of_kill_switch():
    for kill in (False, True):
        market = _ce_market(is_expiry_day=True)
        engine = EntryEngine(_expiry_settings())
        _seed_iv(engine, market.candidates[(20100.0, "CE")].symbol)

        decision = engine.evaluate(
            now_ist=NOW,
            market=market,
            account=_account(trades_today=1, kill_switch=kill),
        )

        assert decision.allowed is False
        assert decision.hard_gate_results["max_trades"].startswith("FAIL")
        assert any(
            "expiry-day maximum of 1 trade already used" in reason
            for reason in decision.reasons
        )

# ------------------------------------------------- layer 3 verifications
def test_ce_equality_with_signal_high_is_not_a_breakout():
    engine, market = _armed_ce_engine()

    equal = engine.evaluate(
        now_ist=NOW + timedelta(minutes=1),
        market=replace(market, futures_ltp=_ce_candle().high),
        account=_account(),
    )
    assert equal.allowed is False
    assert equal.breakout_status.startswith("WAITING")

    crossed = engine.evaluate(
        now_ist=NOW + timedelta(minutes=2),
        market=replace(market, futures_ltp=_ce_candle().high + 10),
        account=_account(),
    )
    assert crossed.allowed is True
    assert crossed.breakout_status.startswith("TRIGGERED")


def test_pe_equality_with_signal_low_is_not_a_breakdown():
    engine, market = _armed_pe_engine()

    equal = engine.evaluate(
        now_ist=NOW + timedelta(minutes=1),
        market=replace(market, futures_ltp=_pe_candle().low),
        account=_account(),
    )
    assert equal.allowed is False
    assert equal.breakout_status.startswith("WAITING")

    crossed = engine.evaluate(
        now_ist=NOW + timedelta(minutes=2),
        market=replace(market, futures_ltp=_pe_candle().low - 10),
        account=_account(),
    )
    assert crossed.allowed is True
    assert crossed.breakout_status.startswith("TRIGGERED")


def test_breakout_failing_live_fut_vwap_is_rejected_without_consuming_setup():
    engine, market = _armed_ce_engine()

    decision = engine.evaluate(
        now_ist=NOW + timedelta(minutes=1),
        market=replace(market, futures_ltp=20160.0, vwap=20200.0),
        account=_account(),
    )

    assert decision.allowed is False
    assert decision.breakout_status.startswith("REJECTED")
    assert engine.armed_setup is not None
    assert engine.armed_setup.used is False


def test_breakout_failing_option_vwap_is_rejected_without_consuming_setup():
    engine, market = _armed_ce_engine()
    weak_options = {
        key: replace(value, option_vwap=value.ltp + 50.0)
        for key, value in market.candidates.items()
    }

    decision = engine.evaluate(
        now_ist=NOW + timedelta(minutes=1),
        market=replace(market, futures_ltp=20160.0, candidates=weak_options),
        account=_account(),
    )

    assert decision.allowed is False
    assert decision.breakout_status.startswith("REJECTED")
    assert engine.armed_setup is not None
    assert engine.armed_setup.used is False

# -------------------------------------------- frequency settings (SPEC 6.x)
def test_breakout_eight_minutes_after_arming_enters():
    engine, market = _armed_ce_engine()

    decision = engine.evaluate(
        now_ist=NOW + timedelta(minutes=8),
        market=replace(
            market,
            futures_ltp=20160.0,
            oi=flat_oi_polls(3, start=NOW + timedelta(minutes=6)),
        ),
        account=_account(),
    )

    assert decision.allowed is True
    assert decision.breakout_status.startswith("TRIGGERED")


def test_setup_expires_when_a_new_signal_candle_closes():
    engine, _ = _armed_ce_engine()
    # A new completed candle with a close below VWAP flips direction to PE,
    # so no fresh CE setup can re-arm in the same evaluation.
    new_candle = FutCandle(
        timestamp=NOW,
        open=20100,
        high=20120,
        low=20000,
        close=20000,
        volume=10_000,
    )

    decision = engine.evaluate(
        now_ist=NOW + timedelta(minutes=1),
        market=_ce_market(last_closed_5m=new_candle),
        account=_account(),
    )

    assert engine.armed_setup is None
    assert engine.setup_counters["setups_expired_unused_today"] == 1
    assert any("expired" in reason.lower() for reason in decision.reasons)


def test_two_rising_observations_arm_ce_with_default_slope_setting():
    market = _ce_market(vwap_5m_history=(20070.0, 20080.0))
    engine = EntryEngine(settings())
    _seed_iv(engine, market.candidates[(20100.0, "CE")].symbol)

    decision = engine.evaluate(now_ist=NOW, market=market, account=_account())

    assert decision.core_setup_results["vwap_slope"].startswith("PASS")
    assert engine.armed_setup is not None
    assert engine.armed_setup.direction == "CE"


def test_two_falling_observations_arm_pe_with_default_slope_setting():
    market = _pe_market(vwap_5m_history=(20010.0, 20000.0))
    engine = EntryEngine(settings())
    _seed_iv(engine, market.candidates[(20000.0, "PE")].symbol)

    decision = engine.evaluate(now_ist=NOW, market=market, account=_account())

    assert decision.core_setup_results["vwap_slope"].startswith("PASS")
    assert engine.armed_setup is not None
    assert engine.armed_setup.direction == "PE"


def test_two_equal_observations_do_not_arm():
    market = _ce_market(vwap_5m_history=(20080.0, 20080.0))
    engine = EntryEngine(settings())
    _seed_iv(engine, market.candidates[(20100.0, "CE")].symbol)

    decision = engine.evaluate(now_ist=NOW, market=market, account=_account())

    assert decision.core_setup_results["vwap_slope"].startswith("FAIL")
    assert engine.armed_setup is None


def test_three_observation_setting_still_requires_three_points():
    config = settings(vwap_slope_observations=3)

    too_short = _ce_market(vwap_5m_history=(20070.0, 20080.0))
    engine = EntryEngine(config)
    _seed_iv(engine, too_short.candidates[(20100.0, "CE")].symbol)
    decision = engine.evaluate(now_ist=NOW, market=too_short, account=_account())
    assert decision.core_setup_results["vwap_slope"].startswith("FAIL")
    assert engine.armed_setup is None

    complete = _ce_market(vwap_5m_history=(20060.0, 20070.0, 20080.0))
    engine = EntryEngine(config)
    _seed_iv(engine, complete.candidates[(20100.0, "CE")].symbol)
    decision = engine.evaluate(now_ist=NOW, market=complete, account=_account())
    assert decision.core_setup_results["vwap_slope"].startswith("PASS")
    assert engine.armed_setup is not None


def _pcr_oi(deltas: list[tuple[float, float]]) -> OITracker:
    tracker = OITracker()
    ce, pe = 1000.0, 1000.0
    count = len(deltas)
    tracker.add_snapshot(
        [StrikeOI(20000.0, ce, pe)], 20000.0, NOW - timedelta(minutes=count + 1)
    )
    for index, (ce_delta, pe_delta) in enumerate(deltas):
        ce += ce_delta
        pe += pe_delta
        tracker.add_snapshot(
            [StrikeOI(20000.0, ce, pe)], 20000.0, NOW - timedelta(minutes=count - index)
        )
    return tracker


def _pcr_point(direction: str, tracker: OITracker) -> bool:
    engine = EntryEngine(settings())
    if direction == "CE":
        market = _ce_market(oi=tracker)
        candidate = market.candidates[(20100.0, "CE")]
    else:
        market = _pe_market(oi=tracker)
        candidate = market.candidates[(20000.0, "PE")]
    return engine._confirmation_details(direction, market, candidate, 0.20)["pcr"]


def test_pcr_ce_point_uses_one_point_ten_with_rising_requirement():
    # Latest delta-PCR = 100/112 = 1.12, previous = 1.00 -> rising.
    assert _pcr_point("CE", _pcr_oi([(100, 100), (100, 112)])) is True
    # Latest = 100/112 = 1.12 but previous = 1.36 -> falling.
    assert _pcr_point("CE", _pcr_oi([(100, 136), (100, 112)])) is False


def test_pcr_pe_point_uses_zero_point_ninety_with_falling_requirement():
    # Latest delta-PCR = 100/88 = 0.88, previous = 1.00 -> falling.
    assert _pcr_point("PE", _pcr_oi([(100, 100), (100, 88)])) is True
    # Latest = 0.88 but previous = 0.80 -> rising.
    assert _pcr_point("PE", _pcr_oi([(100, 80), (100, 88)])) is False
