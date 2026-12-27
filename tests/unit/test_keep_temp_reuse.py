"""``--keep-temp``로 남긴 변환본을 성공한 뒤의 재실행에서 다시 쓰는 조건."""

from __future__ import annotations

import inspect
import os
import shutil
import sqlite3
import threading
from collections.abc import Callable, Iterator
from contextlib import closing
from datetime import datetime
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from tubearchive.app.cli import pipeline
from tubearchive.app.cli.validators import ValidatedArgs
from tubearchive.domain.media.audio_sync import AudioSyncDrift, AudioSyncError, AudioSyncOffset
from tubearchive.domain.media.transcoder import Transcoder
from tubearchive.domain.models.job import JobStatus
from tubearchive.domain.models.video import VideoFile, VideoMetadata
from tubearchive.infra.db.repository import TranscodingJobRepository, VideoRepository
from tubearchive.infra.db.resume import program_mark
from tubearchive.infra.db.schema import init_database
from tubearchive.infra.ffmpeg.executor import FFmpegError
from tubearchive.infra.ffmpeg.parsers import ClipTiming

METADATA = VideoMetadata(
    width=1080,
    height=1920,
    duration_seconds=5,
    fps=30,
    codec="hevc",
    pixel_format="yuv420p",
    is_portrait=True,
    is_vfr=False,
    device_model="TestCam",
    color_space=None,
    color_transfer=None,
    color_primaries=None,
)


class Shoot:
    """FFmpeg와 ffprobe만 대체하고 파이프라인을 실행마다 새 임시 폴더에서 반복한다."""

    def __init__(self, root: Path, executor: MagicMock, video_encoder: MagicMock) -> None:
        self.root = root
        self.clip = root / "in" / "a.mp4"
        self.clip.parent.mkdir()
        self.clip.write_bytes(b"original")
        self.merged_inputs: list[Path] = []
        self.executor = executor
        self.video_encoder = video_encoder
        self.runs = 0
        executor.run.side_effect = self.encode
        executor.run_analysis.return_value = ""
        executor.probe_clip_timing.return_value = ClipTiming(5.0, 5.0, 5)

    def encode(self, *_args: object, **_kwargs: object) -> None:
        output = self.executor.build_transcode_command.call_args.kwargs["output_path"]
        output.write_bytes(b"encoded %d" % self.executor.run.call_count)

    def new_temp_dir(self) -> Path:
        self.runs += 1
        folder = self.root / f"run{self.runs}"
        folder.mkdir()
        return folder

    def merge(self, inputs: list[Path], output: Path, **_kwargs: object) -> Path:
        self.merged_inputs = inputs
        output.write_bytes(b"merged")
        return output

    def run(self, *, keep_temp: bool = False, **options: Any) -> int:
        """한 번 실행하고 새로 변환한 횟수를 돌려준다."""
        before = self.executor.run.call_count
        args = ValidatedArgs(
            targets=[self.clip.parent],
            output=self.root / "out.mp4",
            output_dir=None,
            no_resume=options.pop("no_resume", False),
            keep_temp=keep_temp,
            dry_run=False,
            **options,
        )
        pipeline.run_pipeline(args)
        return self.executor.run.call_count - before


@pytest.fixture
def shoot(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Shoot]:
    monkeypatch.setenv("TUBEARCHIVE_DB_PATH", str(tmp_path / "jobs.db"))
    media = "tubearchive.domain.media.transcoder"
    with (
        patch(f"{media}.FFmpegExecutor") as executor,
        patch(f"{media}.probe_video_codec", return_value="hevc"),
        patch.object(pipeline.transcode, "detect_metadata", return_value=METADATA),
        patch.object(pipeline, "probe_video_encoder", return_value="same") as video_encoder,
        patch.object(pipeline, "check_source_speeds"),
        patch.object(pipeline, "Merger") as merger,
        patch.object(pipeline, "get_temp_dir") as temp_dir,
    ):
        state = Shoot(tmp_path, executor.return_value, video_encoder)
        merger.return_value.merge.side_effect = state.merge
        temp_dir.side_effect = state.new_temp_dir
        yield state


def _rows(shoot: Shoot) -> list[sqlite3.Row]:
    with closing(init_database(shoot.root / "jobs.db")) as conn:
        return conn.execute("SELECT * FROM transcoding_jobs ORDER BY id").fetchall()


