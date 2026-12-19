"""지문 이력 조회와 기존 SQLite DB 호환성."""

import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from tubearchive.infra.db.repository import TranscodingJobRepository, VideoRepository
from tubearchive.infra.db.schema import init_database


def test_legacy_database_migrates_only_on_write_session(tmp_path: Path) -> None:
    path = tmp_path / "legacy.db"
    with closing(sqlite3.connect(path)) as db:
        db.row_factory = sqlite3.Row
        db.executescript("""
            CREATE TABLE videos (
                id INTEGER PRIMARY KEY AUTOINCREMENT, original_path TEXT NOT NULL UNIQUE,
                creation_time TEXT NOT NULL, duration_seconds REAL, device_model TEXT,
                is_portrait INTEGER DEFAULT 0, metadata_json TEXT, created_at TEXT
            );
            INSERT INTO videos (original_path, creation_time) VALUES ('old.mp4', '2026-01-01');
        """)
        assert VideoRepository(db).processed_fingerprints() == []
        assert "phash" not in {r[1] for r in db.execute("PRAGMA table_info(videos)")}
    for _ in range(2):
        with closing(init_database(path)) as db:
            assert tuple(db.execute("SELECT original_path, phash FROM videos").fetchone()) == (
                "old.mp4",
                None,
            )
            row = db.execute("SELECT * FROM videos").fetchone()
            assert row.keys()[-2:] == ["created_at", "phash"]
            assert tuple(VideoRepository(db).get_by_id(1)) == tuple(row)
            assert "idx_videos_phash" in {r[1] for r in db.execute("PRAGMA index_list(videos)")}
            assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
            assert db.execute("PRAGMA foreign_key_check").fetchall() == []


def test_only_this_job_and_path_can_publish_a_fingerprint(tmp_path: Path) -> None:
    with closing(init_database(tmp_path / "sample.db")) as db:
        videos = VideoRepository(db)
        jobs = TranscodingJobRepository(db)
        with db:
            db.execute(
                "INSERT INTO videos (original_path, creation_time) "
                "VALUES ('clip.mp4', '2026-01-01')"
            )
        job_id = jobs.create(1)
        out = tmp_path / "part.mp4"
        jobs.mark_completed(job_id, out)
        assert videos.processed_fingerprints() == []
        assert (
            jobs.mark_merged_results(
                [(job_id, tmp_path / "other.mp4")], fingerprints={job_id: "ignored"}
            )
            == 0
        )
        assert videos.get_by_id(1).phash is None
        assert jobs.mark_merged_results([(job_id, out)], fingerprints={job_id: "sample"}) == 1
        [saved] = videos.processed_fingerprints()
        assert saved.original_path == Path("clip.mp4")
        assert saved.phash == "sample"
        assert saved.processed_at == jobs.get_by_id(job_id).completed_at.isoformat()
        assert videos.get_by_id(1).phash == "sample"
        # 같은 경로가 이후 다른 내용으로 다시 처리됐다면 과거 지문을 재사용하지 않는다.
        changed = jobs.create(1)
        jobs.mark_completed(changed, out)
        assert jobs.mark_merged_results([(changed, out)]) == 1
        assert videos.processed_fingerprints() == []


def test_failed_fingerprint_save_rolls_back_job_transition(tmp_path: Path) -> None:
    with closing(init_database(tmp_path / "sample.db")) as db:
        db.executescript("""
            INSERT INTO videos (original_path, creation_time) VALUES ('clip.mp4', '2026-01-01');
            CREATE TRIGGER rejected BEFORE UPDATE OF phash ON videos
            BEGIN SELECT RAISE(ABORT,'rejected'); END;
        """)
        jobs = TranscodingJobRepository(db)
        job_id = jobs.create(1)
        out = tmp_path / "part.mp4"
        jobs.mark_completed(job_id, out)
        with pytest.raises(sqlite3.IntegrityError, match="rejected"):
            jobs.mark_merged_results([(job_id, out)], fingerprints={job_id: "sample"})
        assert jobs.get_by_id(job_id).status.value == "completed"
        assert VideoRepository(db).processed_fingerprints() == []
