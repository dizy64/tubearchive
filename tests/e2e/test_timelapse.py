"""타임랩스 생성 E2E 테스트.

파이프라인(트랜스코딩+병합) 이후 TimelapseGenerator를 실행하여
배속, 오디오 유지, 해상도 변환을 검증한다.
"""

import os
import shutil
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from tubearchive.app.cli.main import run_pipeline
from tubearchive.domain.media.timelapse import TimelapseGenerator

from .conftest import (
    create_test_video,
    get_audio_stream_count,
    get_video_duration,
    make_pipeline_args,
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
        e2e_video_dir: Path,
        e2e_output_dir: Path,
        e2e_db: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """10초 영상 → 파이프라인 → 10x 타임랩스 → 약 1초 출력."""
        create_test_video(e2e_video_dir / "clip.mov", duration=10.0)

        output_file = e2e_output_dir / "merged.mp4"
        args = make_pipeline_args(
            [e2e_video_dir],
            output_file,
            db_path=e2e_db,
            monkeypatch=monkeypatch,
        )
        merged = run_pipeline(args)

        timelapse_out = e2e_output_dir / "timelapse.mp4"
        generator = TimelapseGenerator()
        generator.generate(
            input_path=merged,
            output_path=timelapse_out,
            speed=10,
            keep_audio=False,
        )

        assert timelapse_out.exists()
        duration = get_video_duration(timelapse_out)
        # 10초 / 10배속 ≈ 1초 (±0.5초 허용)
        assert abs(duration - 1.0) < 0.5

    def test_timelapse_with_audio(
        self,
        e2e_video_dir: Path,
        e2e_output_dir: Path,
        e2e_db: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """6초 영상 → 파이프라인 → 2x 타임랩스(오디오 유지) → 오디오 스트림 존재."""
        create_test_video(e2e_video_dir / "clip.mov", duration=6.0, audio=True)

        output_file = e2e_output_dir / "merged.mp4"
        args = make_pipeline_args(
            [e2e_video_dir],
            output_file,
            db_path=e2e_db,
            monkeypatch=monkeypatch,
        )
        merged = run_pipeline(args)

        timelapse_out = e2e_output_dir / "timelapse_audio.mp4"
        generator = TimelapseGenerator()
        generator.generate(
            input_path=merged,
            output_path=timelapse_out,
            speed=2,
            keep_audio=True,
        )

        assert timelapse_out.exists()
        assert get_audio_stream_count(timelapse_out) >= 1

        duration = get_video_duration(timelapse_out)
        # 6s / 2x ≈ 3s (±0.5s tolerance)
        assert abs(duration - 3.0) < 0.5

    def test_timelapse_resolution(
        self,
        e2e_video_dir: Path,
        e2e_output_dir: Path,
        e2e_db: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """5초 영상 → 파이프라인 → 5x 타임랩스(720p) → 1280x720 출력."""
        create_test_video(
            e2e_video_dir / "clip.mov",
            duration=5.0,
            width=1920,
            height=1080,
        )

        output_file = e2e_output_dir / "merged.mp4"
        args = make_pipeline_args(
            [e2e_video_dir],
            output_file,
            db_path=e2e_db,
            monkeypatch=monkeypatch,
        )
        merged = run_pipeline(args)

        timelapse_out = e2e_output_dir / "timelapse_720p.mp4"
        generator = TimelapseGenerator()
        generator.generate(
            input_path=merged,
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
            sys.executable,
            "-m",
            "tubearchive",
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


def test_cli_presets_render_single_upload(
    e2e_video_dir: Path, e2e_output_dir: Path, e2e_db: Path, tmp_path: Path
) -> None:
    """단일 파일도 처리한 결과와 실제 생성된 썸네일만 전송 단계에 전달한다."""
    from tubearchive.app.cli.main import main
    from tubearchive.domain.media.detector import detect_metadata
    from tubearchive.domain.media.scanner import scan_videos
    from tubearchive.infra.db import database_session
    from tubearchive.infra.db.repository import TranscodingJobRepository, VideoRepository

    source = create_test_video(e2e_video_dir / "original.mp4", duration=3, width=320, height=180)
    original = source.read_bytes()
    settings = tmp_path / "config.toml"
    settings.write_text('[presets.clip]\nthumbnail = true\ntimelapse = "2x"\n')
    output = e2e_output_dir / "clip%02d.mp4"
    protected = e2e_output_dir / "clip01_thumb_01.jpg"
    protected.write_bytes(b"existing")
    env = {key: value for key, value in os.environ.items() if not key.startswith("TUBEARCHIVE_")}
    env.update(HOME=str(tmp_path), TUBEARCHIVE_DB_PATH=str(e2e_db))
    argv = [
        "tubearchive",
        "--config",
        str(settings),
        "--preset",
        "clip",
        "--upload",
        "-o",
        str(output),
        str(source),
    ]
    with (
        patch.dict(os.environ, env, clear=True),
        patch("sys.argv", argv),
        patch("tubearchive.app.cli.main.setup_logging"),
        patch("tubearchive.app.cli.main._upload_after_pipeline") as upload,
    ):
        # 외부 녹음이나 효과가 다른 이전 실행의 완료본은 프리셋 업로드에 쓰지 않는다.
        previous = create_test_video(
            tmp_path / "previous.mp4", duration=1, width=320, height=180, audio=False
        )
        old_data = previous.read_bytes()
        with database_session() as db:
            video_id = VideoRepository(db).create(scan_videos([source])[0], detect_metadata(source))
            jobs = TranscodingJobRepository(db)
            old_job = jobs.create(video_id)
            jobs.mark_completed(old_job, previous)
        main()
        with database_session() as db:
            latest = TranscodingJobRepository(db).get_latest_by_video_id(video_id)
            assert latest is not None and latest.id != old_job
        assert previous.read_bytes() == old_data
        assert get_video_duration(output) == pytest.approx(3, abs=0.25)
        assert get_audio_stream_count(output) == 1
    upload.assert_called_once()
    assert upload.call_args.args[0] == output
    assert output.is_file() and source.read_bytes() == original
    assert (e2e_output_dir / "clip%02d_timelapse_2x.mp4").is_file()
    thumbnails = upload.call_args.kwargs["generated_thumbnail_paths"]
    assert len(thumbnails) == 3
    assert all(path.is_file() and "clip%02d" in path.name for path in thumbnails)
    assert protected.read_bytes() == b"existing"

    from tubearchive.infra.ffmpeg.thumbnail import _probe_image_size, prepare_thumbnail_for_youtube

    sibling = thumbnails[0].with_name(f"{thumbnails[0].stem}_youtube.jpg")
    sibling.write_bytes(b"existing")
    prepared = prepare_thumbnail_for_youtube(thumbnails[0])
    try:
        width, height = _probe_image_size(prepared)
        assert width >= 1280 and height >= 720
        assert sibling.read_bytes() == protected.read_bytes() == b"existing"
        assert thumbnails[0].is_file()
    finally:
        if prepared != thumbnails[0].resolve():
            prepared.unlink(missing_ok=True)