def test_kept_result_is_reused_after_a_successful_run(shoot: Shoot) -> None:
    assert shoot.run(keep_temp=True) == 1
    kept = list(shoot.merged_inputs)
    assert shoot.run(keep_temp=True) == 0
    assert shoot.merged_inputs == kept
    # 재사용은 변환이 아니므로 작업 기록을 늘리지 않는다.
    assert [row["status"] for row in _rows(shoot)] == ["merged"]
    # 새 임시 폴더에 같은 변환본을 다시 쌓지 않는다.
    assert list((shoot.root / "run2").iterdir()) == []


def test_run_without_the_option_neither_deletes_nor_forgets_kept_files(shoot: Shoot) -> None:
    shoot.run(keep_temp=True)
    [kept] = shoot.merged_inputs
    content = kept.read_bytes()
    assert shoot.run() == 0
    assert kept.read_bytes() == content
    assert not (shoot.root / "run2").exists()
    assert shoot.run() == 0


def test_only_the_changed_clip_is_encoded_again(shoot: Shoot) -> None:
    second = shoot.clip.with_name("b.mp4")
    second.write_bytes(b"second")
    assert shoot.run(keep_temp=True, fade_duration=0.0) == 2
    first_result = shoot.merged_inputs[0]
    second.write_bytes(b"edited")
    assert shoot.run(keep_temp=True, fade_duration=0.0) == 1
    assert shoot.merged_inputs[0] == first_result


def test_encoders_of_kept_results_are_read_at_the_same_time(shoot: Shoot) -> None:
    shoot.clip.with_name("b.mp4").write_bytes(b"second")
    shoot.run(keep_temp=True)
    both_started = threading.Barrier(2, timeout=5)

    def read(_path: Path) -> str:
        both_started.wait()
        return "same"

    shoot.video_encoder.side_effect = read
    assert shoot.run(keep_temp=True) == 0


def test_leftover_of_a_run_without_the_option_is_not_reused(shoot: Shoot) -> None:
    """옵션 없이 실행한 결과는 다른 이유로 파일이 남아 있어도 지금처럼 다시 변환한다."""
    with patch.object(pipeline, "_cleanup_temp"):
        shoot.run()
    [leftover] = shoot.merged_inputs
    assert leftover.exists()
    assert shoot.run() == 1


def test_no_resume_and_reset_build_encode_again(shoot: Shoot) -> None:
    from tubearchive.app.cli.status import cmd_reset_build

    shoot.run(keep_temp=True)
    assert shoot.run(keep_temp=True, no_resume=True) == 1
    assert shoot.run(keep_temp=True) == 0
    cmd_reset_build(str(shoot.root / "out.mp4"))
    assert shoot.run(keep_temp=True) == 1


def _rewrite(path: Path, content: bytes) -> None:
    """크기와 수정 시각을 그대로 두고 내용만 바꾼다."""
    info = path.stat()
    assert len(content) == info.st_size
    path.write_bytes(content)
    os.utime(path, ns=(info.st_atime_ns, info.st_mtime_ns))


def _replace(path: Path, content: bytes) -> None:
    other = path.with_name("other.tmp")
    other.write_bytes(content)
    shutil.copystat(path, other)
    other.replace(path)


def _link(path: Path) -> None:
    target = path.with_name("moved.bin")
    path.rename(target)
    path.symlink_to(target)


CHANGES: dict[str, Callable[[Path], object]] = {
    "rewritten": lambda path: _rewrite(path, path.read_bytes()[::-1]),
    "replaced": lambda path: _replace(path, path.read_bytes()[::-1]),
    "truncated": lambda path: path.write_bytes(path.read_bytes()[:3]),
}


@pytest.mark.parametrize("change", CHANGES)
def test_changed_source_is_encoded_again(shoot: Shoot, change: str) -> None:
    shoot.run(keep_temp=True)
    CHANGES[change](shoot.clip)
    assert shoot.run(keep_temp=True) == 1


@pytest.mark.parametrize("change", [*CHANGES, "deleted", "emptied", "linked", "folder"])
def test_changed_result_is_encoded_again(shoot: Shoot, change: str) -> None:
    shoot.run(keep_temp=True)
    [kept] = shoot.merged_inputs
    if change in CHANGES:
        CHANGES[change](kept)
    elif change == "emptied":
        kept.write_bytes(b"")
    elif change == "linked":
        _link(kept)
    else:
        kept.unlink()
        if change == "folder":
            kept.mkdir()
    assert shoot.run(keep_temp=True) == 1
    assert shoot.merged_inputs[0].parent == shoot.root / "run2"


