"""FFmpeg 분석 결과와 재시도 판단에 필요한 오류를 추출한다."""

import json
import math
import re
from dataclasses import dataclass, replace

# 48kHz AAC 한 패킷과 MP4 시각 반올림은 스트림 복사로 더 잘게 자를 수 없다.
AAC_END_TOLERANCE = 1024 / 48000 + 0.001


@dataclass(frozen=True)
class ClipTiming:
    """변환된 MP4의 공통 시간축에서 측정한 스트림 끝 시각(초)."""

    video_end: float
    audio_end: float
    video_frames: int
    format_start: float | None = None

    @property
    def has_excess_audio(self) -> bool:
        return self.audio_end - self.video_end > AAC_END_TOLERANCE


def parse_clip_timing(output: str) -> ClipTiming:
    """make_zero와 AAC 인코더 지연으로 두 스트림의 시작 시각이 다를 수 있다."""
    try:
        info = json.loads(output)
        streams = {s["codec_type"]: s for s in info["streams"]}
        ends = {}
        for kind in ("video", "audio"):
            stream = streams[kind]
            start = float(stream["start_time"])
            duration = float(stream["duration"])
            end = start + duration
            if not math.isfinite(end) or duration <= 0 or not 0 < end < 1e9:
                raise ValueError(kind)
            ends[kind] = end
        frames = int(streams["video"]["nb_frames"])
        if frames <= 0:
            raise ValueError("nb_frames")
        raw_start = info.get("format", {}).get("start_time")
        format_start = float(raw_start) if raw_start is not None else None
        if format_start is not None and not 0 < ends["video"] - format_start < 1e9:
            raise ValueError("format.start_time")
    except (KeyError, TypeError, ValueError, OverflowError) as exc:
        raise ValueError(
            "변환본의 영상·오디오 종료 시각 또는 프레임 수를 확인할 수 없습니다."
        ) from exc
    return ClipTiming(ends["video"], ends["audio"], frames, format_start)


@dataclass(frozen=True)
class LoudnormAnalysis:
    """EBU R128 loudnorm 1st pass 분석 결과."""

    input_i: float
    input_tp: float
    input_lra: float
    input_thresh: float
    target_offset: float


_LOUDNORM_JSON_PATTERN = re.compile(
    r"\[Parsed_loudnorm.*?\].*?(\{.*?\})",
    re.DOTALL,
)

# 제목·코멘트에 포함된 문자열은 건너뛰고 필터 이벤트 줄에서만 값을 읽는다.
_ANSI_COLOR = re.compile(r"\x1b\[[0-9;]*m")
_SILENCE_EVENT = re.compile(
    r"^\s*(?:\[(?:Parsed_silencedetect_\d+|silencedetect)\s+@ [^\]]+\]\s*)?"
    r"silence_(start|end):\s*([^\s|]+)"
)
_SOUND_RESUMES = re.compile(
    r"^\s*\[(?:Parsed_ametadata_\d+|ametadata)\s+@ [^\]]+\]\s*lavfi\.silence_end="
)


@dataclass(frozen=True)
class SilenceSegment:
    """무음 구간 정보."""

    start: float
    """무음 구간 시작 시간 (초)."""
    end: float
    """무음 구간 종료 시간 (초)."""
    duration: float
    """무음 구간 길이 (초)."""
    sound_resumes: bool = False
    """무음 이후 소리가 있는 프레임을 ametadata에서 확인했는지 여부."""


