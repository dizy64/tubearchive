"""Master video probe와 명령은 실제 FFmpeg 없이 검증한다."""

from __future__ import annotations

import copy
import json
from dataclasses import replace
from decimal import Decimal
from fractions import Fraction
from pathlib import Path
from unittest.mock import Mock

import pytest

from tubearchive.infra.ffmpeg.master_video import (
    build_copy_command,
    build_mux_command,
    probe_video,
    require_copy_compatible,
    verify_mux_output,
    video_stream_hash,
)


def video_payload(*, duration=3, videos=1, audio=False):
    video = {
        "index": 0,
        "codec_type": "video",
        "codec_name": "hevc",
        "codec_tag_string": "hvc1",
        "profile": "Main",
        "level": 30,
        "width": 320,
        "height": 240,
        "pix_fmt": "yuv420p",
        "time_base": "1/10240",
        "duration_ts": duration * 10240,
        "start_pts": 0,
        "avg_frame_rate": "10/1",
        "r_frame_rate": "10/1",
        "sample_aspect_ratio": "1:1",
        "field_order": "progressive",
        "extradata_hash": "SHA256:" + "a" * 64,
        "extradata_size": 2500,
        "disposition": {"attached_pic": 0},
    }
    streams = [dict(video, index=i) for i in range(videos)]
    if audio:
        streams.append(
            {
                "index": videos,
                "codec_type": "audio",
                "codec_name": "aac",
                "sample_rate": "48000",
                "channels": 2,
                "channel_layout": "stereo",
                "time_base": "1/48000",
                "duration_ts": duration * 48000,
                "bit_rate": "320000",
            }
        )
    return {"streams": streams}


@pytest.fixture
def probe_stub(monkeypatch):
    stub = Mock(return_value=json.dumps(video_payload()))
    monkeypatch.setattr("tubearchive.infra.ffmpeg.master_video.run_command", stub)
    return stub


def test_first_video_is_selected_and_other_input_streams_are_discarded(probe_stub, tmp_path):
    info = video_payload(videos=2, audio=True)
    info["streams"][1]["codec_name"] = "h264"
    probe_stub.return_value = json.dumps(info)
    video = probe_video(tmp_path / "영상.mp4")
    assert video.codec == "hevc"
    assert video.duration == Fraction(3)
    assert video.video_stream_count == 2
    assert len(video.audio_streams) == 1


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("codec_name", "unknown"),
        ("width", 0),
        ("profile", "unknown"),
        ("time_base", "0/0"),
        ("duration_ts", True),
        ("duration_ts", 0),
        ("start_pts", 100),
        ("avg_frame_rate", "0/0"),
        ("extradata_hash", "SHA256:bad"),
        ("disposition", {"attached_pic": 1}),
    ],
)
def test_unverifiable_first_video_is_rejected(probe_stub, tmp_path, key, value):
    data = video_payload()
    data["streams"][0][key] = value
    probe_stub.return_value = json.dumps(data)
    with pytest.raises(ValueError, match="video"):
        probe_video(tmp_path / "v.mp4")


@pytest.mark.parametrize(
    "key",
    [
        "codec_name",
        "profile",
        "level",
        "pix_fmt",
        "time_base",
        "duration_ts",
        "extradata_hash",
        "disposition",
    ],
)
def test_missing_copy_compatibility_fields_fail_closed(probe_stub, tmp_path, key):
    data = video_payload()
    del data["streams"][0][key]
    probe_stub.return_value = json.dumps(data)
    with pytest.raises(ValueError, match="video"):
        probe_video(tmp_path / "v.mp4")


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("profile", "Main 10"),
        ("width", 640),
        ("time_base", "1/90000"),
        ("extradata_hash", "SHA256:" + "b" * 64),
        ("color_primaries", "bt2020"),
    ],
)
def test_incompatible_copy_inputs_have_no_encoder_fallback(probe_stub, tmp_path, field, value):
    first = probe_video(tmp_path / "one.mp4")
    changed = video_payload()
    changed["streams"][0][field] = value
    probe_stub.return_value = json.dumps(changed)
    second = probe_video(tmp_path / "two.mp4")
    with pytest.raises(ValueError, match="compatible"):
        require_copy_compatible((first, second))


def test_copy_and_mux_arguments_never_reencode_video(probe_stub, tmp_path):
    video = probe_video(tmp_path / "v.mp4")
    copy = build_copy_command(Path("/source.mp4"), 7, video)
    assert copy[copy.index("-map") + 1] == "0:v:0"
    assert copy[copy.index("-c:v") + 1] == "copy"
    assert "-an" in copy and copy[-4:] == ["-f", "mp4", "-y", "/dev/fd/7"]
    mux = build_mux_command(
        Path("/video.mp4"),
        Path("/original.wav"),
        8,
        144000,
        video_info=video,
    )
    assert [mux[i + 1] for i, item in enumerate(mux) if item == "-map"] == ["0:v:0", "1:a:0"]
    for option, value in (
        ("-c:v", "copy"),
        ("-c:a", "aac"),
        ("-b:a", "320k"),
        ("-ar", "48000"),
        ("-ac", "2"),
    ):
        assert mux[mux.index(option) + 1] == value
    assert [mux[i + 1] for i, item in enumerate(mux) if item == "-f"] == ["wav", "mp4"]
    assert mux[-4:] == ["-f", "mp4", "-y", "/dev/fd/8"] and "-movflags" not in mux
    assert mux[mux.index("-map_chapters") + 1] == "-1"
    assert int(mux[mux.index("-moov_size") + 1]) > 65536
    assert mux[mux.index("-af") + 1] == "apad,atrim=end_sample=144000,asetpts=PTS-STARTPTS"
    assert "loudnorm" not in " ".join(mux) and "-vf" not in mux
    corrected = build_mux_command(
        Path("/video.mp4"),
        Path("/original.wav"),
        8,
        144000,
        video_info=video,
        attenuation_db=Decimal("1.4"),
    )
    assert "volume=-1.4dB" in corrected[corrected.index("-af") + 1]


