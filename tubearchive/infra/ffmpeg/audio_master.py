"""실제 PCM fingerprint, WAV container, ffprobe 결과의 교차 검증."""

from __future__ import annotations

import hashlib
import os
import re
import stat
import struct
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
from typing import BinaryIO

from tubearchive.domain.models._audio_master_json import decode_json, fail
from tubearchive.domain.models.audio_master import (
    MAX_SAMPLES,
    SAMPLE_RATE,
    AudioMasterManifest,
    AudioMasterValidationError,
)
from tubearchive.infra.ffmpeg.master_process import run_command

_PROBE_TIMEOUT_SECONDS = 30
_FLOAT_SUBTYPE = bytes.fromhex("0300000000001000800000aa00389b71")
_BLOCK_ALIGN = 8
_UINT32_MAX = 0xFFFFFFFF
_MAX_WAV_CHUNKS = 128


@dataclass(frozen=True)
class FileFingerprint:
    """SHA 이력과 같은 실행 내 파일 교체/수정 감지용 stat 상태."""

    sha256: str
    size_bytes: int
    mtime_ns: int
    ctime_ns: int
    device: int
    inode: int


def _state(value: os.stat_result) -> tuple[int, int, int, int, int]:
    return value.st_size, value.st_mtime_ns, value.st_ctime_ns, value.st_dev, value.st_ino


def _file_stat(path: Path) -> os.stat_result:
    try:
        result = path.stat()
    except OSError as exc:
        raise AudioMasterValidationError("PCM/input: cannot read regular file") from exc
    if not stat.S_ISREG(result.st_mode):
        fail("PCM/input", "must be a regular file")
    return result


def fingerprint_file(path: Path) -> FileFingerprint:
    """고정 크기 streaming SHA와 읽기 전후 파일 identity를 확인한다."""
    before = _file_stat(path)
    try:
        with path.open("rb") as stream:
            if _state(os.fstat(stream.fileno())) != _state(before):
                fail("PCM/input", "file changed before hashing")
            checksum = hashlib.file_digest(stream, "sha256").hexdigest()
            after = os.fstat(stream.fileno())
    except OSError as exc:
        raise AudioMasterValidationError("PCM/input: cannot read file for SHA-256") from exc
    if _state(before) != _state(after) or _state(after) != _state(_file_stat(path)):
        fail("PCM/input", "file changed during hashing")
    return FileFingerprint(checksum, *_state(after))


def assert_file_unchanged(path: Path, fingerprint: FileFingerprint) -> None:
    """호출자는 렌더 전후 이 guard를 재사용할 수 있다. mtime 이력 일치는 요구하지 않는다."""
    expected = (
        fingerprint.size_bytes,
        fingerprint.mtime_ns,
        fingerprint.ctime_ns,
        fingerprint.device,
        fingerprint.inode,
    )
    if _state(_file_stat(path)) != expected:
        fail("PCM/input", "file changed since fingerprint validation")


@dataclass(frozen=True)
class PCMInfo:
    codec: str
    sample_format: str
    byte_order: str
    sample_rate: int
    channels: int
    channel_layout: str
    sample_count: int
    rf64: bool

    @property
    def duration(self) -> Fraction:
        return Fraction(self.sample_count, self.sample_rate)


@dataclass(frozen=True)
class VerifiedAudioMaster:
    path: Path
    manifest: AudioMasterManifest
    fingerprint: FileFingerprint
    pcm_info: PCMInfo


def _read(stream: BinaryIO, size: int) -> bytes:
    result = stream.read(size)
    if len(result) != size:
        fail("PCM WAV", "truncated container")
    return result


