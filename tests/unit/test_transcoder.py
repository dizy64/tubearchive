"""트랜스코더 통합 테스트.

라우드니스 정규화(loudnorm)는 트랜스코딩이 아닌 병합 직후 단계에서 적용된다.
관련 테스트는 :mod:`tests.unit.test_loudnorm_post_merge` 에 있다.
"""

from __future__ import annotations

import contextlib
import json
import logging
from collections.abc import Callable, Generator
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from tubearchive.domain.models.video import VideoFile, VideoMetadata
from tubearchive.infra.db.resume import completed_file_state


@pytest.fixture
def mock_transcoder(tmp_path: Path) -> Generator[MagicMock]:
    """작업 재개 정책을 실행하고 DB 조회와 FFmpeg 실행만 대체한다."""
    from tubearchive.domain.media.transcoder import Transcoder
    from tubearchive.domain.models.job import JobStatus

    with (
        patch("tubearchive.domain.media.transcoder.init_database"),
        patch("tubearchive.domain.media.transcoder.VideoRepository"),
        patch("tubearchive.infra.db.resume.TranscodingJobRepository"),
        Transcoder(db_path=tmp_path / "test.db", temp_dir=tmp_path) as transcoder,
        patch.object(transcoder.resume_mgr, "get_or_create_job", return_value=1),
    ):
        transcoder.executor = MagicMock()
        # FFmpeg를 대체하므로 완료 시점에 측정할 임시 파일도 준비한다.
        transcoder.job_repo.mark_processing.side_effect = lambda _, path: path.write_bytes(b"ready")
        transcoder.job_repo.get_latest_by_video_id.return_value = None
        transcoder.job_repo.get_by_id.return_value = MagicMock(
            status=JobStatus.PENDING, progress_percent=0
        )
        transcoder.video_repo.get_by_path.return_value = None
        transcoder.video_repo.create.return_value = 1
        yield transcoder


@pytest.fixture
def video_file(tmp_path: Path) -> MagicMock:
    vf = MagicMock(spec=VideoFile)
    vf.path = tmp_path / "test_video.mp4"
    vf.path.touch()
    vf.size_bytes = vf.path.stat().st_size
    return vf


class TestTranscoderMetadataReuse:
    """Transcoder의 메타데이터 재사용 동작 테스트."""

    @pytest.fixture
    def mock_metadata(self) -> MagicMock:
        meta = MagicMock()
        meta.width = 3840
        meta.height = 2160
        meta.is_portrait = False
        meta.duration_seconds = 60.0
        meta.device_model = "TestCam"
        meta.color_transfer = "bt709"
        meta.audio_stream_count = 1
        meta.audio_start_offset = 0.0
        return meta

    def test_transcode_with_metadata_does_not_redetect(
        self,
        mock_transcoder: MagicMock,
        mock_metadata: MagicMock,
        video_file: MagicMock,
    ) -> None:
        """메타데이터를 전달하면 detect_metadata를 재호출하지 않는다."""
        with patch("tubearchive.domain.media.transcoder.detect_metadata") as mock_detect:
            mock_transcoder.executor.run.return_value = None
            with contextlib.suppress(Exception):
                mock_transcoder.transcode_video(video_file, metadata=mock_metadata)

        mock_detect.assert_not_called()

    @pytest.mark.parametrize(
        ("mode", "sync", "expected"),
        [
            ("mix", "clap", 0.6),
            ("replace", "off", 0.1),
            ("replace", "clap", 0.979),
            ("replace", "drift", 0.979),
        ],
    )
    def test_external_audio_clap_sync_passes_offset_to_ffmpeg(
        self,
        mock_transcoder: MagicMock,
        mock_metadata: MagicMock,
        video_file: MagicMock,
        tmp_path: Path,
        mode: str,
        sync: str,
        expected: float,
    ) -> None:
        """카메라 시작 지연은 클랩 교체에만 적용하며 드리프트 실패 시에도 한 번만 더한다."""
        from tubearchive.domain.media.audio_sync import AudioSyncError, AudioSyncOffset

        external_audio = tmp_path / "mic.wav"
        external_audio.touch()
        mock_metadata.has_audio = True
        mock_metadata.audio_start_offset = 0.379
        with (
            patch(
                "tubearchive.domain.media.transcoder.detect_metadata", return_value=mock_metadata
            ),
            patch("tubearchive.domain.media.transcoder.create_combined_filter") as mock_filter,
            patch(
                "tubearchive.domain.media.transcoder.calculate_clap_sync_drift",
                side_effect=AudioSyncError("single clap"),
            ),
            patch(
                "tubearchive.domain.media.transcoder.calculate_clap_sync_offset",
                return_value=AudioSyncOffset(
                    offset_seconds=0.5,
                    confidence=0.9,
                    reference_time_seconds=2.0,
                    external_time_seconds=1.5,
                ),
            ),
        ):
            mock_filter.return_value = ("scale=3840:2160", "afade=t=in:st=0:d=0.5")
            mock_transcoder.executor.run.return_value = None
            mock_transcoder.executor.build_transcode_command.return_value = ["ffmpeg"]

            output, _, _ = mock_transcoder.transcode_video(
                video_file,
                external_audio_path=external_audio,
                sync_audio_clap=sync != "off",
                external_audio_drift_correction=sync == "drift",
                external_audio_offset=0.1,
                external_audio_mode=mode,
                camera_audio_volume=0.12,
            )

        build_call = mock_transcoder.executor.build_transcode_command.call_args
        assert build_call is not None
        assert build_call.kwargs["external_audio_path"] == external_audio
        assert build_call.kwargs["external_audio_offset"] == pytest.approx(expected)
        assert build_call.kwargs["external_audio_mode"] == mode
        assert build_call.kwargs["camera_audio_volume"] == 0.12
        mock_transcoder.executor.trim_padded_audio.assert_called_once_with(output)

    def test_external_audio_dir_selects_candidate_and_applies_drift(
        self,
        mock_transcoder: MagicMock,
        mock_metadata: MagicMock,
        video_file: MagicMock,
        tmp_path: Path,
    ) -> None:
        """외부 오디오 디렉토리에서 후보를 고르고 drift tempo를 FFmpeg에 전달한다."""
        from tubearchive.domain.media.audio_sync import AudioSyncDrift, ExternalAudioCandidate

        audio_dir = tmp_path / "audio"
        audio_dir.mkdir()
        external_audio = audio_dir / "take.wav"
        external_audio.touch()
        mock_metadata.has_audio = True
        from datetime import datetime

        video_file.creation_time = datetime(2026, 1, 1, 12, 0, 0)
        with (
            patch(
                "tubearchive.domain.media.transcoder.detect_metadata", return_value=mock_metadata
            ),
            patch("tubearchive.domain.media.transcoder.create_combined_filter") as mock_filter,
            patch(
                "tubearchive.domain.media.transcoder.select_external_audio_candidate",
                return_value=ExternalAudioCandidate(
                    path=external_audio,
                    score=0.92,
                    duration_seconds=mock_metadata.duration_seconds,
                    duration_delta_seconds=0.1,
                    mtime_delta_seconds=3.0,
                ),
            ),
            patch(
                "tubearchive.domain.media.transcoder.calculate_clap_sync_drift",
                return_value=AudioSyncDrift(
                    offset_seconds=0.25,
                    tempo_ratio=1.001,
                    confidence=0.9,
                    reference_start_time_seconds=1.0,
                    external_start_time_seconds=0.75,
                    reference_end_time_seconds=9.0,
                    external_end_time_seconds=8.758,
                ),
            ),
        ):
            mock_filter.return_value = ("scale=3840:2160", "")
            mock_transcoder.executor.run.return_value = None
            mock_transcoder.executor.build_transcode_command.return_value = ["ffmpeg"]

            mock_transcoder.transcode_video(
                video_file,
                external_audio_dir=audio_dir,
                sync_audio_clap=True,
                external_audio_drift_correction=True,
            )

        build_call = mock_transcoder.executor.build_transcode_command.call_args
        assert build_call is not None
        assert build_call.kwargs["external_audio_path"] == external_audio
        assert build_call.kwargs["external_audio_offset"] == pytest.approx(0.25)
        assert build_call.kwargs["external_audio_tempo"] == pytest.approx(1.001)

    def test_external_audio_segment_passes_start_and_duration_to_ffmpeg(
        self,
        mock_transcoder: MagicMock,
        mock_metadata: MagicMock,
        video_file: MagicMock,
        tmp_path: Path,
    ) -> None:
        """긴 외부 녹음의 클립별 구간 시작/길이를 FFmpeg 빌더에 전달한다."""
        external_audio = tmp_path / "recorder.wav"
        external_audio.touch()
        mock_metadata.has_audio = True
        with (
            patch(
                "tubearchive.domain.media.transcoder.detect_metadata", return_value=mock_metadata
            ),
            patch("tubearchive.domain.media.transcoder.create_combined_filter") as mock_filter,
        ):
            mock_filter.return_value = ("scale=3840:2160", "")
            mock_transcoder.executor.run.return_value = None
            mock_transcoder.executor.build_transcode_command.return_value = ["ffmpeg"]

            mock_transcoder.transcode_video(
                video_file,
                external_audio_path=external_audio,
                external_audio_start=12.5,
                external_audio_duration=3.0,
            )

        build_call = mock_transcoder.executor.build_transcode_command.call_args
        assert build_call is not None
        assert build_call.kwargs["external_audio_start"] == pytest.approx(12.5)
        assert build_call.kwargs["external_audio_duration"] == pytest.approx(3.0)


