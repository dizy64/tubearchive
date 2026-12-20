"""
스케줄 업로드 E2E 테스트.

실제 파이프라인과 CLI 인자 파싱을 포함한 통합 테스트.
YouTube 업로드는 mock으로 처리하여 실제 API 호출 없이 검증.
"""

import os
import shutil
import subprocess
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from tubearchive.app.cli.main import create_parser, parse_schedule_datetime, validate_args
from tubearchive.infra.youtube.uploader import UploadResult

from .conftest import create_bgm_audio, create_test_video

# ffmpeg 없으면 전체 모듈 스킵
pytestmark = [
    pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg not installed"),
    pytest.mark.e2e_shard1,
]


# ---------- Fixtures ----------


@pytest.fixture(autouse=True)
def isolate_upload_environment(monkeypatch: pytest.MonkeyPatch, e2e_db: Path) -> None:
    """사용자의 백업·아카이브·감시 설정을 합성 영상에 적용하지 않는다."""
    for key in list(os.environ):
        if key.startswith("TUBEARCHIVE_"):
            monkeypatch.delenv(key)
    monkeypatch.setenv("TUBEARCHIVE_DB_PATH", str(e2e_db))


@pytest.fixture
def test_videos_for_upload(e2e_video_dir: Path) -> Path:
    """업로드 테스트용 영상 2개 생성."""
    create_test_video(e2e_video_dir / "clip_001.mov", duration=2.0)
    create_test_video(e2e_video_dir / "clip_002.mov", duration=2.0)
    return e2e_video_dir


@pytest.fixture
def future_schedule() -> str:
    """미래 시간 스케줄 (고정: 2050년)."""
    return "2050-12-31T23:59:59+09:00"


# ---------- 테스트 ----------


class TestScheduleParsing:
    """스케줄 파싱 E2E 테스트."""

    def test_parse_iso8601_with_timezone(self) -> None:
        """ISO 8601 형식 (타임존 포함) 파싱."""
        schedule = "2050-12-31T23:59:59+09:00"
        result = parse_schedule_datetime(schedule)
        assert result == "2050-12-31T23:59:59+09:00"

    def test_parse_space_separated_format(self) -> None:
        """공백 구분 형식 자동 변환."""
        schedule = "2050-12-31 23:59:59+09:00"
        result = parse_schedule_datetime(schedule)
        assert result == "2050-12-31T23:59:59+09:00"

    def test_auto_add_timezone(self) -> None:
        """타임존 없으면 로컬 타임존 자동 추가."""
        schedule = "2050-12-31T23:59:59"
        result = parse_schedule_datetime(schedule)
        # 로컬 타임존이 추가되어야 함
        assert result.startswith("2050-12-31T23:59:59")
        assert "+" in result or "-" in result or result.endswith("Z")

    def test_past_time_raises_with_details(self) -> None:
        """과거 시간은 상세한 에러 메시지와 함께 실패."""
        with pytest.raises(ValueError) as exc_info:
            parse_schedule_datetime("2020-01-01T00:00:00+09:00")
        error_msg = str(exc_info.value)
        assert "future" in error_msg.lower()
        assert any(word in error_msg for word in ["전", "ago", "Current time"])


class TestScheduleWithCLI:
    """CLI 인자 파싱 E2E 테스트."""

    def test_schedule_option_in_parser(self, future_schedule: str) -> None:
        """--schedule 옵션이 파서에서 올바르게 파싱됨."""
        parser = create_parser()
        args = parser.parse_args(["--schedule", future_schedule, "/dummy/path"])
        assert args.schedule == future_schedule

    def test_validated_args_includes_schedule(
        self, test_videos_for_upload: Path, tmp_path: Path, future_schedule: str
    ) -> None:
        """ValidatedArgs에 schedule이 포함되고 파싱됨."""
        parser = create_parser()
        args = parser.parse_args(
            [
                "--schedule",
                future_schedule,
                "--output",
                str(tmp_path),
                str(test_videos_for_upload),
            ]
        )

        validated_args = validate_args(args)
        assert validated_args.schedule is not None
        assert validated_args.schedule.startswith("2050-")


