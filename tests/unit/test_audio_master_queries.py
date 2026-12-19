"""Master 모드의 메타데이터 조회는 DB를 생성하거나 갱신하지 않는다."""

from __future__ import annotations

import argparse
import hashlib
import os
import sqlite3
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from tubearchive.app.cli.audio_master_queries import run_audio_master_query
from tubearchive.app.cli.status import cmd_status, cmd_status_detail
from tubearchive.app.queries.catalog import CATALOG_STATUS_SENTINEL, cmd_catalog
from tubearchive.app.queries.project import cmd_project_detail, cmd_project_list
from tubearchive.infra.db.read_only import read_only_database_session
from tubearchive.infra.db.schema import get_default_db_path, init_database


def query_args(**changes: object) -> argparse.Namespace:
    values: dict[str, object] = {
        "project_list": False,
        "project_detail": None,
        "status_detail": None,
        "status": None,
        "stats": False,
        "period": None,
        "catalog": False,
        "search": None,
        "device": None,
        "json": False,
        "csv": False,
    }
    values.update(changes)
    return argparse.Namespace(**values)


def file_digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_path_lookup_does_not_create_directories(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """경로 조회는 디렉터리를 생성하지 않는다."""
    target = tmp_path / "missing" / "database"
    monkeypatch.setenv("TUBEARCHIVE_DB_PATH", str(target))

    assert get_default_db_path(create_directory=False) == target / "tubearchive.db"
    assert not target.parent.exists()


def test_cli_import_does_not_create_database_directory(tmp_path: Path) -> None:
    """CLI import는 DB 디렉터리를 생성하지 않는다."""
    target = tmp_path / "missing" / "database"
    environment = dict(os.environ, TUBEARCHIVE_DB_PATH=str(target))

    result = subprocess.run(
        [sys.executable, "-c", "import tubearchive.app.cli.main"],
        env=environment,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert not target.parent.exists()


def test_missing_database_fails_without_creation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """없는 DB는 생성하지 않고 실패한다."""
    target = tmp_path / "missing" / "database"
    monkeypatch.setenv("TUBEARCHIVE_DB_PATH", str(target))

    with (
        pytest.raises(sqlite3.OperationalError, match="unable to open database file"),
        read_only_database_session(),
    ):
        pytest.fail("없는 데이터베이스를 열면 안 된다")

    assert not target.parent.exists()


def test_unicode_uri_reads_database_and_rejects_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """유니코드 URI DB를 읽고 쓰기와 스키마 변경을 거부한다."""
    path = tmp_path / "한글 ?# DB.sqlite"
    with sqlite3.connect(path) as initial:
        initial.execute("CREATE TABLE sample (value TEXT)")
        initial.execute("INSERT INTO sample VALUES ('원본')")
    initial.close()
    before = file_digest(path)
    monkeypatch.setenv("TUBEARCHIVE_DB_PATH", str(path))

    with read_only_database_session() as conn:
        assert conn.row_factory is sqlite3.Row
        assert conn.execute("PRAGMA query_only").fetchone()[0] == 1
        assert conn.execute("SELECT value FROM sample").fetchone()["value"] == "원본"
        for sql in ("INSERT INTO sample VALUES ('변경')", "CREATE TABLE forbidden (id INT)"):
            with pytest.raises(sqlite3.OperationalError, match="readonly database"):
                conn.execute(sql)
        conn.execute("PRAGMA query_only=OFF")
        with pytest.raises(sqlite3.OperationalError, match="readonly database"):
            conn.execute("DELETE FROM sample")

    assert file_digest(path) == before
    with pytest.raises(sqlite3.ProgrammingError, match="closed database"):
        conn.execute("SELECT 1")


def test_query_failure_closes_connection(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """조회 예외에도 연결을 닫는다."""
    path = tmp_path / "database.sqlite"
    sqlite3.connect(path).close()
    monkeypatch.setenv("TUBEARCHIVE_DB_PATH", str(path))

    with pytest.raises(ValueError, match="조회 실패"), read_only_database_session() as conn:
        raise ValueError("조회 실패")

    with pytest.raises(sqlite3.ProgrammingError, match="closed database"):
        conn.execute("SELECT 1")


@pytest.mark.parametrize(
    "options",
    [
        {"project_list": True},
        {"project_detail": 123},
        {"status_detail": 123},
        {"status": CATALOG_STATUS_SENTINEL},
        {"stats": True},
        {"catalog": True, "json": True},
        {"search": "영상", "csv": True},
        {"device": "camera"},
        {"status": "completed"},
    ],
)
def test_all_metadata_commands_only_read_existing_database(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, options: dict[str, object]
) -> None:
    """모든 메타데이터 조회가 기존 DB만 읽는다."""
    path = tmp_path / "database.sqlite"
    conn = init_database(path)
    conn.close()
    before = file_digest(path)
    monkeypatch.setenv("TUBEARCHIVE_DB_PATH", str(path))

    with (
        patch("tubearchive.infra.db.schema.init_database", side_effect=AssertionError("쓰기")),
        patch("tubearchive.app.cli.main.init_database", side_effect=AssertionError("쓰기")),
        patch("tubearchive.app.queries.catalog.init_database", side_effect=AssertionError("쓰기")),
        patch(
            "tubearchive.app.queries.project.database_session", side_effect=AssertionError("쓰기")
        ),
    ):
        assert run_audio_master_query(query_args(**options)) is True

    assert file_digest(path) == before


def test_no_query_does_not_open_database() -> None:
    """조회 옵션이 없으면 DB를 열지 않는다."""
    with patch(
        "tubearchive.app.cli.audio_master_queries.read_only_database_session",
        side_effect=AssertionError("불필요한 DB 접근"),
    ):
        assert run_audio_master_query(query_args()) is False


def test_old_schema_fails_without_migration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """오래된 DB는 자동 마이그레이션 없이 명시적으로 실패한다."""
    path = tmp_path / "old.sqlite"
    with sqlite3.connect(path) as initial:
        initial.execute("CREATE TABLE legacy_only (id INT)")
    initial.close()
    before = file_digest(path)
    monkeypatch.setenv("TUBEARCHIVE_DB_PATH", str(path))

    with pytest.raises(sqlite3.OperationalError, match="no such table: projects"):
        run_audio_master_query(query_args(project_list=True))

    assert file_digest(path) == before


@pytest.mark.parametrize(
    "command", ["catalog", "project_list", "project_detail", "status", "status_detail"]
)
def test_query_preserves_injected_connection_ownership(tmp_path: Path, command: str) -> None:
    """주입된 조회 연결의 소유권을 유지한다."""
    conn = init_database(tmp_path / "database.sqlite")
    try:
        if command == "catalog":
            cmd_catalog(query_args(catalog=True), connection=conn)
        elif command == "project_list":
            cmd_project_list(connection=conn)
        elif command == "project_detail":
            cmd_project_detail(123, connection=conn)
        elif command == "status":
            cmd_status(connection=conn)
        else:
            cmd_status_detail(123, connection=conn)

        assert conn.execute("SELECT 1").fetchone()[0] == 1
    finally:
        conn.close()


def test_multiple_query_options_keep_legacy_precedence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """중복 조회 옵션의 기존 우선순위를 유지한다."""
    path = tmp_path / "database.sqlite"
    init_database(path).close()
    monkeypatch.setenv("TUBEARCHIVE_DB_PATH", str(path))
    with (
        patch("tubearchive.app.cli.audio_master_queries.cmd_project_list") as project,
        patch("tubearchive.app.cli.audio_master_queries.cmd_catalog") as catalog,
    ):
        assert run_audio_master_query(query_args(project_list=True, catalog=True))

    project.assert_called_once()
    catalog.assert_not_called()
