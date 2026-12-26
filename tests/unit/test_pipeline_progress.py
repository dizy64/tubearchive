# tests/unit/test_pipeline_progress.py
from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from tubearchive.app.cli import pipeline
from tubearchive.app.cli.context import PipelineContext
from tubearchive.app.cli.validators import ValidatedArgs


def _pipeline_args(source: Path, output: Path | None = None) -> ValidatedArgs:
    return ValidatedArgs(
        targets=[source],
        output=output,
        output_dir=None,
        no_resume=False,
        keep_temp=False,
        dry_run=False,
    )


def test_run_pipeline_accepts_context_parameter(tmp_path: Path) -> None:
    ctx = PipelineContext(merge_job_id=17)
    with pytest.raises(OSError):
        pipeline.run_pipeline(
            _pipeline_args(tmp_path / "missing.mov", tmp_path / "out.mp4"), context=ctx
        )
    assert ctx.merge_job_id is None


def test_run_pipeline_context_none_is_backward_compat(tmp_path: Path) -> None:
    with pytest.raises(OSError):
        pipeline.run_pipeline(_pipeline_args(tmp_path / "missing.mov"))


def test_run_pipeline_notifier_called_on_merge(tmp_path: Path) -> None:
    from tubearchive.domain.models.clip import ClipInfo
    from tubearchive.infra.notification.events import EventType

    source = tmp_path / "clip.mov"
    source.touch()
    merged = tmp_path / "out.mp4"
    result = pipeline.TranscodeResult(
        tmp_path / "clip_tc.mp4", 1, ClipInfo(source.name, 10.0, None, None), job_id=93
    )
    notifier = MagicMock()
    stages = []
    ctx = PipelineContext(notifier=notifier, on_progress=stages.append)
    args = _pipeline_args(source, merged)
    args.keep_temp = True
    with (
        patch.object(pipeline, "get_temp_dir", return_value=tmp_path),
        patch.object(pipeline, "_transcode_sequential", return_value=[result]),
        patch.object(pipeline, "Merger") as merger,
        patch.object(pipeline, "save_merge_job_to_db", return_value=(None, 41)),
        patch.object(pipeline, "_mark_transcoding_jobs_merged") as mark_merged,
        patch.object(pipeline, "_archive_originals"),
    ):
        merger.return_value.merge.return_value = merged
        assert pipeline.run_pipeline(args, context=ctx) == merged

    mark_merged.assert_called_once_with([(93, result.output_path)], kept=True)
    assert ctx.merge_job_id == 41
    assert [(e.stage, e.status) for e in stages] == [
        ("scan", "running"),
        ("scan", "done"),
        ("transcode", "running"),
        ("transcode", "done"),
        ("merge", "running"),
        ("merge", "done"),
    ]
    events = [call.args[0] for call in notifier.notify.call_args_list]
    assert [event.event_type for event in events] == [
        EventType.TRANSCODE_COMPLETE,
        EventType.MERGE_COMPLETE,
    ]
    assert events[1].metadata["output_path"] == str(merged)


@pytest.mark.parametrize("missing_job", [False, True])
def test_merged_jobs_warn_only_for_missing_ids(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, missing_job: bool
) -> None:
    from tubearchive.domain.models.clip import ClipInfo

    clip = ClipInfo("clip", 10.0, None, None)
    result = pipeline.TranscodeResult(tmp_path / "clip_tc.mp4", 1, clip, job_id=93)
    results = [result]
    if missing_job:
        results.append(pipeline.TranscodeResult(tmp_path / "other_tc.mp4", 42, clip))

    with patch.object(pipeline, "_mark_transcoding_jobs_merged") as mark_merged:
        pipeline._record_merged_jobs(results, [], None)

    mark_merged.assert_called_once_with([(93, result.output_path)], kept=False)
    messages = [msg for msg in caplog.messages if "missing job_id" in msg]
    if missing_job:
        assert len(messages) == 1 and "video_id=42" in messages[0]
    else:
        assert not messages


