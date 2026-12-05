from __future__ import annotations

from dataclasses import fields, is_dataclass

import pytest

from src.vix_filter import VixAssessment, VixMode, classify_vix


def test_vix_mode_values_match_the_new_regime():
    assert [mode.value for mode in VixMode] == [
        "HARD_NO_TRADE",
        "CAUTION",
        "NORMAL",
    ]


def test_assessment_keeps_only_the_public_dataclass_fields():
    assert [item.name for item in fields(VixAssessment)] == [
        "mode",
        "current_vix",
        "day_open_vix",
        "intraday_pct_change",
        "reasons",
    ]


def test_normal_when_vix_is_above_caution_and_change_is_calm():
    assessment = classify_vix(13.0, 12.5)

    assert is_dataclass(assessment)
    assert isinstance(assessment, VixAssessment)
    assert assessment.mode is VixMode.NORMAL
    assert assessment.hard_no_trade is False
    assert assessment.caution is False
    assert assessment.current_vix == pytest.approx(13.0)
    assert assessment.day_open_vix == pytest.approx(12.5)
    assert assessment.intraday_pct_change == pytest.approx(4.0)
    assert assessment.ce_confirmation is True
    assert assessment.pe_confirmation is True
    assert assessment.allow_ce is True
    assert assessment.allow_pe is True
    assert isinstance(assessment.reasons, tuple)


@pytest.mark.parametrize("current", [10.8, 10.9])
def test_low_vix_is_caution_and_still_confirms_ce_when_change_is_modest(current):
    assessment = classify_vix(current, 11.0)

    assert assessment.mode is VixMode.CAUTION
    assert assessment.caution is True
    assert assessment.hard_no_trade is False
    assert assessment.intraday_pct_change >= -3.0
    assert assessment.ce_confirmation is True
    assert assessment.allow_ce is True
    assert assessment.pe_confirmation is False
    assert assessment.allow_pe is False
    assert any("caution level" in reason for reason in assessment.reasons)


def test_low_vix_with_a_steep_drop_stays_caution_but_blocks_ce():
    assessment = classify_vix(10.8, 11.4)

    assert assessment.mode is VixMode.CAUTION
    assert assessment.hard_no_trade is False
    assert assessment.intraday_pct_change == pytest.approx(-5.2631578947)
    assert assessment.ce_confirmation is False
    assert assessment.pe_confirmation is False


def test_change_between_minus_seven_and_minus_three_is_caution():
    assessment = classify_vix(12.4, 13.0)

    assert assessment.mode is VixMode.CAUTION
    assert assessment.caution is True
    assert assessment.hard_no_trade is False
    assert assessment.intraday_pct_change == pytest.approx(-4.6153846154)
    assert assessment.ce_confirmation is False
    assert assessment.pe_confirmation is False
    assert any("caution band" in reason for reason in assessment.reasons)


def test_exactly_minus_seven_percent_is_hard_no_trade():
    assessment = classify_vix(12.09, 13.0)

    assert assessment.intraday_pct_change == pytest.approx(-7.0)
    assert assessment.mode is VixMode.HARD_NO_TRADE
    assert assessment.hard_no_trade is True
    assert assessment.caution is False
    assert assessment.ce_confirmation is False
    assert assessment.pe_confirmation is False
    assert assessment.reasons


def test_below_minus_seven_percent_is_hard_no_trade():
    assessment = classify_vix(12.0, 13.0)

    assert assessment.intraday_pct_change < -7.0
    assert assessment.mode is VixMode.HARD_NO_TRADE
    assert assessment.hard_no_trade is True
    assert assessment.no_trade is True
    assert assessment.ce_confirmation is False
    assert assessment.pe_confirmation is False


def test_ce_confirmation_boundary_is_exactly_minus_three_percent():
    at_boundary = classify_vix(12.125, 12.5)
    assert at_boundary.intraday_pct_change == pytest.approx(-3.0)
    assert at_boundary.mode is VixMode.NORMAL
    assert at_boundary.ce_confirmation is True

    just_below = classify_vix(12.124, 12.5)
    assert just_below.intraday_pct_change < -3.0
    assert just_below.mode is VixMode.CAUTION
    assert just_below.ce_confirmation is False

    just_above = classify_vix(12.126, 12.5)
    assert just_above.intraday_pct_change > -3.0
    assert just_above.mode is VixMode.NORMAL
    assert just_above.ce_confirmation is True


def test_pe_confirmation_only_when_current_vix_is_at_or_above_day_open():
    rising = classify_vix(13.0, 12.5)
    equal = classify_vix(13.0, 13.0)
    falling = classify_vix(12.9, 13.0)

    assert rising.pe_confirmation is True
    assert equal.pe_confirmation is True
    assert equal.ce_confirmation is True
    assert falling.pe_confirmation is False
    assert falling.ce_confirmation is True
    assert any("PE confirmation" in reason for reason in falling.reasons)


