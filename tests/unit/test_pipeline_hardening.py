"""파이프라인 분리 후 안전성 회귀 테스트."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest


def test_get_temp_dir_creates_unique_atomic_run_directories() -> None:
    """동시 실행은 공통 base 아래 서로 다른 실행 디렉터리를 사용한다."""
    from tubearchive.app.cli.pipeline.io_utils import get_temp_dir

    first = get_temp_dir()
    second = get_temp_dir()
    try:
        assert first != second
        assert first.parent == Path("/tmp/tubearchive")
        assert second.parent == Path("/tmp/tubearchive")
        assert first.is_dir()
        assert second.is_dir()
    finally:
        shutil.rmtree(first, ignore_errors=True)
        shutil.rmtree(second, ignore_errors=True)


def test_has_audio_stream_returns_false_for_valid_empty_probe() -> None:
    """정상 ffprobe 결과에 오디오 스트림이 없을 때만 False를 반환한다."""
    from tubearchive.app.cli.pipeline.io_utils import _has_audio_stream

    with patch(
        "tubearchive.app.cli.pipeline.io_utils.subprocess.run",
        return_value=SimpleNamespace(stdout=json.dumps({"streams": []})),
    ):
        assert _has_audio_stream(Path("silent.mp4")) is False


@pytest.mark.parametrize(
    "side_effect",
    [
        subprocess.CalledProcessError(1, ["ffprobe"]),
        subprocess.TimeoutExpired(["ffprobe"], 30),
    ],
)
def test_has_audio_stream_propagates_probe_failures(side_effect: Exception) -> None:
    """ffprobe 운영 실패를 오디오 없음으로 오인하지 않는다."""
    from tubearchive.app.cli.pipeline.io_utils import _has_audio_stream

    with (
        patch(
            "tubearchive.app.cli.pipeline.io_utils.subprocess.run",
            side_effect=side_effect,
        ),
        pytest.raises(type(side_effect)),
    ):
        _has_audio_stream(Path("broken.mp4"))


def test_has_audio_stream_propagates_invalid_json() -> None:
    """손상된 ffprobe 응답은 JSON 오류로 구분한다."""
    from tubearchive.app.cli.pipeline.io_utils import _has_audio_stream

    with (
        patch(
            "tubearchive.app.cli.pipeline.io_utils.subprocess.run",
            return_value=SimpleNamespace(stdout="{"),
        ),
        pytest.raises(json.JSONDecodeError),
    ):
        _has_audio_stream(Path("broken.mp4"))


def test_cleanup_temp_preserves_directory_when_file_is_in_use(tmp_path: Path) -> None:
    """사용 중 파일이 있으면 상위 임시 디렉터리까지 보존한다."""
    from tubearchive.app.cli.pipeline import TranscodeResult, _cleanup_temp
    from tubearchive.domain.models.clip import ClipInfo

    temp_dir = tmp_path / "run"
    temp_dir.mkdir()
    in_use = temp_dir / "chunk.mp4"
    in_use.write_bytes(b"keep")
    result = TranscodeResult(
        output_path=in_use,
        video_id=1,
        job_id=93,
        clip_info=ClipInfo(name="chunk.mp4", duration=1.0, device=None, shot_time=None),
        silence_segments=None,
    )

    with patch("tubearchive.app.cli.pipeline._is_file_in_use", return_value=True):
        _cleanup_temp(temp_dir, [result], tmp_path / "final.mp4")

    assert in_use.read_bytes() == b"keep"
    assert temp_dir.exists()


def test_backup_history_failure_is_non_fatal(tmp_path: Path) -> None:
    """백업 완료 후 이력 DB 장애가 파이프라인 성공을 뒤집지 않는다."""
    from tubearchive.app.cli.pipeline.archive import _run_backup
    from tubearchive.domain.media.backup import BackupResult

    final_path = tmp_path / "merged.mp4"
    final_path.write_bytes(b"merged")
    args = MagicMock(backup_remote="remote:path")
    executor = MagicMock()
    executor.copy.return_value = BackupResult(
        source=final_path,
        remote="remote:path",
        success=True,
    )

    with (
        patch("tubearchive.app.cli.pipeline.archive.BackupExecutor", return_value=executor),
        patch(
            "tubearchive.app.cli.main.database_session",
            side_effect=RuntimeError("database unavailable"),
        ),
    ):
        _run_backup(
            final_path=final_path,
            split_files=[],
            timelapse_path=None,
            original_paths_for_backup=[],
            validated_args=args,
            merge_job_id=42,
        )

    executor.copy.assert_called_once_with(final_path)


def test_subtitle_burn_uses_videotoolbox_then_libx265_fallback(tmp_path: Path) -> None:
    """자막 burn도 하드웨어 가속을 우선하고 실패할 때만 libx265를 쓴다."""
    from tubearchive.app.cli.pipeline.postprocess import _apply_subtitle_burn

    input_path = tmp_path / "input.mp4"
    subtitle_path = tmp_path / "captions.srt"
    input_path.write_bytes(b"input")
    subtitle_path.write_text("captions", encoding="utf-8")
    results = [
        SimpleNamespace(returncode=1, stderr="VideoToolbox unavailable"),
        SimpleNamespace(returncode=0, stderr=""),
    ]

    def run(cmd: list[str], **_: object) -> SimpleNamespace:
        result = results.pop(0)
        if result.returncode == 0:
            Path(cmd[-1]).write_bytes(b"burned")
        return result

    with (
        patch(
            "tubearchive.domain.media.subtitle.build_subtitle_filter",
            return_value="subtitles=captions.srt",
        ),
        patch(
            "tubearchive.app.cli.pipeline.postprocess.subprocess.run",
            side_effect=run,
        ) as mock_run,
    ):
        output = _apply_subtitle_burn(input_path, subtitle_path)

    assert output.read_bytes() == b"burned"
    assert all("-b:v" not in call.args[0] for call in mock_run.call_args_list)
    assert [call.args[0][call.args[0].index("-c:v") + 1] for call in mock_run.call_args_list] == [
        "hevc_videotoolbox",
        "libx265",
    ]


def test_interrupted_subtitle_burn_can_retry_without_removing_existing_files(
    tmp_path: Path,
) -> None:
    """중단된 인코딩의 조각만 지우고, 재시도에 성공한 파일은 다음 호출에서도 보호한다."""
    from tubearchive.app.cli.pipeline.postprocess import _apply_subtitle_burn, subtitle_burn_path

    video = tmp_path / "video.mp4"
    video.write_bytes(b"original")
    captions = tmp_path / "captions.srt"
    captions.write_text("captions", encoding="utf-8")
    output = subtitle_burn_path(video)

    def interrupt(cmd: list[str], **_: object) -> None:
        Path(cmd[-1]).write_bytes(b"partial")
        raise KeyboardInterrupt

    with (
        patch("tubearchive.app.cli.pipeline.postprocess.subprocess.run", side_effect=interrupt),
        pytest.raises(KeyboardInterrupt),
    ):
        _apply_subtitle_burn(video, captions)
    assert not output.exists()

    def complete(cmd: list[str], **_: object) -> SimpleNamespace:
        Path(cmd[-1]).write_bytes(b"complete")
        return SimpleNamespace(returncode=0)

    with patch(
        "tubearchive.app.cli.pipeline.postprocess.subprocess.run", side_effect=complete
    ) as run:
        assert _apply_subtitle_burn(video, captions) == output
        with pytest.raises(FileExistsError):
            _apply_subtitle_burn(video, captions)
        run.assert_called_once()
    assert output.read_bytes() == b"complete"
    assert video.read_bytes() == b"original"


@pytest.mark.parametrize("cancelled", [True, False])
def test_subtitle_burn_does_not_remove_or_publish_a_replacement(
    tmp_path: Path, cancelled: bool
) -> None:
    from tubearchive.app.cli.pipeline.postprocess import _apply_subtitle_burn, subtitle_burn_path

    video = tmp_path / "video.mp4"
    video.write_bytes(b"original")
    captions = tmp_path / "captions.srt"
    captions.write_text("captions", encoding="utf-8")
    output = subtitle_burn_path(video)

    def swap(cmd: list[str], **_: object) -> SimpleNamespace:
        other = tmp_path / "other.mp4"
        other.write_bytes(b"other")
        other.replace(cmd[-1])
        if cancelled:
            raise KeyboardInterrupt
        return SimpleNamespace(returncode=0)

    with (
        patch("tubearchive.app.cli.pipeline.postprocess.subprocess.run", side_effect=swap),
        pytest.raises(KeyboardInterrupt if cancelled else OSError),
    ):
        _apply_subtitle_burn(video, captions)
    assert output.read_bytes() == b"other"
    assert video.read_bytes() == b"original"


def test_subtitle_result_replaces_final_without_preemptive_unlink(tmp_path: Path) -> None:
    """교체 실패 전까지 기존 병합 결과를 먼저 삭제하지 않는다."""
    from tubearchive.app.cli.pipeline.postprocess import _apply_post_merge_processing

    final_path = tmp_path / "merged.mp4"
    final_path.write_bytes(b"original")
    final_path.chmod(0o600)
    subtitle_path = tmp_path / "merged.srt"
    subtitle_path.write_text("captions", encoding="utf-8")
    burned_path = tmp_path / "merged_subtitled.mp4"
    burned_path.write_bytes(b"burned")
    burned_path.chmod(0o644)
    args = SimpleNamespace(
        upload=False,
        normalize_audio=False,
        bgm_path=None,
        subtitle=True,
        subtitle_format="srt",
        subtitle_model="tiny",
        subtitle_lang="ko",
        subtitle_burn=True,
        codec="av1",
        quality_report=False,
    )

    with (
        patch(
            "tubearchive.domain.media.subtitle.generate_subtitles",
            return_value=SimpleNamespace(
                subtitle_path=subtitle_path,
                detected_language="ko",
            ),
        ),
        patch(
            "tubearchive.app.cli.pipeline.postprocess._apply_subtitle_burn",
            return_value=burned_path,
        ) as burn,
        patch.object(Path, "unlink", autospec=True) as mock_unlink,
    ):
        _apply_post_merge_processing(
            final_path,
            tmp_path,
            args,  # type: ignore[arg-type]
            [],
            [],
            [],
        )

    mock_unlink.assert_not_called()
    assert burn.call_args.kwargs["codec"] == "av1"
    assert final_path.read_bytes() == b"burned"
    assert final_path.stat().st_mode & 0o077 == 0


@pytest.mark.parametrize(
    "source_state", ["unchanged", "replaced", "interrupted", "offline", "unstamped"]
)
def test_backup_copies_only_the_scanned_original(tmp_path: Path, source_state: str) -> None:
    from tubearchive.app.cli import pipeline
    from tubearchive.app.cli.duplicates import DuplicateScan, _stamp
    from tubearchive.app.cli.validators import ValidatedArgs
    from tubearchive.domain.media.backup import BackupResult
    from tubearchive.domain.models.clip import ClipInfo

    source = tmp_path / "input.mov"
    source.write_bytes(b"source")
    output = tmp_path / "out.mp4"
    output.touch()
    args = ValidatedArgs(
        targets=[source],
        output=output,
        output_dir=None,
        no_resume=True,
        keep_temp=False,
        dry_run=False,
        skip_duplicates=True,
        backup_remote="remote:video",
        backup_all=True,
    )
    scan = DuplicateScan(
        retained=[pipeline._to_video_file(source)],
        stamps={} if source_state == "unstamped" else {source: _stamp(source)},
        fingerprints={source: "checked"},
    )
    result = pipeline.TranscodeResult(
        tmp_path / "clip.mp4", 1, ClipInfo(source.name, 1.0, None, None), job_id=17
    )

    def copy(path: Path) -> BackupResult:
        if source_state == "replaced" and path == output:
            source.write_bytes(b"unrelated replacement")
        return BackupResult(source=path, remote="remote:video", success=True)

    io_error = OSError(5, "I/O error", source)

    def stamp(path: Path) -> tuple[int, int, int, int]:
        nonlocal interrupted
        if interrupted or source_state == "offline":
            interrupted = False
            raise io_error
        return _stamp(path)

    interrupted = source_state == "interrupted"
    with (
        patch("tubearchive.app.cli.duplicates._stamp", side_effect=stamp),
        patch.object(pipeline, "_scan_for_deduplication", return_value=scan),
        patch.object(pipeline, "get_temp_dir", return_value=tmp_path / "work"),
        patch.object(pipeline, "_run_transcoding", return_value=[result]),
        patch.object(pipeline, "Merger") as merger,
        patch.object(pipeline, "save_merge_job_to_db", return_value=(None, None)),
        patch("tubearchive.app.cli.pipeline.archive.BackupExecutor") as executor,
        patch.object(pipeline, "_mark_transcoding_jobs_merged") as mark_merged,
        patch.object(pipeline, "_archive_originals") as archive,
    ):
        merger.return_value.merge.return_value = output
        executor.return_value.copy.side_effect = copy
        if source_state != "unchanged":
            if source_state in {"interrupted", "offline"}:
                with pytest.raises(OSError) as error:
                    pipeline.run_pipeline(args)
                assert error.value is io_error
            else:
                with pytest.raises(ValueError, match="원본이 변경"):
                    pipeline.run_pipeline(args)
            executor.return_value.copy.assert_called_once_with(output)
            archive.assert_not_called()
        else:
            context = pipeline.PipelineContext()
            assert pipeline.run_pipeline(args, context=context) == output
            assert [c.args[0] for c in executor.return_value.copy.call_args_list] == [
                output,
                source,
            ]
            archive.assert_called_once_with([(1, source)], args, context=context)
    fingerprints = {17: "checked"} if source_state == "unchanged" else {}
    mark_merged.assert_called_once_with(
        [(17, result.output_path)], fingerprints=fingerprints, kept=False
    )
