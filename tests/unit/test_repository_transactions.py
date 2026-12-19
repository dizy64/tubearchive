"""실제 SQLite에서 저장 경계와 복합 작업의 실패 복구를 확인한다."""

import json
import sqlite3
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import pytest

from tubearchive.app.cli.status import cmd_reset_build
from tubearchive.infra.db.repository import (
    MergeJobRepository,
    ProjectRepository,
    TranscodingJobRepository,
    VideoRepository,
)
from tubearchive.infra.db.resume import ResumeManager
from tubearchive.infra.db.schema import get_connection, init_database


@pytest.fixture
def db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[sqlite3.Connection]:
    path = tmp_path / "test.db"
    monkeypatch.setenv("TUBEARCHIVE_DB_PATH", str(path))
    with closing(init_database(path)) as conn:
        yield conn


@pytest.fixture
def video_id(db: sqlite3.Connection) -> int:
    with db:
        cursor = db.execute(
            "INSERT INTO videos (original_path, creation_time) VALUES (?, ?)",
            ("clip.mp4", "2026-01-01T00:00:00"),
        )
    assert cursor.lastrowid is not None
    return cursor.lastrowid


def test_repository_respects_explicit_begin(db: sqlite3.Connection) -> None:
    projects = ProjectRepository(db)
    db.execute("BEGIN")
    projects.create("uncommitted")
    db.rollback()
    assert projects.get_by_name("uncommitted") is None


def test_failed_project_refresh_does_not_leak_into_next_write(db: sqlite3.Connection) -> None:
    projects = ProjectRepository(db)
    project_id = projects.create("concert")
    merge_id = MergeJobRepository(db).create(Path("concert.mp4"), [], date="2026-01-01")
    db.execute("""
        CREATE TRIGGER fail_refresh BEFORE UPDATE ON projects BEGIN
            SELECT RAISE(ABORT, 'refresh failed');
        END
    """)
    with pytest.raises(sqlite3.IntegrityError, match="refresh failed"):
        projects.add_merge_job(project_id, merge_id)
    projects.create("later")
    with closing(get_connection()) as reader:
        assert ProjectRepository(reader).get_merge_job_ids(project_id) == []
        assert ProjectRepository(reader).get_by_name("later") is not None


@pytest.mark.parametrize("interactive", [False, True])
@pytest.mark.parametrize(
    ("action", "exception", "message"),
    [
        ("RAISE(ABORT, 'reset failed')", sqlite3.IntegrityError, "reset failed"),
        ("RAISE(IGNORE)", RuntimeError, "삭제하지 못했습니다"),
    ],
)
def test_build_reset_rolls_back_all_records_on_error(
    db: sqlite3.Connection,
    video_id: int,
    tmp_path: Path,
    interactive: bool,
    action: str,
    exception: type[Exception],
    message: str,
) -> None:
    job_id = TranscodingJobRepository(db).create(video_id)
    output = (tmp_path / "output.mp4").resolve()
    merge_id = MergeJobRepository(db).create(output, [video_id])
    db.execute(f"""
        CREATE TRIGGER fail_reset BEFORE DELETE ON merge_jobs BEGIN
            SELECT {action};
        END
    """)
    with (
        patch("tubearchive.app.cli.main._interactive_select", return_value=0),
        pytest.raises(exception, match=message),
    ):
        cmd_reset_build("" if interactive else str(output))
    assert MergeJobRepository(db).get_by_id(merge_id) is not None
    assert VideoRepository(db).get_by_id(video_id) is not None
    assert TranscodingJobRepository(db).get_by_id(job_id) is not None


def test_resume_methods_preserve_callers_transaction(db: sqlite3.Connection, video_id: int) -> None:
    jobs = TranscodingJobRepository(db)
    job_id = jobs.create(video_id)
    jobs.update_progress(job_id, 50)
    manager = ResumeManager(db)
    db.execute("BEGIN")
    manager.set_temp_file(job_id, Path("temp.mp4"))
    manager.reset_job_for_retry(job_id)
    db.rollback()
    job = jobs.get_by_id(job_id)
    assert job is not None
    assert job.temp_file_path is None
    assert job.progress_percent == 50


def test_commit_failure_releases_transaction(db: sqlite3.Connection) -> None:
    jobs = TranscodingJobRepository(db)
    with pytest.raises(sqlite3.IntegrityError), jobs.transaction():
        db.execute("PRAGMA defer_foreign_keys = ON")
        jobs.create(999)
    assert not db.in_transaction
    assert not jobs.get_by_video_id(999)