class TestScheduleUploadIntegration:
    """스케줄 업로드 통합 테스트 (mock YouTube)."""

    @patch("tubearchive.app.cli.upload.upload_to_youtube")
    def test_upload_with_schedule(
        self,
        mock_upload: MagicMock,
        test_videos_for_upload: Path,
        e2e_output_dir: Path,
        future_schedule: str,
    ) -> None:
        """--upload --schedule에서 업로드 예약 시각 전달을 검증."""
        from tubearchive.app.cli.main import (
            _upload_after_pipeline,
            create_parser,
            run_pipeline,
            validate_args,
        )

        # Mock 설정
        mock_upload.return_value = UploadResult.from_video_id(
            "test_video_id",
            "Test Title",
            scheduled_publish_at=future_schedule,
        )

        # 출력 파일명 지정
        output_file = e2e_output_dir / "merged.mp4"

        # CLI 인자 파싱
        parser = create_parser()
        args = parser.parse_args(
            [
                str(test_videos_for_upload),
                "--output",
                str(output_file),
                "--schedule",
                future_schedule,
                "--upload",
                "--upload-title",
                "E2E Test Video",
            ]
        )

        # ValidatedArgs 생성
        validated_args = validate_args(args)

        # 파이프라인 실행 (병합까지)
        output_path = run_pipeline(validated_args)

        _upload_after_pipeline(
            output_path=output_path,
            args=args,
            publish_at=validated_args.schedule,
            generated_thumbnail_paths=validated_args.generated_thumbnail_paths,
            explicit_thumbnail=validated_args.set_thumbnail,
        )

        # 병합 파일 생성 확인
        assert output_path.exists()
        assert output_path.stat().st_size > 0
        assert mock_upload.call_count == 1
        assert mock_upload.call_args.kwargs["publish_at"] == future_schedule
        assert mock_upload.call_args.kwargs["title"] == "E2E Test Video"

    @patch("tubearchive.infra.youtube.auth.get_authenticated_service")
    @patch("tubearchive.infra.youtube.auth.check_auth_status")
    @patch("tubearchive.infra.youtube.uploader.validate_upload")
    @patch("tubearchive.infra.youtube.uploader.YouTubeUploader")
    def test_upload_passes_publish_at_correctly(
        self,
        mock_uploader_class: MagicMock,
        mock_validate: MagicMock,
        mock_check_auth_status: MagicMock,
        mock_get_authenticated_service: MagicMock,
        tmp_path: Path,
        future_schedule: str,
    ) -> None:
        """업로드 시 publish_at이 올바르게 전달됨."""
        from tubearchive.app.cli.main import upload_to_youtube
        from tubearchive.infra.youtube.uploader import UploadValidation

        # Validation mock
        mock_validate.return_value = UploadValidation(
            is_valid=True,
            file_size_bytes=1024,
            duration_seconds=10.0,
            errors=[],
            warnings=[],
        )
        mock_check_auth_status.return_value = MagicMock(
            has_client_secrets=True,
            has_valid_token=True,
        )
        mock_get_authenticated_service.return_value = MagicMock()

        # Mock 인스턴스 설정
        mock_uploader = MagicMock()
        mock_uploader_class.return_value = mock_uploader
        mock_uploader.upload.return_value = UploadResult.from_video_id(
            "test_id",
            "Test",
            scheduled_publish_at=future_schedule,
        )

        # 테스트 파일 생성
        test_file = tmp_path / "test.mp4"
        test_file.write_bytes(b"fake video")

        # 업로드 실행
        upload_to_youtube(
            file_path=test_file,
            title="Test Upload",
            description="Test",
            privacy="unlisted",
            publish_at=future_schedule,
            merge_job_id=None,
            playlist_ids=[],
            chunk_mb=32,
        )

        # publish_at이 전달되었는지 확인
        mock_uploader.upload.assert_called_once()
        call_kwargs = mock_uploader.upload.call_args.kwargs
        assert call_kwargs["publish_at"] == future_schedule

    @patch("tubearchive.app.cli.upload.upload_to_youtube")
    def test_upload_uses_set_thumbnail_option(
        self,
        mock_upload: MagicMock,
        test_videos_for_upload: Path,
        e2e_output_dir: Path,
    ) -> None:
        """--set-thumbnail 지정 시 업로드 요청 인자에 썸네일 경로가 전달된다."""
        from tubearchive.app.cli.main import (
            _upload_after_pipeline,
            create_parser,
            run_pipeline,
            validate_args,
        )

        mock_upload.return_value = None
        output_file = e2e_output_dir / "merged.mp4"
        thumbnail = e2e_output_dir / "cover.jpg"
        thumbnail.write_bytes(b"fake jpg")

        parser = create_parser()
        args = parser.parse_args(
            [
                str(test_videos_for_upload),
                "--output",
                str(output_file),
                "--upload",
                "--set-thumbnail",
                str(thumbnail),
            ]
        )
        validated_args = validate_args(args)
        output_path = run_pipeline(validated_args)
        _upload_after_pipeline(
            output_path=output_path,
            args=args,
            explicit_thumbnail=validated_args.set_thumbnail,
        )

        assert output_path == output_file
        assert output_path.exists()

        mock_upload.assert_called_once()
        call_kwargs = mock_upload.call_args.kwargs
        assert call_kwargs["thumbnail"] == thumbnail

    def test_schedule_without_upload_works(
        self,
        test_videos_for_upload: Path,
        e2e_output_dir: Path,
        future_schedule: str,
    ) -> None:
        """--schedule만 있고 --upload 없으면 병합까지만 실행."""
        from tubearchive.app.cli.main import create_parser, run_pipeline, validate_args

        # 출력 파일명 지정
        output_file = e2e_output_dir / "merged.mp4"

        parser = create_parser()
        args = parser.parse_args(
            [
                str(test_videos_for_upload),
                "--output",
                str(output_file),
                "--schedule",
                future_schedule,
                # --upload 없음
            ]
        )

        validated_args = validate_args(args)

        # schedule은 파싱되지만 upload가 False이므로 병합만 실행
        assert validated_args.schedule is not None
        assert validated_args.upload is False

        # 파이프라인 실행 (병합까지)
        output_path = run_pipeline(validated_args)

        # 병합 파일 생성 확인
        assert output_path.exists()
        assert output_path.stat().st_size > 0