class TestTranscoderVidstab:
    """Transcoder의 vidstab 2-pass 통합 테스트."""

    @pytest.fixture
    def mock_metadata(self) -> MagicMock:
        """메타데이터 mock."""
        meta = MagicMock()
        meta.width = 3840
        meta.height = 2160
        meta.is_portrait = False
        meta.duration_seconds = 60.0
        meta.device_model = "TestCam"
        meta.color_transfer = "bt709"
        return meta

    def test_stabilize_false_skips_vidstab(
        self,
        mock_transcoder: MagicMock,
        mock_metadata: MagicMock,
        video_file: MagicMock,
    ) -> None:
        """stabilize=False이면 vidstab 분석을 실행하지 않는다."""
        with patch(
            "tubearchive.domain.media.transcoder.detect_metadata", return_value=mock_metadata
        ):
            mock_transcoder.executor.run.return_value = None
            mock_transcoder.transcode_video(video_file, stabilize=False)

        mock_transcoder.executor.build_vidstab_detect_command.assert_not_called()

    def test_stabilize_true_runs_vidstab_analysis(
        self,
        mock_transcoder: MagicMock,
        mock_metadata: MagicMock,
        video_file: MagicMock,
    ) -> None:
        """stabilize=True이면 vidstab detect + transform을 실행한다."""
        with (
            patch(
                "tubearchive.domain.media.transcoder.detect_metadata", return_value=mock_metadata
            ),
            patch(
                "tubearchive.domain.media.analyzers.vidstab.create_vidstab_detect_filter"
            ) as mock_detect,
            patch(
                "tubearchive.domain.media.analyzers.vidstab.create_vidstab_transform_filter"
            ) as mock_transform,
        ):
            mock_detect.return_value = "vidstabdetect=shakiness=5"
            mock_transform.return_value = "vidstabtransform=smoothing=10"
            mock_transcoder.executor.run.return_value = None
            mock_transcoder.executor.run_analysis.return_value = ""
            mock_transcoder.executor.build_vidstab_detect_command.return_value = ["ffmpeg"]
            mock_transcoder.transcode_video(
                video_file,
                stabilize=True,
                stabilize_strength="medium",
                stabilize_crop="crop",
            )

        mock_detect.assert_called_once()
        mock_transcoder.executor.build_vidstab_detect_command.assert_called_once()
        mock_transcoder.executor.run_analysis.assert_called()
        mock_transform.assert_called_once()

    def test_stabilize_passes_filter_to_combined_filter(
        self,
        mock_transcoder: MagicMock,
        mock_metadata: MagicMock,
        video_file: MagicMock,
    ) -> None:
        """stabilize=True이면 transform 필터를 create_combined_filter에 전달한다."""
        with (
            patch(
                "tubearchive.domain.media.transcoder.detect_metadata", return_value=mock_metadata
            ),
            patch(
                "tubearchive.domain.media.analyzers.vidstab.create_vidstab_detect_filter"
            ) as mock_detect,
            patch(
                "tubearchive.domain.media.analyzers.vidstab.create_vidstab_transform_filter"
            ) as mock_transform,
            patch("tubearchive.domain.media.transcoder.create_combined_filter") as mock_combined,
        ):
            mock_detect.return_value = "vidstabdetect=shakiness=5"
            mock_transform.return_value = "vidstabtransform=smoothing=10:crop=keep"
            mock_combined.return_value = ("video_filter", "audio_filter")
            mock_transcoder.executor.run.return_value = None
            mock_transcoder.executor.run_analysis.return_value = ""
            mock_transcoder.executor.build_vidstab_detect_command.return_value = ["ffmpeg"]
            mock_transcoder.transcode_video(
                video_file,
                stabilize=True,
                stabilize_strength="medium",
                stabilize_crop="crop",
            )

        mock_combined.assert_called_once()
        stabilize_arg = mock_combined.call_args.kwargs["stabilize_filter"]
        assert "vidstabtransform" in stabilize_arg

    def test_vidstab_retries_without_fileformat_on_unsupported_option(
        self,
        mock_transcoder: MagicMock,
        mock_metadata: MagicMock,
        video_file: MagicMock,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """fileformat 옵션 미지원 시 1회 재시도 후 안정화를 계속 진행한다."""
        from tubearchive.infra.ffmpeg.executor import FFmpegError

        with (
            caplog.at_level(logging.INFO, logger="tubearchive.domain.media.transcoder"),
            patch(
                "tubearchive.domain.media.transcoder.detect_metadata", return_value=mock_metadata
            ),
            patch(
                "tubearchive.domain.media.analyzers.vidstab.create_vidstab_detect_filter"
            ) as mock_detect,
            patch(
                "tubearchive.domain.media.analyzers.vidstab.create_vidstab_transform_filter"
            ) as mock_transform,
        ):
            mock_detect.side_effect = [
                "vidstabdetect=shakiness=8:accuracy=15:result=/tmp/test.trf:fileformat=ascii",
                "vidstabdetect=shakiness=8:accuracy=15:result=/tmp/test.trf",
            ]
            mock_transform.return_value = "vidstabtransform=smoothing=30:crop=black"
            mock_transcoder.executor.run.return_value = None
            mock_transcoder.executor.run_analysis.side_effect = [
                FFmpegError(
                    "FFmpeg analysis failed with exit code 8",
                    stderr="Error applying option 'fileformat' to filter 'vidstabdetect':"
                    " Option not found",
                ),
                "",
            ]
            mock_transcoder.executor.build_vidstab_detect_command.side_effect = [
                ["ffmpeg", "-vf", "with_fileformat"],
                ["ffmpeg", "-vf", "without_fileformat"],
            ]
            mock_transcoder.transcode_video(
                video_file,
                stabilize=True,
                stabilize_strength="heavy",
                stabilize_crop="crop",
            )

        assert mock_detect.call_count == 2
        first_call_kwargs = mock_detect.call_args_list[0].kwargs
        second_call_kwargs = mock_detect.call_args_list[1].kwargs
        assert first_call_kwargs["include_fileformat"] is True
        assert second_call_kwargs["include_fileformat"] is False
        assert mock_transcoder.executor.run_analysis.call_count == 2
        mock_transform.assert_called_once()
        assert caplog.messages.count("Vidstab: strength=heavy, crop=crop") == 1

    def test_vidstab_analysis_failure_skips_stabilization(
        self,
        mock_transcoder: MagicMock,
        mock_metadata: MagicMock,
        video_file: MagicMock,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """vidstab detect 실패 시 graceful degradation (스킵 + warning)."""
        from tubearchive.infra.ffmpeg.executor import FFmpegError

        with (
            caplog.at_level(logging.INFO, logger="tubearchive.domain.media.transcoder"),
            patch(
                "tubearchive.domain.media.transcoder.detect_metadata", return_value=mock_metadata
            ),
            patch(
                "tubearchive.domain.media.analyzers.vidstab.create_vidstab_detect_filter"
            ) as mock_detect,
            patch("tubearchive.domain.media.transcoder.create_combined_filter") as mock_combined,
        ):
            mock_detect.return_value = "vidstabdetect=shakiness=5"
            mock_combined.return_value = ("video_filter", "audio_filter")
            mock_transcoder.executor.run.return_value = None
            mock_transcoder.executor.run_analysis.side_effect = FFmpegError("vidstab failed")
            mock_transcoder.executor.build_vidstab_detect_command.return_value = ["ffmpeg"]
            mock_transcoder.transcode_video(
                video_file,
                stabilize=True,
                stabilize_strength="medium",
                stabilize_crop="crop",
            )

        # combined_filter에 stabilize_filter=""로 전달 (스킵)
        mock_combined.assert_called_once()
        stabilize_arg = mock_combined.call_args.kwargs["stabilize_filter"]
        assert stabilize_arg == ""
        assert "Vidstab: strength=" not in caplog.text

    @pytest.mark.parametrize("failure", [None, "filter", "analysis_interrupt", "encode"])
    def test_trf_temp_file_cleanup(
        self,
        mock_transcoder: MagicMock,
        mock_metadata: MagicMock,
        video_file: MagicMock,
        tmp_path: Path,
        failure: str | None,
    ) -> None:
        """분석이 시작된 뒤 어느 단계에서 중단해도 이번 작업의 trf만 정리한다."""
        from tubearchive.infra.ffmpeg.executor import FFmpegError

        paths: list[Path] = []
        executor = mock_transcoder.executor

        def detect(command: list[str]) -> str:
            path = Path(command[-1].split("result=")[1].split(":fileformat")[0])
            paths.append(path)
            path.write_text("motion data")
            if failure == "analysis_interrupt":
                raise KeyboardInterrupt
            return ""

        def encode(*args: object, **kwargs: object) -> None:
            assert paths[0].read_text() == "motion data"
            if failure == "encode":
                raise FFmpegError("encoder failure")

        executor.build_vidstab_detect_command.side_effect = lambda **kw: ["-vf", kw["video_filter"]]
        executor.run_analysis.side_effect = detect
        executor.run.side_effect = encode
        errors = {
            "filter": FileNotFoundError,
            "analysis_interrupt": KeyboardInterrupt,
            "encode": FFmpegError,
        }
        with pytest.raises(errors[failure]) if failure else contextlib.nullcontext():
            mock_transcoder.transcode_video(
                video_file,
                metadata=mock_metadata,
                stabilize=True,
                lut_path=str(tmp_path / "missing.cube") if failure == "filter" else None,
            )
        assert len(paths) == 1 and not paths[0].exists()

    def test_failure_recording_error_preserves_original_exception(
        self,
        mock_transcoder: MagicMock,
        mock_metadata: MagicMock,
        video_file: MagicMock,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """실패 기록을 저장할 수 없으면 작업 ID를 남기고 원래 오류를 전파한다."""
        import sqlite3

        mock_transcoder.job_repo.mark_failed.side_effect = sqlite3.OperationalError("busy")
        error = ValueError("invalid filter")
        with (
            patch("tubearchive.domain.media.transcoder.create_combined_filter", side_effect=error),
            pytest.raises(ValueError) as caught,
        ):
            mock_transcoder.transcode_video(video_file, metadata=mock_metadata)
        assert caught.value is error
        assert "Could not record failure for transcoding job 1" in caplog.text
        mock_transcoder.job_repo.mark_completed.assert_not_called()

    def test_stabilization_preserves_existing_motion_data(
        self,
        mock_transcoder: MagicMock,
        mock_metadata: MagicMock,
        video_file: MagicMock,
        tmp_path: Path,
    ) -> None:
        previous = tmp_path / "vidstab_1.trf"
        previous.write_text("previous")
        mock_transcoder.transcode_video(video_file, metadata=mock_metadata, stabilize=True)
        assert previous.read_text() == "previous"

    def test_stabilization_is_measured_once_across_both_retries(
        self, mock_transcoder: MagicMock, mock_metadata: MagicMock, video_file: MagicMock
    ) -> None:
        from tubearchive.infra.ffmpeg.executor import FFmpegError

        executor = mock_transcoder.executor
        executor.run.side_effect = [
            FFmpegError("No such filter: drawtext"),
            FFmpegError("hardware unavailable"),
            None,
        ]
        with patch.object(
            mock_transcoder, "_build_transcode_cmd", return_value=["ffmpeg"]
        ) as build:
            mock_transcoder.transcode_video(
                video_file, metadata=mock_metadata, stabilize=True, watermark_text="hello"
            )

        executor.run_analysis.assert_called_once()
        assert [call.args[3].video_codec for call in build.call_args_list] == [
            "hevc_videotoolbox",
            "hevc_videotoolbox",
            "libx265",
        ]
        videos = [call.args[4] for call in build.call_args_list]
        assert "drawtext=" in videos[0] and "drawtext=" not in videos[1]
        assert "vidstabtransform=" in videos[1] and videos[1] == videos[2]
        mock_transcoder.job_repo.mark_completed.assert_called_once()
        mock_transcoder.job_repo.mark_failed.assert_not_called()

    def test_stabilize_strength_parameter_passed(
        self,
        mock_transcoder: MagicMock,
        mock_metadata: MagicMock,
        video_file: MagicMock,
    ) -> None:
        """각 strength별 올바른 파라미터 전달."""
        for strength in ("light", "medium", "heavy"):
            with (
                patch(
                    "tubearchive.domain.media.transcoder.detect_metadata",
                    return_value=mock_metadata,
                ),
                patch(
                    "tubearchive.domain.media.analyzers.vidstab.create_vidstab_detect_filter"
                ) as mock_detect,
                patch(
                    "tubearchive.domain.media.analyzers.vidstab.create_vidstab_transform_filter",
                ) as mock_transform,
            ):
                mock_detect.return_value = "vidstabdetect"
                mock_transform.return_value = "vidstabtransform"
                mock_transcoder.executor.run.return_value = None
                mock_transcoder.executor.run_analysis.return_value = ""
                mock_transcoder.executor.build_vidstab_detect_command.return_value = ["ffmpeg"]
                mock_transcoder.transcode_video(
                    video_file,
                    stabilize=True,
                    stabilize_strength=strength,
                    stabilize_crop="crop",
                )

                # StabilizeStrength enum으로 변환되어 전달되는지 확인
                from tubearchive.infra.ffmpeg.effects import StabilizeStrength

                mock_detect.assert_called_once()
                call_kwargs = mock_detect.call_args.kwargs
                assert call_kwargs["strength"] == StabilizeStrength(strength)


class TestTranscoderSilenceAnalysis:
    """무음 구간 분석 경로 테스트."""

    @pytest.fixture
    def mock_metadata(self) -> MagicMock:
        meta = MagicMock()
        meta.width = 3840
        meta.height = 2160
        meta.duration_seconds = 60.0
        meta.fps = 29.97
        meta.audio_sample_rate = 48000
        meta.video_start_offset = 0.0
        meta.is_portrait = False
        meta.is_vfr = False
        meta.device_model = "Nikon Z6III"
        meta.color_transfer = None
        meta.has_audio = True
        return meta

    @pytest.mark.parametrize(
        ("events", "start", "end"),
        [
            ([(0, 2.01, True), (10, 15, True), (56.99, 60, False)], 2, 57),
            ([(0, 2.01, True)], 2, 60),
            ([(56.99, 60, False)], 0, 57),
            ([(56.99, 59.99, False)], 0, 57),
        ],
    )
    def test_trim_uses_matching_frame_boundaries_and_shortened_fades(
        self, mock_transcoder, mock_metadata, video_file, events, start, end
    ) -> None:
        mock_metadata.fps = 30
        mock_transcoder.executor.run_analysis.return_value = "".join(
            f"silence_start: {a}\nsilence_end: {b}\n"
            + (f"[Parsed_ametadata_2 @ 0x01] lavfi.silence_end={b}\n" if resumes else "")
            for a, b, resumes in events
        )
        _, _, segments = mock_transcoder.transcode_video(
            video_file, metadata=mock_metadata, trim_silence=True
        )
        assert [(s.start, s.end, s.sound_resumes) for s in segments] == events
        args = mock_transcoder.executor.build_transcode_command.call_args.kwargs
        for name, prefix in [("video_filter", ""), ("audio_filter", "a")]:
            chain = args[name]
            assert f"{prefix}trim=" in chain
            if start:
                assert f"start={start}" in chain
            if end < 60:
                assert f"end={end}" in chain
            assert f"{prefix}fade=t=out:st={end - start - 0.5}" in chain
        assert mock_transcoder.executor.run.call_args.args[1] == end - start

    @pytest.mark.parametrize(
        "events",
        [
            "silence_start: 0\nsilence_end: 60",
            "silence_start: 0\nsilence_end: 45",
            "silence_start: 0.01\nsilence_end: 59.99\n"
            "[Parsed_ametadata_2 @ 0x1] lavfi.silence_end=59.99",
            "silence_start: 3\nsilence_end: 1e30",
        ],
    )
    def test_trim_keeps_silent_tracks_and_internal_pauses(
        self, mock_transcoder, mock_metadata, video_file, events
    ) -> None:
        mock_transcoder.executor.run_analysis.return_value = events
        mock_transcoder.transcode_video(video_file, metadata=mock_metadata, trim_silence=True)
        args = mock_transcoder.executor.build_transcode_command.call_args.kwargs
        assert "trim=" not in args["video_filter"]
        assert "trim=" not in args["audio_filter"]
        assert "silenceremove" not in args["audio_filter"]

    @pytest.mark.parametrize("mode", ["mix", "replace"])
    def test_trim_preserves_external_audio_timeline(
        self, mock_transcoder, mock_metadata, video_file, tmp_path, mode, caplog
    ) -> None:
        recording = tmp_path / "mic.wav"
        recording.touch()
        mock_transcoder.executor.run_analysis.return_value = "silence_start: 0\nsilence_end: 12"
        mock_transcoder.transcode_video(
            video_file,
            metadata=mock_metadata,
            external_audio_path=recording,
            external_audio_mode=mode,
            external_audio_start=10.0,
            trim_silence=True,
        )
        mock_transcoder.executor.run_analysis.assert_not_called()
        assert "--trim-silence" in caplog.text
        args = mock_transcoder.executor.build_transcode_command.call_args.kwargs
        assert args["external_audio_start"] == 10
        assert "trim=" not in args["video_filter"] and "trim=" not in args["audio_filter"]

    @pytest.mark.parametrize(
        ("fps", "rate", "end"), [(60, 44100, 60.022948), (120, 48000, 60.018666)]
    )
    def test_trim_keeps_aac_rounding_within_one_packet(
        self, mock_transcoder, mock_metadata, video_file, fps, rate, end
    ) -> None:
        mock_metadata.fps = fps
        mock_metadata.audio_sample_rate = rate
        mock_transcoder.executor.run_analysis.return_value = (
            f"silence_start: 57\nsilence_end: {end}"
        )
        mock_transcoder.transcode_video(video_file, metadata=mock_metadata, trim_silence=True)
        args = mock_transcoder.executor.build_transcode_command.call_args.kwargs
        assert "trim=end=57" in args["video_filter"]
        assert "atrim=end=57" in args["audio_filter"]

    def test_cfr_trim_includes_frames_at_fractional_stream_offset(
        self, mock_transcoder, mock_metadata, video_file
    ) -> None:
        mock_metadata.video_start_offset = 0.021
        mock_metadata.fps = 30
        mock_transcoder.executor.run_analysis.return_value = (
            "silence_start: 0\nsilence_end: 2.005\n"
            "[Parsed_ametadata_2 @ 0x1] lavfi.silence_end=2.005\n"
            "silence_start: 56.995\nsilence_end: 60.021"
        )
        mock_transcoder.transcode_video(video_file, metadata=mock_metadata, trim_silence=True)
        args = mock_transcoder.executor.build_transcode_command.call_args.kwargs
        for chain in (args["video_filter"], args["audio_filter"]):
            assert "trim=start=1.98766666667:end=57.021" in chain

    def test_trim_silence_runs_analysis(
        self,
        mock_transcoder: MagicMock,
        mock_metadata: MagicMock,
        video_file: MagicMock,
    ) -> None:
        """trim_silence=True → 무음 분석 실행."""
        with (
            patch(
                "tubearchive.domain.media.transcoder.detect_metadata", return_value=mock_metadata
            ),
            patch(
                "tubearchive.domain.media.transcoder.create_combined_filter",
                return_value=("vf", "af"),
            ),
            patch(
                "tubearchive.domain.media.analyzers.silence.create_silence_detect_filter",
                return_value="silencedetect",
            ),
            patch(
                "tubearchive.domain.media.analyzers.silence.parse_silence_segments", return_value=[]
            ),
        ):
            mock_transcoder.executor.run.return_value = None
            mock_transcoder.executor.run_analysis.return_value = ""
            mock_transcoder.executor.build_silence_detection_command.return_value = ["ffmpeg"]

            mock_transcoder.transcode_video(video_file, trim_silence=True)

            mock_transcoder.executor.build_silence_detection_command.assert_called_once()

    def test_trim_silence_no_audio_skips(
        self,
        mock_transcoder: MagicMock,
        mock_metadata: MagicMock,
        video_file: MagicMock,
    ) -> None:
        """has_audio=False → 무음 분석 스킵."""
        mock_metadata.has_audio = False

        with (
            patch(
                "tubearchive.domain.media.transcoder.detect_metadata", return_value=mock_metadata
            ),
            patch(
                "tubearchive.domain.media.transcoder.create_combined_filter",
                return_value=("vf", "af"),
            ),
        ):
            mock_transcoder.executor.run.return_value = None

            mock_transcoder.transcode_video(video_file, trim_silence=True)

            # 무음 분석 명령이 호출되지 않아야 함
            mock_transcoder.executor.build_silence_detection_command.assert_not_called()

    def test_trim_silence_failure_continues(
        self,
        mock_transcoder: MagicMock,
        mock_metadata: MagicMock,
        video_file: MagicMock,
    ) -> None:
        """무음 분석 실패 → 경고 후 트랜스코딩 계속."""
        from tubearchive.infra.ffmpeg.executor import FFmpegError

        with (
            patch(
                "tubearchive.domain.media.transcoder.detect_metadata", return_value=mock_metadata
            ),
            patch(
                "tubearchive.domain.media.transcoder.create_combined_filter",
                return_value=("vf", "af"),
            ),
            patch(
                "tubearchive.domain.media.analyzers.silence.create_silence_detect_filter",
                return_value="silencedetect",
            ),
        ):
            mock_transcoder.executor.run.return_value = None
            mock_transcoder.executor.run_analysis.side_effect = FFmpegError("silence fail")
            mock_transcoder.executor.build_silence_detection_command.return_value = ["ffmpeg"]

            mock_transcoder.transcode_video(video_file, trim_silence=True)

            # 실패해도 build_transcode_command는 호출됨 (트랜스코딩 진행)
            mock_transcoder.executor.build_transcode_command.assert_called()


class TestTranscoderNoAudioPaths:
    """오디오 없는 영상 경로 테스트."""

    @pytest.fixture
    def mock_metadata(self) -> MagicMock:
        meta = MagicMock()
        meta.width = 3840
        meta.height = 2160
        meta.duration_seconds = 60.0
        meta.fps = 29.97
        meta.is_portrait = False
        meta.is_vfr = False
        meta.device_model = None
        meta.color_transfer = None
        meta.has_audio = False
        return meta

    def test_required_denoise_needs_a_real_audio_source(
        self, mock_transcoder: MagicMock, mock_metadata: MagicMock, video_file: MagicMock
    ) -> None:
        with pytest.raises(ValueError, match="denoise"):
            mock_transcoder.transcode_video(
                video_file, metadata=mock_metadata, denoise=True, require_edits=True
            )
        mock_transcoder.executor.run.assert_not_called()

    def test_required_denoise_accepts_external_audio(
        self, mock_transcoder: MagicMock, mock_metadata: MagicMock, video_file: MagicMock
    ) -> None:
        audio = video_file.path.with_suffix(".wav")
        audio.touch()
        mock_transcoder.transcode_video(
            video_file,
            metadata=mock_metadata,
            denoise=True,
            external_audio_path=audio,
            require_edits=True,
        )
        mock_transcoder.executor.run.assert_called_once()

    def test_no_audio_passes_through(
        self,
        mock_transcoder: MagicMock,
        mock_metadata: MagicMock,
        video_file: MagicMock,
    ) -> None:
        """has_audio=False여도 트랜스코딩이 정상 진행된다.

        과거에는 normalize_audio 옵션 분기에서 별도 처리가 필요했으나,
        라우드니스 정규화가 병합 후 단계로 옮겨진 뒤에는 트랜스코더에서
        오디오 유무를 더 이상 분기하지 않는다.
        """
        with (
            patch(
                "tubearchive.domain.media.transcoder.detect_metadata", return_value=mock_metadata
            ),
            patch(
                "tubearchive.domain.media.transcoder.create_combined_filter",
                return_value=("vf", "af"),
            ),
        ):
            mock_transcoder.executor.run.return_value = None

            with contextlib.suppress(Exception):
                mock_transcoder.transcode_video(video_file)

            mock_transcoder.executor.build_loudness_analysis_command.assert_not_called()


class TestTranscoderLutResolution:
    """LUT 해석 우선순위 테스트."""

    def test_lut_path_priority(self, tmp_path: Path) -> None:
        """lut_path + auto_lut=True → lut_path 우선."""
        from tubearchive.domain.media.transcoder import _resolve_auto_lut

        lut_file = tmp_path / "manual.cube"
        lut_file.touch()
        auto_lut_file = tmp_path / "auto.cube"
        auto_lut_file.touch()

        # _resolve_auto_lut가 auto 파일을 반환하더라도, transcode_video에서
        # lut_path가 None이 아니면 _resolve_auto_lut를 호출하지 않음
        # 여기서는 _resolve_auto_lut 자체의 동작만 검증
        result = _resolve_auto_lut("Nikon Z6III", {"nikon": str(auto_lut_file)})
        assert result == str(auto_lut_file)

    def test_auto_lut_from_device(self, tmp_path: Path) -> None:
        """auto_lut=True + device_luts → 기기 매칭."""
        from tubearchive.domain.media.transcoder import _resolve_auto_lut

        lut_file = tmp_path / "nikon.cube"
        lut_file.touch()

        result = _resolve_auto_lut("NIKON Z6III", {"nikon": str(lut_file)})
        assert result == str(lut_file)

    def test_auto_lut_no_match(self) -> None:
        """매칭 안되면 None."""
        from tubearchive.domain.media.transcoder import _resolve_auto_lut

        result = _resolve_auto_lut("Canon R5", {"nikon": "/nonexistent.cube"})
        assert result is None

    def test_auto_lut_empty_model(self) -> None:
        """빈 device_model이면 None."""
        from tubearchive.domain.media.transcoder import _resolve_auto_lut

        result = _resolve_auto_lut("", {"nikon": "/some.cube"})
        assert result is None


class TestTranscoderFallback:
    """VideoToolbox 폴백 테스트."""

    @pytest.fixture
    def mock_metadata(self) -> MagicMock:
        meta = MagicMock()
        meta.width = 3840
        meta.height = 2160
        meta.video_start_offset = 0.0
        meta.duration_seconds = 60.0
        meta.fps = 29.97
        meta.is_portrait = False
        meta.is_vfr = False
        meta.device_model = None
        meta.color_transfer = None
        meta.has_audio = True
        meta.audio_stream_count = 1
        meta.audio_start_offset = 0.0
        return meta

    def test_required_auto_lut_rejects_missing_device_match(
        self, mock_transcoder: MagicMock, mock_metadata: MagicMock, video_file: MagicMock
    ) -> None:
        mock_metadata.device_model = "Nikon Z6III"
        with pytest.raises(FileNotFoundError, match="LUT"):
            mock_transcoder.transcode_video(
                video_file,
                metadata=mock_metadata,
                auto_lut=True,
                require_edits=True,
                device_luts={"nikon": str(video_file.path.with_suffix(".cube"))},
            )
        mock_transcoder.executor.run.assert_not_called()

    def test_required_auto_lut_allows_unmapped_device(
        self, mock_transcoder: MagicMock, mock_metadata: MagicMock, video_file: MagicMock
    ) -> None:
        mock_metadata.device_model = "Canon R5"
        mock_transcoder.transcode_video(
            video_file,
            metadata=mock_metadata,
            auto_lut=True,
            require_edits=True,
            device_luts={"nikon": str(video_file.path.with_suffix(".cube"))},
        )
        mock_transcoder.executor.run.assert_called_once()

    @pytest.mark.parametrize(
        ("option", "message"),
        [
            ("--watermark", "drawtext"),
            ("--trim-silence", "analysis failed"),
            ("--stabilize", "안정화"),
        ],
    )
    def test_single_upload_never_retries_without_requested_edit(
        self,
        tmp_path: Path,
        mock_transcoder: MagicMock,
        mock_metadata: MagicMock,
        video_file: MagicMock,
        option: str,
        message: str,
    ) -> None:
        from tubearchive.app.cli.parser import create_parser
        from tubearchive.app.cli.pipeline import run_pipeline
        from tubearchive.app.cli.validators import validate_args
        from tubearchive.infra.ffmpeg.executor import FFmpegError

        argv = [str(video_file.path), "--upload", option, "-o", str(tmp_path / "out.mp4")]
        args = validate_args(create_parser().parse_args(argv))
        mock_transcoder.executor.run_analysis.side_effect = FFmpegError("analysis failed")
        mock_transcoder.executor.run.side_effect = FFmpegError("No such filter: drawtext")
        with (
            patch("tubearchive.app.cli.pipeline.get_temp_dir", return_value=tmp_path),
            patch(
                "tubearchive.app.cli.pipeline.transcode.Transcoder", return_value=mock_transcoder
            ),
            patch(
                "tubearchive.app.cli.pipeline.transcode.detect_metadata", return_value=mock_metadata
            ),
            pytest.raises((FFmpegError, ValueError), match=message),
        ):
            run_pipeline(args)
        assert mock_transcoder.executor.run.call_count == (1 if args.watermark else 0)
        mock_transcoder.job_repo.mark_failed.assert_called_once()
        mock_transcoder.job_repo.mark_completed.assert_not_called()

    def test_previous_stream_copy_is_not_a_transcoded_result(
        self,
        tmp_path: Path,
        mock_transcoder: MagicMock,
        mock_metadata: MagicMock,
        video_file: MagicMock,
    ) -> None:
        """복사 판정 후 병합이 중단됐어도 원본을 범위 변환 결과로 재사용하지 않는다."""
        from tubearchive.domain.models.job import JobStatus

        video_file.path = tmp_path / "full.mp4"
        video_file.path.touch()
        mock_metadata.color_range = "pc"
        mock_transcoder.job_repo.get_latest_by_video_id.return_value = MagicMock(
            id=83, status=JobStatus.COMPLETED, temp_file_path=video_file.path
        )

        output, _, _ = mock_transcoder.transcode_video(video_file, metadata=mock_metadata)

        assert output != video_file.path
        assert mock_transcoder.completed_job_id == 1
        mock_transcoder.executor.run.assert_called_once()

    def _completed_clip(
        self,
        tmp_path: Path,
        mock_transcoder: MagicMock,
        video_file: MagicMock,
        mock_metadata: MagicMock,
        **options: object,
    ) -> Path:
        """실제 실행이 만든 파일명으로 이전 실행의 완료 기록을 준비한다."""
        from tubearchive.domain.models.job import JobStatus

        output, _, _ = mock_transcoder.transcode_video(
            video_file, metadata=mock_metadata, **options
        )
        previous = tmp_path / "previous" / output.name
        previous.parent.mkdir()
        previous.write_bytes(b"previous")
        mock_transcoder.executor.reset_mock()
        mock_transcoder.job_repo.reset_mock()
        mock_transcoder.job_repo.get_latest_by_video_id.return_value = MagicMock(
            id=83,
            status=JobStatus.COMPLETED,
            temp_file_path=previous,
            temp_file_state=completed_file_state(previous),
        )
        return previous

    def test_already_processed_returns_early(
        self,
        tmp_path: Path,
        mock_transcoder: MagicMock,
        mock_metadata: MagicMock,
        video_file: MagicMock,
    ) -> None:
        """실제 변환본이 존재하는 완료 기록은 재인코딩하지 않는다."""
        existing_path = self._completed_clip(tmp_path, mock_transcoder, video_file, mock_metadata)
        with patch("tubearchive.domain.media.transcoder.probe_video_codec", return_value="hevc"):
            result = mock_transcoder.transcode_video(video_file, metadata=mock_metadata)
        assert result == (existing_path, 1, None)
        assert mock_transcoder.completed_job_id == 83
        mock_transcoder.executor.run.assert_not_called()
        mock_transcoder.job_repo.mark_processing.assert_not_called()

    @pytest.mark.parametrize("same_file", [True, False])
    def test_resume_after_volume_remount(
        self,
        tmp_path: Path,
        mock_transcoder: MagicMock,
        mock_metadata: MagicMock,
        video_file: MagicMock,
        same_file: bool,
    ) -> None:
        """재마운트로 장치 번호만 바뀐 원본과 생성 시각이 다른 파일을 구분한다."""
        from types import SimpleNamespace

        info = SimpleNamespace(
            st_dev=10, st_ino=8, st_size=0, st_mtime_ns=100, st_ctime_ns=100, st_birthtime=1.0
        )
        video_file.path = MagicMock(spec=Path, wraps=video_file.path)
        video_file.path.stat.return_value = info
        previous = self._completed_clip(tmp_path, mock_transcoder, video_file, mock_metadata)
        if same_file:
            info.st_dev += 1
        else:
            info.st_birthtime += 1

        with patch("tubearchive.domain.media.transcoder.probe_video_codec", return_value="hevc"):
            output, _, _ = mock_transcoder.transcode_video(video_file, metadata=mock_metadata)
        assert (output == previous) is same_file
        assert mock_transcoder.executor.run.call_count == int(not same_file)

    @pytest.mark.parametrize("changed", ["legacy", "source", "fade", "watermark", "denoise"])
    def test_resume_rejects_different_clip_conditions(
        self,
        tmp_path: Path,
        mock_transcoder: MagicMock,
        mock_metadata: MagicMock,
        video_file: MagicMock,
        changed: str,
    ) -> None:
        """코덱이 같아도 설정을 모르는 완료본이나 입력이 달라진 완료본은 제외한다."""
        previous = self._completed_clip(tmp_path, mock_transcoder, video_file, mock_metadata)
        if changed == "legacy":
            previous = previous.rename(previous.parent / "transcoded_1.mp4")
            mock_transcoder.job_repo.get_latest_by_video_id.return_value.temp_file_path = previous
        if changed == "source":
            replacement = tmp_path / "replacement.mp4"
            replacement.touch()
            replacement.replace(video_file.path)

        with patch("tubearchive.domain.media.transcoder.probe_video_codec", return_value="hevc"):
            output, _, _ = mock_transcoder.transcode_video(
                video_file,
                metadata=mock_metadata,
                fade_out_duration=0.0 if changed == "fade" else None,
                watermark_text="concert" if changed == "watermark" else None,
                denoise=changed == "denoise",
            )
        assert output != previous
        assert previous.read_bytes() == b"previous"
        mock_transcoder.executor.run.assert_called_once()

    @pytest.mark.parametrize(
        "change", [{"external_audio_start": 10.0}, {"external_audio_mode": "mix"}]
    )
    def test_resume_rechecks_recorder_settings(
        self,
        tmp_path: Path,
        mock_transcoder: MagicMock,
        mock_metadata: MagicMock,
        video_file: MagicMock,
        change: dict[str, object],
    ) -> None:
        """녹음 파일이 같아도 선택 구간이나 믹싱 방식이 다르면 새로 변환한다."""
        recording = tmp_path / "concert.wav"
        recording.touch()
        previous = self._completed_clip(
            tmp_path, mock_transcoder, video_file, mock_metadata, external_audio_path=recording
        )
        with patch("tubearchive.domain.media.transcoder.probe_video_codec", return_value="hevc"):
            output, _, _ = mock_transcoder.transcode_video(
                video_file, metadata=mock_metadata, external_audio_path=recording, **change
            )
        assert output.name != previous.name
        mock_transcoder.executor.run.assert_called_once()

    @pytest.mark.parametrize(
        ("mode", "offset", "sync", "has_audio", "reencode"),
        [
            ("mix", -0.3, "off", True, True),
            ("mix", 0.0, "clap", True, True),
            ("replace", -0.3, "off", True, True),
            ("replace", 0.0, "off", True, False),
            ("replace", 0.3, "off", True, False),
            ("mix", 0.0, "off", True, True),
            ("mix", -0.3, "off", False, True),
            ("mix", 0.3, "off", False, False),
            ("replace", 0.0, "drift", True, True),
            ("replace", 0.0, "clap", True, True),
        ],
    )
    def test_resume_reencodes_legacy_external_audio(
        self,
        tmp_path: Path,
        mock_transcoder: MagicMock,
        mock_metadata: MagicMock,
        video_file: MagicMock,
        mode: str,
        offset: float,
        sync: str,
        has_audio: bool,
        reencode: bool,
    ) -> None:
        """믹싱 음량이나 외부음의 속도·시작 시각 보정이 달라질 수 있는 완료본만 다시 변환한다."""
        from tubearchive.domain.media.audio_sync import AudioSyncDrift, AudioSyncOffset

        recording = tmp_path / "concert.wav"
        recording.touch()
        mock_metadata.has_audio = has_audio
        mock_transcoder.executor.probe_clip_timing.return_value.has_excess_audio = False
        options = {
            "external_audio_path": recording,
            "external_audio_mode": mode,
            "external_audio_offset": offset,
            "sync_audio_clap": sync != "off",
            "external_audio_drift_correction": sync == "drift",
        }

        def legacy_settings(settings: dict[str, object]) -> str:
            # 0.11.3은 믹싱 오프셋 보정 여부만 구분한다.
            new_keys = {"mix_gain", "drift_alignment", "replace_offset"}
            legacy = {k: v for k, v in settings.items() if k not in new_keys}
            if mode == "mix" and has_audio and (offset or sync != "off"):
                legacy["mix_offset"] = "samples"
            return json.dumps(legacy)

        with (
            patch(
                "tubearchive.domain.media.transcoder.calculate_clap_sync_drift",
                return_value=AudioSyncDrift(0.3, 1.01, 0.9, 0.5, 0.202, 1.5, 1.212),
            ),
            patch("tubearchive.domain.media.transcoder.probe_video_codec", return_value="hevc"),
            patch(
                "tubearchive.domain.media.transcoder.calculate_clap_sync_offset",
                return_value=AudioSyncOffset(0.3, 0.9, 0.5, 0.2),
            ),
        ):
            with patch("tubearchive.domain.media.transcoder.json") as legacy_json:
                legacy_json.dumps.side_effect = legacy_settings
                previous = self._completed_clip(
                    tmp_path, mock_transcoder, video_file, mock_metadata, **options
                )
            output, _, _ = mock_transcoder.transcode_video(
                video_file, metadata=mock_metadata, **options
            )

        assert (output.name != previous.name) is reencode
        assert mock_transcoder.executor.run.call_count == int(reencode)

    @pytest.mark.parametrize(
        ("mode", "sync", "method", "tracks", "reencode"),
        [
            ("replace", True, None, 1, True),
            ("replace", False, None, 1, False),
            ("mix", True, None, 1, False),
            ("mix", True, None, 2, True),
            ("replace", False, "envelope", 1, True),
            ("replace", False, "transient", 1, True),
            ("replace", False, "bext+correlation", 1, True),
            ("replace", False, "bext", 1, False),
            ("replace", False, "timestamp", 1, False),
            ("mix", False, "envelope", 1, False),
        ],
    )
    def test_resume_rechecks_camera_audio_start(
        self,
        tmp_path: Path,
        mock_transcoder: MagicMock,
        mock_metadata: MagicMock,
        video_file: MagicMock,
        mode: str,
        sync: bool,
        method: str | None,
        tracks: int,
        reencode: bool,
    ) -> None:
        """파형 매칭의 시간 기준 또는 분석 트랙 선택이 달라지는 완료본만 다시 변환한다."""
        from tubearchive.domain.media.audio_sync import AudioSyncOffset

        recording = tmp_path / "mic.wav"
        recording.touch()
        mock_transcoder.executor.probe_clip_timing.return_value.has_excess_audio = False
        options = {
            "external_audio_path": recording,
            "external_audio_mode": mode,
            "external_audio_offset": 0.1,
            "sync_audio_clap": sync,
            "external_audio_method": method,
            "external_audio_start": 0.0 if method else None,
        }
        with (
            patch(
                "tubearchive.domain.media.transcoder.calculate_clap_sync_offset",
                return_value=AudioSyncOffset(0.3, 0.9, 0.5, 0.2),
            ),
            patch("tubearchive.domain.media.transcoder.probe_video_codec", return_value="hevc"),
        ):
            previous = self._completed_clip(
                tmp_path, mock_transcoder, video_file, mock_metadata, **options
            )
            mock_metadata.audio_start_offset = 0.379
            mock_metadata.audio_stream_count = tracks
            output, _, _ = mock_transcoder.transcode_video(
                video_file, metadata=mock_metadata, **options
            )
        assert (output.name != previous.name) is reencode
        assert mock_transcoder.executor.run.call_count == int(reencode)

    def test_resume_rebuilds_clip_with_excess_silence(
        self,
        tmp_path: Path,
        mock_transcoder: MagicMock,
        mock_metadata: MagicMock,
        video_file: MagicMock,
    ) -> None:
        """같은 설정으로 만든 완료본도 무음이 영상보다 길면 새 작업에서 다시 변환한다."""
        from tubearchive.infra.ffmpeg.parsers import ClipTiming

        mock_metadata.has_audio = False
        previous = self._completed_clip(tmp_path, mock_transcoder, video_file, mock_metadata)
        mock_transcoder.executor.probe_clip_timing.return_value = ClipTiming(0.42, 1.0, 12)
        with patch("tubearchive.domain.media.transcoder.probe_video_codec", return_value="hevc"):
            output, _, _ = mock_transcoder.transcode_video(video_file, metadata=mock_metadata)

        assert output != previous
        assert previous.read_bytes() == b"previous"
        mock_transcoder.executor.trim_padded_audio.assert_called_once_with(output)
        assert mock_transcoder.completed_job_id == 1

    def test_audio_trim_failure_does_not_complete_job(
        self, mock_transcoder: MagicMock, mock_metadata: MagicMock, video_file: MagicMock
    ) -> None:
        from tubearchive.infra.ffmpeg.executor import FFmpegError

        mock_metadata.has_audio = False
        mock_transcoder.executor.trim_padded_audio.side_effect = FFmpegError("trim failed")
        with pytest.raises(FFmpegError, match="trim failed"):
            mock_transcoder.transcode_video(video_file, metadata=mock_metadata)

        mock_transcoder.job_repo.mark_failed.assert_called_once()
        mock_transcoder.job_repo.mark_completed.assert_not_called()
        mock_transcoder.executor.run.assert_called_once()

    def test_resume_reencodes_when_switching_back_to_hevc(
        self,
        tmp_path: Path,
        mock_transcoder: MagicMock,
        mock_metadata: MagicMock,
        video_file: MagicMock,
    ) -> None:
        self._completed_clip(tmp_path, mock_transcoder, video_file, mock_metadata)
        with patch("tubearchive.domain.media.transcoder.probe_video_codec", return_value="av1"):
            mock_transcoder.transcode_video(video_file, metadata=mock_metadata)

        assert mock_transcoder.completed_job_id == 1
        mock_transcoder.executor.run.assert_called_once()

    @pytest.mark.parametrize(
        ("codec", "encoders"),
        [
            ("av1", ["av1_videotoolbox", "libsvtav1"]),
            ("h264", ["h264_videotoolbox", "libx264"]),
            ("vp9", ["libvpx-vp9"]),
        ],
    )
    def test_encoder_retry_preserves_codec(
        self,
        mock_transcoder: MagicMock,
        mock_metadata: MagicMock,
        video_file: MagicMock,
        codec: str,
        encoders: list[str],
    ) -> None:
        from tubearchive.infra.ffmpeg.executor import FFmpegError

        mock_transcoder.executor.run.side_effect = [
            FFmpegError("encoder unavailable", stderr="Unknown encoder"),
            None,
        ]
        with patch("tubearchive.infra.ffmpeg.profiles._av1_hardware_available", return_value=True):
            if codec == "vp9":
                with pytest.raises(FFmpegError):
                    mock_transcoder.transcode_video(video_file, metadata=mock_metadata, codec=codec)
            else:
                mock_transcoder.transcode_video(video_file, metadata=mock_metadata, codec=codec)
        calls = mock_transcoder.executor.build_transcode_command.call_args_list
        assert [call.kwargs["profile"].video_codec for call in calls] == encoders

    def test_resume_rebuilds_full_clip_without_seeking(
        self,
        mock_transcoder: MagicMock,
        mock_metadata: MagicMock,
        video_file: MagicMock,
    ) -> None:
        """신규 파일에는 이어 붙일 앞부분이 없으므로 진행률로 입력을 건너뛰지 않는다."""
        from tubearchive.domain.models.job import JobStatus

        mock_job = MagicMock()
        mock_job.status = JobStatus.PROCESSING
        mock_job.progress_percent = 50
        mock_transcoder.job_repo.get_by_id.return_value = mock_job

        mock_transcoder.transcode_video(video_file, metadata=mock_metadata)
        build = mock_transcoder.executor.build_transcode_command
        build.assert_called_once()
        assert build.call_args.kwargs.get("seek_start") is None
        mock_transcoder.job_repo.mark_processing.assert_called_once_with(
            1, build.call_args.kwargs["output_path"]
        )

    @pytest.mark.parametrize(
        "drawtext_error",
        [
            "No such filter: 'drawtext'",
            (
                "Failed to set value 'drawtext=text=2026.03.03' "
                "for option 'filter_complex': Filter not found"
            ),
            "Unable to find filter 'drawtext'",
        ],
    )
    def test_missing_drawtext_retries_without_watermark(
        self,
        mock_transcoder: MagicMock,
        mock_metadata: MagicMock,
        video_file: MagicMock,
        drawtext_error: str,
    ) -> None:
        """drawtext 미지원 패턴이면 워터마크 없이 재시도한다."""
        from tubearchive.infra.ffmpeg.executor import FFmpegError

        with (
            patch(
                "tubearchive.domain.media.transcoder.detect_metadata",
                return_value=mock_metadata,
            ),
            patch(
                "tubearchive.domain.media.transcoder.create_combined_filter",
                side_effect=[("vf_with_wm", "af"), ("vf_no_wm", "af")],
            ),
            patch.object(
                mock_transcoder,
                "_build_transcode_cmd",
                side_effect=[["ffmpeg", "wm"], ["ffmpeg", "no-wm"]],
            ) as mock_build_cmd,
        ):
            mock_transcoder.executor.run.side_effect = [
                FFmpegError("failed", stderr=drawtext_error),
                None,
            ]

            result_path, video_id, silence_segments = mock_transcoder.transcode_video(
                video_file,
                watermark_text="2026.03.03",
            )

        assert result_path.parent == mock_transcoder.temp_dir
        assert result_path == mock_build_cmd.call_args.args[2]
        assert video_id == 1
        assert silence_segments is None
        assert mock_transcoder.executor.run.call_count == 2
        assert mock_build_cmd.call_args_list[0].args[4] == "vf_with_wm"
        assert mock_build_cmd.call_args_list[1].args[4] == "vf_no_wm"
        mock_transcoder.job_repo.mark_completed.assert_called_once()

    @pytest.mark.parametrize(
        "diagnostic",
        [
            "Error opening input: No such file or directory",
            "Error during demuxing: Input/output error",
            "[in#0/mov @ 0x123] corrupt input packet in stream 0",
            "[in#0/mp4 @ 0x123] stream 0, offset 0x57d7: partial file",
            "[in#0/mp4 @ 0x123] root atom offset 0x4039c: partial file",
            "[aist#0:1/none @ 0x123] Decoding requested, but no decoder found for: none",
            "Error while decoding stream #0:0: Invalid data found when processing input",
            "[vist#0:0/h264 @ 0x123] [dec:h264 @ 0x456] "
            "Error submitting packet to decoder: Invalid data",
        ],
    )
    def test_input_failure_does_not_retry_with_another_encoder(
        self,
        mock_transcoder: MagicMock,
        mock_metadata: MagicMock,
        video_file: MagicMock,
        diagnostic: str,
    ) -> None:
        from tubearchive.infra.ffmpeg.executor import FFmpegError

        error = FFmpegError("failed", stderr=diagnostic)
        mock_transcoder.executor.run.side_effect = error
        with pytest.raises(FFmpegError) as raised:
            mock_transcoder.transcode_video(video_file, metadata=mock_metadata)
        assert raised.value is error
        mock_transcoder.executor.run.assert_called_once()
        mock_transcoder.job_repo.mark_failed.assert_called_once()
        mock_transcoder.job_repo.mark_completed.assert_not_called()

    def test_missing_drawtext_detects_exception_message_without_stderr(
        self,
        mock_transcoder: MagicMock,
        mock_metadata: MagicMock,
        video_file: MagicMock,
    ) -> None:
        """stderr가 비어도 예외 메시지로 drawtext 미지원을 감지해 재시도한다."""
        from tubearchive.infra.ffmpeg.executor import FFmpegError

        with (
            patch(
                "tubearchive.domain.media.transcoder.detect_metadata",
                return_value=mock_metadata,
            ),
            patch(
                "tubearchive.domain.media.transcoder.create_combined_filter",
                side_effect=[("vf_with_wm", "af"), ("vf_no_wm", "af")],
            ),
            patch.object(
                mock_transcoder,
                "_build_transcode_cmd",
                side_effect=[["ffmpeg", "wm"], ["ffmpeg", "no-wm"]],
            ) as mock_build_cmd,
        ):
            mock_transcoder.executor.run.side_effect = [
                FFmpegError("Filter not found: drawtext"),
                None,
            ]

            result_path, video_id, silence_segments = mock_transcoder.transcode_video(
                video_file,
                watermark_text="2026.03.03",
            )

        assert result_path.parent == mock_transcoder.temp_dir
        assert result_path == mock_build_cmd.call_args.args[2]
        assert video_id == 1
        assert silence_segments is None
        assert mock_transcoder.executor.run.call_count == 2
        assert mock_build_cmd.call_args_list[0].args[4] == "vf_with_wm"
        assert mock_build_cmd.call_args_list[1].args[4] == "vf_no_wm"
        mock_transcoder.job_repo.mark_completed.assert_called_once()

    def test_fallback_drawtext_retries_without_watermark(
        self,
        mock_transcoder: MagicMock,
        mock_metadata: MagicMock,
        video_file: MagicMock,
    ) -> None:
        """폴백 경로에서도 drawtext 미지원이면 워터마크 없이 재시도한다."""
        from tubearchive.infra.ffmpeg.executor import FFmpegError

        with (
            patch(
                "tubearchive.domain.media.transcoder.detect_metadata",
                return_value=mock_metadata,
            ),
            patch(
                "tubearchive.domain.media.transcoder.create_combined_filter",
                side_effect=[("vf_with_wm", "af"), ("vf_no_wm", "af")],
            ),
            patch.object(
                mock_transcoder,
                "_build_transcode_cmd",
                side_effect=[
                    ["ffmpeg", "wm"],
                    ["ffmpeg", "fallback-wm"],
                    ["ffmpeg", "fallback-no-wm"],
                ],
            ) as mock_build_cmd,
        ):
            mock_transcoder.executor.run.side_effect = [
                FFmpegError(
                    "videotoolbox failed",
                    stderr="    title           : Partial file 01\nVideoToolbox encoder failure",
                ),
                FFmpegError("fallback drawtext", stderr="Filter not found: drawtext"),
                None,
            ]

            result_path, video_id, silence_segments = mock_transcoder.transcode_video(
                video_file,
                watermark_text="2026.03.03",
            )

        assert result_path.parent == mock_transcoder.temp_dir
        assert result_path == mock_build_cmd.call_args.args[2]
        assert video_id == 1
        assert silence_segments is None
        assert mock_transcoder.executor.run.call_count == 3
        assert mock_build_cmd.call_args_list[0].args[4] == "vf_with_wm"
        assert mock_build_cmd.call_args_list[1].args[4] == "vf_with_wm"
        assert mock_build_cmd.call_args_list[2].args[4] == "vf_no_wm"
        mock_transcoder.job_repo.mark_completed.assert_called_once()
        mock_transcoder.job_repo.mark_failed.assert_not_called()

    def test_fallback_drawtext_retry_failure_marks_failed(
        self,
        mock_transcoder: MagicMock,
        mock_metadata: MagicMock,
        video_file: MagicMock,
    ) -> None:
        """폴백의 워터마크 제거 재시도까지 실패하면 실패 상태로 마킹한다."""
        from tubearchive.infra.ffmpeg.executor import FFmpegError

        retry_error = FFmpegError("retry failed", stderr="fallback retry failed")
        with (
            patch(
                "tubearchive.domain.media.transcoder.detect_metadata",
                return_value=mock_metadata,
            ),
            patch(
                "tubearchive.domain.media.transcoder.create_combined_filter",
                side_effect=[("vf_with_wm", "af"), ("vf_no_wm", "af")],
            ),
            patch.object(
                mock_transcoder,
                "_build_transcode_cmd",
                side_effect=[
                    ["ffmpeg", "wm"],
                    ["ffmpeg", "fallback-wm"],
                    ["ffmpeg", "fallback-no-wm"],
                ],
            ),
        ):
            mock_transcoder.executor.run.side_effect = [
                FFmpegError("videotoolbox failed", stderr="VideoToolbox encoder failure"),
                FFmpegError("fallback drawtext", stderr="Unable to find filter drawtext"),
                retry_error,
            ]

            with pytest.raises(FFmpegError):
                mock_transcoder.transcode_video(
                    video_file,
                    watermark_text="2026.03.03",
                )

        mock_transcoder.job_repo.mark_completed.assert_not_called()
        mock_transcoder.job_repo.mark_failed.assert_called_once_with(
            1,
            str(retry_error),
            expected_path=mock_transcoder.job_repo.mark_processing.call_args.args[1],
        )

    def test_last_attempt_preserves_ffmpeg_error_even_if_drawtext_retry_is_available(
        self,
        mock_transcoder: MagicMock,
        mock_metadata: MagicMock,
        video_file: MagicMock,
    ) -> None:
        """폴백 프로파일도 하드웨어 인코더인 경우 마지막 오류를 다른 예외로 바꾸지 않는다."""
        from tubearchive.infra.ffmpeg.executor import FFmpegError
        from tubearchive.infra.ffmpeg.profiles import PROFILE_SDR

        last = FFmpegError("No such filter: drawtext")
        mock_transcoder.executor.run.side_effect = [
            FFmpegError("first encoder failed"),
            FFmpegError("second encoder failed"),
            last,
        ]
        with (
            patch(
                "tubearchive.domain.media.transcoder.get_fallback_profile", return_value=PROFILE_SDR
            ),
            pytest.raises(FFmpegError) as raised,
        ):
            mock_transcoder.transcode_video(
                video_file, metadata=mock_metadata, watermark_text="2026.03.03"
            )
        assert raised.value is last
        assert mock_transcoder.executor.run.call_count == 3
        mock_transcoder.job_repo.mark_failed.assert_called_once_with(
            1, str(last), expected_path=mock_transcoder.job_repo.mark_processing.call_args.args[1]
        )
        mock_transcoder.job_repo.mark_completed.assert_not_called()


@pytest.fixture
def source_clip(tmp_path: Path) -> tuple[VideoFile, VideoMetadata]:
    from datetime import datetime

    source = tmp_path / "source.mp4"
    source.write_bytes(b"original")
    video = VideoFile(source, datetime(2026, 1, 1), source.stat().st_size)
    metadata = VideoMetadata(
        width=320,
        height=180,
        duration_seconds=5,
        fps=30,
        codec="hevc",
        pixel_format="yuv420p",
        is_portrait=False,
        is_vfr=False,
        device_model="TestCam",
        color_space=None,
        color_transfer=None,
        color_primaries=None,
    )
    return video, metadata


@pytest.mark.parametrize(
    ("failure", "error"),
    [
        ("missing_lut", FileNotFoundError),
        ("invalid_lut", ValueError),
        ("file_bytes", FileNotFoundError),
        ("retry_filter", FileNotFoundError),
        ("command", ValueError),
        ("empty_output", OSError),
        ("interrupt", KeyboardInterrupt),
    ],
)
def test_job_state_after_transcode_error(
    tmp_path: Path,
    source_clip: tuple[VideoFile, VideoMetadata],
    failure: str,
    error: type[BaseException],
) -> None:
    """필터 구성과 재시도 오류는 실패로 남기고 사용자 중단만 재개한다."""
    from tubearchive.domain.media.transcoder import Transcoder
    from tubearchive.domain.models.job import JobStatus
    from tubearchive.infra.ffmpeg.executor import FFmpegError

    video, metadata = source_clip
    lut = tmp_path / ("unsupported.txt" if failure == "invalid_lut" else "valid.cube")
    lut.touch()
    db = tmp_path / "job.db"
    with (
        patch("tubearchive.domain.media.transcoder.FFmpegExecutor") as executor,
        Transcoder(db, tmp_path) as transcoder,
    ):
        video_id = transcoder.register_video(video, metadata)
        if failure == "missing_lut":
            lut.unlink()
        elif failure == "retry_filter":

            def fail_drawtext(*args: object, **kwargs: object) -> None:
                lut.unlink()
                raise FFmpegError("No such filter: drawtext")

            executor.return_value.run.side_effect = fail_drawtext
        elif failure == "file_bytes":
            executor.return_value.build_transcode_command.side_effect = FileNotFoundError(
                "bad_\udc80.cube"
            )
        elif failure == "command":
            executor.return_value.build_transcode_command.side_effect = ValueError("bad command")
        elif failure == "empty_output":

            def write_empty_output(*args: object, **kwargs: object) -> None:
                executor.return_value.build_transcode_command.call_args.kwargs[
                    "output_path"
                ].touch()

            executor.return_value.run.side_effect = write_empty_output
        elif failure == "interrupt":
            executor.return_value.run.side_effect = KeyboardInterrupt

        with pytest.raises(error) as caught:
            transcoder.transcode_video(
                video,
                metadata=metadata,
                lut_path=str(lut),
                watermark_text="concert",
            )
        with pytest.raises(RuntimeError, match="No completed transcode"):
            _ = transcoder.completed_job_id
        assert executor.return_value.run.call_count == int(
            failure in {"retry_filter", "empty_output", "interrupt"}
        )

    with (
        patch("tubearchive.domain.media.transcoder.FFmpegExecutor"),
        Transcoder(db, tmp_path) as check,
    ):
        (job,) = check.job_repo.get_by_video_id(video_id)
        if failure == "interrupt":
            assert job.status == JobStatus.PROCESSING
            assert job.error_message is None
            assert check.resume_mgr.get_or_create_job(video_id) == job.id
        else:
            assert job.status == JobStatus.FAILED
            if failure == "file_bytes":
                assert job.error_message == r"bad_\udc80.cube"
            else:
                assert job.error_message == str(caught.value)
            assert job.completed_at is not None
            assert check.resume_mgr.get_or_create_job(video_id) != job.id
    assert video.path.read_bytes() == b"original"


def test_missing_audio_candidate_records_failure(
    tmp_path: Path, source_clip: tuple[VideoFile, VideoMetadata]
) -> None:
    """후보 선택 실패가 이전 완료본을 덮지 않고 통계에 한 번만 반영된다."""
    from tubearchive.app.queries.stats import fetch_stats
    from tubearchive.domain.media.audio_sync import AudioSyncError
    from tubearchive.domain.media.transcoder import Transcoder
    from tubearchive.domain.models.job import JobStatus

    video, metadata = source_clip
    recordings = tmp_path / "recordings"
    recordings.mkdir()
    with (
        patch("tubearchive.domain.media.transcoder.FFmpegExecutor") as executor,
        Transcoder(tmp_path / "jobs.db", tmp_path) as worker,
    ):
        video_id = worker.register_video(video, metadata)
        previous = tmp_path / "completed.mp4"
        previous.write_bytes(b"previous")
        completed_id = worker.job_repo.create(video_id)
        worker.job_repo.mark_completed(completed_id, previous)

        with pytest.raises(AudioSyncError, match="No supported external audio") as error:
            worker.transcode_video(video, metadata=metadata, external_audio_dir=recordings)

        executor.return_value.run.assert_not_called()
        stats = fetch_stats(worker.conn).transcoding
        assert (stats.completed, stats.failed, stats.total) == (1, 1, 2)
        failed, completed = worker.job_repo.get_by_video_id(video_id)
        assert failed.status == JobStatus.FAILED
        assert failed.error_message == str(error.value)
        assert completed.id == completed_id and completed.status == JobStatus.COMPLETED
        assert previous.read_bytes() == b"previous"


def test_short_input_is_not_saved_as_a_resumable_result(
    tmp_path: Path, source_clip: tuple[VideoFile, VideoMetadata]
) -> None:
    from tubearchive.domain.media.transcoder import Transcoder
    from tubearchive.domain.models.job import JobStatus

    video, metadata = source_clip
    with (
        patch("tubearchive.domain.media.transcoder.FFmpegExecutor") as executor,
        Transcoder(tmp_path / "jobs.db", tmp_path) as transcoder,
    ):
        video_id = transcoder.register_video(video, metadata)

        def truncate(*args: object, **kwargs: object) -> None:
            video.path.write_bytes(b"short")
            command = executor.return_value.build_transcode_command
            command.call_args.kwargs["output_path"].write_bytes(b"partial")

        executor.return_value.run.side_effect = truncate
        with pytest.raises(OSError, match="크기"):
            transcoder.transcode_video(video, metadata=metadata)
        job = transcoder.job_repo.get_latest_by_video_id(video_id)
        assert job is not None and job.status == JobStatus.FAILED
        assert transcoder.resume_mgr.find_existing_result(video_id, video.path) is None


@pytest.mark.parametrize("newer_failed", [True, False])
def test_stale_transcode_cannot_update_resumed_job(
    tmp_path: Path,
    source_clip: tuple[VideoFile, VideoMetadata],
    newer_failed: bool,
) -> None:
    """첫 변환의 진행이나 완료가 다른 디렉터리에서 재개한 작업을 덮지 않는다."""
    from tubearchive.domain.media.transcoder import Transcoder
    from tubearchive.domain.models.job import JobStatus

    video, metadata = source_clip
    db = tmp_path / "shared.db"
    new_output = tmp_path / "new" / "transcoded_1.mp4"
    with (
        patch("tubearchive.domain.media.transcoder.FFmpegExecutor"),
        Transcoder(db, tmp_path / "first") as first,
        Transcoder(db, new_output.parent) as newer,
    ):
        video_id = first.register_video(video, metadata)

        def supersede(cmd: list[str], duration: float, progress: Callable[[int], None]) -> None:
            first.executor.build_transcode_command.call_args.kwargs["output_path"].write_bytes(
                b"result"
            )
            job_id = newer.resume_mgr.prepare_transcode(video_id, new_output)
            newer.resume_mgr.save_progress(job_id, 20)
            if newer_failed:
                newer.job_repo.mark_failed(job_id, "invalid LUT", expected_path=new_output)
            progress(85)

        first.executor.run.side_effect = supersede
        with pytest.raises(RuntimeError, match="superseded"):
            first.transcode_video(video, metadata=metadata)
        with pytest.raises(RuntimeError, match="No completed transcode"):
            _ = first.completed_job_id
        (job,) = newer.job_repo.get_by_video_id(video_id)
        assert job.status == (JobStatus.FAILED if newer_failed else JobStatus.PROCESSING)
        assert job.temp_file_path == new_output
        assert job.progress_percent == 20
        assert job.error_message == ("invalid LUT" if newer_failed else None)


@pytest.mark.parametrize(
    ("edit", "legacy_key"),
    [
        ("none", "48b0cb00f7be2b1c8ddadbb74cb6798286d45a72251ebc6e307f9d2edd8d8b8a"),
        ("trim_silence", "776af2208a4eb7e337b33cf9102334c007782668c1be97f00babd169284cd1ac"),
        ("denoise", "0b65b8199ca2a35110f42bb3d8da26e9fb13e5970fc10867cf604d659352748f"),
    ],
)
def test_resume_reencodes_only_changed_audio_edits(
    tmp_path: Path, source_clip: tuple[VideoFile, VideoMetadata], edit: str, legacy_key: str
) -> None:
    """0.11.5에서 고정 입력 상태로 얻은 완료본 중 오디오 처리가 달라진 것만 다시 만든다."""
    from tubearchive.domain.media.transcoder import Transcoder

    video, metadata = source_clip
    state = ("source.mp4", None, 1, 8, 1, 1)
    with (
        Transcoder(tmp_path / "test.db", tmp_path) as worker,
        patch("tubearchive.domain.media.transcoder._input_state", return_value=state),
        patch("tubearchive.domain.media.transcoder.probe_video_codec", return_value="hevc"),
        patch.object(worker.executor, "run_analysis", return_value=""),
        patch.object(worker.executor, "run") as execute,
    ):
        video_id = worker.register_video(video, metadata)
        old = tmp_path / f"transcoded_{video_id}_{legacy_key}.mp4"
        with worker._transcode_job(video_id, old):
            old.write_bytes(b"previous")
        execute.side_effect = lambda cmd, *args, **kwargs: Path(cmd[-1]).write_bytes(b"new")
        output, _, _ = worker.transcode_video(
            video, metadata=metadata, trim_silence=edit == "trim_silence", denoise=edit == "denoise"
        )
        assert (output != old) is (edit != "none")
        assert execute.call_count == int(edit != "none")


def test_rotated_portrait_blur_uses_display_size(
    mock_transcoder: MagicMock, source_clip: tuple[VideoFile, VideoMetadata]
) -> None:
    """표시 행렬로 회전한 세로 영상의 전경을 늘리지 않고 기본 블러 키를 유지한다."""
    from dataclasses import replace

    from tubearchive.infra.ffmpeg.effects import create_combined_filter

    video, metadata = source_clip
    rotated = replace(metadata, width=1920, height=1080, is_portrait=True)
    with patch(
        "tubearchive.domain.media.transcoder.create_combined_filter", wraps=create_combined_filter
    ) as filters:
        mock_transcoder.transcode_video(video, metadata=rotated)
    args = filters.call_args.kwargs
    assert (args["source_width"], args["source_height"]) == (1080, 1920)
    assert "portrait_background" not in args
    graph = mock_transcoder.executor.build_transcode_command.call_args.kwargs["filter_complex"]
    assert "[fg]scale=1215:2160" in graph