def test_nested_failure_preserves_previous_and_later_writes(db: sqlite3.Connection) -> None:
    projects = ProjectRepository(db)
    merges = MergeJobRepository(db)
    with closing(get_connection()) as reader:
        with projects.transaction():
            first = projects.create("first")
            with pytest.raises(sqlite3.IntegrityError), merges.transaction():
                merges.create(Path("discarded.mp4"), [])
                projects.create("first")
            last = projects.create("last")
            assert ProjectRepository(reader).get_all() == []
        saved = ProjectRepository(reader)
        assert saved.get_by_id(first) is not None
        assert saved.get_by_id(last) is not None
        assert MergeJobRepository(reader).get_all() == []


def test_interrupt_rolls_back_group(db: sqlite3.Connection) -> None:
    projects = ProjectRepository(db)
    with pytest.raises(KeyboardInterrupt), projects.transaction():
        projects.create("interrupted")
        raise KeyboardInterrupt
    assert not db.in_transaction
    assert projects.get_all() == []


def test_failure_starting_transcode_rolls_back_new_job(
    db: sqlite3.Connection, video_id: int
) -> None:
    db.execute("""
        CREATE TRIGGER fail_start BEFORE UPDATE ON transcoding_jobs BEGIN
            SELECT RAISE(ABORT, 'start failed');
        END
    """)
    with pytest.raises(sqlite3.IntegrityError, match="start failed"):
        ResumeManager(db).prepare_transcode(video_id, Path("clip.mp4"))
    assert TranscodingJobRepository(db).get_by_video_id(video_id) == []


def test_failed_link_does_not_leave_empty_project(db: sqlite3.Connection) -> None:
    from tubearchive.app.cli.pipeline.persistence import _link_merge_job_to_project

    _link_merge_job_to_project("missing merge", 999)
    assert ProjectRepository(db).get_by_name("missing merge") is None


