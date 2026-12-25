"""중단된 변환을 새 실행 디렉터리에서 재시작해도 영상 앞부분이 유지된다."""

import shutil
import subprocess
from datetime import datetime
from pathlib import Path

import pytest

from tubearchive.domain.media.detector import detect_metadata
from tubearchive.domain.media.transcoder import Transcoder
from tubearchive.domain.models.job import JobStatus
from tubearchive.domain.models.video import VideoFile

from .conftest import create_test_video, probe_video

pytestmark = [
    pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg not installed"),
    pytest.mark.e2e_shard1,
]


@pytest.mark.parametrize("percent", [50, 100])
def test_interrupted_clip_rebuilds_entire_output(tmp_path: Path, percent: int) -> None:
    source = create_test_video(tmp_path / "input.mp4", duration=4, width=320, height=180)
    original = source.read_bytes()
    video = VideoFile(source, datetime(2026, 1, 2), source.stat().st_size)
    metadata = detect_metadata(source)
    db = tmp_path / "jobs.db"
    first = tmp_path / "first"
    previous = first / "partial.mp4"
    with Transcoder(db, first) as initial:
        video_id = initial.register_video(video, metadata)
        old_file = first / "old.mp4"
        old_file.write_bytes(b"older completed output")
        old_id = initial.job_repo.create(video_id)
        initial.job_repo.mark_completed(old_id, old_file)
    with Transcoder(db, first, no_resume=True) as fresh:
        job_id = fresh.resume_mgr.prepare_transcode(video_id, previous)
        assert job_id != old_id
        previous.write_bytes(b"unfinished")
        fresh.resume_mgr.save_progress(job_id, percent)

    with Transcoder(db, tmp_path / "next") as resumed:
        output, _, _ = resumed.transcode_video(
            video, metadata=metadata, target_width=320, target_height=180, fade_duration=0
        )
        assert resumed.completed_job_id == job_id
        job = resumed.job_repo.get_by_id(job_id)
        assert job is not None and job.status == JobStatus.COMPLETED
        assert job.temp_file_path == output
    streams = {s["codec_type"]: s for s in probe_video(output)["streams"]}
    assert int(streams["video"]["nb_frames"]) == 120
    assert float(streams["video"]["duration"]) == pytest.approx(4.0, abs=0.05)
    assert float(streams["audio"]["duration"]) == pytest.approx(4.0, abs=0.08)
    assert old_file.read_bytes() == b"older completed output"
    assert previous.read_bytes() == b"unfinished"
    assert source.read_bytes() == original


@pytest.mark.full_resolution
def test_resize_after_interrupted_merge(tmp_path: Path) -> None:
    """병합 전 중단 후 출력 해상도를 바꾸면 새 설정으로 변환한다."""
    source = create_test_video(tmp_path / "clip.mp4", width=320, height=180, duration=0.5)
    video = VideoFile(source, datetime(2026, 1, 2), source.stat().st_size)
    for width, height in [(320, 180), (640, 360)]:
        with Transcoder(tmp_path / "jobs.db", tmp_path / str(width)) as worker:
            output, _, _ = worker.transcode_video(
                video, target_width=width, target_height=height, fade_duration=0
            )
        stream = probe_video(output)["streams"][0]
        assert (stream["width"], stream["height"]) == (width, height)


@pytest.mark.parametrize("same_size", [False, True])
def test_resume_rebuilds_shortened_completed_clip(tmp_path: Path, same_size: bool) -> None:
    """완료본을 같은 코덱의 짧은 파일로 바꿔도 원본 프레임을 모두 복원한다."""
    source = create_test_video(tmp_path / "input.mp4", duration=3, width=320, height=180)
    video = VideoFile(source, datetime(2026, 1, 2), source.stat().st_size)

    def transcode(directory: str) -> Path:
        with Transcoder(tmp_path / "jobs.db", tmp_path / directory) as worker:
            output, _, _ = worker.transcode_video(
                video, target_width=320, target_height=180, fade_duration=0
            )
            return output

    previous = transcode("first")
    assert transcode("unchanged") == previous
    short = tmp_path / "short.mp4"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-i", str(previous), "-t", "0.5", "-c", "copy", str(short)],
        check=True,
        timeout=30,
    )
    if same_size:
        # 남은 공간을 MP4 free 박스로 채우면 재생 길이만 다른 같은 크기의 파일이 된다.
        padding = previous.stat().st_size - short.stat().st_size
        assert padding >= 8
        with short.open("ab") as stream:
            stream.write(padding.to_bytes(4, "big") + b"free" + bytes(padding - 8))
        assert short.stat().st_size == previous.stat().st_size
    short.replace(previous)
    assert int(probe_video(previous)["streams"][0]["nb_frames"]) < 30

    rebuilt = transcode("resumed")
    assert int(probe_video(rebuilt)["streams"][0]["nb_frames"]) == 90
    assert rebuilt != previous