def test_result_of_another_version_is_encoded_again(
    shoot: Shoot, monkeypatch: pytest.MonkeyPatch
) -> None:
    """설정이 같아도 버전에 따라 필터가 달라질 수 있다."""
    shoot.run(keep_temp=True)
    monkeypatch.setattr("tubearchive.infra.db.resume.FINISHED_RESULT_MARK", " v99.0.0")
    assert shoot.run(keep_temp=True) == 1


def test_updated_program_is_distinguished_without_a_version_change(tmp_path: Path) -> None:
    """버전은 릴리스할 때만 올라, 그 사이에 필터를 고친 프로그램은 버전이 같다."""
    filters = tmp_path / "infra" / "effects.py"
    filters.parent.mkdir()
    filters.write_text("PORTRAIT_BLUR_RADIUS = 20")
    before = program_mark(tmp_path)
    assert program_mark(tmp_path) == before
    filters.write_text("PORTRAIT_BLUR_RADIUS = 10")
    assert program_mark(tmp_path) != before


@pytest.mark.parametrize("recorded", ["state", "none"])
def test_merged_row_of_an_older_release_is_encoded_again(shoot: Shoot, recorded: str) -> None:
    """이전 버전은 --keep-temp 없이 병합한 행에도 파일 상태만 적거나 아예 비워 두었다."""
    from tubearchive.infra.db.resume import completed_file_state

    shoot.run(keep_temp=True)
    state = completed_file_state(shoot.merged_inputs[0]) if recorded == "state" else None
    with closing(init_database(shoot.root / "jobs.db")) as conn, conn:
        conn.execute("UPDATE transcoding_jobs SET temp_file_state = ?", (state,))
    assert shoot.run(keep_temp=True) == 1


@pytest.mark.parametrize("effect", ["watermark", "stabilize", "trim_silence"])
def test_result_missing_a_requested_effect_is_only_reused_for_retry(
    shoot: Shoot, effect: str
) -> None:
    """효과를 적용할 수 있게 된 뒤에도 효과가 빠진 결과를 다시 쓰지 않는다."""

    def fail_drawtext(*args: object, **kwargs: object) -> None:
        if shoot.executor.run.call_count == 1:
            raise FFmpegError("No such filter: drawtext")
        shoot.encode(*args, **kwargs)

    if effect == "watermark":
        shoot.executor.run.side_effect = fail_drawtext
    else:
        shoot.executor.run_analysis.side_effect = FFmpegError("analysis failed")
    # 병합하지 못한 뒤의 재시도에서는 지금처럼 변환본을 다시 쓴다.
    with (
        patch.object(pipeline, "_merge_videos", side_effect=RuntimeError("disk full")),
        pytest.raises(RuntimeError, match="disk full"),
    ):
        shoot.run(keep_temp=True, **{effect: True})
    assert shoot.run(keep_temp=True, **{effect: True}) == 0

    shoot.executor.run.side_effect = shoot.encode
    shoot.executor.run_analysis.side_effect = None
    assert shoot.run(keep_temp=True, **{effect: True}) == 1
    assert shoot.run(keep_temp=True, **{effect: True}) == 0


def test_result_without_requested_drift_correction_is_encoded_again(shoot: Shoot) -> None:
    recording = shoot.root / "mic.wav"
    recording.write_bytes(b"recording")
    options = {
        "external_audio_path": recording,
        "sync_audio_clap": True,
        "external_audio_drift_correction": True,
    }
    media = "tubearchive.domain.media.transcoder"
    drift = AudioSyncDrift(0.3, 1.01, 0.9, 0.5, 0.202, 1.5, 1.212)
    with (
        patch(f"{media}.calculate_clap_sync_drift", side_effect=AudioSyncError("one clap")) as sync,
        patch(
            f"{media}.calculate_clap_sync_offset", return_value=AudioSyncOffset(0.3, 0.9, 0.5, 0.2)
        ),
    ):
        assert shoot.run(keep_temp=True, **options) == 1
        sync.side_effect = None
        sync.return_value = drift
        assert shoot.run(keep_temp=True, **options) == 1
        assert shoot.run(keep_temp=True, **options) == 0


def test_changed_source_during_duplicate_scan_leaves_no_reusable_result(shoot: Shoot) -> None:
    from tubearchive.app.cli.duplicates import DuplicateScan

    with patch.object(pipeline, "_scan_for_deduplication") as scan:
        scan.side_effect = lambda videos, _args: DuplicateScan(
            retained=videos,
            fingerprints={shoot.clip: "previous"},
            stamps={shoot.clip: (0, 0, 0, 0)},
        )
        with pytest.raises(ValueError, match="원본이 변경"):
            shoot.run(keep_temp=True, skip_duplicates=True, no_resume=True)
    assert shoot.run(keep_temp=True) == 1


