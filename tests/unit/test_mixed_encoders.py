"""한 번 실행하는 동안 일부 클립의 인코더만 바뀌었을 때 병합에 넘기는 변환본."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from datetime import datetime
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from tubearchive.app.cli import pipeline
from tubearchive.app.cli.validators import ValidatedArgs
from tubearchive.domain.models.video import VideoMetadata
from tubearchive.infra.ffmpeg.executor import ClipTiming, FFmpegError
from tubearchive.infra.ffmpeg.parsers import SilenceSegment

HARDWARE = "hevc_videotoolbox"
SOFTWARE = "libx265"
METADATA = VideoMetadata(
    width=1920,
    height=1080,
    duration_seconds=5,
    fps=30,
    codec="h264",
    pixel_format="yuv420p",
    is_portrait=False,
    is_vfr=False,
    device_model="TestCam",
    color_space=None,
    color_transfer=None,
    color_primaries=None,
)


class Shoot:
    """FFmpeg와 ffprobe만 대체하고 클립 a·b·c를 파이프라인으로 처리한다."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.source = root / "in"
        self.source.mkdir()
        self.add_clips("abc")
        self.fails: Callable[[str, str], bool] = lambda _clip, _encoder: False
        self.encodes: list[tuple[str, str]] = []
        self.merged: list[str] = []
        self.runs = 0

    def add_clips(self, names: str) -> None:
        for name in names:
            (self.source / f"{name}.mp4").write_text(name)

    @staticmethod
    def command(**options: Any) -> tuple[str, str, Path]:
        return options["input_path"].stem, options["profile"].video_codec, options["output_path"]

    def encode(self, command: tuple[str, str, Path], *_args: object, **_kwargs: object) -> None:
        clip, encoder, output = command
        output.write_text(f"{clip} {encoder}")
        self.encodes.append((clip, encoder))
        if self.fails(clip, encoder):
            raise FFmpegError("failed", "Error: cannot create compression session")

    def merge(self, inputs: list[Path], output: Path, **_kwargs: object) -> Path:
        self.merged = [path.read_text() for path in inputs]
        output.write_bytes(b"merged")
        return output

    def new_temp_dir(self) -> Path:
        self.runs += 1
        folder = self.root / f"run{self.runs}"
        folder.mkdir()
        return folder

    def run(self, **options: Any) -> list[tuple[str, str]]:
        """한 번 실행하고 시도한 인코딩을 순서대로 돌려준다."""
        self.encodes = []
        self.merged = []
        settings: dict[str, Any] = {
            "targets": [self.source],
            "output": self.root / "out.mp4",
            "output_dir": None,
            "no_resume": False,
            "keep_temp": False,
            "dry_run": False,
            "fade_duration": 0.0,
        }
        pipeline.run_pipeline(ValidatedArgs(**settings | options))
        return self.encodes


@pytest.fixture
def shoot(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Shoot]:
    monkeypatch.setenv("TUBEARCHIVE_DB_PATH", str(tmp_path / "jobs.db"))
    # 생성 시각을 읽는 방법은 환경마다 다르므로 촬영 순서를 이름순으로 고정한다.
    monkeypatch.setattr(
        "tubearchive.domain.media.scanner._get_creation_time",
        lambda path: datetime(2026, 1, 1 + "abcd".index(path.stem)),
    )
    state = Shoot(tmp_path)
    with (
        patch("tubearchive.domain.media.transcoder.FFmpegExecutor") as executor,
        patch("tubearchive.domain.media.transcoder.probe_video_codec", return_value="hevc"),
        patch.object(pipeline.transcode, "detect_metadata", return_value=METADATA),
        patch.object(
            pipeline, "probe_video_encoder", side_effect=lambda path: path.read_text().split()[1]
        ),
        patch.object(pipeline, "check_source_speeds"),
        patch.object(pipeline, "Merger") as merger,
        patch.object(pipeline, "get_temp_dir", side_effect=state.new_temp_dir),
    ):
        executor.return_value = MagicMock()
        executor.return_value.build_transcode_command.side_effect = state.command
        executor.return_value.run.side_effect = state.encode
        executor.return_value.probe_clip_timing.return_value = ClipTiming(5, 5, 0)
        merger.return_value.merge.side_effect = state.merge
        yield state


def _merged(encoder: str, clips: str = "abc") -> list[str]:
    return [f"{clip} {encoder}" for clip in clips]


def test_temporary_hardware_failure_encodes_only_that_clip_again(shoot: Shoot) -> None:
    """한 번 실패한 클립만 하드웨어로 다시 변환해 나머지 클립을 느린 인코더로 바꾸지 않는다."""
    shoot.fails = lambda clip, encoder: (
        (clip, encoder) == ("b", HARDWARE) and shoot.encodes.count(("b", HARDWARE)) == 1
    )
    assert shoot.run() == [
        ("a", HARDWARE),
        ("b", HARDWARE),
        ("b", SOFTWARE),
        ("c", HARDWARE),
        ("b", HARDWARE),
    ]
    assert shoot.merged == _merged(HARDWARE)


