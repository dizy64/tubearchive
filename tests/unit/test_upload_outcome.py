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
@pytest.mark.parametrize("title", ["20260810 합주 | 원문 유지", " 앞뒤 공백 "])
def test_explicit_title_is_preserved(video: Path, send: MagicMock, mode: str, title: str) -> None:
    job_id = _record_merge(video, split=mode == "split") if mode in ("merged", "split") else None
    flag = "--upload-only" if mode == "only" else "--upload"
    args = create_parser().parse_args([flag, str(video), "--upload-title", title])

    if mode == "only":
        upload.cmd_upload_only(args)
    else:
        upload._upload_after_pipeline(video, args, merge_job_id=job_id)

    expected = [f"{title} (Part {n}/2)" for n in (1, 2)] if mode == "split" else [title]
    assert [call.kwargs["title"] for call in send.call_args_list] == expected


@pytest.mark.parametrize("has_job", [True, False])
def test_generated_title_still_formats_dates(video: Path, send: MagicMock, has_job: bool) -> None:
    job_id = _record_merge(video) if has_job else None
    args = create_parser().parse_args(["--upload", str(video)])
    notifier = MagicMock()
    upload._upload_after_pipeline(video, args, merge_job_id=job_id, notifier=notifier)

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
        result = upload._upload_after_pipeline(
            video, args, merge_job_id=job_id, notifier=notifier, hooks=HooksConfig()
        )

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
    job_id = _record_merge(video, split=True)
    for n in range(1, missing + 1):
        video.with_name(f"part-{n}.mp4").unlink()

    args = create_parser().parse_args(["--upload", str(video)])
    notifier = MagicMock()
    with pytest.raises(FileNotFoundError, match=r"part-1\.mp4"):
        upload._upload_after_pipeline(video, args, merge_job_id=job_id, notifier=notifier)

    send.assert_not_called()
    notifier.notify.assert_not_called()


@pytest.mark.parametrize("split_args", [["--split-size", "1G"], ["--split-duration", "1h"]])
def test_requested_split_cannot_fall_back_to_whole_file(
    video: Path, send: MagicMock, split_args: list[str]
) -> None:
    job_id = _record_merge(video)
    args = create_parser().parse_args(["--upload", str(video), *split_args])
    with pytest.raises(ValueError, match="분할"):
        upload._upload_after_pipeline(video, args, merge_job_id=job_id)

    send.assert_not_called()


def test_resplit_only_uploads_latest_parts(video: Path, send: MagicMock) -> None:
    job_id = _record_merge(video, split=True)
    replacement = video.with_name("replacement.mp4")
    replacement.touch()
    with database_session() as conn:
        SplitJobRepository(conn).create(job_id, "duration", "2s", [replacement])

    args = create_parser().parse_args(["--upload", str(video), "--split-duration", "2s"])
    upload._upload_after_pipeline(video, args, merge_job_id=job_id)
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
        job_id = repo.create(video, [], title="current")
        assert repo.get_by_output_path(video).id == job_id

    args = create_parser().parse_args(["--upload", str(video)])
    upload._upload_after_pipeline(video, args, merge_job_id=job_id)
    assert send.call_args.kwargs["file_path"] == video
    assert send.call_args.kwargs["title"] == "current"


def test_unreadable_split_list_does_not_upload_whole_file(video: Path, send: MagicMock) -> None:
    job_id = _record_merge(video)
    with database_session() as conn:
        SplitJobRepository(conn).create(job_id, "duration", "1h", [])
    args = create_parser().parse_args(["--upload", str(video)])
    with pytest.raises(ValueError, match="분할"):
        upload._upload_after_pipeline(video, args, merge_job_id=job_id)
    send.assert_not_called()


@pytest.mark.parametrize("completed", [0, 1])
def test_split_cancel_stops_remaining_uploads(video: Path, completed: int) -> None:
    parts = [video.with_name(f"part-{n}.mp4") for n in range(3)]
    with (
        patch.object(upload, "probe_duration", return_value=1.0),
        patch.object(upload, "upload_to_youtube") as send,
    ):
        send.side_effect = ["ok"] * completed + [None, "unexpected", "unexpected"]
        ids = upload._upload_split_files(parts, "공연", None, "private", None, [], 32)
    assert send.call_count == completed + 1
    assert ids == ["ok"] * completed