def test_changed_source_does_not_publish_stale_fingerprint(tmp_path: Path) -> None:
    from tubearchive.app.cli.duplicates import DuplicateScan
    from tubearchive.app.cli.pipeline.io_utils import _to_video_file
    from tubearchive.domain.models.clip import ClipInfo

    source = tmp_path / "input.mov"
    source.touch()
    video = _to_video_file(source)
    result = pipeline.TranscodeResult(
        tmp_path / "clip.mp4", 1, ClipInfo("clip", 1.0, None, None), job_id=17
    )
    scan = DuplicateScan(fingerprints={source: "previous"}, stamps={source: (0, 0, 0, 0)})
    source.unlink()

    with (
        patch.object(pipeline, "_mark_transcoding_jobs_merged") as mark_merged,
        pytest.raises(FileNotFoundError),
    ):
        pipeline._record_merged_jobs([result], [(result, video)], scan)
    mark_merged.assert_called_once_with([(17, result.output_path)], fingerprints={}, kept=False)


@pytest.mark.parametrize("source_type", ["file", "directory"])
def test_upload_refuses_skipped_external_audio_trim(tmp_path: Path, source_type: str) -> None:
    source = tmp_path / "clip.mp4"
    source.touch()
    args = _pipeline_args(source, tmp_path / "out.mp4")
    args.upload = True
    args.trim_silence = True
    if source_type == "file":
        args.external_audio_path = tmp_path / "mic.wav"
    else:
        args.external_audio_dir = tmp_path
    with (
        patch.object(pipeline, "_prepare_video_assembly") as prepare,
        pytest.raises(ValueError, match="--trim-silence"),
    ):
        pipeline.run_pipeline(args)
    prepare.assert_not_called()


def test_trim_uses_completed_clip_duration_for_chapters(tmp_path: Path) -> None:
    """이전 완료본을 재사용해도 챕터 길이는 실제로 병합할 파일 기준이다."""
    from datetime import datetime

    from tubearchive.app.cli.pipeline.transcode import TranscodeOptions, _transcode_single
    from tubearchive.domain.models.video import VideoFile
    from tubearchive.infra.ffmpeg.parsers import ClipTiming

    source = tmp_path / "original.mov"
    source.touch()
    output = tmp_path / "trimmed.mp4"
    worker = MagicMock()
    worker.transcode_video.return_value = (output, 1, None)
    worker.executor.probe_clip_timing.return_value = ClipTiming(6.05, 6.04, 180, 0.02)
    result = _transcode_single(
        VideoFile(source, datetime.now(), 0),
        tmp_path,
        TranscodeOptions(trim_silence=True),
        cached_metadata=MagicMock(duration_seconds=10, device_model="Camera"),
        transcoder=worker,
    )
    worker.executor.probe_clip_timing.assert_called_once_with(output)
    assert result.clip_info.duration == pytest.approx(6.03)
    assert result.clip_info.name == source.name
    assert result.clip_info.device == "Camera"


def test_transcode_sequential_emits_start_and_done_events(tmp_path: Path) -> None:
    """_transcode_sequential이 FileStartEvent와 FileDoneEvent를 emit한다."""
    from tubearchive.app.cli.context import FileDoneEvent, FileStartEvent, PipelineContext
    from tubearchive.app.cli.pipeline import TranscodeOptions, _transcode_sequential
    from tubearchive.domain.models.clip import ClipInfo

    events: list[object] = []
    ctx = PipelineContext(on_progress=events.append)

    fake_video = MagicMock()
    fake_video.path = tmp_path / "clip.mov"

    fake_result = MagicMock()
    fake_result.output_path = tmp_path / "out.mp4"
    fake_result.video_id = 1
    fake_result.clip_info = ClipInfo(name="clip", duration=5.0, device="x", shot_time=None)
    fake_result.silence_segments = []

    opts = TranscodeOptions()

    with (
        patch("tubearchive.app.cli.pipeline.transcode.Transcoder") as mock_tc_cls,
        patch("tubearchive.app.cli.pipeline.transcode.detect_metadata"),
        patch(
            "tubearchive.app.cli.pipeline.transcode._collect_clip_info",
            return_value=fake_result.clip_info,
        ),
    ):
        mock_tc = MagicMock()
        mock_tc_cls.return_value.__enter__ = MagicMock(return_value=mock_tc)
        mock_tc_cls.return_value.__exit__ = MagicMock(return_value=False)
        mock_tc.transcode_video.return_value = (fake_result.output_path, 1, [])

        mock_tc.completed_job_id = 135
        results = _transcode_sequential([fake_video], tmp_path, opts, context=ctx)
        assert [r.job_id for r in results] == [135]

    start_events = [e for e in events if isinstance(e, FileStartEvent)]
    done_events = [e for e in events if isinstance(e, FileDoneEvent)]

    assert len(start_events) == 1
    assert start_events[0].filename == "clip.mov"
    assert start_events[0].file_index == 0
    assert start_events[0].total_files == 1

    assert len(done_events) == 1
    assert done_events[0].filename == "clip.mov"
    assert done_events[0].file_index == 0
    assert done_events[0].success is True


