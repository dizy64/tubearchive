"""합성 영상과 격리한 SQLite에서 중복 조회와 실제 제외 범위를 검증한다."""

import os
import shutil
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest

from .conftest import create_test_video, get_video_duration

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

    def invoke(*args: str) -> str:
        result = subprocess.run(
            [sys.executable, "-m", "tubearchive", *args, "--sort", "name", str(e2e_video_dir)],
            env=env,
            capture_output=True,
            text=True,
            timeout=180,
        )
        assert result.returncode == 0, result.stderr[-1000:]
        return result.stdout

    report = invoke("--check-duplicates")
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