def test_no_current_job_does_not_reuse_earlier_split(video: Path, send: MagicMock) -> None:
    _record_merge(video, split=True)
    args = create_parser().parse_args(["--upload", str(video)])
    upload._upload_after_pipeline(video, args)
    send.assert_called_once()
    assert send.call_args.kwargs["file_path"] == video


def test_upload_only_does_not_ignore_split_request(video: Path, send: MagicMock) -> None:
    args = create_parser().parse_args(["--upload-only", str(video), "--split-size", "1G"])
    with pytest.raises(ValueError, match="--upload-only"):
        upload.cmd_upload_only(args)
    send.assert_not_called()


def test_blank_upload_title_is_rejected() -> None:
    with pytest.raises(SystemExit) as error:
        create_parser().parse_args(["--upload", "--upload-title", "  "])
    assert error.value.code == 2


@pytest.mark.parametrize("upload_flags", [[], ["--upload"]])
def test_watch_cannot_requeue_its_own_parts(tmp_path: Path, upload_flags: list[str]) -> None:
    from tubearchive.app.cli.validators import validate_args

    nested = tmp_path / "parts"
    nested.mkdir()
    args = create_parser().parse_args(
        [
            "--watch",
            str(tmp_path),
            *upload_flags,
            "--split-duration",
            "1h",
            "--output-dir",
            str(nested),
        ]
    )
    with pytest.raises(ValueError, match="감시"):
        validate_args(args)


def test_upload_rejects_mismatched_output(video: Path, send: MagicMock) -> None:
    job_id = _record_merge(video, split=True)
    args = create_parser().parse_args(["--upload", str(video)])
    with pytest.raises(ValueError, match="병합 이력"):
        upload._upload_after_pipeline(video.with_name("other.mp4"), args, merge_job_id=job_id)
    send.assert_not_called()


@pytest.mark.parametrize("mode", ["--upload", "--upload-only"])
@pytest.mark.parametrize("split", ["--split-size=", "--split-duration=  "])
def test_blank_split_arguments_are_rejected(mode: str, split: str) -> None:
    with pytest.raises(SystemExit) as error:
        create_parser().parse_args([mode, "input.mp4", split])
    assert error.value.code == 2


def test_watch_rejects_aliased_output_directory(tmp_path: Path) -> None:
    from tubearchive.app.cli.validators import validate_args

    watch_root = tmp_path / "Videos"
    watch_root.mkdir()
    alias = tmp_path / "videos"
    if not alias.exists():
        alias.symlink_to(watch_root, target_is_directory=True)
    (alias / "parts").mkdir()
    args = create_parser().parse_args(
        [
            "--watch",
            str(watch_root),
            "--upload",
            "--split-size",
            "1G",
            "--output-dir",
            str(alias / "parts"),
        ]
    )
    with pytest.raises(ValueError, match="감시"):
        validate_args(args)


@pytest.mark.parametrize("interrupted", [True, False])
def test_failed_split_reports_directory_and_excludes_partial_files(
    video: Path, capsys: pytest.CaptureFixture[str], interrupted: bool
) -> None:
    from tubearchive.app.cli.pipeline import _run_splitting
    from tubearchive.app.cli.validators import validate_args
    from tubearchive.domain.media.scanner import scan_videos
    from tubearchive.domain.media.splitter import VideoSplitter

    args = validate_args(create_parser().parse_args([str(video), "--split-duration", "1h"]))

    def fail_split(source: Path, destination: Path, options: object) -> None:
        (destination / "partial.mp4").write_bytes(b"incomplete")
        if interrupted:
            raise KeyboardInterrupt
        raise RuntimeError("split stopped")

    with patch.object(VideoSplitter, "split_video", side_effect=fail_split):
        if interrupted:
            with pytest.raises(KeyboardInterrupt):
                _run_splitting(video, args, None)
        else:
            assert _run_splitting(video, args, None) == []
    folder = next(video.parent.glob("parts-*"))
    assert (folder / "partial.mp4").read_bytes() == b"incomplete"
    assert [item.path for item in scan_videos([video.parent])] == [video.resolve()]
    assert str(folder) in capsys.readouterr().out


