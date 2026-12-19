"""CLI에서 선택한 제목과 실제 업로드 결과가 알림과 훅에 전달되는지 검증한다."""

from collections.abc import Iterator
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from tubearchive.app.cli import upload
from tubearchive.app.cli.parser import create_parser
from tubearchive.config import HooksConfig
from tubearchive.infra.db import database_session
from tubearchive.infra.db.repository import MergeJobRepository, SplitJobRepository


@pytest.fixture
def video(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("TUBEARCHIVE_DB_PATH", str(tmp_path / "test.db"))
    monkeypatch.delenv("TUBEARCHIVE_YOUTUBE_PLAYLIST", raising=False)
    output = tmp_path / "20260809 촬영.mp4"
    output.touch()
    return output


@pytest.fixture
def send() -> Iterator[MagicMock]:
    with (
        patch("tubearchive.infra.youtube.auth.check_auth_status"),
        patch("tubearchive.infra.youtube.auth.get_authenticated_service"),
        patch("tubearchive.infra.youtube.uploader.validate_upload") as validate,
        patch("tubearchive.infra.youtube.uploader.YouTubeUploader") as uploader,
        patch.object(upload, "probe_duration", return_value=1.0),
    ):
        validate.return_value.warnings = []
        uploader.return_value.upload.return_value.video_id = "new-id"
        yield uploader.return_value.upload


def _record_merge(video: Path, *, split: bool = False) -> int:
    with database_session() as conn:
        job_id = MergeJobRepository(conn).create(video, [], title="20260808 폴더")
        if split:
            parts = [video.with_name(f"part-{n}.mp4") for n in (1, 2)]
            for part in parts:
                part.touch()
            SplitJobRepository(conn).create(job_id, "duration", "1s", parts)
        return job_id


@pytest.mark.parametrize("mode", ["only", "merged", "no-job", "split"])
def test_explicit_title_is_preserved(video: Path, send: MagicMock, mode: str) -> None:
    title = "20260810 합주 | 원문 유지"
    if mode in ("merged", "split"):
        _record_merge(video, split=mode == "split")
    flag = "--upload-only" if mode == "only" else "--upload"
    args = create_parser().parse_args([flag, str(video), "--upload-title", title])

    if mode == "only":
        upload.cmd_upload_only(args)
    else:
        upload._upload_after_pipeline(video, args)

    expected = [f"{title} (Part {n}/2)" for n in (1, 2)] if mode == "split" else [title]
    assert [call.kwargs["title"] for call in send.call_args_list] == expected


@pytest.mark.parametrize("has_job", [True, False])
def test_generated_title_still_formats_dates(video: Path, send: MagicMock, has_job: bool) -> None:
    if has_job:
        _record_merge(video)
    args = create_parser().parse_args(["--upload", str(video)])
    notifier = MagicMock()
    upload._upload_after_pipeline(video, args, notifier=notifier)

    expected = "2026년 8월 8일 폴더" if has_job else "2026년 8월 9일 촬영"
    assert send.call_args.kwargs["title"] == expected
    event = notifier.notify.call_args.args[0]
    assert event.metadata["video_title"] == expected
    assert event.metadata["youtube_id"] == "new-id"


def test_cancel_does_not_report_success(video: Path, send: MagicMock) -> None:
    args = create_parser().parse_args(["--upload", str(video)])
    notifier = MagicMock()
    with (
        patch("tubearchive.infra.youtube.uploader.validate_upload") as validate,
        patch("tubearchive.app.cli.main.safe_input", return_value="n"),
        patch.object(upload, "run_hooks") as hooks,
    ):
        validate.return_value.warnings = ["업로드 전 확인"]
        ids = upload._upload_after_pipeline(video, args, notifier=notifier, hooks=HooksConfig())

    assert ids == []
    send.assert_not_called()
    notifier.notify.assert_not_called()
    hooks.assert_not_called()


@pytest.mark.parametrize("successes", [0, 1, 2])
def test_split_completion_requires_all_parts(video: Path, send: MagicMock, successes: int) -> None:
    job_id = _record_merge(video, split=True)
    args = create_parser().parse_args(["--upload", str(video), "--upload-title", "합주"])
    notifier = MagicMock()
    ids = [f"id-{n}" for n in range(successes)]
    send.side_effect = [MagicMock(video_id=i) for i in ids] + [RuntimeError("failed")] * (
        2 - successes
    )

    with patch.object(upload, "run_hooks") as hooks:
        result = upload._upload_after_pipeline(video, args, notifier=notifier, hooks=HooksConfig())

    assert result == ids
    with database_session() as conn:
        job = SplitJobRepository(conn).get_by_merge_job_id(job_id)[0]
        assert job.youtube_ids == ids
    if successes == 2:
        notifier.notify.assert_called_once()
        assert notifier.notify.call_args.args[0].metadata["video_title"] == "합주"
        hooks.assert_called_once()
        assert hooks.call_args.kwargs["context"].youtube_id == "id-0;id-1"
    else:
        notifier.notify.assert_not_called()
        hooks.assert_not_called()


@pytest.mark.parametrize("missing", [1, 2])
def test_missing_parts_do_not_turn_into_a_complete_upload(
    video: Path, send: MagicMock, missing: int
) -> None:
    _record_merge(video, split=True)
    for n in range(1, missing + 1):
        video.with_name(f"part-{n}.mp4").unlink()

    args = create_parser().parse_args(["--upload", str(video)])
    notifier = MagicMock()
    with pytest.raises(FileNotFoundError, match=r"part-1\.mp4"):
        upload._upload_after_pipeline(video, args, notifier=notifier)

    send.assert_not_called()
    notifier.notify.assert_not_called()


@pytest.mark.parametrize("split_args", [["--split-size", "1G"], ["--split-duration", "1h"]])
def test_requested_split_cannot_fall_back_to_whole_file(
    video: Path, send: MagicMock, split_args: list[str]
) -> None:
    _record_merge(video)
    args = create_parser().parse_args(["--upload", str(video), *split_args])
    with pytest.raises(ValueError, match="분할"):
        upload._upload_after_pipeline(video, args)

    send.assert_not_called()


def test_resplit_only_uploads_latest_parts(video: Path, send: MagicMock) -> None:
    job_id = _record_merge(video, split=True)
    replacement = video.with_name("replacement.mp4")
    replacement.touch()
    with database_session() as conn:
        SplitJobRepository(conn).create(job_id, "duration", "2s", [replacement])

    args = create_parser().parse_args(["--upload", str(video), "--split-duration", "2s"])
    upload._upload_after_pipeline(video, args)
    send.assert_called_once()
    assert send.call_args.kwargs["file_path"] == replacement
    with database_session() as conn:
        old, latest = SplitJobRepository(conn).get_by_merge_job_id(job_id)
        assert old.youtube_ids == []
        assert latest.youtube_ids == ["new-id"]


def test_reused_output_does_not_upload_previous_split(video: Path, send: MagicMock) -> None:
    with database_session() as conn:
        conn.create_function("current_timestamp", 0, lambda: "2026-01-15 10:30:00")
        repo = MergeJobRepository(conn)
        old_id = repo.create(video, [], title="old")
        old_part = video.with_name("old-part.mp4")
        old_part.touch()
        SplitJobRepository(conn).create(old_id, "duration", "1h", [old_part])
        repo.create(video, [], title="current")

    args = create_parser().parse_args(["--upload", str(video)])
    upload._upload_after_pipeline(video, args)
    assert send.call_args.kwargs["file_path"] == video
    assert send.call_args.kwargs["title"] == "current"


def test_unreadable_split_list_does_not_upload_whole_file(video: Path, send: MagicMock) -> None:
    job_id = _record_merge(video)
    with database_session() as conn:
        SplitJobRepository(conn).create(job_id, "duration", "1h", [])
    args = create_parser().parse_args(["--upload", str(video)])
    with pytest.raises(ValueError, match="분할"):
        upload._upload_after_pipeline(video, args)
    send.assert_not_called()