def test_transcode_parallel_emits_start_and_done_events(tmp_path: Path) -> None:
    """_transcode_parallel이 각 파일에 대해 FileStartEvent와 FileDoneEvent를 emit한다.

    FileStartEvent는 루프 선행이 아닌 워커 내부(_transcode_single)에서 emit되어야 한다.
    """
    from tubearchive.app.cli.context import FileDoneEvent, FileStartEvent, PipelineContext
    from tubearchive.app.cli.pipeline import TranscodeOptions, _transcode_parallel
    from tubearchive.domain.models.clip import ClipInfo

    events: list[object] = []
    ctx = PipelineContext(on_progress=events.append)

    fake_video = MagicMock()
    fake_video.path = tmp_path / "clip.mov"

    fake_result_clip = ClipInfo(name="clip", duration=5.0, device="x", shot_time=None)
    opts = TranscodeOptions()

    # _transcode_single이 실제로 실행되어야 FileStartEvent가 워커 내부에서 emit된다.
    with (
        patch("tubearchive.app.cli.pipeline.transcode.Transcoder") as mock_tc_cls,
        patch("tubearchive.app.cli.pipeline.transcode.detect_metadata"),
        patch(
            "tubearchive.app.cli.pipeline.transcode._collect_clip_info",
            return_value=fake_result_clip,
        ),
    ):
        mock_tc = MagicMock()
        mock_tc_cls.return_value.__enter__ = MagicMock(return_value=mock_tc)
        mock_tc_cls.return_value.__exit__ = MagicMock(return_value=False)
        mock_tc.transcode_video.return_value = (tmp_path / "out.mp4", 1, [])

        mock_tc.completed_job_id = 135
        results = _transcode_parallel([fake_video], tmp_path, 1, opts, context=ctx)
        assert [r.job_id for r in results] == [135]

    start_events = [e for e in events if isinstance(e, FileStartEvent)]
    done_events = [e for e in events if isinstance(e, FileDoneEvent)]
    assert len(start_events) == 1
    assert start_events[0].filename == "clip.mov"
    assert start_events[0].file_index == 0
    assert start_events[0].total_files == 1
    assert len(done_events) == 1
    assert done_events[0].file_index == 0
    assert done_events[0].success is True