def _validate_fmt(data: bytes) -> None:
    if len(data) < 16:
        fail("PCM WAV", "invalid fmt chunk")
    tag, channels, rate, byte_rate, alignment, bits = struct.unpack("<HHIIHH", data[:16])
    if (channels, rate, byte_rate, alignment, bits) != (2, SAMPLE_RATE, 384000, 8, 32):
        fail("PCM WAV", "fmt must describe 32-bit little-endian float 48000 Hz stereo")
    if tag == 3:
        if len(data) not in {16, 18} or (len(data) == 18 and data[16:] != b"\0\0"):
            fail("PCM WAV", "unsupported IEEE-float fmt extension")
    elif tag == 65534:
        if len(data) != 40:
            fail("PCM WAV", "invalid extensible fmt size")
        extension, valid_bits, mask = struct.unpack("<HHI", data[16:24])
        if (extension, valid_bits, mask) != (22, 32, 3) or data[24:] != _FLOAT_SUBTYPE:
            fail("PCM WAV", "extensible format must explicitly declare float stereo mask")
    else:
        fail("PCM WAV", "fmt is not IEEE float")


def _wave_info(path: Path) -> tuple[int, bool]:
    """RIFF/RF64 chunk를 bounded read/seek로 검사해 exact frame 수를 반환한다."""
    size = _file_stat(path).st_size
    try:
        with path.open("rb") as stream:
            magic, riff_size, wave = struct.unpack("<4sI4s", _read(stream, 12))
            if magic not in {b"RIFF", b"RF64"} or wave != b"WAVE":
                fail("PCM WAV", "must be little-endian RIFF/RF64 WAVE (not RIFX)")
            rf64 = magic == b"RF64"
            if riff_size != (_UINT32_MAX if rf64 else size - 8):
                fail("PCM WAV", "RIFF size does not match file size")
            data_size: int | None = None
            declared_data: int | None = None
            declared_samples: int | None = None
            has_fmt = False
            chunk_count = 0
            while stream.tell() < size:
                chunk_count += 1
                if chunk_count > _MAX_WAV_CHUNKS:
                    fail("PCM WAV", "unsupported container: chunk limit is 128")
                kind, length = struct.unpack("<4sI", _read(stream, 8))
                if kind == b"data" and length == _UINT32_MAX and rf64:
                    if declared_data is None:
                        fail("PCM WAV", "RF64 data requires an earlier ds64 chunk")
                    length = declared_data
                end = stream.tell() + length
                if end + (length % 2) > size:
                    fail("PCM WAV", "chunk exceeds file size")
                if kind == b"ds64":
                    if not rf64 or declared_data is not None or length < 28:
                        fail("PCM WAV", "invalid or duplicate ds64 chunk")
                    declared_riff, declared_data, declared_samples, table_size = struct.unpack(
                        "<QQQI", _read(stream, 28)
                    )
                    if declared_riff != size - 8 or length != 28 + table_size * 12:
                        fail("PCM WAV", "ds64 size mismatch")
                    if table_size:
                        fail("PCM WAV", "unsupported RF64 extra data table")
                elif kind == b"fmt ":
                    if has_fmt or length > 40:
                        fail("PCM WAV", "invalid or duplicate fmt chunk")
                    _validate_fmt(_read(stream, length))
                    has_fmt = True
                elif kind == b"data":
                    if data_size is not None:
                        fail("PCM WAV", "duplicate data chunk")
                    data_size = length
                stream.seek(end + (length % 2))
    except (OSError, struct.error) as exc:
        raise AudioMasterValidationError("PCM WAV: cannot read container") from exc
    if not has_fmt or not data_size or data_size % _BLOCK_ALIGN:
        fail("PCM WAV", "missing fmt/data or nonintegral PCM frames")
    count = data_size // _BLOCK_ALIGN
    if count > MAX_SAMPLES:
        fail("PCM WAV", "sample count exceeds supported range")
    if rf64 and (declared_data != data_size or declared_samples != count):
        fail("PCM WAV", "RF64 ds64 sample/data size mismatch")
    return count, rf64


def _probe_int(value: object, field: str) -> int:
    if type(value) is int:
        return value
    if isinstance(value, str) and re.fullmatch(r"[0-9]+", value):
        return int(value)
    fail(f"PCM ffprobe.{field}", "must be an integer or integer string")


