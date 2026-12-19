"""무음 목록 출력과 잘라내기에서 공용으로 사용하는 분석."""

from dataclasses import dataclass
from pathlib import Path

from tubearchive.infra.ffmpeg.effects import create_silence_detect_filter
from tubearchive.infra.ffmpeg.executor import FFmpegExecutor
from tubearchive.infra.ffmpeg.parsers import SilenceSegment, parse_silence_segments


@dataclass(frozen=True)
class SilenceAnalyzer:
    executor: FFmpegExecutor

    def analyze(
        self,
        media_path: Path,
        *,
        threshold: str = "-30dB",
        min_duration: float = 2.0,
    ) -> list[SilenceSegment]:
        command = self.executor.build_silence_detection_command(
            input_path=media_path,
            audio_filter=create_silence_detect_filter(threshold, min_duration),
        )
        return parse_silence_segments(self.executor.run_analysis(command))