def test_single_upload_requires_configured_denoise_even_without_cli_flag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from tubearchive.app.cli.main import main

    source = create_test_video(
        tmp_path / "clip.mp4", duration=1, width=320, height=180, audio=False
    )
    original = source.read_bytes()
    config = tmp_path / "config.toml"
    config.write_text("[general]\ndenoise = true\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        "sys.argv", ["tubearchive", str(source), "--config", str(config), "--upload"]
    )
    monkeypatch.setattr("tubearchive.app.cli.pipeline.io_utils.TEMP_ROOT", tmp_path / "work")
    with (
        patch.dict(os.environ),
        patch("tubearchive.app.cli.upload.upload_to_youtube") as send,
        pytest.raises(SystemExit) as error,
    ):
        main()
    assert error.value.code == 1
    assert "오디오가 없어 --denoise" in capsys.readouterr().err
    send.assert_not_called()
    assert source.read_bytes() == original


@pytest.mark.parametrize("option", [None, "--trim-silence", "--bgm", "--watermark"])
def test_single_upload_without_codec_sends_only_requested_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, option: str | None
) -> None:
    from tubearchive.app.cli.main import main

    source = create_test_video(tmp_path / "source.mp4", duration=1, width=320, height=180)
    original = source.read_bytes()
    output = tmp_path / "edited.mp4"
    config = tmp_path / "empty.toml"
    config.touch()
    argv = ["tubearchive", str(source), "--config", str(config), "--upload", "-o", str(output)]
    if option:
        argv.append(option)
    if option == "--bgm":
        argv.append(str(create_bgm_audio(tmp_path / "music.mp3", duration=2)))
    monkeypatch.setattr("sys.argv", argv)
    monkeypatch.setattr("tubearchive.app.cli.pipeline.io_utils.TEMP_ROOT", tmp_path / "work")
    with patch("tubearchive.app.cli.upload.upload_to_youtube", return_value="local-id") as send:
        if option == "--watermark" and "drawtext" not in subprocess.check_output(
            ["ffmpeg", "-hide_banner", "-filters"], text=True, timeout=10
        ):
            with pytest.raises(SystemExit) as error:
                main()
            assert error.value.code == 1
            send.assert_not_called()
        else:
            main()
            send.assert_called_once()
            assert send.call_args.kwargs["file_path"] == (output if option else source)
            assert output.is_file() == bool(option)
    assert source.read_bytes() == original


