"""AAC 후보를 변경하지 않고 전체 디코드한 뒤 유한한 EBU 측정값만 반환한다."""

from __future__ import annotations

import math
import re
from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, localcontext
from fractions import Fraction
from pathlib import Path

from tubearchive.infra.ffmpeg.master_process import media_timeout, run_command

METADATA_LINE_BYTES = 1024
# 일반 stderr에는 긴 입력 경로/컨테이너 설명이 포함되므로 metadata와 상한을 구분한다.
STDERR_LINE_BYTES = 64 * 1024
PEAK_SCALE = 65536
SAMPLE_RATE = 48000
METADATA_SAMPLES = SAMPLE_RATE // 10
# ebur128은 완성된 100ms 프레임만 보고한다. 마지막 불완전 프레임을 채우고
# 리샘플러가 지연시킨 끝 샘플도 온전한 다음 프레임에서 측정한다.
PEAK_FLUSH_SAMPLES = 2 * METADATA_SAMPLES
# This consumer encodes native AAC-LC with 1024-sample frames. A final partially
# used frame can retain at most 1023 samples when decoder end-discard is absent.
AAC_PADDING_SAMPLES = 1023
_FRAME = re.compile(rb"frame:(\d+)\s+pts:(-?\d+)\s+pts_time:(\S+)")
_COMPLETION = re.compile(
    rb"\[ashowinfo@completion @ [^\]]+\] n:(\d+) pts:(-?\d+) pts_time:(\S+) "
    rb"fmt:dbl channels:2 chlayout:stereo rate:48000 nb_samples:(\d+) "
    rb"checksum:[0-9A-F]{8} plane_checksums: \[ [0-9A-F]{8} \]"
)
_SUMMARY = re.compile(rb"\[ebur128@metrics @ [^\]]+\] Summary:")
_PEAK_VALUE = re.compile(rb"\d+\.\d{3}")
_SUMMARY_FIELDS = (
    (b"I:", "lufs", b"LUFS"),
    (b"LRA:", "lra_lu", b"LU"),
    (b"Peak:", "sample_peak_dbfs", b"dBFS"),
    (b"Threshold:", "integrated_threshold", b"LUFS"),
)


@dataclass(frozen=True)
class DecodedAudioMetrics:
    """true_peak_dbtp는 metadata 양자화 오차를 보상한 보수적 상한이다."""

    lufs: float
    lra_lu: float
    sample_peak_dbfs: float
    true_peak_dbtp: float

    def __post_init__(self) -> None:
        values = (self.lufs, self.lra_lu, self.sample_peak_dbfs, self.true_peak_dbtp)
        if any(isinstance(value, bool) or not math.isfinite(value) for value in values):
            raise ValueError("audio-master: decoded metrics must be finite")
        if self.lra_lu < 0:
            raise ValueError("audio-master: decoded loudness range must be nonnegative")


class _Lines:
    """부분 UTF-8/개행 경계와 무관하게 한 줄만 보유하는 byte parser."""

    def __init__(self, name: str, limit: int, consume: Callable[[bytes], None]) -> None:
        self.name = name
        self.limit = limit
        self.consume = consume
        self.pending = bytearray()

    def feed(self, chunk: bytes) -> None:
        start = 0
        while start < len(chunk):
            newline = chunk.find(b"\n", start)
            end = len(chunk) if newline < 0 else newline
            if len(self.pending) + end - start > self.limit:
                raise ValueError(f"audio-master: {self.name} line exceeds {self.limit} byte limit")
            self.pending.extend(chunk[start:end])
            if newline < 0:
                return
            line = bytes(self.pending).removesuffix(b"\r")
            self.pending.clear()
            self.consume(line)
            start = newline + 1

    def finish(self) -> None:
        if self.pending:
            raise ValueError(f"audio-master: incomplete {self.name} line")