def test_reuse_clears_the_fingerprint_like_a_new_encode(shoot: Shoot) -> None:
    """지문 없이 다시 병합하면 이전 지문을 지우던 동작을 재사용할 때도 지킨다."""
    shoot.run(keep_temp=True)
    with closing(init_database(shoot.root / "jobs.db")) as conn, conn:
        conn.execute("UPDATE videos SET phash = 'sample'")
        assert VideoRepository(conn).processed_fingerprints()
    assert shoot.run(keep_temp=True) == 0
    with closing(init_database(shoot.root / "jobs.db")) as conn:
        assert VideoRepository(conn).processed_fingerprints() == []


def test_results_of_different_encoders_are_not_mixed(
    shoot: Shoot, monkeypatch: pytest.MonkeyPatch
) -> None:
    """복사 병합은 첫 클립의 디코딩 설정만 남기므로 섞이면 뒤쪽 화면이 깨진다."""
    # 생성 시각이 없는 환경에서는 고친 클립이 맨 뒤로 가므로 촬영 순서를 이름순으로 고정한다.
    monkeypatch.setattr(
        "tubearchive.domain.media.scanner._get_creation_time",
        lambda path: datetime(2026, 1, 1 + "abc".index(path.stem)),
    )
    second = shoot.clip.with_name("b.mp4")
    second.write_bytes(b"second")
    shoot.clip.with_name("c.mp4").write_bytes(b"third")
    assert shoot.run(keep_temp=True, fade_duration=0.0) == 3
    second.write_bytes(b"edited")
    shoot.video_encoder.side_effect = lambda path: path.parent.name
    # 이번에 변환한 b는 그대로 두고, 이전 실행에서 가져온 a와 c만 다시 변환한다.
    assert shoot.run(keep_temp=True, fade_duration=0.0) == 3
    assert [path.read_bytes() for path in shoot.merged_inputs] == [
        b"encoded 5",
        b"encoded 4",
        b"encoded 6",
    ]


def test_mixed_results_of_one_run_are_not_reused(shoot: Shoot) -> None:
    """한 클립만 소프트웨어 인코더로 바뀐 실행을 다시 하면 지금처럼 모두 다시 변환한다."""
    second = shoot.clip.with_name("b.mp4")
    second.write_bytes(b"second")
    assert shoot.run(keep_temp=True) == 2
    # 새로 변환한 결과끼리는 비교하지 않아 첫 실행에 드는 시간은 그대로이다.
    shoot.video_encoder.assert_not_called()
    broken = shoot.merged_inputs[1]
    shoot.video_encoder.side_effect = lambda path: "software" if path == broken else "hardware"
    assert shoot.run(keep_temp=True) == 2
    assert shoot.run(keep_temp=True) == 0


def test_status_changes_only_for_the_job_that_was_merged(tmp_path: Path) -> None:
    """보존 표시는 이번에 병합 완료로 바뀐 작업에만 붙이고 두 번 붙이지 않는다."""
    with closing(init_database(tmp_path / "jobs.db")) as conn:
        with conn:
            conn.execute(
                "INSERT INTO videos (original_path, creation_time) VALUES ('a.mp4', '2026-01-01')"
            )
        jobs = TranscodingJobRepository(conn)
        output = tmp_path / "part.mp4"
        kept, copied, processing = [jobs.create(1) for _ in range(3)]
        jobs.mark_completed(kept, output, temp_file_state="state")
        jobs.mark_completed(copied, output)
        results = [(kept, output), (copied, output), (processing, output)]
        jobs.mark_merged_results(results, kept=True)
        jobs.mark_merged_results(results, kept=True)
        states = {job: jobs.get_by_id(job) for job in (kept, copied, processing)}
        assert states[kept].temp_file_state == "state kept"
        assert states[copied].temp_file_state is None
        assert states[processing].status == JobStatus.PENDING