def test_split_uses_real_parent_before_creating_parts(tmp_path: Path) -> None:
    """심볼릭 링크 다음의 ..는 링크 대상의 부모를 가리킨다."""
    from tubearchive.app.cli.pipeline import _run_splitting
    from tubearchive.app.cli.validators import validate_args
    from tubearchive.domain.media.scanner import scan_videos
    from tubearchive.domain.media.splitter import VideoSplitter

    parent = tmp_path / "actual"
    child = parent / "child"
    child.mkdir(parents=True)
    link = tmp_path / "alias"
    link.symlink_to(child, target_is_directory=True)
    merged = link / ".." / "merged.mp4"
    merged.touch()
    args = validate_args(create_parser().parse_args([str(merged), "--split-duration", "1h"]))

    def split(source: Path, destination: Path, options: object) -> list[Path]:
        part = destination / "merged_000.mp4"
        part.touch()
        return [part]

    with patch.object(VideoSplitter, "split_video", side_effect=split):
        parts = _run_splitting(merged, args, None)
    assert len(parts) == 1 and parts[0].parent.parent.samefile(parent)
    assert [item.path for item in scan_videos([parent])] == [merged.resolve()]


@pytest.mark.parametrize(
    ("scenario", "expected"),
    [("all", "done"), ("partial", "failed"), ("cancel", "cancelled")],
)
def test_pipeline_upload_status_requires_all_ids(
    video: Path, send: MagicMock, scenario: str, expected: str
) -> None:
    from tubearchive.app.cli.context import PipelineCancelledError, PipelineContext
    from tubearchive.app.cli.main import upload_pipeline_output
    from tubearchive.app.cli.validators import ValidatedArgs

    args = ValidatedArgs(
        targets=[video],
        output=video,
        output_dir=None,
        no_resume=True,
        keep_temp=False,
        dry_run=False,
        upload=True,
        upload_privacy="private",
    )
    events = []
    job = _record_merge(video, split=True)
    ctx = PipelineContext(merge_job_id=job, on_progress=events.append)
    if scenario == "partial":
        send.side_effect = [MagicMock(video_id="ok"), RuntimeError("fail")]

    with patch("tubearchive.infra.youtube.uploader.validate_upload") as validate:
        validate.return_value.warnings = ["확인 필요"] if scenario == "cancel" else []
        with patch("tubearchive.app.cli.main.safe_input", return_value="n"):
            if scenario == "all":
                upload_pipeline_output(video, args, ctx, [], [])
                assert send.call_count == 2
                assert send.call_args.kwargs["privacy"] == "private"
            else:
                error = PipelineCancelledError if scenario == "cancel" else RuntimeError
                with pytest.raises(error):
                    upload_pipeline_output(video, args, ctx, [], [])
                assert send.call_count == (0 if scenario == "cancel" else 2)
    assert [(e.stage, e.status) for e in events] == [("upload", "running"), ("upload", expected)]


@pytest.mark.parametrize("scenario", ["cancel", "split-cancel", "split-error"])
def test_cli_upload_keeps_output_visible_on_incomplete_upload(
    video: Path, send: MagicMock, capsys: pytest.CaptureFixture[str], scenario: str
) -> None:
    from tubearchive.app.cli.context import PipelineContext
    from tubearchive.app.cli.main import main
    from tubearchive.config import AppConfig

    job_id = _record_merge(video, split=scenario != "cancel")

    def merged(_: object, *, context: PipelineContext, **kwargs: object) -> Path:
        context.merge_job_id = job_id
        return video

    failed = scenario == "split-error"
    if failed:
        send.side_effect = [MagicMock(video_id="ok"), RuntimeError("failed")]
    with (
        patch("sys.argv", ["tubearchive", "--upload", "--notify", str(video.parent)]),
        patch("tubearchive.app.cli.main.load_config", return_value=AppConfig()),
        patch("tubearchive.app.cli.main.run_pipeline", side_effect=merged),
        patch("tubearchive.infra.youtube.uploader.validate_upload") as validate,
        patch("tubearchive.app.cli.main.safe_input", return_value="n"),
        patch("tubearchive.infra.notification.Notifier") as notifier,
        patch("tubearchive.app.cli.main.run_hooks") as hooks,
        patch.object(upload, "run_hooks") as complete,
    ):
        validate.return_value.get_summary.return_value = "업로드 검사"
        validate.return_value.warnings = [] if failed else ["확인 필요"]
        with pytest.raises(SystemExit) as exit_info:
            main()

    assert exit_info.value.code == (1 if failed else 130)
    complete.assert_not_called()
    notify = notifier.return_value.notify
    if failed:
        assert send.call_count == 2
        hooks.assert_called_once()
        assert hooks.call_args.args[1] == "on_error"
        assert hooks.call_args.kwargs["context"].output_path == video
        notify.assert_called_once()
        assert notify.call_args.args[0].metadata["stage"] == "pipeline"
    else:
        send.assert_not_called()
        hooks.assert_not_called()
        notify.assert_not_called()
    output = capsys.readouterr().out
    assert "✅ 완료!" not in output
    path = f"출력 파일: {video}"
    assert output.count(path) == 1 and output.index(path) < output.index("업로드 검사")