@pytest.mark.parametrize("attenuation", [Decimal(0), Decimal("1.4")])
def test_mux_preserves_accepted_low_timescale_and_codec_tag(probe_stub, tmp_path, attenuation):
    """초기 AAC와 보정 AAC 모두 원래 MP4 track timescale과 codec tag를 고정한다."""
    payload = video_payload()
    payload["streams"][0].update(time_base="1/1000", duration_ts=3000, codec_tag_string="hev1")
    probe_stub.return_value = json.dumps(payload)
    info = probe_video(tmp_path / "video.mp4")
    command = build_mux_command(
        tmp_path / "video.mp4",
        tmp_path / "master.wav",
        8,
        144000,
        video_info=info,
        attenuation_db=attenuation,
    )
    assert command[command.index("-video_track_timescale") + 1] == "1000"
    assert command[command.index("-tag:v") + 1] == "hev1"
    assert command[command.index("-c:v") + 1] == "copy"


def test_hash_command_is_stream_copy_and_concat_is_safe(probe_stub, tmp_path):
    probe_stub.return_value = "SHA256=" + "b" * 64 + "\n"
    assert video_stream_hash(tmp_path / "input.ffconcat", Fraction(6), concat=True) == "b" * 64
    command = probe_stub.call_args.args[0]
    assert command[command.index("-safe") + 1] == "1"
    assert command[command.index("-auto_convert") + 1] == "0"
    assert command[command.index("-c:v") + 1] == "copy"
    probe_stub.return_value = "SHA256=bad"
    with pytest.raises(ValueError, match="hash"):
        video_stream_hash(tmp_path / "clip.mp4", Fraction(3))


def test_final_output_requires_exactly_one_video_and_one_aac(probe_stub, tmp_path):
    data = video_payload(audio=True)
    probe_stub.return_value = json.dumps(data)
    valid = probe_video(tmp_path / "final.mp4")
    verify_mux_output(valid, Fraction(3))
    for streams in (video_payload()["streams"], video_payload(videos=2, audio=True)["streams"]):
        probe_stub.return_value = json.dumps({"streams": streams})
        with pytest.raises(ValueError, match="output"):
            verify_mux_output(probe_video(tmp_path / "bad.mp4"), Fraction(3))
    changed = copy.deepcopy(data)
    changed["streams"][-1]["sample_rate"] = "44100"
    probe_stub.return_value = json.dumps(changed)
    with pytest.raises(ValueError, match="output"):
        verify_mux_output(probe_video(tmp_path / "bad.mp4"), Fraction(3))


@pytest.mark.parametrize("difference_ms", [99, 100, 101, 198])
@pytest.mark.parametrize("direction", [-1, 1])
def test_direct_audio_video_difference_is_limited_even_when_each_matches_expected(
    probe_stub, tmp_path, difference_ms, direction
):
    """각 stream이 expected와100ms내여도둘사이101ms이상차이는거부한다."""
    probe_stub.return_value = json.dumps(video_payload(audio=True))
    original = probe_video(tmp_path / "result.mp4")
    video_duration = Fraction(10) + direction * Fraction(99, 1000)
    audio_duration = video_duration - direction * Fraction(difference_ms, 1000)
    audio = {**original.audio_streams[0], "duration_ts": int(audio_duration * 48000)}
    actual = replace(original, duration=video_duration, audio_streams=(audio,))
    if difference_ms <= 100:
        assert verify_mux_output(actual, Fraction(10)).duration == audio_duration
    else:
        with pytest.raises(ValueError, match="duration mismatch"):
            verify_mux_output(actual, Fraction(10))


def test_external_video_inputs_cannot_load_playlists_or_network_resources(probe_stub, tmp_path):
    source = tmp_path / "renamed.mp4"
    info = probe_video(source)
    probe = probe_stub.call_args.args[0]
    copy_command = build_copy_command(source, 8, info)
    mux = build_mux_command(source, tmp_path / "sound.wav", 8, 144000, video_info=info)
    probe_stub.return_value = "SHA256=" + "b" * 64
    video_stream_hash(source, info.duration)
    for command in (probe, copy_command, mux, probe_stub.call_args.args[0]):
        before_source = command[: command.index(str(source.resolve()))]
        assert before_source[before_source.index("-protocol_whitelist") + 1] == "file"
        formats = before_source[before_source.index("-format_whitelist") + 1].split(",")
        assert "mov" in formats
        assert {"concat", "hls", "dash", "image2"}.isdisjoint(formats)
    assert mux.count("-protocol_whitelist") == 2