# 결과에 영향을 주는 인자와 기본 실행에서 달라지는 값. 녹음 관련 값은 녹음이 있을 때 비교한다.
SETTINGS: dict[str, object] = {
    "target_width": 2160,
    "target_height": 3840,
    "fade_duration": 0.3,
    "fade_in_duration": 0.1,
    "fade_out_duration": 0.1,
    "denoise": True,
    "denoise_level": "heavy",
    "trim_silence": True,
    "silence_threshold": "-50dB",
    "silence_min_duration": 1.0,
    "stabilize": True,
    "stabilize_strength": "heavy",
    "stabilize_crop": "expand",
    "lut_path": "a.cube",
    "auto_lut": True,
    "lut_before_hdr": True,
    "device_luts": {"testcam": "b.cube"},
    "video_denoise": True,
    "video_denoise_strength": "heavy",
    "wb_kelvin": 3200,
    "auto_white_balance": True,
    "device_wb": {"testcam": "tungsten"},
    "external_audio_path": "other.wav",
    "external_audio_dir": "recordings",
    "sync_audio_clap": True,
    "external_audio_drift_correction": True,
    "external_audio_offset": 0.5,
    "external_audio_mode": "mix",
    "camera_audio_volume": 0.5,
    "external_audio_min_confidence": 0.9,
    "external_audio_start": 3.0,
    "external_audio_duration": 4.0,
    "watermark_text": "concert",
    "watermark_position": "top-left",
    "watermark_size": 20,
    "watermark_color": "red",
    "watermark_alpha": 0.3,
    "codec": "h264",
    "portrait_background": "black",
}
# 결과가 아니라 실행 방식만 바꾸거나, 위 값으로 정해져 따로 비교할 필요가 없는 인자.
NOT_SETTINGS = {
    "video_file",
    "metadata",
    "progress_info_callback",
    "require_edits",
    "software_only",
    "keep_software_result",
    "external_audio_match_window",
    "external_audio_method",
}


def test_every_transcode_setting_is_compared() -> None:
    """변환 인자를 추가하면 재사용 판단에 넣을지 정하도록 한다."""
    parameters = set(inspect.signature(Transcoder.transcode_video).parameters) - {"self"}
    assert parameters == SETTINGS.keys() | NOT_SETTINGS


@pytest.mark.parametrize("name", SETTINGS)
def test_changed_setting_gives_another_result_name(tmp_path: Path, name: str) -> None:
    """남은 변환본은 파일 이름이 같을 때만 다시 쓴다."""
    media = "tubearchive.domain.media.transcoder"
    recordings = tmp_path / "recordings"
    recordings.mkdir()
    for file in ("mic.wav", "other.wav", "recordings/dir.wav", "a.cube", "b.cube", "clip.mp4"):
        (tmp_path / file).write_bytes(file.encode())
    source = tmp_path / "clip.mp4"
    video = VideoFile(source, datetime(2026, 1, 1), source.stat().st_size)
    base: dict[str, Any] = {"external_audio_path": tmp_path / "mic.wav"}
    # 이 값들은 짝이 되는 옵션을 켜야 의미가 있다.
    if name == "device_luts":
        base |= {"auto_lut": True, "device_luts": {"testcam": str(tmp_path / "a.cube")}}
    elif name == "auto_lut":
        base["device_luts"] = {"testcam": str(tmp_path / "a.cube")}
    elif name == "device_wb":
        base |= {"auto_white_balance": True, "device_wb": {"testcam": "daylight"}}
    elif name == "auto_white_balance":
        base["device_wb"] = {"testcam": "tungsten"}
    elif name == "external_audio_dir":
        base = {}
    value = SETTINGS[name]
    if name in {"lut_path", "external_audio_path", "external_audio_dir"}:
        value = tmp_path / str(value)
    elif name == "device_luts":
        value = {"testcam": str(tmp_path / "b.cube")}
    changed = base | {name: str(value) if name == "lut_path" else value}

    with (
        patch(f"{media}.FFmpegExecutor") as executor,
        patch(f"{media}.get_profiles"),
        patch(f"{media}.calculate_clap_sync_offset", return_value=AudioSyncOffset(0.1, 1, 0, 0)),
        patch(f"{media}.select_external_audio_candidate") as candidate,
        Transcoder(tmp_path / "jobs.db", tmp_path / "work", no_resume=True) as worker,
    ):
        candidate.return_value.path = recordings / "dir.wav"
        candidate.return_value.score = candidate.return_value.duration_delta_seconds = 0.0
        candidate.return_value.mtime_delta_seconds = 0.0
        command = executor.return_value.build_transcode_command
        executor.return_value.run_analysis.return_value = ""
        executor.return_value.run.side_effect = lambda *_args, **_kwargs: command.call_args.kwargs[
            "output_path"
        ].write_bytes(b"result")
        names = [
            worker.transcode_video(video, metadata=METADATA, **options)[0].name
            for options in (base, base, changed)
        ]
    assert names[0] == names[1] != names[2]
