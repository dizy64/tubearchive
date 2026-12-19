"""FFmpeg 1차 분석의 유효 범위와 기존 import 계약."""

import json

import pytest

from tubearchive.infra.ffmpeg import effects


def loudnorm_log(**overrides: object) -> str:
    data = {
        "input_i": -21,
        "input_tp": -1,
        "input_lra": 5,
        "input_thresh": -35,
        "target_offset": -0.3,
    }
    return "[Parsed_loudnorm_0 @ 0x01]\n" + json.dumps({**data, **overrides})


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("input_i", -99.1),
        ("input_i", 0.1),
        ("input_tp", -100),
        ("input_tp", 100),
        ("input_lra", -0.01),
        ("input_lra", 100),
        ("input_thresh", -100),
        ("input_thresh", 1),
        ("target_offset", -100),
        ("target_offset", 100),
        ("target_offset", True),
        ("input_i", None),
        ("input_tp", 10**400),
    ],
)
def test_loudnorm_rejects_invalid_second_pass_values(key, value):
    with pytest.raises(ValueError):
        effects.parse_loudnorm_stats(loudnorm_log(**{key: value}))


@pytest.mark.parametrize("offset", [-99, 99])
def test_loudnorm_inclusive_ffmpeg_bounds(offset):
    result = effects.parse_loudnorm_stats(
        loudnorm_log(input_i=-99, input_tp=99, input_lra=0, input_thresh=0, target_offset=offset)
    )
    assert result == effects.LoudnormAnalysis(-99, 99, 0, 0, offset)


@pytest.mark.parametrize(
    ("start", "end"),
    [("0", "inf"), ("-1", "1"), ("5", "4"), ("0", "NaN"), ("0", "1e400"), ("0", "9" * 400)],
)
def test_invalid_silence_timestamps_must_not_trigger_trim(start, end):
    with pytest.raises(ValueError):
        effects.parse_silence_segments(f"silence_start: {start}\nsilence_end: {end}")


def test_scientific_notation_is_not_truncated_to_mantissa():
    assert effects.parse_silence_segments(
        "silence_start: 1e-4\nsilence_end: 1.0001 | duration"
    ) == [effects.SilenceSegment(0.0001, 1.0001, 1.0)]


def test_effects_reexports_same_parsers_and_result_types():
    from tubearchive.infra.ffmpeg import parsers

    assert effects.LoudnormAnalysis is parsers.LoudnormAnalysis
    assert effects.SilenceSegment is parsers.SilenceSegment
    assert effects.parse_loudnorm_stats is parsers.parse_loudnorm_stats
    assert effects.parse_silence_segments is parsers.parse_silence_segments