def test_transcode_parallel_emits_done_for_all_files_on_partial_failure(
    tmp_path: Path,
) -> None:
    """파일 중 하나가 실패해도 나머지 FileDoneEvent가 모두 emit된 뒤 예외가 전파된다."""
    from tubearchive.app.cli.context import FileDoneEvent, PipelineContext
    from tubearchive.app.cli.pipeline import TranscodeOptions, _transcode_parallel
    from tubearchive.domain.models.clip import ClipInfo

    events: list[object] = []
    ctx = PipelineContext(on_progress=events.append)

    fake_video_a = MagicMock()
    fake_video_a.path = tmp_path / "a.mov"
    fake_video_b = MagicMock()
    fake_video_b.path = tmp_path / "b.mov"

    clip_a = ClipInfo(name="a", duration=5.0, device="x", shot_time=None)
    clip_b = ClipInfo(name="b", duration=5.0, device="x", shot_time=None)
    opts = TranscodeOptions()

    call_count = 0

    def fake_collect_clip_info(*args, **kwargs):
        nonlocal call_count
        call_count += 1
        return clip_a if call_count == 1 else clip_b

    with (
        patch("tubearchive.app.cli.pipeline.transcode.Transcoder") as mock_tc_cls,
        patch("tubearchive.app.cli.pipeline.transcode.detect_metadata"),
        patch(
            "tubearchive.app.cli.pipeline.transcode._collect_clip_info",
            side_effect=fake_collect_clip_info,
        ),
    ):
        mock_tc = MagicMock()
        mock_tc_cls.return_value.__enter__ = MagicMock(return_value=mock_tc)
        mock_tc_cls.return_value.__exit__ = MagicMock(return_value=False)

        # 두 번째 파일 트랜스코딩은 실패
        mock_tc.transcode_video.side_effect = [
            (tmp_path / "a_tc.mp4", 1, []),
            RuntimeError("transcode failed"),
        ]

        with pytest.raises(RuntimeError, match="transcode failed"):
            _transcode_parallel([fake_video_a, fake_video_b], tmp_path, 2, opts, context=ctx)

    done_events = [e for e in events if isinstance(e, FileDoneEvent)]
    # 두 파일 모두 FileDoneEvent가 emit되어야 한다
    assert len(done_events) == 2
    success_flags = {e.file_index: e.success for e in done_events}
    assert False in success_flags.values(), "실패한 파일의 FileDoneEvent.success가 False여야 함"


def test_transcode_result_preserves_public_constructor(tmp_path: Path) -> None:
    from tubearchive.app.cli.pipeline import TranscodeResult
    from tubearchive.domain.models.clip import ClipInfo

    clip = ClipInfo(name="clip", duration=5.0, device=None, shot_time=None)
    output = tmp_path / "out.mp4"
    by_position = TranscodeResult(output, 1, clip, [])
    assert by_position.clip_info == clip
    assert by_position.silence_segments == []
    by_name = TranscodeResult(output_path=output, video_id=1, clip_info=clip)
    assert by_position.job_id is by_name.job_id is None


@pytest.mark.parametrize("workers", [1, 2])
def test_probe_error_finishes_started_clip_and_propagates(tmp_path: Path, workers: int) -> None:
    from tubearchive.app.cli.context import FileDoneEvent, FileStartEvent
    from tubearchive.app.cli.pipeline import transcode
    from tubearchive.app.cli.pipeline.io_utils import _to_video_file

    path = tmp_path / "invalid.mov"
    path.touch()
    video = _to_video_file(path)
    events = []
    context = PipelineContext(on_progress=events.append)
    error = ValueError("invalid metadata")
    opts = transcode.TranscodeOptions()
    with (
        patch.object(transcode, "Transcoder"),
        patch.object(transcode, "detect_metadata", side_effect=error),
        pytest.raises(ValueError) as caught,
    ):
        if workers == 1:
            transcode._transcode_sequential([video], tmp_path, opts, context)
        else:
            transcode._transcode_parallel([video], tmp_path, workers, opts, context)

    assert caught.value is error
    assert events == [FileStartEvent(path.name, 0, 1), FileDoneEvent(path.name, 0, False)]


def test_parallel_results_keep_input_order_when_second_clip_finishes_first(tmp_path: Path) -> None:
    from threading import Event

    from tubearchive.app.cli.context import FileDoneEvent, FileProgressEvent, FileStartEvent
    from tubearchive.app.cli.pipeline import transcode
    from tubearchive.app.cli.pipeline.io_utils import _to_video_file
    from tubearchive.shared.progress import ProgressInfo

    videos = []
    for folder in ("a", "b"):
        path = tmp_path / folder / "clip.mov"
        path.parent.mkdir()
        path.touch()
        videos.append(_to_video_file(path))

    second_done = Event()
    events = []

    def record(event):
        events.append(event)
        if isinstance(event, FileDoneEvent) and event.file_index == 1:
            second_done.set()

    def encode(video, *, progress_info_callback, **kwargs):
        index = videos.index(video)
        if index == 0:
            assert second_done.wait(timeout=5)
        progress_info_callback(ProgressInfo(50, 2, 4, 24))
        return video.path.with_suffix(".mp4"), index + 1, None

    with (
        patch.object(transcode, "Transcoder") as factory,
        patch.object(transcode, "detect_metadata", return_value=MagicMock(duration_seconds=4)),
    ):
        factory.return_value.__enter__.return_value.transcode_video.side_effect = encode
        results = transcode._transcode_parallel(
            videos, tmp_path, 2, transcode.TranscodeOptions(), PipelineContext(on_progress=record)
        )

    assert [result.video_id for result in results] == [1, 2]
    assert [result.output_path for result in results] == [
        v.path.with_suffix(".mp4") for v in videos
    ]
    assert [e.file_index for e in events if isinstance(e, FileDoneEvent)] == [1, 0]
    for i in range(2):
        assert [e for e in events if e.file_index == i] == [
            FileStartEvent("clip.mov", i, 2),
            FileProgressEvent("clip.mov", i, ProgressInfo(50, 2, 4, 24)),
            FileDoneEvent("clip.mov", i, True),
        ]


