"""
파이프라인 옵션 E2E 테스트.

dry-run, parallel 등 파이프라인 옵션의 동작을 실제 ffmpeg로 검증한다.

실행:
    uv run pytest tests/e2e/test_pipeline_options.py -v
"""

import json
import logging
import shutil
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest

from tubearchive.app.cli.context import PipelineContext
from tubearchive.app.cli.main import _cmd_dry_run, main, run_pipeline
from tubearchive.domain.media import scanner
from tubearchive.infra.db import database_session
from tubearchive.infra.db.repository import MergeJobRepository, VideoRepository

from .conftest import (
    create_test_video,
    get_video_duration,
    make_pipeline_args,
    probe_video,
)

# ffmpeg 없으면 전체 모듈 스킵
pytestmark = [
    pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg not installed"),
    pytest.mark.e2e_shard1,
]


@pytest.mark.parametrize(
    ("codec", "encoder", "tag"),
    [("av1", "libsvtav1", "av01"), ("vp9", "libvpx-vp9", "vp09"), ("h264", "libx264", "avc1")],
)
def test_selected_output_codec(
    e2e_video_dir: Path,
    e2e_output_dir: Path,
    e2e_db: Path,
    monkeypatch: pytest.MonkeyPatch,
    codec: str,
    encoder: str,
    tag: str,
) -> None:
    encoders = subprocess.check_output(
        ["ffmpeg", "-hide_banner", "-encoders"], text=True, timeout=10
    )
    if encoder not in encoders:
        pytest.skip(f"FFmpeg build without {encoder}")

    source = create_test_video(
        e2e_video_dir / "source.mp4", duration=0.3, width=320, height=180, audio=False
    )
    output = e2e_output_dir / f"{codec}.mp4"
    args = make_pipeline_args(
        [source],
        output,
        db_path=e2e_db,
        monkeypatch=monkeypatch,
        codec=codec,
        fade_duration=0,
        normalize_audio=False,
    )
    run_pipeline(args)
    video, audio = probe_video(output)["streams"]
    assert (video["codec_name"], video["codec_tag_string"]) == (codec, tag)
    assert (video["width"], video["height"], video["color_range"]) == (3840, 2160, "tv")
    assert (audio["codec_name"], audio["sample_rate"]) == ("aac", "48000")


