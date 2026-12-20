"""FFmpeg 1차 분석의 유효 범위와 기존 import 계약."""

import json

import pytest

from tubearchive.infra.ffmpeg import effects
from tubearchive.infra.ffmpeg.parsers import parse_clip_timing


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


@pytest.mark.parametrize(
    "prefix",
    ["", "[silencedetect @ 0x0] ", "\x1b[1;32m[Parsed_silencedetect_0 @ 0x01] \x1b[0m"],
)
def test_silence_ignores_metadata_and_reads_filter_events(prefix):
    stderr = (
        "    title : silence_start: prelude\n"
        "    comment : silence_start: 42\n"
        "    description : silence_end: 46\n"
        f"frame=0 time=00:00:00.00\r{prefix}silence_start: 0\n"
        f"{prefix}silence_end: 3 | silence_duration: 3\n"
    )
    assert effects.parse_silence_segments(stderr) == [effects.SilenceSegment(0, 3, 3)]


def test_clip_timing_accounts_for_different_stream_starts() -> None:
    timing = parse_clip_timing("""{"format":{"start_time":"-0.025"},"streams":[
        {"codec_type":"video","start_time":"0.066","duration":"0.4","nb_frames":"12"},
        {"codec_type":"audio","start_time":"-0.025","duration":"0.50"}
    ]}""")
    assert timing.video_end == pytest.approx(0.466)
    assert timing.audio_end == pytest.approx(0.475)
    assert timing.format_start == pytest.approx(-0.025)
    assert not timing.has_excess_audio


@pytest.mark.parametrize("duration", ["NaN", "inf", "-1", "0", "N/A"])
def test_invalid_duration_cannot_set_trim_point(duration: str) -> None:
    with pytest.raises(ValueError, match="종료 시각"):
        parse_clip_timing(
            json.dumps(
                {
                    "streams": [
                        {
                            "codec_type": "video",
                            "start_time": "0",
                            "duration": duration,
                            "nb_frames": "12",
                        },
                        {"codec_type": "audio", "start_time": "0", "duration": "1"},
                    ]
                }
            )
        )
