"""합성 영상과 격리한 SQLite에서 중복 조회와 실제 제외 범위를 검증한다."""

import os
import shutil
import sqlite3
import subprocess
import sys
from collections.abc import Sequence
from contextlib import closing
from pathlib import Path

import pytest

from .conftest import FAST_CLI, create_test_video, get_video_duration

pytestmark = [
    pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg not installed"),
    pytest.mark.e2e_shard2,
]


def test_cli_skips_tagged_copy_but_keeps_other_audio(
    tmp_path: Path, e2e_video_dir: Path, e2e_output_dir: Path
) -> None:
    source = create_test_video(e2e_video_dir / "a.mp4", duration=2, width=320, height=180)
    tagged = e2e_video_dir / "b.mp4"
    dubbed = e2e_video_dir / "c.mp4"
    cmd = ["ffmpeg", "-nostdin", "-v", "error", "-i", str(source)]
    subprocess.run(
        [*cmd, "-map", "0", "-c", "copy", "-metadata", "title=copy", tagged],
        check=True,
        timeout=30,
    )
    subprocess.run(
        [
            *cmd,
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=880:duration=2",
            "-map",
            "0:v:0",
            "-map",
            "1:a:0",
            "-c:v",
            "copy",
            "-c:a",
            "aac",
            dubbed,
        ],
        check=True,
        timeout=30,
    )
    originals = {p: p.read_bytes() for p in (source, tagged, dubbed)}
    assert originals[tagged] != originals[source]
    db = tmp_path / "state.db"
    env = {key: value for key, value in os.environ.items() if not key.startswith("TUBEARCHIVE_")}
    env.update(HOME=str(tmp_path), TUBEARCHIVE_DB_PATH=str(db))

    def invoke(*args: str, cli: Sequence[str] = FAST_CLI) -> str:
        result = subprocess.run(
            [*cli, *args, "--sort", "name", str(e2e_video_dir)],
            env=env,
            capture_output=True,
            text=True,
            timeout=180,
        )
        assert result.returncode == 0, result.stderr[-1000:]
        return result.stdout

    report = invoke("--check-duplicates", cli=[sys.executable, "-m", "tubearchive"])
    assert "100.0% · 중복 ·" in report and "b.mp4" in report
    assert "자동 제외 안 함" in report and "c.mp4" in report
    assert not db.exists()
    output = e2e_output_dir / "kept.mp4"
    invoke("--skip-duplicates", "-o", str(output))
    assert abs(get_video_duration(output) - 4) < 0.5
    with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as conn:
        rows = conn.execute(
            "SELECT v.original_path FROM videos v JOIN transcoding_jobs t ON v.id = t.video_id "
            "WHERE t.status = 'merged' AND v.phash IS NOT NULL"
        ).fetchall()
    assert [Path(row[0]) for row in sorted(rows)] == [source.resolve(), dubbed.resolve()]

    before = db.read_bytes()
    again = e2e_output_dir / "again.mp4"
    repeat = invoke("--skip-duplicates", "-o", str(again))
    assert "이전 처리" in repeat and "모두 중복" in repeat
    assert not again.exists() and db.read_bytes() == before
    assert all(p.read_bytes() == data for p, data in originals.items())


def test_same_audio_at_different_offsets_is_not_excluded(e2e_video_dir: Path) -> None:
    """음성 패킷이 같아도 영상에 대한 재생 시점이 다르면 동기화가 다른 두 영상이다."""
    from tubearchive.domain.media.scanner import scan_fingerprint

    video = create_test_video(
        e2e_video_dir / "video.mp4", duration=3, width=320, height=180, audio=False
    )
    audio = e2e_video_dir / "sound.m4a"
    subprocess.run(
        [
            "ffmpeg",
            "-nostdin",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "sine=duration=1",
            "-c:a",
            "aac",
            audio,
        ],
        check=True,
        timeout=30,
    )
    clips = []
    for delay in ("0.2", "1.2"):
        output = e2e_video_dir / f"delay-{delay}.mp4"
        subprocess.run(
            [
                "ffmpeg",
                "-nostdin",
                "-v",
                "error",
                "-i",
                video,
                "-itsoffset",
                delay,
                "-i",
                audio,
                "-c",
                "copy",
                output,
            ],
            check=True,
            timeout=30,
        )
        clips.append(scan_fingerprint(output))
    a, b = clips
    assert a.similarity(b) == 1
    assert not a.can_skip(b)


@pytest.mark.parametrize("fps, duration", [(24, 3), (1, 5)])
def test_sample_time_stays_inside_video(e2e_video_dir: Path, fps: int, duration: int) -> None:
    from tubearchive.domain.media.scanner import scan_fingerprint

    video = create_test_video(
        e2e_video_dir / "video.mp4", duration=duration, fps=fps, width=320, height=180, audio=False
    )
    output = e2e_video_dir / "with-audio.mp4"
    subprocess.run(
        [
            "ffmpeg",
            "-nostdin",
            "-v",
            "error",
            "-i",
            video,
            "-f",
            "lavfi",
            "-i",
            "sine=duration=4",
            "-c:v",
            "copy",
            "-c:a",
            "aac",
            output,
        ],
        check=True,
        timeout=30,
    )
    fp = scan_fingerprint(output)
    assert fp.duration_ms == 1000 * duration
    assert len(fp.hashes) == 5


def test_replaced_source_does_not_reuse_old_transcode(
    e2e_video_dir: Path, e2e_output_dir: Path, e2e_db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tubearchive.app.cli import pipeline
    from tubearchive.infra.db.repository import VideoRepository
    from tubearchive.infra.db.resume import ResumeManager

    from .conftest import make_pipeline_args

    source = create_test_video(e2e_video_dir / "a.mp4", duration=2, width=320, height=180)
    args = make_pipeline_args(
        [source],
        e2e_output_dir / "merged.mp4",
        db_path=e2e_db,
        monkeypatch=monkeypatch,
        skip_duplicates=True,
        no_resume=True,
        keep_temp=True,
    )
    work = e2e_output_dir / "temp"
    work.mkdir()
    monkeypatch.setattr(pipeline, "get_temp_dir", lambda: work)

    def replace_after_merge(_hooks: object, event: str, **_kwargs: object) -> None:
        if event == "on_merge":
            source.write_bytes(b"new file at the same path")

    monkeypatch.setattr(pipeline, "run_hooks", replace_after_merge)
    with pytest.raises(ValueError, match="원본이 변경"):
        pipeline.run_pipeline(args)
    assert source.read_bytes() == b"new file at the same path"
    with closing(sqlite3.connect(e2e_db.as_uri() + "?mode=ro", uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        videos = VideoRepository(conn)
        record = videos.get_by_path(source.resolve())
        assert record and record.phash is None
        assert ResumeManager(conn).find_existing_result(record.id, source.resolve()) is None


def test_fragmented_mp4_without_frame_count(e2e_video_dir: Path) -> None:
    from tubearchive.domain.media.scanner import scan_fingerprint

    path = e2e_video_dir / "slow.mp4"
    subprocess.run(
        [
            "ffmpeg",
            "-nostdin",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "testsrc=duration=5:size=320x180:rate=1",
            "-pix_fmt",
            "yuv420p",
            "-c:v",
            "libx264",
            "-bf",
            "0",
            "-movflags",
            "+frag_keyframe+empty_moov",
            path,
        ],
        check=True,
        timeout=30,
    )
    assert len(scan_fingerprint(path).hashes) == 5