def test_caution_does_not_block_pe_when_vix_is_at_or_above_day_open():
    assessment = classify_vix(10.8, 10.5)

    assert assessment.mode is VixMode.CAUTION
    assert assessment.current_vix >= assessment.day_open_vix
    assert assessment.pe_confirmation is True
    assert assessment.allow_pe is True
    assert assessment.ce_confirmation is True


def test_exactly_minus_three_percent_is_normal_not_caution():
    assessment = classify_vix(12.125, 12.5)

    assert assessment.intraday_pct_change == pytest.approx(-3.0)
    assert assessment.mode is VixMode.NORMAL
    assert assessment.caution is False
    assert assessment.hard_no_trade is False
    assert assessment.ce_confirmation is True


@pytest.mark.parametrize(
    ("current", "open_vix", "reason_fragment"),
    [
        (0.0, 12.0, "current"),
        (12.0, 0.0, "day-open"),
        (-1.0, 12.0, "current"),
        (12.0, -1.0, "day-open"),
        (0.0, 0.0, "current"),
    ],
)
def test_zero_or_negative_values_are_safe_hard_no_trade(
    current, open_vix, reason_fragment
):
    assessment = classify_vix(current, open_vix)

    assert assessment.mode is VixMode.HARD_NO_TRADE
    assert assessment.hard_no_trade is True
    assert assessment.no_trade is True
    assert assessment.ce_confirmation is False
    assert assessment.pe_confirmation is False
    assert assessment.reasons
    assert any(
        reason_fragment in reason.lower() for reason in assessment.reasons
    )


@pytest.mark.parametrize(
    "bad_value",
    ["bad", None, float("nan"), float("inf"), float("-inf")],
)
def test_non_numeric_or_non_finite_values_raise_value_error(bad_value):
    with pytest.raises(ValueError):
        classify_vix(bad_value, 12.0)
    with pytest.raises(ValueError):
        classify_vix(12.0, bad_value)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"hard_crush_pct": -3.0, "caution_pct": -7.0},
        {"hard_crush_pct": -7.0, "caution_pct": -7.0},
        {"hard_crush_pct": -8.0, "caution_pct": 0.0},
        {"caution_vix_level": 0.0},
        {"caution_vix_level": -11.0},
        {"hard_crush_pct": float("nan")},
        {"caution_pct": float("inf")},
        {"caution_vix_level": float("nan")},
        {"hard_crush_pct": "bad"},
        {"caution_pct": None},
    ],
)
def test_invalid_thresholds_raise_value_error(kwargs):
    with pytest.raises(ValueError):
        classify_vix(13.0, 12.5, **kwargs)


def test_custom_thresholds_drive_mode_and_ce_confirmation():
    default = classify_vix(12.8, 13.0)
    custom_caution = classify_vix(12.8, 13.0, caution_pct=-1.0)
    custom_crush = classify_vix(
        12.8, 13.0, hard_crush_pct=-1.0, caution_pct=-0.5
    )
    custom_level = classify_vix(
        11.8, 11.5, caution_vix_level=12.0
    )

    assert default.mode is VixMode.NORMAL
    assert custom_caution.mode is VixMode.CAUTION
    assert custom_caution.ce_confirmation is False
    assert custom_crush.mode is VixMode.HARD_NO_TRADE
    assert custom_level.mode is VixMode.CAUTION
    assert custom_level.ce_confirmation is True


def test_high_is_always_false_and_there_is_no_size_reduction_signal():
    assessments = [
        classify_vix(13.0, 12.5),
        classify_vix(10.8, 11.0),
        classify_vix(12.4, 13.0),
        classify_vix(12.09, 13.0),
    ]

    for assessment in assessments:
        assert assessment.high is False
        for attribute in (
            "position_multiplier",
            "size_multiplier",
            "position_size_multiplier",
            "caution_size_multiplier",
            "size_reduction",
        ):
            assert not hasattr(assessment, attribute)
        assert not any(
            "size" in item.name or "scale" in item.name
            for item in fields(assessment)
        )


@pytest.mark.parametrize(
    ("current", "open_vix", "expected_hard_no_trade"),
    [
        (13.0, 12.5, False),
        (10.8, 11.0, False),
        (12.4, 13.0, False),
        (12.09, 13.0, True),
        (12.0, 13.0, True),
    ],
)
def test_no_trade_alias_matches_hard_no_trade(
    current, open_vix, expected_hard_no_trade
):
    assessment = classify_vix(current, open_vix)

    assert assessment.no_trade is assessment.hard_no_trade
    assert assessment.hard_no_trade is expected_hard_no_trade
    assert assessment.allow_ce is assessment.ce_confirmation
    assert assessment.allow_pe is assessment.pe_confirmation