def test_failed_scan_never_reports_completion(tmp_path: Path) -> None:
    events = []
    with pytest.raises(OSError):
        pipeline.run_pipeline(
            _pipeline_args(tmp_path / "not-found.mp4"), PipelineContext(on_progress=events.append)
        )
    assert [(e.stage, e.status) for e in events] == [("scan", "running"), ("scan", "failed")]


def test_cancellation_during_scan_stops_before_transcoding(tmp_path: Path) -> None:
    from threading import Event

    from tubearchive.app.cli.context import PipelineCancelledError

    cancel = Event()
    events = []
    source = tmp_path / "clip.mov"
    source.touch()

    def notify(event):
        events.append((event.stage, event.status))
        if event.stage == "scan" and event.status == "running":
            cancel.set()

    with (
        patch.object(pipeline, "_prepare_video_assembly") as assemble,
        pytest.raises(PipelineCancelledError),
    ):
        pipeline.run_pipeline(
            _pipeline_args(source), PipelineContext(on_progress=notify, cancel_event=cancel)
        )
    assemble.assert_not_called()
    assert events == [("scan", "running"), ("scan", "cancelled")]


def test_all_duplicates_is_skipped_not_failed(tmp_path: Path) -> None:
    from tubearchive.app.cli.duplicates import AllVideosSkippedError

    events = []
    with (
        patch.object(pipeline, "_scan_inputs", side_effect=AllVideosSkippedError),
        pytest.raises(AllVideosSkippedError),
    ):
        pipeline.run_pipeline(_pipeline_args(tmp_path), PipelineContext(on_progress=events.append))
    assert [(e.stage, e.status) for e in events] == [("scan", "running"), ("scan", "skipped")]


@pytest.mark.parametrize("workers", [1, 2])
def test_cancelled_before_start_does_not_report_a_failed_file(tmp_path: Path, workers: int) -> None:
    from threading import Event

    from tubearchive.app.cli.context import PipelineCancelledError
    from tubearchive.app.cli.pipeline import transcode
    from tubearchive.app.cli.pipeline.io_utils import _to_video_file

    source = tmp_path / "input.mov"
    source.touch()
    videos = [_to_video_file(source)]
    events = []
    cancel = Event()
    cancel.set()
    ctx = PipelineContext(on_progress=events.append, cancel_event=cancel)
    opts = transcode.TranscodeOptions()
    with patch.object(transcode, "Transcoder"), pytest.raises(PipelineCancelledError):
        if workers == 1:
            transcode._transcode_sequential(videos, tmp_path, opts, ctx)
        else:
            transcode._transcode_parallel(videos, tmp_path, workers, opts, ctx)
    assert events == []


@pytest.mark.parametrize("policy", ["move", "delete"])
def test_archive_cancellation_preserves_remaining_originals(tmp_path: Path, policy: str) -> None:
    from threading import Event

    from tubearchive.app.cli.context import PipelineCancelledError
    from tubearchive.domain.media.archiver import Archiver

    originals = [(i, tmp_path / f"clip-{i}.mov") for i in range(2)]
    cancel = Event()
    ctx = PipelineContext(cancel_event=cancel)
    args = _pipeline_args(tmp_path)
    args.archive_force = True
    operation = "_move_file" if policy == "move" else "_delete_file"

    def finish_first(path):
        cancel.set()
        return path

    with (
        patch("tubearchive.config.get_default_archive_policy", return_value=policy),
        patch("tubearchive.config.get_default_archive_destination", return_value=tmp_path),
        patch("tubearchive.app.cli.main.database_session"),
        patch.object(Archiver, operation, side_effect=finish_first) as perform,
        patch.object(Archiver, "_record_history") as history,
        pytest.raises(PipelineCancelledError),
    ):
        pipeline._archive_originals(originals, args, context=ctx)
    perform.assert_called_once_with(originals[0][1])
    history.assert_called_once()