def test_tui_confirmation_precedes_playlist_and_upload(video: Path, send: MagicMock) -> None:
    from tubearchive.app.cli.context import PipelineCancelledError, PipelineContext
    from tubearchive.app.cli.main import upload_pipeline_output
    from tubearchive.app.tui.bridge import build_validated_args
    from tubearchive.app.tui.models import TuiOptionState

    prompt = MagicMock(return_value="n")
    args = build_validated_args(
        [video],
        TuiOptionState(upload=True, upload_privacy="private", upload_playlists=[" ", " target "]),
    )
    assert args.playlist == ["target"]
    args.project = "Concert"
    with (
        patch("tubearchive.app.cli.upload.resolve_playlist_ids") as playlists,
        pytest.raises(PipelineCancelledError),
    ):
        upload_pipeline_output(
            video, args, PipelineContext(prompt=prompt, merge_job_id=_record_merge(video)), [], []
        )
    message = prompt.call_args.args[0]
    assert video.name in message and "private" in message
    assert "Concert" in message and "연결된 경우" in message and "생성" in message
    playlists.assert_not_called()
    send.assert_not_called()


@pytest.mark.parametrize("split", [True, False])
def test_cancel_after_transfer_keeps_id_without_further_requests(
    video: Path, send: MagicMock, split: bool
) -> None:
    from threading import Event

    from tubearchive.app.cli.context import PipelineCancelledError, PipelineContext

    job_id = _record_merge(video, split=split)
    args = create_parser().parse_args(["--upload", str(video), "--playlist", "dest"])
    cancel = Event()
    context = PipelineContext(cancel_event=cancel)

    def transfer(**kwargs):
        cancel.set()
        return MagicMock(video_id="first-id")

    send.side_effect = transfer
    with (
        patch("tubearchive.infra.youtube.uploader.YouTubeUploader") as uploader,
        patch("tubearchive.infra.youtube.playlist.add_to_playlist") as add,
        patch.object(upload, "run_hooks") as hooks,
        pytest.raises(PipelineCancelledError),
    ):
        uploader.return_value.upload = send
        upload._upload_after_pipeline(
            video,
            args,
            merge_job_id=job_id,
            context=context,
            explicit_thumbnail=video,
            subtitle_path=video,
            hooks=HooksConfig(),
        )

    send.assert_called_once()
    uploader.return_value.set_thumbnail.assert_not_called()
    uploader.return_value.set_captions.assert_not_called()
    add.assert_not_called()
    hooks.assert_not_called()
    with database_session() as conn:
        if split:
            assert SplitJobRepository(conn).get_by_merge_job_id(job_id)[0].youtube_ids == [
                "first-id"
            ]
        else:
            assert MergeJobRepository(conn).get_by_id(job_id).youtube_id == "first-id"


@pytest.mark.parametrize("selection", [[], ["chosen"]])
def test_tui_playlist_override_reaches_only_selected_destinations(
    video: Path, send: MagicMock, selection: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from tubearchive.app.cli.context import PipelineContext
    from tubearchive.app.cli.main import upload_pipeline_output
    from tubearchive.app.tui.bridge import build_validated_args
    from tubearchive.app.tui.models import TuiOptionState

    monkeypatch.setenv("TUBEARCHIVE_YOUTUBE_PLAYLIST", "previous")
    state = TuiOptionState(upload=True, upload_playlists=selection)
    args = build_validated_args([video], state)
    with patch("tubearchive.infra.youtube.playlist.add_to_playlist") as add:
        upload_pipeline_output(video, args, PipelineContext(prompt=lambda _: "y"), [], [])
    send.assert_called_once()
    assert [call.args[1] for call in add.call_args_list] == selection