@pytest.mark.parametrize("change", ["delete", "upload"])
def test_interactive_reset_keeps_video_when_selection_changed(
    db: sqlite3.Connection,
    video_id: int,
    change: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """선택을 기다리다 다른 연결에서 변경된 기록으로 영상 이력을 삭제하지 않는다."""
    job_id = TranscodingJobRepository(db).create(video_id)
    merges = MergeJobRepository(db)
    merge_id = merges.create(Path("concert.mp4"), [video_id])

    def select(*args: object) -> int:
        if change == "delete":
            merges.delete(merge_id)
        else:
            merges.update_youtube_id(merge_id, "uploaded")
        return 0

    with patch("tubearchive.app.cli.main._interactive_select", select):
        cmd_reset_build("")
    assert VideoRepository(db).get_by_id(video_id) is not None
    assert TranscodingJobRepository(db).get_by_id(job_id) is not None
    assert "빌드 기록 삭제됨" not in capsys.readouterr().out
    if change == "upload":
        assert merges.get_by_id(merge_id).youtube_id == "uploaded"


def test_read_only_session_can_query_but_cannot_change_records(db: sqlite3.Connection) -> None:
    from tubearchive.infra.db.read_only import read_only_database_session

    projects = ProjectRepository(db)
    key = projects.create("read only")
    with read_only_database_session() as conn:
        reader = ProjectRepository(conn)
        assert reader.count() == 1
        assert reader.get_all() == [projects.get_by_id(key)]
        with pytest.raises(sqlite3.OperationalError):
            reader.delete(key)
        assert not conn.in_transaction
    assert projects.get_by_id(key) is not None


def test_whole_transaction_rollback_rejects_subsequent_writes(db: sqlite3.Connection) -> None:
    projects = ProjectRepository(db)
    merges = MergeJobRepository(db)
    db.execute("""
        CREATE TRIGGER cancel_all BEFORE INSERT ON projects WHEN NEW.name = 'bad' BEGIN
            SELECT RAISE(ROLLBACK, 'aborted');
        END
    """)
    with pytest.raises(sqlite3.OperationalError), projects.transaction():
        projects.create("first")
        with pytest.raises(sqlite3.IntegrityError, match="aborted"):
            projects.create("bad")
        merges.create(Path("must-not-commit.mp4"), [])
    with closing(get_connection()) as reader:
        assert ProjectRepository(reader).count() == 0
        assert MergeJobRepository(reader).count() == 0
    projects.create("fresh")
    assert projects.count() == 1


@pytest.mark.parametrize("target", ["videos", "transcoding_jobs", "merge_jobs"])
def test_partial_reset_rolls_back_even_when_another_merge_was_deleted(
    db: sqlite3.Connection,
    video_id: int,
    tmp_path: Path,
    target: str,
) -> None:
    output = (tmp_path / "duplicate.mp4").resolve()
    merges = MergeJobRepository(db)
    jobs = TranscodingJobRepository(db)
    old = merges.create(output, [])
    current = merges.create(output, [video_id])
    job_id = jobs.create(video_id)
    keep = {"videos": video_id, "transcoding_jobs": job_id, "merge_jobs": current}[target]
    db.execute(f"""
        CREATE TRIGGER keep_one BEFORE DELETE ON {target} WHEN OLD.id = {keep} BEGIN
            SELECT RAISE(IGNORE);
        END
    """)
    with pytest.raises(RuntimeError, match="삭제하지 못했습니다"):
        cmd_reset_build(str(output))
    assert merges.get_by_id(old) is not None
    assert merges.get_by_id(current) is not None
    assert jobs.get_by_id(job_id) is not None
    assert VideoRepository(db).get_by_id(video_id) is not None


def test_empty_batches_do_not_need_a_write_lock(db: sqlite3.Connection) -> None:
    with ProjectRepository(db).transaction(), closing(get_connection()) as other:
        other.execute("PRAGMA busy_timeout=0")
        jobs = TranscodingJobRepository(other)
        assert jobs.mark_merged_results([]) == 0
        assert jobs.mark_merged_by_video_ids([]) == 0
        assert jobs.delete_by_video_ids([]) == 0
        assert VideoRepository(other).delete_by_ids([]) == 0


def test_batch_delete_tolerates_missing_and_duplicate_ids(
    db: sqlite3.Connection,
    video_id: int,
) -> None:
    ids = [video_id, video_id, video_id + 10]
    jobs = TranscodingJobRepository(db)
    jobs.create(video_id)
    assert jobs.delete_by_video_ids(ids) == 1
    assert VideoRepository(db).delete_by_ids(ids) == 1


@pytest.mark.parametrize("by_path", [False, True])
def test_merge_delete_refreshes_only_linked_project_dates(
    db: sqlite3.Connection,
    by_path: bool,
) -> None:
    projects = ProjectRepository(db)
    merges = MergeJobRepository(db)
    p1, p2, other = [projects.create(name) for name in ("pair", "single", "untouched")]
    path = Path("clip.mp4")
    key = merges.create(path, [], date="2026-01-01")
    later = merges.create(Path("later.mp4"), [], date="2026-01-08")
    for project_id in (p1, p2):
        projects.add_merge_job(project_id, key)
    projects.add_merge_job(p1, later)
    unchanged = projects.get_by_id(other)
    if by_path:
        assert merges.delete_by_output_path(path) == 1
    else:
        assert merges.delete(key) == 1
    first = projects.get_by_id(p1)
    second = projects.get_by_id(p2)
    assert first.date_range_start == first.date_range_end == "2026-01-08"
    assert second.date_range_start is None and second.date_range_end is None
    assert projects.get_by_id(other) == unchanged


@pytest.mark.parametrize("unlink_only", [False, True])
def test_delete_with_an_imported_orphan_link(
    db: sqlite3.Connection, tmp_path: Path, unlink_only: bool
) -> None:
    """같은 이름의 프로젝트를 가져오며 남은 연결이 정상 프로젝트의 날짜 갱신을 막지 않는다."""
    from tubearchive.app.queries.migrate import cmd_import_db

    projects = ProjectRepository(db)
    merges = MergeJobRepository(db)
    pid = projects.create("concert")
    early = merges.create(Path("early.mp4"), [], date="2026-01-01")
    late = merges.create(Path("late.mp4"), [], date="2026-01-08")
    projects.add_merge_job(pid, early)
    projects.add_merge_job(pid, late)

    data = tmp_path / "import.json"
    tables = {
        "projects": [{"id": pid + 1, "name": "concert"}],
        "project_merge_jobs": [{"project_id": pid + 1, "merge_job_id": early}],
    }
    data.write_text(json.dumps({"format_version": 1, "tables": tables}))
    cmd_import_db(data)
    assert projects.get_by_id(pid + 1) is None
    assert projects.get_merge_job_ids(pid + 1) == [early]

    if unlink_only:
        projects.remove_merge_job(pid + 1, early)
        assert merges.get_by_id(early) is not None
        assert projects.get_merge_job_ids(pid) == [early, late]
        assert projects.get_by_id(pid).date_range_start == "2026-01-01"
    else:
        assert merges.delete_by_output_path(Path("early.mp4")) == 1
        assert projects.get_merge_job_ids(pid) == [late]
        assert projects.get_by_id(pid).date_range_start == "2026-01-08"
    assert projects.get_merge_job_ids(pid + 1) == []
    assert db.execute("PRAGMA foreign_key_check").fetchall() == []


def test_merge_delete_rolls_back_if_project_refresh_fails(db: sqlite3.Connection) -> None:
    projects = ProjectRepository(db)
    merges = MergeJobRepository(db)
    pid = projects.create("concert")
    key = merges.create(Path("output.mp4"), [], date="2026-01-01")
    projects.add_merge_job(pid, key)
    db.execute("""
        CREATE TRIGGER fail_on_change BEFORE UPDATE ON projects BEGIN
            SELECT RAISE(ABORT, 'refresh failed');
        END
    """)
    with pytest.raises(sqlite3.IntegrityError, match="refresh failed"):
        merges.delete(key)
    assert merges.get_by_id(key) is not None
    assert projects.get_merge_job_ids(pid) == [key]


def test_removing_a_link_after_project_deletion_is_a_noop(db: sqlite3.Connection) -> None:
    projects = ProjectRepository(db)
    pid = projects.create("concert")
    key = MergeJobRepository(db).create(Path("output.mp4"), [])
    projects.add_merge_job(pid, key)
    projects.delete(pid)
    projects.remove_merge_job(pid, key)
    assert projects.get_merge_job_ids(pid) == []


def test_new_transcode_during_selection_is_not_deleted(
    db: sqlite3.Connection,
    video_id: int,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    merges = MergeJobRepository(db)
    jobs = TranscodingJobRepository(db)
    key = merges.create(tmp_path / "existing.mp4", [video_id])

    def start_new_job(*args: object) -> int:
        job_id = jobs.create(video_id)
        jobs.mark_processing(job_id, tmp_path / "new.mp4")
        return 0

    with patch("tubearchive.app.cli.main._interactive_select", start_new_job):
        cmd_reset_build("")
    assert merges.get_by_id(key) is not None
    assert jobs.get_latest_by_video_id(video_id).temp_file_path == tmp_path / "new.mp4"
    assert "빌드 기록 삭제됨" not in capsys.readouterr().out


def test_ignored_link_does_not_commit_empty_project(db: sqlite3.Connection) -> None:
    from tubearchive.app.cli.pipeline.persistence import _link_merge_job_to_project

    merge_id = MergeJobRepository(db).create(Path("clip.mp4"), [])
    db.execute("""
        CREATE TRIGGER refuse_link BEFORE INSERT ON project_merge_jobs BEGIN
            SELECT RAISE(IGNORE);
        END
    """)
    _link_merge_job_to_project("blocked", merge_id)
    assert ProjectRepository(db).get_by_name("blocked") is None


def test_ignored_unlink_preserves_existing_project(db: sqlite3.Connection) -> None:
    projects = ProjectRepository(db)
    pid = projects.create("linked")
    key = MergeJobRepository(db).create(Path("output.mp4"), [])
    projects.add_merge_job(pid, key)
    db.execute("""
        CREATE TRIGGER refuse_unlink BEFORE DELETE ON project_merge_jobs BEGIN
            SELECT RAISE(IGNORE);
        END
    """)
    with pytest.raises(RuntimeError, match="연결"):
        projects.remove_merge_job(pid, key)
    assert projects.get_merge_job_ids(pid) == [key]


def test_ignored_insert_never_returns_another_project(db: sqlite3.Connection) -> None:
    projects = ProjectRepository(db)
    previous = projects.create("first")
    db.execute("""
        CREATE TRIGGER refuse_project BEFORE INSERT ON projects BEGIN
            SELECT RAISE(IGNORE);
        END
    """)
    with pytest.raises(RuntimeError, match="projects"):
        projects.get_or_create("second")
    assert projects.get_by_name("second") is None
    assert projects.get_by_name("first").id == previous


def test_unlink_rolls_back_if_existing_project_cannot_be_updated(db: sqlite3.Connection) -> None:
    projects = ProjectRepository(db)
    pid = projects.create("concert")
    key = MergeJobRepository(db).create(Path("clip.mp4"), [], date="2026-01-01")
    projects.add_merge_job(pid, key)
    db.execute("""
        CREATE TRIGGER refuse_refresh BEFORE UPDATE ON projects BEGIN
            SELECT RAISE(IGNORE);
        END
    """)
    with pytest.raises(RuntimeError, match="날짜"):
        projects.remove_merge_job(pid, key)
    assert projects.get_merge_job_ids(pid) == [key]
    assert projects.get_by_id(pid).date_range_start == "2026-01-01"


@pytest.mark.parametrize("module", ["tubearchive.app.cli.main", "tubearchive.infra.db"])
def test_database_session_closes_connection_on_error(module: str) -> None:
    from importlib import import_module

    entry = import_module(module)
    with patch.object(entry, "init_database", side_effect=AssertionError("early factory")) as early:
        session = entry.database_session()
        early.assert_not_called()

    # 컨텍스트에 진입하기 전에 초기화 함수를 바꿔도 새 연결 설정을 사용해야 한다.
    with patch.object(
        entry, "init_database", side_effect=lambda: sqlite3.connect(":memory:")
    ) as init:
        with pytest.raises(RuntimeError, match="interrupted"), session as conn:
            conn.execute("SELECT 1")
            raise RuntimeError("interrupted")
        init.assert_called_once_with()
    with pytest.raises(sqlite3.ProgrammingError, match="closed"):
        conn.execute("SELECT 1")