def parse_loudnorm_stats(ffmpeg_output: str) -> LoudnormAnalysis:
    """FFmpeg stderr에서 loudnorm JSON 블록을 추출하여 파싱한다.

    Args:
        ffmpeg_output: FFmpeg 프로세스의 stderr 전체 출력

    Returns:
        LoudnormAnalysis 분석 결과

    Raises:
        ValueError: JSON 블록을 찾을 수 없거나 파싱 실패
    """
    match = _LOUDNORM_JSON_PATTERN.search(ffmpeg_output)
    if not match:
        raise ValueError("loudnorm JSON block not found in FFmpeg output")

    try:
        data = json.loads(match.group(1))
    except json.JSONDecodeError as e:
        raise ValueError(f"Failed to parse loudnorm JSON: {e}") from e

    # ffmpeg -h filter=loudnorm의 measured_*와 offset 허용 범위.
    def measurement(key: str, lower: float, upper: float) -> float:
        try:
            raw = data[key]
            if isinstance(raw, bool):
                raise ValueError(key)
            value = float(raw)
        except (KeyError, TypeError, ValueError, OverflowError) as exc:
            raise ValueError(f"Invalid loudnorm analysis data: {key}") from exc
        if not math.isfinite(value):
            raise ValueError(f"Detected silent or degenerate audio (non-finite {key})")
        if not lower <= value <= upper:
            raise ValueError(f"Invalid loudnorm analysis data: {key} outside [{lower}, {upper}]")
        return value

    return LoudnormAnalysis(
        input_i=measurement("input_i", -99, 0),
        input_tp=measurement("input_tp", -99, 99),
        input_lra=measurement("input_lra", 0, 99),
        input_thresh=measurement("input_thresh", -99, 0),
        target_offset=measurement("target_offset", -99, 99),
    )


def _silence_time(token: str) -> float:
    value = float(token)
    if not math.isfinite(value) or value < 0:
        raise ValueError("Invalid silencedetect timestamp")
    return value


def parse_silence_segments(ffmpeg_output: str) -> list[SilenceSegment]:
    """FFmpeg stderr에서 silencedetect 로그를 파싱하여 무음 구간 리스트를 반환한다.

    Args:
        ffmpeg_output: FFmpeg 프로세스의 stderr 전체 출력

    Returns:
        무음 구간 리스트 (SilenceSegment)
    """
    segments: list[SilenceSegment] = []
    current_start: float | None = None

    for line in ffmpeg_output.splitlines():
        if "silence_" not in line:
            continue
        line = _ANSI_COLOR.sub("", line)
        if segments and _SOUND_RESUMES.match(line):
            segments[-1] = replace(segments[-1], sound_resumes=True)
            continue
        event = _SILENCE_EVENT.match(line)
        if not event:
            continue
        kind, token = event.groups()
        if kind == "start":
            current_start = _silence_time(token)
        elif current_start is not None:
            end = _silence_time(token)
            if end < current_start:
                raise ValueError("silencedetect interval ends before it starts")
            segments.append(
                SilenceSegment(start=current_start, end=end, duration=end - current_start)
            )
            current_start = None

    return segments


def is_vidstab_fileformat_unsupported(message: str, stderr: str | None = None) -> bool:
    """vidstabdetect의 fileformat 옵션을 지원하지 않는 버전만 재시도한다."""
    text = f"{message}\n{stderr or ''}".lower()
    return "fileformat" in text and "option not found" in text


def is_missing_drawtext_filter(message: str, stderr: str | None = None) -> bool:
    """지원하지 않는 drawtext만 워터마크를 빼고 재시도한다."""
    text = f"{message}\n{stderr or ''}".lower()
    indicators = ("no such filter", "filter not found", "unable to find filter")
    return "drawtext" in text and any(indicator in text for indicator in indicators)


# 입력 파일명과 title에도 오류 문구가 들어갈 수 있어 FFmpeg 진단 행의 시작만 본다.
_INPUT_ERROR = re.compile(
    r"^(?:\[[^\]\r\n]+\][ \t]*)*"
    r"(?:error opening input|error during demuxing|corrupt input packet"
    r"|(?:stream \d+,|root atom) offset \S+: partial file"
    r"|error while decoding stream|decoding error:"
    r"|error submitting packet to decoder|error processing packet in decoder"
    r"|decoding requested, but no decoder found)",
    re.IGNORECASE | re.MULTILINE,
)


def is_input_error(stderr: str | None) -> bool:
    """입력 열기·역다중화·디코딩 실패는 출력 인코더를 바꿔도 해결되지 않는다."""
    return _INPUT_ERROR.search(_ANSI_COLOR.sub("", stderr or "")) is not None