def test_single_upload_converts_current_source_even_after_interrupted_merge(
    e2e_video_dir: Path, e2e_output_dir: Path, e2e_db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tubearchive.domain.media.transcoder import Transcoder

    monkeypatch.setenv("TUBEARCHIVE_DB_PATH", str(e2e_db))
    source = create_test_video(e2e_video_dir / "clip.mp4", duration=0.3, width=320, height=180)
    prior = e2e_output_dir / "previous"
    prior.mkdir()
    with Transcoder(db_path=e2e_db, temp_dir=prior) as worker:
        worker.transcode_video(scanner.scan_videos([source])[0], codec="h264", fade_duration=0)

    create_test_video(source, duration=1.0, width=320, height=180)
    output = e2e_output_dir / "new.mp4"
    args = make_pipeline_args(
        [source],
        output,
        db_path=e2e_db,
        monkeypatch=monkeypatch,
        codec="h264",
        upload=True,
        fade_duration=0,
        normalize_audio=False,
    )
    # 전송 직전까지 실행하고 실제 YouTube 요청은 보내지 않는다.
    assert run_pipeline(args) == output
    video = probe_video(output)["streams"][0]
    assert video["codec_name"] == "h264"
    assert int(video["nb_frames"]) >= 29


class TestDryRun:
    """dry-run 옵션 테스트."""

    def test_dry_run_no_output(
        self,
        e2e_video_dir: Path,
        e2e_output_dir: Path,
        e2e_db: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """dry_run=True → _cmd_dry_run 호출 시 출력 파일 미생성."""
        create_test_video(e2e_video_dir / "clip.mov", duration=2.0)

        output_file = e2e_output_dir / "dry_run_output.mp4"
        args = make_pipeline_args(
            [e2e_video_dir],
            output_file,
            db_path=e2e_db,
            monkeypatch=monkeypatch,
            dry_run=True,
        )

        # dry_run은 main()에서 _cmd_dry_run을 호출하고 run_pipeline을 스킵함
        _cmd_dry_run(args)

        assert not output_file.exists(), "dry-run에서는 출력 파일이 생성되면 안 됨"

    def test_dry_run_warns_slow_remote_source(
        self,
        e2e_video_dir: Path,
        e2e_output_dir: Path,
        e2e_db: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """원격/외장 경로에서 느린 읽기 속도 경고가 출력된다."""
        create_test_video(e2e_video_dir / "clip.mov", duration=2.0)

        output_file = e2e_output_dir / "dry_run_remote.mp4"
        args = make_pipeline_args(
            [e2e_video_dir],
            output_file,
            db_path=e2e_db,
            monkeypatch=monkeypatch,
            dry_run=True,
        )

        caplog.set_level(logging.WARNING)

        monkeypatch.setattr(
            scanner, "_get_remote_source_root", lambda *_args, **_kwargs: Path("/Volumes/RemoteNAS")
        )
        monkeypatch.setattr(
            scanner, "_measure_source_read_speed", lambda *_args, **_kwargs: 2 * 1024 * 1024
        )

        _cmd_dry_run(args)

        assert any("로컬 복사 후 처리하는 것을 권장합니다" in rec.message for rec in caplog.records)


def test_full_range_is_converted_to_limited(
    e2e_video_dir: Path,
    e2e_output_dir: Path,
    e2e_db: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """해상도와 픽셀 포맷이 같아도 색 태그와 실제 휘도가 함께 변환된다."""
    source = e2e_video_dir / "full.mp4"
    # 10비트 검정(Y=64)의 값은 유지한 채 full range로 표시해 변환 여부를 구분한다.
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "color=black:s=3840x2160:r=30000/1001,format=yuv420p10le,setparams=range=full",
            "-f",
            "lavfi",
            "-i",
            "anullsrc=r=48000:cl=stereo,aformat=sample_fmts=s16",
            "-t",
            "0.14",
            "-c:v",
            "libx265",
            "-preset",
            "ultrafast",
            "-x265-params",
            "lossless=1:pools=2:log-level=error",
            "-color_range",
            "pc",
            "-c:a",
            "aac",
            str(source),
        ],
        check=True,
        timeout=30,
    )

    def read_luma(path: Path) -> int:
        result = subprocess.run(
            [
                "ffmpeg",
                "-v",
                "error",
                "-i",
                str(path),
                "-vf",
                "crop=2:2",
                "-frames:v",
                "1",
                "-f",
                "rawvideo",
                "pipe:1",
            ],
            capture_output=True,
            check=True,
            timeout=15,
        )
        return int.from_bytes(result.stdout[:2], "little")

    assert probe_video(source)["streams"][0]["color_range"] == "pc"
    assert read_luma(source) == 64
    args = make_pipeline_args(
        [e2e_video_dir],
        e2e_output_dir / "limited.mp4",
        db_path=e2e_db,
        monkeypatch=monkeypatch,
        fade_duration=0.0,
    )
    output = run_pipeline(args)

    assert probe_video(output)["streams"][0]["color_range"] == "tv"
    # 10비트 limited Y = 64 + 876 * Y / 1023. 인코더의 반올림 오차를 허용한다.
    assert read_luma(output) == pytest.approx(119, abs=3)


@pytest.mark.parametrize("fade_duration", [0.0, 0.5])
def test_lost_input_after_first_clip_does_not_record_partial_merge(
    fade_duration: float,
    e2e_video_dir: Path,
    e2e_output_dir: Path,
    e2e_db: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """첫 변환 직후 입력 경로가 사라져도 남은 한 클립을 병합본으로 기록하지 않는다."""
    from tubearchive.app.cli.context import FileDoneEvent, ProgressEvent
    from tubearchive.infra.ffmpeg.executor import FFmpegError

    for name in ("a.mov", "b.mov"):
        create_test_video(e2e_video_dir / name, duration=0.5)

    output = e2e_output_dir / "merged.mp4"
    args = make_pipeline_args(
        [e2e_video_dir],
        output,
        db_path=e2e_db,
        monkeypatch=monkeypatch,
        sort_key="name",
        fade_duration=fade_duration,
    )
    temp = e2e_output_dir / "temp"
    temp.mkdir()
    monkeypatch.setattr("tubearchive.app.cli.pipeline.get_temp_dir", lambda: temp)
    results = []

    def disconnect(event: ProgressEvent) -> None:
        if isinstance(event, FileDoneEvent):
            results.append((event.filename, event.success))
            if event.file_index == 0 and event.success:
                e2e_video_dir.rename(e2e_video_dir.with_name("offline"))

    # 페이드가 없으면 복사 가능 여부를 판단할 때 두 번째 파일까지 미리 분석한다.
    expected = (
        pytest.raises(FFmpegError)
        if fade_duration == 0
        else pytest.raises(RuntimeError, match=r"ffprobe failed: .*b\.mov")
    )
    with expected:
        run_pipeline(args, context=PipelineContext(on_progress=disconnect))

    assert not e2e_video_dir.exists()
    assert results == [("a.mov", True), ("b.mov", False)]
    assert not output.exists()
    with database_session() as conn:
        assert MergeJobRepository(conn).get_by_output_path(output) is None


@pytest.fixture
def copy_source(e2e_video_dir: Path, e2e_db: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """스트림 복사 조건을 충족하는 HEVC와 48 kHz AAC 입력."""
    temp = e2e_db.parent / "work"
    temp.mkdir()
    monkeypatch.setattr("tubearchive.app.cli.pipeline.get_temp_dir", lambda: temp)
    first = e2e_video_dir / "a.mp4"
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "color=blue:s=3840x2160:r=30000/1001:d=1,format=yuv420p10le",
            "-f",
            "lavfi",
            "-i",
            "anullsrc=r=48000:cl=stereo:d=1",
            "-c:a",
            "aac",
            "-c:v",
            "libx265",
            "-preset",
            "ultrafast",
            "-x265-params",
            "pools=2:log-level=error",
            "-colorspace",
            "bt709",
            "-color_trc",
            "bt709",
            "-color_primaries",
            "bt709",
            "-color_range",
            "tv",
            str(first),
        ],
        check=True,
        timeout=30,
    )
    return first


def test_copy_merge_handles_audio_timestamp_overlap(
    copy_source: Path, e2e_output_dir: Path
) -> None:
    """정상 AAC의 경계 타임스탬프를 FFmpeg가 조정해도 두 클립을 모두 병합한다."""
    from tubearchive.domain.media.merger import Merger

    output = e2e_output_dir / "merged.mp4"
    Merger(temp_dir=e2e_output_dir).merge([copy_source, copy_source], output)
    assert get_video_duration(output) == pytest.approx(2, abs=0.1)
    assert [s["codec_name"] for s in probe_video(output)["streams"]] == ["hevc", "aac"]


def test_copy_merge_losing_second_input_keeps_previous_output(
    copy_source: Path, e2e_output_dir: Path, e2e_db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """재인코딩을 건너뛴 경우 concat이 둘째 입력을 열지 못하면 이전 출력을 보존한다."""
    from tubearchive.app.cli.context import FileDoneEvent, ProgressEvent

    first = copy_source
    second = first.with_name("b.mp4")
    shutil.copyfile(first, second)
    output = e2e_output_dir / "merged.mp4"
    output.write_bytes(b"previous")
    args = make_pipeline_args(
        [first, second],
        output,
        db_path=e2e_db,
        monkeypatch=monkeypatch,
        sort_key="name",
        fade_duration=0.0,
    )

    def disconnect(event: ProgressEvent) -> None:
        if isinstance(event, FileDoneEvent) and event.filename == second.name and event.success:
            second.rename(second.with_suffix(".offline"))

    with pytest.raises(RuntimeError, match="FFmpeg merge failed"):
        run_pipeline(args, context=PipelineContext(on_progress=disconnect))

    assert not second.exists()
    assert output.read_bytes() == b"previous"
    assert list(e2e_output_dir.iterdir()) == [output]
    with database_session() as conn:
        assert MergeJobRepository(conn).get_by_output_path(output) is None


@pytest.mark.parametrize("multiple", [False, True])
def test_copy_rejects_short_read(
    multiple: bool,
    copy_source: Path,
    e2e_output_dir: Path,
    e2e_db: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tubearchive.app.cli.context import FileDoneEvent, ProgressEvent

    output = e2e_output_dir / "merged.mp4"
    output.write_bytes(b"previous")
    targets = [copy_source]
    if multiple:
        # 조각 경계에서 끊긴 MP4는 정상 EOF처럼 읽혀 FFmpeg가 오류를 보고하지 않는다.
        fragment = copy_source.with_name("b.mp4")
        subprocess.run(
            [
                "ffmpeg",
                "-v",
                "error",
                "-i",
                str(copy_source),
                "-c",
                "copy",
                "-movflags",
                "+empty_moov+default_base_moof",
                "-frag_duration",
                "500000",
                str(fragment),
            ],
            check=True,
            timeout=30,
        )
        data = fragment.read_bytes()
        boundary = data.index(b"moof", data.index(b"moof") + 4) - 4
        targets.append(fragment)
    else:
        boundary = copy_source.stat().st_size // 2
    args = make_pipeline_args(
        targets, output, db_path=e2e_db, monkeypatch=monkeypatch, fade_duration=0.0
    )

    def truncate(event: ProgressEvent) -> None:
        if (
            isinstance(event, FileDoneEvent)
            and event.success
            and event.file_index == len(targets) - 1
        ):
            with targets[-1].open("r+b") as stream:
                stream.truncate(boundary)

    with pytest.raises(OSError, match="크기"):
        run_pipeline(args, context=PipelineContext(on_progress=truncate))
    assert output.read_bytes() == b"previous"
    with database_session() as conn:
        assert MergeJobRepository(conn).get_by_output_path(output) is None


@pytest.mark.parametrize("link", [False, True])
def test_reencoding_cannot_replace_source(
    e2e_video_dir: Path, e2e_db: Path, monkeypatch: pytest.MonkeyPatch, link: bool
) -> None:
    source = create_test_video(e2e_video_dir / "original.mp4", duration=1, width=320, height=180)
    before = source.read_bytes()
    monkeypatch.chdir(e2e_video_dir)
    output = Path("link.mp4") if link else Path(source.name)
    if link:
        output.symlink_to(source)
    args = make_pipeline_args([source], output, db_path=e2e_db, monkeypatch=monkeypatch)
    temp = e2e_db.parent / "work"
    temp.mkdir()
    monkeypatch.setattr("tubearchive.app.cli.pipeline.get_temp_dir", lambda: temp)

    # 경로가 바뀌기 전에 원본과 출력이 같은 파일인지 확인해야 한다.
    def unexpected_transcode(*args: object) -> None:
        pytest.fail("출력이 원본이면 변환 전에 거부해야 합니다.")

    monkeypatch.setattr("tubearchive.app.cli.pipeline._run_transcoding", unexpected_transcode)
    with pytest.raises(ValueError, match="심볼릭 링크" if link else "입력 파일"):
        run_pipeline(args)
    assert source.read_bytes() == before


@pytest.mark.parametrize("method", ["rename", "copy_over_existing"])
def test_original_moved_to_output_after_transcoding_is_protected(
    e2e_video_dir: Path, e2e_db: Path, monkeypatch: pytest.MonkeyPatch, method: str
) -> None:
    from tubearchive.app.cli.context import FileDoneEvent, ProgressEvent

    source = create_test_video(e2e_video_dir / "original.mp4", duration=1, width=320, height=180)
    before = source.read_bytes()
    output = source.with_name("merged.mp4")
    if method == "copy_over_existing":
        output.write_bytes(b"previous")
    args = make_pipeline_args([source], output, db_path=e2e_db, monkeypatch=monkeypatch)
    temp = e2e_db.parent / "work"
    temp.mkdir()
    monkeypatch.setattr("tubearchive.app.cli.pipeline.get_temp_dir", lambda: temp)

    def move(event: ProgressEvent) -> None:
        if isinstance(event, FileDoneEvent) and event.success:
            if method == "rename":
                source.rename(output)
            else:
                import shutil

                shutil.copy2(source, output)
                source.unlink()

    with pytest.raises(ValueError, match="입력 파일"):
        run_pipeline(args, context=PipelineContext(on_progress=move))
    assert not source.exists()
    assert output.read_bytes() == before


def test_truncated_video_is_not_published(
    e2e_video_dir: Path, e2e_output_dir: Path, e2e_db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """컨테이너 헤더는 정상이어도 입력을 끝까지 읽지 못하면 변환 실패로 처리한다."""
    from tubearchive.domain.models.job import JobStatus
    from tubearchive.infra.db.repository import TranscodingJobRepository
    from tubearchive.infra.ffmpeg.executor import FFmpegError

    source = e2e_video_dir / "interrupted.mp4"
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=s=320x180:r=24:d=1.5",
            "-c:v",
            "libx264",
            "-movflags",
            "+faststart",
            str(source),
        ],
        check=True,
        timeout=30,
    )
    with source.open("r+b") as clip:
        clip.truncate(source.stat().st_size // 2)
    assert get_video_duration(source) == pytest.approx(1.5)
    output = e2e_output_dir / "incomplete.mp4"
    args = make_pipeline_args([source], output, db_path=e2e_db, monkeypatch=monkeypatch)
    temp = e2e_db.parent / "work"
    temp.mkdir()
    monkeypatch.setattr("tubearchive.app.cli.pipeline.get_temp_dir", lambda: temp)

    with pytest.raises(FFmpegError):
        run_pipeline(args)
    assert not output.exists()
    with database_session() as conn:
        assert MergeJobRepository(conn).get_by_output_path(output) is None
        video = VideoRepository(conn).get_by_path(source.resolve())
        assert video is not None
        job = TranscodingJobRepository(conn).get_latest_by_video_id(video.id)
        assert job is not None and job.status == JobStatus.FAILED


class TestParallel:
    """parallel 옵션 테스트."""

    def test_parallel_transcoding(
        self,
        e2e_video_dir: Path,
        e2e_output_dir: Path,
        e2e_db: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """parallel=2로 2개 영상을 병렬 트랜스코딩 후 병합."""
        create_test_video(e2e_video_dir / "clip_001.mov", duration=2.0)
        create_test_video(e2e_video_dir / "clip_002.mov", duration=2.0)

        output_file = e2e_output_dir / "parallel_output.mp4"
        args = make_pipeline_args(
            [e2e_video_dir],
            output_file,
            db_path=e2e_db,
            monkeypatch=monkeypatch,
            parallel=2,
        )

        result_path = run_pipeline(args)

        assert result_path.exists(), "병렬 트랜스코딩 결과 파일이 존재해야 함"
        assert result_path.stat().st_size > 0

        info = probe_video(result_path)
        video_stream = next(s for s in info["streams"] if s["codec_type"] == "video")
        assert video_stream["codec_name"] == "hevc"


class TestTemplateOptions:
    """템플릿 옵션 테스트."""

    def test_template_intro_and_outro_merged(
        self,
        e2e_video_dir: Path,
        e2e_output_dir: Path,
        e2e_db: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """인트로/아웃트로 템플릿 지정 시 본문 앞뒤에 병합된다."""
        intro = e2e_video_dir / "intro.mov"
        body = e2e_video_dir / "body.mov"
        outro = e2e_video_dir / "outro.mov"
        create_test_video(intro, duration=1.0)
        create_test_video(body, duration=1.5)
        create_test_video(outro, duration=1.0)

        output_file = e2e_output_dir / "templated_output.mp4"
        args = make_pipeline_args(
            [body],
            output_file,
            db_path=e2e_db,
            monkeypatch=monkeypatch,
            template_intro=intro,
            template_outro=outro,
        )

        context = PipelineContext()
        result_path = run_pipeline(args, context=context)
        duration = get_video_duration(result_path)

        assert result_path.exists()
        assert duration >= 3.0

        # 출력에는 양쪽 템플릿이 포함되지만 원본 이력과 챕터에는 본편만 남는다.
        assert context.merge_job_id is not None
        with database_session() as conn:
            job = MergeJobRepository(conn).get_by_id(context.merge_job_id)
            main_video = VideoRepository(conn).get_by_path(body.resolve())
        assert job is not None and main_video is not None
        assert job.video_ids == [main_video.id]
        assert job.clips_info_json is not None
        assert [clip["name"] for clip in json.loads(job.clips_info_json)] == [body.name]


class TestWatchMode:
    """watch 모드 호출 e2e 테스트."""

    def test_main_uses_watch_mode(self, e2e_video_dir: Path) -> None:
        """--watch 옵션 시 main에서 watch 모드 핸들러를 호출."""
        watch_dir = e2e_video_dir / "watch"
        watch_dir.mkdir()

        with (
            patch("tubearchive.app.cli.main._run_watch_mode") as mock_run_watch_mode,
            patch("sys.argv", ["tubearchive", "--watch", str(watch_dir)]),
        ):
            main()

        mock_run_watch_mode.assert_called_once()


class TestWatermark:
    """워터마크 옵션 테스트."""

    def test_pipeline_with_watermark(
        self,
        e2e_video_dir: Path,
        e2e_output_dir: Path,
        e2e_db: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """워터마크 옵션으로 run_pipeline 실행."""
        create_test_video(e2e_video_dir / "clip.mov", duration=2.0)

        output_file = e2e_output_dir / "watermark_output.mp4"
        args = make_pipeline_args(
            [e2e_video_dir],
            output_file,
            db_path=e2e_db,
            monkeypatch=monkeypatch,
            watermark=True,
            watermark_pos="top-left",
            watermark_size=36,
            watermark_color="yellow",
            watermark_alpha=0.7,
        )

        result_path = run_pipeline(args)

        assert result_path == output_file
        assert result_path.exists()
        assert result_path.stat().st_size > 0
