"""PCM 파일 I/O는 합성 bytes, ffprobe는 stub만 사용한다."""

from __future__ import annotations

import hashlib
import json
import struct
from pathlib import Path
from unittest.mock import Mock

import pytest

from tubearchive.domain.models.audio_master import (
    AudioMasterValidationError,
    parse_audio_master_manifest,
)
from tubearchive.infra.ffmpeg.audio_master import (
    assert_file_unchanged,
    fingerprint_file,
    probe_pcm,
    verify_audio_master,
)

FIXTURE = Path(__file__).parents[1] / "fixtures/audio-master-manifest-v1.json"


def wav_bytes(*, rf64=False, extensible=False, mask=3, samples=480):
    fmt = struct.pack("<HHIIHH", 65534 if extensible else 3, 2, 48000, 384000, 8, 32)
    fmt += (
        struct.pack("<HHI", 22, 32, mask) + bytes.fromhex("0300000000001000800000aa00389b71")
        if extensible
        else b"\0\0"
    )
    data = b"\0" * (samples * 8)
    body = (
        b"fmt "
        + struct.pack("<I", len(fmt))
        + fmt
        + b"data"
        + struct.pack("<I", 0xFFFFFFFF if rf64 else len(data))
        + data
    )
    if rf64:
        body = b"ds64" + struct.pack("<IQQQI", 28, len(body) + 40, len(data), samples, 0) + body
    return (
        (b"RF64" if rf64 else b"RIFF")
        + struct.pack("<I", 0xFFFFFFFF if rf64 else len(body) + 4)
        + b"WAVE"
        + body
    )


def probe_payload(*, layout="stereo", samples=480):
    stream = {
        "codec_type": "audio",
        "codec_name": "pcm_f32le",
        "sample_fmt": "flt",
        "sample_rate": "48000",
        "channels": 2,
        "duration_ts": samples,
        "time_base": "1/48000",
    }
    if layout is not None:
        stream["channel_layout"] = layout
    return {"format": {"format_name": "wav"}, "streams": [stream]}


@pytest.fixture
def pcm_case(tmp_path, monkeypatch):
    path = tmp_path / "다른 이름.wav"
    path.write_bytes(wav_bytes())
    data = json.loads(FIXTURE.read_text())
    data["output"].update(
        size_bytes=path.stat().st_size,
        sha256=hashlib.sha256(path.read_bytes()).hexdigest(),
        sample_count=480,
        duration_seconds=0.01,
    )
    for timing in data["sources"][0]["timing"]:
        timing["duration_samples"] = 240
    data["sources"][0]["timing"][1]["video_start_samples"] = 240
    stub = Mock(return_value=json.dumps(probe_payload()))
    monkeypatch.setattr("tubearchive.infra.ffmpeg.audio_master.run_command", stub)
    return path, data, stub


def test_verified_pcm_checks_actual_bytes_metadata_and_file_guard(pcm_case):
    path, data, stub = pcm_case
    verified = verify_audio_master(path, parse_audio_master_manifest(data))
    assert verified.path == path.resolve()
    assert verified.pcm_info.sample_count == 480
    assert verified.pcm_info.channel_layout == "stereo"
    assert verified.fingerprint.sha256 == data["output"]["sha256"]
    assert verified.fingerprint.ctime_ns == path.stat().st_ctime_ns
    assert_file_unchanged(path, verified.fingerprint)
    command = stub.call_args.args[0]
    assert command[0] == "ffprobe" and command[-1] == str(path)
    assert stub.call_args.kwargs["timeout"] == 30


def test_changed_pcm_rejected_before_probe_or_encode(pcm_case):
    path, data, stub = pcm_case
    content = bytearray(path.read_bytes())
    content[-1] ^= 1
    path.write_bytes(content)
    with pytest.raises(AudioMasterValidationError, match="SHA-256 mismatch"):
        verify_audio_master(path, parse_audio_master_manifest(data))
    stub.assert_not_called()