@pytest.mark.parametrize("parallel", [1, 2])
@pytest.mark.parametrize("broken", ["a", "b", "bc"])
def test_repeated_hardware_failure_moves_every_clip_to_software(
    shoot: Shoot, broken: str, parallel: int
) -> None:
    shoot.fails = lambda clip, encoder: encoder == HARDWARE and clip in broken
    encodes = shoot.run(parallel=parallel)
    assert shoot.merged == _merged(SOFTWARE)
    # 느린 소프트웨어 변환은 모든 클립에 한 번씩만 하고, 하드웨어는 실패한 클립만 다시 시도한다.
    for clip in "abc":
        assert encodes.count((clip, HARDWARE)) == (2 if clip in broken else 1)
        assert encodes.count((clip, SOFTWARE)) == 1


@pytest.mark.parametrize("available", [True, False])
def test_same_encoder_for_every_clip_needs_no_extra_work(shoot: Shoot, available: bool) -> None:
    shoot.fails = lambda _clip, encoder: encoder == HARDWARE and not available
    attempts = [HARDWARE] if available else [HARDWARE, SOFTWARE]
    assert shoot.run() == [(clip, encoder) for clip in "abc" for encoder in attempts]


def test_h264_results_can_be_mixed(shoot: Shoot) -> None:
    """concat은 H.264만 클립마다 디코딩 설정을 넣어 주므로 다시 변환할 필요가 없다."""
    shoot.fails = lambda clip, encoder: (clip, encoder) == ("b", "h264_videotoolbox")
    assert len(shoot.run(codec="h264")) == 4
    assert shoot.merged == ["a h264_videotoolbox", "b libx264", "c h264_videotoolbox"]


def test_failed_conversion_stops_before_merging(shoot: Shoot) -> None:
    shoot.fails = lambda clip, encoder: (clip, encoder) in {("b", HARDWARE), ("c", SOFTWARE)}
    with pytest.raises(FFmpegError):
        shoot.run()
    assert shoot.encodes[-1] == ("c", SOFTWARE)
    assert shoot.merged == []
    assert not (shoot.root / "out.mp4").exists()


def test_interrupted_hardware_retry_leaves_no_untracked_file(shoot: Shoot) -> None:
    """옮겨 둔 소프트웨어 변환본은 작업 기록에 없어 남으면 다음 실행에서도 지워지지 않는다."""

    def fails(clip: str, encoder: str) -> bool:
        if shoot.encodes.count(("b", HARDWARE)) == 2:
            raise KeyboardInterrupt
        return (clip, encoder) == ("b", HARDWARE)

    shoot.fails = fails
    with pytest.raises(KeyboardInterrupt):
        shoot.run()
    assert list((shoot.root / "run1").glob("*.software.mp4")) == []


def test_software_results_are_reused_by_the_next_run(shoot: Shoot) -> None:
    """소프트웨어로 맞춘 변환본도 요청한 설정대로 만든 결과이므로 다시 쓴다."""
    shoot.fails = lambda clip, encoder: (clip, encoder) == ("b", HARDWARE)
    shoot.run(keep_temp=True)
    assert shoot.run(keep_temp=True) == []
    assert shoot.merged == _merged(SOFTWARE)


def test_software_result_without_a_requested_effect_is_encoded_again(shoot: Shoot) -> None:
    """무음 분석이 처음에만 실패했으면 무음이 남은 변환본을 다음 실행에서 다시 쓰지 않는다."""
    shoot.fails = lambda clip, encoder: (clip, encoder) == ("b", HARDWARE)
    failed: list[Path] = []

    def analyze(path: Path, **_kwargs: object) -> list[SilenceSegment]:
        if path.stem == "b" and not failed:
            failed.append(path)
            raise FFmpegError("failed")
        return []

    with patch("tubearchive.domain.media.transcoder.SilenceAnalyzer") as analyzer:
        analyzer.return_value.analyze.side_effect = analyze
        shoot.run(keep_temp=True, trim_silence=True)
        assert shoot.run(keep_temp=True, trim_silence=True) == [("b", HARDWARE), ("b", SOFTWARE)]


def test_kept_results_follow_a_clip_that_only_software_can_encode(shoot: Shoot) -> None:
    """이전 변환본을 다시 변환한 뒤에도 섞여 있으면 그대로 합치지 않는다."""
    shoot.run(keep_temp=True)
    shoot.add_clips("d")
    shoot.fails = lambda clip, encoder: (clip, encoder) == ("d", HARDWARE)
    shoot.run(keep_temp=True)
    assert shoot.merged == _merged(SOFTWARE, "abcd")
