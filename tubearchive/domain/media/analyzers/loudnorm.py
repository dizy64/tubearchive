"""병합 결과의 EBU R128 분석."""

from dataclasses import dataclass
from pathlib import Path

from tubearchive.infra.ffmpeg.effects import LOUDNORM_TARGET_TP, create_loudnorm_analysis_filter
from tubearchive.infra.ffmpeg.executor import FFmpegExecutor
from tubearchive.infra.ffmpeg.parsers import LoudnormAnalysis, parse_loudnorm_stats


@dataclass(frozen=True)
class LoudnormAnalyzer:
    executor: FFmpegExecutor

    def analyze(
        self, media_path: Path, *, target_tp: float = LOUDNORM_TARGET_TP
    ) -> LoudnormAnalysis:
        command = self.executor.build_loudness_analysis_command(
            input_path=media_path,
            audio_filter=create_loudnorm_analysis_filter(target_tp=target_tp),
        )
        return parse_loudnorm_stats(self.executor.run_analysis(command))
