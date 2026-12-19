"""Master 모드의 조회는 기존 DB만 열고 초기화·마이그레이션하지 않는다."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager

from tubearchive.infra.db.schema import get_default_db_path


@contextmanager
def read_only_database_session() -> Iterator[sqlite3.Connection]:
    """기존 DB의 읽기 연결을 소유하며 예외 발생 시에도 닫는다."""
    path = get_default_db_path(create_directory=False).resolve()
    conn = sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True, timeout=5)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only=ON")
        yield conn
    finally:
        conn.close()