class _Measurement:
    def __init__(self, duration: Fraction) -> None:
        self.stdout = _Lines("metadata", METADATA_LINE_BYTES, self._metadata)
        self.stderr = _Lines("stderr", STDERR_LINE_BYTES, self._summary)
        self.frame = -1
        self.frame_has_peak = False
        self.maximum = Decimal(0)
        self.summary_seen = False
        self.in_summary = False
        self.in_integrated_section = False
        self.values: dict[str, float] = {}
        self.expected_samples = duration * SAMPLE_RATE
        self.completion_frames = 0
        self.completion_samples = 0
        self.partial_completion = False

    @staticmethod
    def _timestamp(frame: int, pts: bytes, raw_time: bytes, kind: str) -> None:
        try:
            time = Decimal(raw_time.decode("ascii"))
        except (InvalidOperation, UnicodeError) as exc:
            raise ValueError(f"audio-master: invalid {kind} timestamp") from exc
        if not time.is_finite():
            raise ValueError(f"audio-master: nonfinite {kind} timestamp")
        # Both logs describe the same ebur128 100ms framing, including the start
        # of the final partial frame. Integer PTS stays authoritative at 8h.
        if int(pts) != frame * METADATA_SAMPLES or time != Decimal(frame) / 10:
            raise ValueError(f"audio-master: discontinuous {kind} timestamp")

    def _metadata(self, line: bytes) -> None:
        frame = _FRAME.fullmatch(line)
        if frame is not None:
            if self.frame >= 0 and not self.frame_has_peak:
                raise ValueError("audio-master: missing peak metadata for frame")
            if int(frame[1]) != self.frame + 1:
                raise ValueError("audio-master: duplicate or discontinuous metadata frame")
            self._timestamp(int(frame[1]), frame[2], frame[3], "metadata")
            self.frame += 1
            self.frame_has_peak = False
            return
        prefix = b"lavfi.r128.true_peak="
        if not line.startswith(prefix) or self.frame < 0 or self.frame_has_peak:
            raise ValueError("audio-master: unexpected or duplicate peak metadata")
        raw = line[len(prefix) :]
        # f_ebur128.c emits the channel-maximum linear amplitude with %.3f, not dB.
        if _PEAK_VALUE.fullmatch(raw) is None:
            raise ValueError("audio-master: invalid peak metadata value")
        value = Decimal(raw.decode("ascii"))
        if not value.is_finite() or not math.isfinite(float(value)):
            raise ValueError("audio-master: nonfinite peak metadata value")
        self.maximum = max(self.maximum, value)
        self.frame_has_peak = True

    def _summary(self, line: bytes) -> None:
        stripped = line.strip()
        if stripped.startswith(b"[ashowinfo@completion @ "):
            self.in_summary = False
            completion = _COMPLETION.fullmatch(stripped)
            if completion is None:
                raise ValueError("audio-master: invalid completion frame")
            number, count = int(completion[1]), int(completion[4])
            if number != self.completion_frames or self.partial_completion:
                raise ValueError("audio-master: duplicate or discontinuous completion frame")
            if not 1 <= count <= METADATA_SAMPLES:
                raise ValueError("audio-master: invalid completion sample count")
            self._timestamp(number, completion[2], completion[3], "completion")
            self.completion_frames += 1
            self.completion_samples += count
            self.partial_completion = count < METADATA_SAMPLES
            return
        if _SUMMARY.fullmatch(stripped) is not None:
            if self.summary_seen:
                raise ValueError("audio-master: duplicate original loudness summary")
            self.summary_seen = self.in_summary = True
            return
        if stripped.startswith(b"["):
            self.in_summary = False
        if not self.in_summary:
            return
        if stripped.endswith(b":"):
            self.in_integrated_section = stripped == b"Integrated loudness:"
            return
        for prefix, field, unit in _SUMMARY_FIELDS:
            if not stripped.startswith(prefix):
                continue
            if field == "integrated_threshold" and not self.in_integrated_section:
                continue
            if field in self.values:
                raise ValueError(f"audio-master: duplicate original summary {field}")
            parts = stripped[len(prefix) :].split()
            if len(parts) != 2 or parts[1] != unit:
                raise ValueError(f"audio-master: invalid original summary {field}")
            try:
                value = float(parts[0])
            except ValueError as exc:
                raise ValueError(f"audio-master: invalid original summary {field}") from exc
            if not math.isfinite(value):
                raise ValueError(f"audio-master: nonfinite original summary {field}")
            self.values[field] = value

    def finish(self) -> DecodedAudioMetrics:
        self.stdout.finish()
        self.stderr.finish()
        if self.frame < 0 or not self.frame_has_peak or self.maximum <= 0:
            raise ValueError("audio-master: missing or zero decoded true peak")
        if not self.summary_seen or set(self.values) != {
            "lufs",
            "lra_lu",
            "sample_peak_dbfs",
            "integrated_threshold",
        }:
            raise ValueError("audio-master: missing original loudness summary fields")
        # f_ebur128 initializes I to -70 and the relative gate to zero until a valid
        # 400ms block passes the absolute gate. Rounded -70 with a real gate is valid.
        if self.values["lufs"] == -70.0 and self.values["integrated_threshold"] == 0.0:
            raise ValueError(
                "audio-master: integrated loudness is unavailable (no valid gated blocks)"
            )
        decoded_samples = self.completion_samples - PEAK_FLUSH_SAMPLES
        if (
            not self.expected_samples
            <= decoded_samples
            <= self.expected_samples + AAC_PADDING_SAMPLES
        ):
            raise ValueError("audio-master: decoded measurement duration does not match AAC stream")
        if self.frame + 1 != self.completion_samples // METADATA_SAMPLES:
            raise ValueError("audio-master: incomplete decoded metadata frame count")
        with localcontext() as context:
            context.prec = 50
            amplitude_upper = (self.maximum + Decimal("0.0005")) / PEAK_SCALE
            peak = 20 * amplitude_upper.log10()
            # Decimal→binary conversion cannot lower the conservative bound.
            peak_float = math.nextafter(float(peak), math.inf)
        return DecodedAudioMetrics(
            lufs=self.values["lufs"],
            lra_lu=self.values["lra_lu"],
            sample_peak_dbfs=self.values["sample_peak_dbfs"],
            true_peak_dbtp=peak_float,
        )


