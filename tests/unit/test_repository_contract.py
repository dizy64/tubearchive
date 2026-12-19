"""일곱 저장소에서 동일하게 보장할 CRUD 및 이전 호출 계약."""

import sqlite3
from collections.abc import Iterator
from contextlib import closing
from datetime import datetime
from pathlib import Path

import pytest

from tubearchive.domain.models.job import (
    BackupHistory,
    JobStatus,
    MergeJob,
    Project,
    SplitJob,
    TranscodingJob,
)
from tubearchive.domain.models.records import ArchiveHistory, VideoRecord
from tubearchive.domain.models.video import VideoFile, VideoMetadata
from tubearchive.infra.db.repository import (
    ArchiveHistoryRepository,
    BackupHistoryRepository,
    MergeJobRepository,
    ProjectRepository,
    SplitJobRepository,
    TranscodingJobRepository,
    VideoRepository,
)
from tubearchive.infra.db.schema import get_connection, init_database


@pytest.fixture
def db(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    with closing(init_database(tmp_path / "catalog.db")) as conn:
        yield conn


@pytest.fixture
def video(tmp_path: Path) -> tuple[VideoFile, VideoMetadata]:
    path = tmp_path / "clip.mp4"
    path.touch()
    return VideoFile(path, datetime(2026, 1, 1), 0), VideoMetadata(
        width=1280,
        height=720,
        duration_seconds=10,
        fps=30,
        codec="hevc",
        pixel_format="yuv420p",
        is_portrait=False,
        is_vfr=False,
        device_model=None,
        color_space=None,
        color_transfer=None,
        color_primaries=None,
    )


@pytest.mark.parametrize(
    ("repo_type", "entity_type"),
    [
        (VideoRepository, VideoRecord),
        (TranscodingJobRepository, TranscodingJob),
        (MergeJobRepository, MergeJob),
        (SplitJobRepository, SplitJob),
        (ArchiveHistoryRepository, ArchiveHistory),
        (BackupHistoryRepository, BackupHistory),
        (ProjectRepository, Project),
    ],
)
def test_common_crud_is_visible_from_another_connection(
    db: sqlite3.Connection,
    video: tuple[VideoFile, VideoMetadata],
    tmp_path: Path,
    repo_type: type,
    entity_type: type,
) -> None:
    repo = repo_type(db)
    assert repo.count() == 0
    assert repo.get_by_id(1) is None
    assert repo.get_all() == []
    if repo_type is VideoRepository:
        key = repo.create(*video)
    elif repo_type is ProjectRepository:
        key = repo.create("concert")
    elif repo_type is MergeJobRepository:
        key = repo.create(Path("output.mp4"), [])
    elif repo_type in (TranscodingJobRepository, ArchiveHistoryRepository):
        video_id = VideoRepository(db).create(*video)
        if repo_type is TranscodingJobRepository:
            key = repo.create(video_id)
        else:
            key = repo.create(video_id, "delete", video[0].path)
    else:
        merge_id = MergeJobRepository(db).create(Path("output.mp4"), [])
        if repo_type is SplitJobRepository:
            key = repo.create(merge_id, "size", "1GB", [Path("part.mp4")])
        else:
            key = repo.create(merge_id, Path("out.mp4"), "test", "output", True)

    with closing(get_connection(tmp_path / "catalog.db")) as reader:
        saved = repo_type(reader)
        assert saved.count() == 1
        item = saved.get_by_id(key)
        assert isinstance(item, entity_type)
        assert item.id == key
        assert saved.get_all() == [item]
        assert repo.delete(key) == 1
        assert saved.get_by_id(key) is None
        assert saved.count() == 0
        assert repo.delete(key) == 0


def test_video_queries_keep_missing_original_and_column_access(
    db: sqlite3.Connection,
    video: tuple[VideoFile, VideoMetadata],
) -> None:
    repo = VideoRepository(db)
    key = repo.insert(*video)
    original = video[0].path
    original.unlink()
    item = repo.get_by_id(video_id=key)
    assert item == repo.get_by_path(original)
    assert item.original_path == original
    assert item["original_path"] == str(original)
    assert item["ID"] == key and item["Original_Path"] == str(original)
    assert item["id"] == item.id == key
    assert repo.get_missing_device_model()[0].original_path == original
    assert repo.count_all() == repo.count() == 1


def test_video_record_conversion_keeps_column_values(
    db: sqlite3.Connection,
    video: tuple[VideoFile, VideoMetadata],
) -> None:
    repo = VideoRepository(db)
    key = repo.create(*video)
    record = repo.get_by_id(key)
    row = db.execute("SELECT * FROM videos WHERE id = ?", (key,)).fetchone()
    assert dict(record) == dict(row)
    assert tuple(record) == tuple(row)
    assert record[-1] == row[-1]
    assert record[1:3] == row[1:3]


def test_archive_queries_keep_join_and_limit(
    db: sqlite3.Connection,
    video: tuple[VideoFile, VideoMetadata],
) -> None:
    video_id = VideoRepository(db).insert(*video)
    repo = ArchiveHistoryRepository(db)
    moved = repo.insert_history(video_id, "move", Path("source.mp4"), Path("archive.mp4"))
    record = repo.get_by_id(moved)
    assert record.destination_path == Path("archive.mp4")
    assert repo.get_by_video_id(video_id) == repo.get_history_by_video(video_id) == [record]
    repo.create(video_id, "delete", Path("archive.mp4"))
    history = repo.get_all_history(limit=1)
    assert len(history) == 1
    assert history[0].video_original_path == video[0].path
    assert history[0]["video_original_path"] == str(video[0].path)
    assert len(repo.get_all()) == 2


@pytest.mark.parametrize("joined", [False, True])
def test_archive_column_access_matches_selected_columns(
    db: sqlite3.Connection,
    video: tuple[VideoFile, VideoMetadata],
    joined: bool,
) -> None:
    video_id = VideoRepository(db).create(*video)
    repo = ArchiveHistoryRepository(db)
    repo.create(video_id, "delete", video[0].path)
    if joined:
        (record,) = repo.get_all_history()
        row = db.execute(
            "SELECT a.*, v.original_path AS video_original_path FROM archive_history a "
            "LEFT JOIN videos v ON v.id = a.video_id"
        ).fetchone()
    else:
        (record,) = repo.get_history_by_video(video_id)
        row = db.execute("SELECT * FROM archive_history").fetchone()
    assert record.keys() == row.keys()
    assert len(record) == len(row)
    assert tuple(record) == tuple(row)
    assert dict(record) == dict(row)
    assert record[-1] == row[-1]


def test_active_job_has_typed_status_and_path(
    db: sqlite3.Connection,
    video: tuple[VideoFile, VideoMetadata],
) -> None:
    video_id = VideoRepository(db).insert(*video)
    jobs = TranscodingJobRepository(db)
    key = jobs.create(video_id)
    assert jobs.get_by_id(job_id=key).id == key
    (active,) = jobs.get_active_with_paths()
    assert active.status is JobStatus.PENDING
    assert active.original_path == video[0].path
    assert active["status"] == "pending"


def test_original_keyword_arguments_and_backup_aliases(db: sqlite3.Connection) -> None:
    merges = MergeJobRepository(db)
    projects = ProjectRepository(db)
    backups = BackupHistoryRepository(db)
    splits = SplitJobRepository(db)
    merge_id = merges.create(Path("output.mp4"), [])
    split_id = splits.create(merge_id, "duration", "10", [])
    project_id = projects.create("concert")
    backup_id = backups.insert_history(merge_id, Path("output.mp4"), "test", "output", False)
    assert backups.get_by_merge_job(merge_id) == backups.get_by_merge_job_id(merge_id)
    assert backups.get_by_merge_job_id(merge_id)[0].id == backup_id
    assert merges.get_by_id(job_id=merge_id).id == merge_id
    assert splits.get_by_id(job_id=split_id).id == split_id
    assert projects.get_by_id(project_id=project_id).id == project_id
    assert splits.delete(job_id=split_id) == 1
    assert merges.delete(job_id=merge_id) == 1
    assert projects.delete(project_id=project_id) == 1
    assert backups.count() == 0


def test_first_registration_reuses_a_concurrent_insert(
    db: sqlite3.Connection,
    video: tuple[VideoFile, VideoMetadata],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tubearchive.domain.media.transcoder import Transcoder

    with Transcoder(db_path=tmp_path / "catalog.db", temp_dir=tmp_path) as transcoder:
        original = transcoder.video_repo.get_by_path
        other = VideoRepository(db)
        inserted = []

        def get_then_insert(path: Path) -> VideoRecord | None:
            found = original(path)
            if not inserted:
                inserted.append(other.create(*video))
            return found

        monkeypatch.setattr(transcoder.video_repo, "get_by_path", get_then_insert)
        key = transcoder.register_video(*video)
        assert [key] == inserted
        assert other.count() == 1
