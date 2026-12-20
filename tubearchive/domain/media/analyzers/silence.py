"""무음 목록 출력과 잘라내기에서 공용으로 사용하는 분석."""

import math
from dataclasses import dataclass
from pathlib import Path

from tubearchive.infra.ffmpeg.effects import create_silence_detect_filter
from tubearchive.infra.ffmpeg.executor import FFmpegExecutor
from tubearchive.infra.ffmpeg.parsers import (
    SilenceSegment,
    parse_silence_segments,
)


@dataclass(frozen=True)
class SilenceAnalyzer:
    executor: FFmpegExecutor

    def analyze(
        self,
        media_path: Path,
        *,
        threshold: str = "-30dB",
        min_duration: float = 2.0,
        for_trim: bool = False,
    ) -> list[SilenceSegment]:
        audio_filter = create_silence_detect_filter(threshold, min_duration)
        if for_trim:
            # 늦게 시작하는 무음 트랙도 전체 무음으로 인식하도록 분석할 때만 앞을 채운다.
            # EOF에서도 silence_end가 출력되지만 소리가 재개된 경우에만 프레임에 기록된다.
            audio_filter = (
                f"aresample=first_pts=0,{audio_filter},ametadata=mode=print:key=lavfi.silence_end"
            )
        command = self.executor.build_silence_detection_command(
            input_path=media_path,
            audio_filter=audio_filter,
        )
        return parse_silence_segments(self.executor.run_analysis(command))


def silence_trim_bounds(
    segments: list[SilenceSegment],
    video_end: float,
    fps: float,
    sample_rate: int | None,
    *,
    frame_origin: float,
) -> tuple[float, float | None] | None:
    """발음이 걸친 프레임은 양쪽 모두 남긴다. 끝이 None이면 원래 끝까지 유지한다."""
    if not segments:
        return None
    if not math.isfinite(video_end) or not math.isfinite(fps) or video_end <= 0 or fps <= 0:
        raise ValueError("Invalid clip timing for silence trim")
    first, last = segments[0], segments[-1]
    # 영상보다 짧은 전체 무음 트랙도 앞부분만 무음인 것으로 오인하지 않는다.
    start = 0.0
    if first.start == 0 and first.sound_resumes and first.end < video_end:
        start = max(0.0, frame_origin + math.floor((first.end - frame_origin) * fps) / fps)
    end = None
    # 고속 촬영에서는 마지막 AAC 패킷이 한 영상 프레임보다 길 수 있다.
    packet = 1024 / sample_rate + 0.001 if sample_rate and sample_rate > 0 else 0.0
    if (
        not last.sound_resumes
        and 0 < last.start < video_end
        and abs(last.end - video_end) <= max(1 / fps, packet)
    ):
        cut = frame_origin + math.ceil((last.start - frame_origin) * fps) / fps
        if frame_origin < cut < video_end:
            end = cut
    if (not start and end is None) or (end is not None and start >= end):
        return None
    return start, end