def test_changed_file_identity_and_size_are_rejected(pcm_case):
    path, data, stub = pcm_case
    fingerprint = fingerprint_file(path)
    path.write_bytes(path.read_bytes() + b"x")
    with pytest.raises(AudioMasterValidationError, match="changed"):
        assert_file_unchanged(path, fingerprint)
    with pytest.raises(AudioMasterValidationError, match="size_bytes mismatch"):
        verify_audio_master(path, parse_audio_master_manifest(data))
    stub.assert_not_called()


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("codec_name", "pcm_s16le"),
        ("sample_fmt", "s16"),
        ("sample_rate", "44100"),
        ("sample_rate", "48000.0"),
        ("channels", True),
        ("channels", 1),
        ("channel_layout", "unknown"),
        ("channel_layout", "2.0(side)"),
        ("duration_ts", 479),
        ("duration_ts", True),
        ("duration_ts", 480.0),
        ("time_base", "0/0"),
        ("time_base", "1/96000"),
        ("duration_ts", "NaN"),
    ],
)
def test_bad_probe_fields_fail_closed(pcm_case, field, value):
    path, data, stub = pcm_case
    info = probe_payload()
    info["streams"][0][field] = value
    stub.return_value = json.dumps(info)
    with pytest.raises(AudioMasterValidationError, match=r"PCM|ffprobe"):
        verify_audio_master(path, parse_audio_master_manifest(data))


@pytest.mark.parametrize("layout", [None, "stereo"])
@pytest.mark.parametrize("rf64", [False, True])
@pytest.mark.parametrize("extensible", [False, True])
def test_classic_and_extensible_stereo_riff_rf64_are_exact(pcm_case, layout, rf64, extensible):
    path, data, stub = pcm_case
    path.write_bytes(wav_bytes(rf64=rf64, extensible=extensible))
    data["output"].update(
        size_bytes=path.stat().st_size,
        sha256=hashlib.sha256(path.read_bytes()).hexdigest(),
        rf64=rf64,
    )
    stub.return_value = json.dumps(probe_payload(layout=layout))
    result = verify_audio_master(path, parse_audio_master_manifest(data))
    assert result.pcm_info.rf64 is rf64
    assert result.pcm_info.channel_layout == "stereo"


@pytest.mark.parametrize(
    "content",
    [
        b"RIFX" + b"\0" * 100,
        b"RIFF",
        b"not a wave",
        wav_bytes(extensible=True, mask=0),
        wav_bytes(extensible=True, mask=12),
        wav_bytes()[:-1],
    ],
)
def test_header_mismatch_is_not_a_missing_layout_fallback(pcm_case, content):
    path, _, stub = pcm_case
    path.write_bytes(content)
    stub.return_value = json.dumps(probe_payload(layout=None))
    with pytest.raises(AudioMasterValidationError, match=r"PCM|WAV"):
        probe_pcm(path)


def test_declared_rf64_and_sample_count_mismatch_rejected(pcm_case):
    path, data, _ = pcm_case
    data["output"]["rf64"] = True
    with pytest.raises(AudioMasterValidationError, match="rf64 mismatch"):
        verify_audio_master(path, parse_audio_master_manifest(data))


@pytest.mark.parametrize(
    "info",
    [
        {},
        {"streams": []},
        {"streams": [probe_payload()["streams"][0]] * 2, "format": {"format_name": "wav"}},
        {"streams": probe_payload()["streams"], "format": {"format_name": "mp4"}},
    ],
)
def test_probe_structure_is_required(pcm_case, info):
    path, _, stub = pcm_case
    stub.return_value = json.dumps(info)
    with pytest.raises(AudioMasterValidationError, match=r"PCM|ffprobe"):
        probe_pcm(path)


@pytest.mark.parametrize(
    "failure",
    [
        ValueError("media command timed out"),
        OSError("unavailable"),
        ValueError("media command output limit exceeded"),
        ValueError("media command failed"),
    ],
)
def test_probe_execution_failure_is_actionable(pcm_case, failure):
    path, _, stub = pcm_case
    stub.side_effect = failure
    with pytest.raises(AudioMasterValidationError, match="ffprobe"):
        probe_pcm(path)