@pytest.mark.parametrize("stage", ["transcode", "merge"])
def test_cancel_suppresses_stage_notification_and_postprocessing(
    tmp_path: Path, stage: str
) -> None:
    from threading import Event

    from tubearchive.app.cli.context import PipelineCancelledError
    from tubearchive.domain.models.clip import ClipInfo

    source = tmp_path / "clip.mov"
    source.touch()
    output = tmp_path / "out.mp4"
    result = pipeline.TranscodeResult(source, 1, ClipInfo(source.name, 2.0, None, None), job_id=7)
    cancel = Event()
    ctx = PipelineContext(notifier=MagicMock(), cancel_event=cancel)

    def transcode(*args):
        if stage == "transcode":
            cancel.set()
        return [result]

    def merge(*args, **kwargs):
        cancel.set()
        return output

    with (
        patch.object(pipeline, "get_temp_dir", return_value=tmp_path),
        patch.object(pipeline, "_run_transcoding", side_effect=transcode),
        patch.object(pipeline, "Merger") as merger,
        patch.object(pipeline, "run_hooks") as hooks,
        patch.object(pipeline, "_apply_post_merge_processing") as post,
        patch.object(pipeline, "save_merge_job_to_db", return_value=(None, None)),
        patch.object(pipeline, "_generate_additional_outputs", return_value=([], None)) as extras,
        patch.object(pipeline, "_record_merged_jobs"),
        patch.object(pipeline, "_cleanup_temp"),
        pytest.raises(PipelineCancelledError),
    ):
        merger.return_value.merge.side_effect = merge
        pipeline.run_pipeline(_pipeline_args(source, output), ctx)
    assert ctx.notifier.notify.call_count == hooks.call_count == (stage == "merge")
    post.assert_not_called()
    extras.assert_not_called()


def test_tui_order_and_delete_prompts_do_not_read_terminal(tmp_path: Path) -> None:
    prompt = MagicMock(side_effect=["2,1", "done", "n"])
    args = _pipeline_args(tmp_path)
    args.reorder = True
    args.sort_key = "name"
    for name in ("a.mov", "b.mov"):
        (tmp_path / name).touch()
    context = PipelineContext(prompt=prompt)
    with (
        patch("builtins.input", side_effect=AssertionError),
        patch("tubearchive.domain.media.ordering._default_input", side_effect=AssertionError),
        patch("tubearchive.config.get_default_archive_policy", return_value="delete"),
        patch("tubearchive.domain.media.archiver.Archiver") as archiver,
    ):
        videos, _ = pipeline._scan_inputs(args, context)
        assert [item.path.name for item in videos] == ["b.mov", "a.mov"]
        pipeline._archive_originals([(1, videos[0].path)], args, context=context)
    assert prompt.call_count == 3
    assert "1. a.mov" in prompt.call_args_list[0].args[0]
    assert "1. b.mov" in prompt.call_args_list[1].args[0]
    assert "삭제" in prompt.call_args.args[0]
    archiver.assert_not_called()


def test_failed_direct_upload_metadata_does_not_mark_scan_done(tmp_path: Path) -> None:
    source = tmp_path / "input.mov"
    source.touch()
    args = _pipeline_args(source)
    args.upload = True
    events = []
    with (
        patch.object(pipeline, "handle_single_file_upload", side_effect=ValueError("probe")),
        pytest.raises(ValueError, match="probe"),
    ):
        pipeline.run_pipeline(args, PipelineContext(on_progress=events.append))
    assert [(e.stage, e.status) for e in events] == [("scan", "running"), ("scan", "failed")]