def measure_decoded_audio(path: Path, *, duration: Fraction) -> DecodedAudioMetrics:
    """실제 stream 규격 검증은 호출자의 probe_video/verify_mux_output 계약이다.

    원본 branch에서 LUFS/LRA/sample peak를 얻고, TP branch만 double 65536배 확대와
    9600-sample tail flush를 적용한다. 두 출력은 null이며 입력/AAC를 수정하지 않는다.
    Python에는 두 부분 줄과 마지막 peak만 남아 실행 길이에 비례한 로그가 쌓이지 않는다.
    TP가 유한하더라도 유효한 integrated gate가 없으면 전체 측정은 실패한다.
    duration은 검증된 실제 AAC stream 길이다. 전체 sample 수와 metadata 완료를
    대조하며, encoder 마지막 1024-sample frame의 잔여 padding만 허용한다.
    """
    if not isinstance(duration, Fraction) or duration <= 0:
        raise ValueError("audio-master: measurement duration must be a positive Fraction")
    graph = (
        "[0:a:0]aformat=sample_fmts=dbl,asplit=2[metrics][peak];"
        "[metrics]ebur128@metrics=peak=sample:framelog=quiet[metrics_out];"
        f"[peak]volume={PEAK_SCALE}:precision=double,apad=pad_len={PEAK_FLUSH_SAMPLES},"
        "ebur128@peak=peak=true:metadata=1:framelog=quiet,"
        "ashowinfo@completion,"
        "ametadata=mode=print:key=lavfi.r128.true_peak:file=-[peak_out]"
    )
    command = [
        "ffmpeg",
        "-hide_banner",
        "-nostdin",
        "-nostats",
        "-loglevel",
        "info",
        "-xerror",
        "-protocol_whitelist",
        "file",
        "-f",
        "mov",
        "-i",
        str(path.resolve()),
        "-filter_complex",
        graph,
        "-map",
        "[metrics_out]",
        "-map",
        "[peak_out]",
        "-vn",
        "-sn",
        "-dn",
        "-c:a",
        "pcm_f64le",
        "-f",
        "null",
        "-",
    ]
    measurement = _Measurement(duration)
    run_command(
        command,
        timeout=media_timeout(min(duration, Fraction(86400))),
        stdout_consumer=measurement.stdout.feed,
        stderr_consumer=measurement.stderr.feed,
    )
    return measurement.finish()
