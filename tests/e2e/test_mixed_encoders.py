"""디코딩 설정이 다른 HEVC 클립을 합친 결과가 끝까지 재생되는지 확인한다.

VideoToolbox가 없는 CI에서도 실행하도록 설정이 다른 libx265 두 가지로 두 인코더를 대신한다.
"""

import shutil
import subprocess
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from tubearchive.app.cli.main import run_pipeline
from tubearchive.domain.media.detector import detect_metadata
from tubearchive.infra.ffmpeg.executor import FFmpegExecutor
from tubearchive.infra.ffmpeg.profiles import CODEC_PROFILES

from .conftest import create_test_video, make_pipeline_args, probe_video

pytestmark = [
    pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg not installed"),
]


def _assert_fully_decodable(path: Path) -> None:
    decoded = subprocess.run(
        ["ffmpeg", "-v", "error", "-i", path, "-map", "0:v", "-f", "framemd5", "-"],
        capture_output=True,
        text=True,
        check=True,
        timeout=120,
    )
    frames = [line for line in decoded.stdout.splitlines() if not line.startswith("#")]
    assert not decoded.stderr
    assert len(frames) == int(probe_video(path)["streams"][0]["nb_frames"])


class Encoders:
    """시도한 인코딩을 순서대로 모으고 지정한 클립의 하드웨어 인코딩을 실패시킨다."""

    def __init__(self) -> None:
        self.attempts: list[tuple[str, str]] = []
        self.failures: list[str] = []


@pytest.fixture
def encoders(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Encoders:
    monkeypatch.setattr("tubearchive.app.cli.pipeline.io_utils.TEMP_ROOT", tmp_path / "temp-root")
    # 생성 시각을 읽는 방법은 환경마다 다르므로 촬영 순서를 이름순으로 고정한다.
    monkeypatch.setattr(
        "tubearchive.domain.media.scanner._get_creation_time",
        lambda path: datetime(2026, 1, 1 + "ab".index(path.stem)),
    )
    state = Encoders()
    build = FFmpegExecutor.build_transcode_command

    def substitute(self: FFmpegExecutor, *args: Any, **kwargs: Any) -> list[str]:
        clip, profile = kwargs["input_path"].stem, kwargs["profile"]
        hardware = "videotoolbox" in profile.video_codec
        state.attempts.append((clip, "hardware" if hardware else "software"))
        if hardware and clip in state.failures:
            state.failures.remove(clip)
            profile = replace(profile, video_codec="hevc_videotoolbox_busy")
        elif hardware:
            software = CODEC_PROFILES["hevc"][-1]
            profile = replace(software, extra_args=(*software.extra_args, "-preset", "medium"))
        if clip == "b":
            # 세로 클립처럼 화소 비율이 다르면 인코더가 같아도 디코딩 설정의 값은 달라진다.
            profile = replace(profile, extra_args=(*profile.extra_args, "-aspect", "4:3"))
        return build(self, *args, **kwargs | {"profile": profile})

    monkeypatch.setattr(FFmpegExecutor, "build_transcode_command", substitute)
    return state


@pytest.mark.parametrize(
    ("failures", "retried"),
    [
        (0, []),
        (1, [("b", "hardware")]),
        (2, [("b", "hardware"), ("b", "software"), ("a", "software")]),
    ],
)
def test_result_is_decodable_when_one_clip_changes_encoder(
    e2e_video_dir: Path,
    e2e_output_dir: Path,
    e2e_db: Path,
    monkeypatch: pytest.MonkeyPatch,
    encoders: Encoders,
    tmp_path: Path,
    failures: int,
    retried: list[tuple[str, str]],
) -> None:
    """화소 비율만 달라 디코딩 설정이 조금 다른 결과는 그대로 합쳐도 되므로 다시 변환하지 않는다."""
    for name in "ab":
        create_test_video(e2e_video_dir / f"{name}.mp4", duration=0.5)
    encoders.failures = ["b"] * failures

    merged = run_pipeline(
        make_pipeline_args(
            [e2e_video_dir],
            e2e_output_dir / "merged.mp4",
            db_path=e2e_db,
            monkeypatch=monkeypatch,
            keep_temp=True,
        )
    )

    parts = (tmp_path / "temp-root").rglob("transcoded_*.mp4")
    assert len({detect_metadata(part).decoder_config for part in parts}) == 2
    _assert_fully_decodable(merged)
    first = [("a", "hardware"), ("b", "hardware"), *[("b", "software")] * bool(failures)]
    assert encoders.attempts == first + retried


@pytest.mark.parametrize(
    ("options", "copied"),
    [(("-crf", "40"), True), (("-preset", "medium"), False)],
)
def test_originals_are_copied_only_with_the_same_decoder_config(
    e2e_video_dir: Path,
    e2e_output_dir: Path,
    e2e_db: Path,
    monkeypatch: pytest.MonkeyPatch,
    encoders: Encoders,
    options: tuple[str, str],
    copied: bool,
) -> None:
    """화질만 다른 원본은 그대로 합치고 디코딩 설정이 다른 원본은 모두 다시 변환한다."""
    software = CODEC_PROFILES["hevc"][-1]
    source = ["-f", "lavfi", "-i", "testsrc2=size=3840x2160:rate=30000/1001:duration=0.3"]
    color = ["-color_primaries", "bt709", "-color_trc", "bt709", "-colorspace", "bt709"]
    base = [*software.to_ffmpeg_args(), "-b:v", "0", "-s", "3840x2160", "-crf", "35"]
    for name, extra in (("a", ()), ("b", options)):
        output = e2e_video_dir / f"{name}.mp4"
        command = ["ffmpeg", "-v", "error", *source, *base, *color, *extra, output]
        subprocess.run(command, check=True, timeout=120)

    merged = run_pipeline(
        make_pipeline_args(
            [e2e_video_dir],
            e2e_output_dir / "merged.mp4",
            db_path=e2e_db,
            monkeypatch=monkeypatch,
            fade_duration=0.0,
        )
    )

    _assert_fully_decodable(merged)
    assert encoders.attempts == ([] if copied else [("a", "hardware"), ("b", "hardware")])