@pytest.mark.parametrize(
    "option,value",
    [
        ("--split-duration", "1s"),
        ("--split-size", "10M"),
        ("--split-duration", " 1s "),
        ("--split-size", " 10M "),
    ],
)
def test_single_upload_uses_only_new_segments(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, option: str, value: str
) -> None:
    """단일 입력을 분할하면 같은 이름의 예전 파트는 전송하지 않는다."""
    from tubearchive.app.cli.main import main

    source = tmp_path / "source.mp4"
    create_test_video(source, duration=2.0)
    output_dir = tmp_path / "output"
    output_dir.mkdir()
    stale = output_dir / "source_999.mp4"
    stale.write_bytes(b"old")
    (tmp_path / "isolated.toml").touch()
    monkeypatch.setattr(
        "sys.argv",
        [
            "tubearchive",
            str(source),
            "--upload",
            option,
            value,
            "--output-dir",
            str(output_dir),
            "--upload-title",
            "20261219 공연",
            "--config",
            str(tmp_path / "isolated.toml"),
        ],
    )
    with patch("tubearchive.app.cli.upload.upload_to_youtube", return_value="local-id") as send:
        main()

    parts = [call.kwargs["file_path"] for call in send.call_args_list]
    assert parts
    assert all(path.parent.parent == output_dir and path.is_file() for path in parts)
    assert source not in parts and stale not in parts
    assert stale.read_bytes() == b"old"
    assert [call.kwargs["title"] for call in send.call_args_list] == [
        f"20261219 공연 (Part {n}/{len(parts)})" for n in range(1, len(parts) + 1)
    ]


def test_retry_directory_does_not_rescan_generated_parts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tubearchive.app.cli.main import main
    from tubearchive.domain.media.scanner import scan_videos

    monkeypatch.chdir(tmp_path)
    source = create_test_video(tmp_path / "source.mp4", duration=1.0)
    (tmp_path / "empty.toml").touch()
    monkeypatch.setattr(
        "sys.argv",
        [
            "tubearchive",
            "--upload",
            "--split-duration",
            "1h",
            "--config",
            str(tmp_path / "empty.toml"),
        ],
    )
    with patch("tubearchive.app.cli.upload.upload_to_youtube", return_value="local-id") as send:
        main()
        first = send.call_args.kwargs["file_path"]
        assert [item.path for item in scan_videos([tmp_path])] == [source.resolve()]
        assert [item.path for item in scan_videos([first.parent])] == [first.resolve()]
        main()
    assert send.call_count == 2
    assert send.call_args.kwargs["file_path"] != first


def test_merged_upload_keeps_parts_out_of_next_scan(
    test_videos_for_upload: Path,
    e2e_output_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """병합본과 이름이 겹치는 기존 영상을 보존하고 이번 분할본만 별도로 전송한다."""
    from tubearchive.app.cli.main import main
    from tubearchive.domain.media.scanner import scan_videos

    merged = e2e_output_dir / "merged.mp4"
    prior = e2e_output_dir / "merged_000.mp4"
    prior.write_bytes(b"keep")
    (e2e_output_dir / "empty.toml").touch()
    monkeypatch.setattr(
        "sys.argv",
        [
            "tubearchive",
            str(test_videos_for_upload),
            "--upload",
            "--split-duration",
            "1h",
            "--output",
            str(merged),
            "--config",
            str(e2e_output_dir / "empty.toml"),
        ],
    )
    with patch("tubearchive.app.cli.upload.upload_to_youtube", return_value="local-id") as send:
        main()
    send.assert_called_once()
    part = send.call_args.kwargs["file_path"]
    assert prior.read_bytes() == b"keep"
    assert part.parent.parent == e2e_output_dir
    assert {item.path for item in scan_videos([e2e_output_dir])} == {
        merged.resolve(),
        prior.resolve(),
    }
    assert [item.path for item in scan_videos([part.parent])] == [part.resolve()]
