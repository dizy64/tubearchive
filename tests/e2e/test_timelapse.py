"""타임랩스 생성 E2E 테스트.

파이프라인(트랜스코딩+병합) 이후 TimelapseGenerator를 실행하여
배속, 오디오 유지, 해상도 변환을 검증한다.
"""

import os
import shutil
import subprocess
from pathlib import Path

import pytest

from tubearchive.domain.media.timelapse import TimelapseGenerator

from .conftest import (
    FAST_CLI,
    create_test_video,
    get_audio_stream_count,
    get_video_duration,
    probe_video,
)

pytestmark = [
    pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg not installed"),
    pytest.mark.e2e_shard3,
]


class TestTimelapse:
    """타임랩스 생성 E2E 테스트."""

    def test_timelapse_basic(
        self,
        pipeline_output: Path,
        e2e_output_dir: Path,
    ) -> None:
        """파이프라인 결과(9초) → 9x 타임랩스 → 약 1초 출력."""
        timelapse_out = e2e_output_dir / "timelapse.mp4"
        generator = TimelapseGenerator()
        generator.generate(
            input_path=pipeline_output,
            output_path=timelapse_out,
            speed=9,
            keep_audio=False,
        )

        assert timelapse_out.exists()
        duration = get_video_duration(timelapse_out)
        # 9초 / 9배속 ≈ 1초 (±0.5초 허용)
        assert abs(duration - 1.0) < 0.5

    def test_timelapse_with_audio(
        self,
        pipeline_output: Path,
        e2e_output_dir: Path,
    ) -> None:
        """파이프라인 결과(9초) → 3x 타임랩스(오디오 유지) → 오디오 스트림 존재."""
        timelapse_out = e2e_output_dir / "timelapse_audio.mp4"
        generator = TimelapseGenerator()
        generator.generate(
            input_path=pipeline_output,
            output_path=timelapse_out,
            speed=3,
            keep_audio=True,
        )

        assert timelapse_out.exists()
        assert get_audio_stream_count(timelapse_out) >= 1

        duration = get_video_duration(timelapse_out)
        # 9s / 3x ≈ 3s (±0.5s tolerance)
        assert abs(duration - 3.0) < 0.5

    def test_timelapse_resolution(
        self,
        pipeline_output: Path,
        e2e_output_dir: Path,
    ) -> None:
        """파이프라인 결과 → 5x 타임랩스(720p) → 1280x720 출력."""
        timelapse_out = e2e_output_dir / "timelapse_720p.mp4"
        generator = TimelapseGenerator()
        generator.generate(
            input_path=pipeline_output,
            output_path=timelapse_out,
            speed=5,
            resolution="720p",
        )

        assert timelapse_out.exists()
        info = probe_video(timelapse_out)
        video_stream = next(s for s in info["streams"] if s["codec_type"] == "video")
        assert int(video_stream["width"]) == 1280
        assert int(video_stream["height"]) == 720


def test_cli_presets_control_rendered_timelapse(
    e2e_video_dir: Path, e2e_output_dir: Path, e2e_db: Path, tmp_path: Path
) -> None:
    """뒤쪽 프리셋의 배속과 CLI 해상도가 실제 별도 영상에 적용된다."""
    source = create_test_video(e2e_video_dir / "clip.mp4", duration=4, width=320, height=180)
    original = source.read_bytes()
    settings = tmp_path / "config.toml"
    settings.write_text(
        '[presets.trip]\nnormalize_audio = false\ntimelapse = "5x"\n'
        '[presets.quick]\ntimelapse = "2x"\ntimelapse_resolution = "720p"\n'
    )
    output = e2e_output_dir / "combined.mp4"
    env = {key: value for key, value in os.environ.items() if not key.startswith("TUBEARCHIVE_")}
    env.update(HOME=str(tmp_path), TUBEARCHIVE_DB_PATH=str(e2e_db))
    result = subprocess.run(
        [
            *FAST_CLI,
            "--config",
            str(settings),
            "--preset",
            "trip,quick",
            "--timelapse-resolution",
            "256x144",
            "--output",
            str(output),
            str(source),
        ],
        env=env,
        capture_output=True,
        text=True,
        timeout=180,
    )
    assert result.returncode == 0, result.stderr[-1000:]
    assert source.read_bytes() == original
    assert abs(get_video_duration(output) - 4) < 0.5
    fast = e2e_output_dir / "combined_timelapse_2x.mp4"
    assert abs(get_video_duration(fast) - 2) < 0.5
    video = next(s for s in probe_video(fast)["streams"] if s["codec_type"] == "video")
    assert (video["width"], video["height"]) == (256, 144)
    assert get_audio_stream_count(fast) == 0