def test_probe_corrupt_json_and_file_race_rejected(pcm_case):
    path, data, stub = pcm_case
    stub.return_value = "not json"
    with pytest.raises(AudioMasterValidationError, match="ffprobe"):
        probe_pcm(path)

    def mutate(*args, **kwargs):
        path.write_bytes(path.read_bytes())
        return json.dumps(probe_payload())

    stub.side_effect = mutate
    with pytest.raises(AudioMasterValidationError, match="changed"):
        verify_audio_master(path, parse_audio_master_manifest(data))


def test_fingerprint_rejects_missing_and_directory(tmp_path):
    for path in (tmp_path, tmp_path / "missing"):
        with pytest.raises(AudioMasterValidationError, match=r"regular file|read"):
            fingerprint_file(path)


def test_relative_option_like_pcm_name_is_absolute_in_probe_argv(pcm_case, monkeypatch):
    path, _, stub = pcm_case
    renamed = path.with_name("-i.wav")
    path.rename(renamed)
    monkeypatch.chdir(renamed.parent)
    probe_pcm(Path(renamed.name))
    assert stub.call_args.args[0][-1] == str(renamed)


@pytest.mark.parametrize("extra_chunks", [126, 127])
def test_wav_chunk_count_is_bounded_without_reading_pcm(pcm_case, extra_chunks):
    path, _, _ = pcm_case
    body = b"JUNK\0\0\0\0" * extra_chunks + wav_bytes()[12:]
    path.write_bytes(b"RIFF" + struct.pack("<I", len(body) + 4) + b"WAVE" + body)
    if extra_chunks == 126:
        assert probe_pcm(path).sample_count == 480
    else:
        with pytest.raises(AudioMasterValidationError, match="chunk limit"):
            probe_pcm(path)


@pytest.mark.parametrize(
    ("offset", "fmt", "value"),
    [
        (20, "H", 1),
        (22, "H", 1),
        (24, "I", 44100),
        (28, "I", 192000),
        (32, "H", 4),
        (34, "H", 16),
        (36, "H", 1),
    ],
)
def test_classic_format_fields_are_verified_not_inferred(pcm_case, offset, fmt, value):
    path, _, stub = pcm_case
    content = bytearray(wav_bytes())
    struct.pack_into("<" + fmt, content, offset, value)
    path.write_bytes(content)
    with pytest.raises(AudioMasterValidationError, match="PCM WAV"):
        probe_pcm(path)
    stub.assert_not_called()


@pytest.mark.parametrize(
    "mutation",
    ["rf64_samples", "rf64_data", "rf64_riff", "missing_fmt", "missing_data", "duplicate_data"],
)
def test_container_size_and_chunk_structure_are_verified(pcm_case, mutation):
    path, _, stub = pcm_case
    content = bytearray(wav_bytes(rf64=True))
    if mutation.startswith("rf64_"):
        offset = {"rf64_samples": 36, "rf64_data": 28, "rf64_riff": 20}[mutation]
        previous = struct.unpack_from("<Q", content, offset)[0]
        struct.pack_into("<Q", content, offset, previous + 1)
    elif mutation == "missing_fmt":
        content[48:52] = b"JUNK"
    elif mutation == "missing_data":
        start = content.index(b"data")
        content[start : start + 4] = b"JUNK"
    else:
        content += b"data\0\0\0\0"
        struct.pack_into("<Q", content, 20, len(content) - 8)
    path.write_bytes(content)
    with pytest.raises(AudioMasterValidationError, match="PCM WAV"):
        probe_pcm(path)
    stub.assert_not_called()


def test_actual_pcm_sample_count_must_match_manifest(pcm_case):
    path, data, _ = pcm_case
    data["output"].update(sample_count=960, duration_seconds=0.02)
    for timing in data["sources"][0]["timing"]:
        timing["duration_samples"] = 480
    data["sources"][0]["timing"][1]["video_start_samples"] = 480
    with pytest.raises(AudioMasterValidationError, match="sample_count mismatch"):
        verify_audio_master(path, parse_audio_master_manifest(data))