def probe_pcm(path: Path, *, ffprobe_path: str = "ffprobe") -> PCMInfo:
    """실제 fmt가 입증한 stereo만 missing ffprobe layout의 근거로 사용한다."""
    try:
        path = path.expanduser().resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise AudioMasterValidationError("PCM: cannot resolve input path") from exc
    count, rf64 = _wave_info(path)
    command = [
        ffprobe_path,
        "-v",
        "error",
        "-protocol_whitelist",
        "file",
        "-f",
        "wav",
        "-show_entries",
        "stream=codec_type,codec_name,sample_fmt,sample_rate,channels,channel_layout,duration_ts,time_base:format=format_name",
        "-of",
        "json",
        str(path),
    ]
    try:
        response = run_command(command, timeout=_PROBE_TIMEOUT_SECONDS)
    except (OSError, ValueError) as exc:
        raise AudioMasterValidationError("PCM ffprobe: execution failed") from exc
    payload = decode_json(response, "PCM ffprobe")
    if not isinstance(payload, dict):
        fail("PCM ffprobe", "response must be an object")
    streams = payload.get("streams")
    container = payload.get("format")
    if not isinstance(container, dict) or container.get("format_name") != "wav":
        fail("PCM ffprobe", "container must be WAV")
    if not isinstance(streams, list) or len(streams) != 1 or not isinstance(streams[0], dict):
        fail("PCM ffprobe", "exactly one PCM audio stream is required")
    stream = streams[0]
    for field, expected in {
        "codec_type": "audio",
        "codec_name": "pcm_f32le",
        "sample_fmt": "flt",
    }.items():
        if stream.get(field) != expected:
            fail(f"PCM ffprobe.{field}", f"must be {expected}")
    if _probe_int(stream.get("sample_rate"), "sample_rate") != SAMPLE_RATE:
        fail("PCM ffprobe.sample_rate", "must be 48000")
    if _probe_int(stream.get("channels"), "channels") != 2:
        fail("PCM ffprobe.channels", "must be 2")
    if "channel_layout" in stream and stream["channel_layout"] != "stereo":
        fail("PCM ffprobe.channel_layout", "must be stereo when explicitly present")
    duration_ts = _probe_int(stream.get("duration_ts"), "duration_ts")
    base = stream.get("time_base")
    if not isinstance(base, str) or re.fullmatch(r"[0-9]+/[0-9]+", base) is None:
        fail("PCM ffprobe.time_base", "must be a positive rational")
    try:
        time_base = Fraction(base)
    except (ValueError, ZeroDivisionError) as exc:
        raise AudioMasterValidationError("PCM ffprobe.time_base: invalid rational") from exc
    if time_base <= 0 or duration_ts <= 0 or duration_ts * time_base * SAMPLE_RATE != count:
        fail("PCM ffprobe", "duration/sample_count does not match exact WAV frames")
    return PCMInfo("pcm_f32le", "flt", "little", SAMPLE_RATE, 2, "stereo", count, rf64)


def verify_audio_master(
    pcm_path: Path, manifest: AudioMasterManifest, *, ffprobe_path: str = "ffprobe"
) -> VerifiedAudioMaster:
    """실제 PCM SHA/size를 먼저 확인한 뒤 probe한다. 이름/mtime는 전송 이력이다."""
    try:
        path = pcm_path.expanduser().resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise AudioMasterValidationError("PCM: cannot resolve input path") from exc
    fingerprint = fingerprint_file(path)
    if fingerprint.size_bytes != manifest.output.size_bytes:
        fail("PCM", "size_bytes mismatch with manifest output")
    if fingerprint.sha256 != manifest.output.sha256:
        fail("PCM", "SHA-256 mismatch with manifest output")
    info = probe_pcm(path, ffprobe_path=ffprobe_path)
    if info.sample_count != manifest.output.sample_count:
        fail("PCM", "sample_count mismatch with manifest output")
    if info.rf64 != manifest.output.rf64:
        fail("PCM", "rf64 mismatch with manifest output")
    assert_file_unchanged(path, fingerprint)
    return VerifiedAudioMaster(path, manifest, fingerprint, info)
