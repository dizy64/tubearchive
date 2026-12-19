"""DB 인프라 공용 엔트리포인트."""

import sqlite3
from collections.abc import Callable, Generator
from contextlib import contextmanager

from tubearchive.infra.db.schema import init_database


@contextmanager
def database_session(
    *,
    connect: Callable[[], sqlite3.Connection] | None = None,
) -> Generator[sqlite3.Connection]:
    """DB 연결을 자동으로 닫아주는 context manager."""
    conn = init_database() if connect is None else connect()
    try:
        yield conn
    finally:
        conn.close()


__all__ = ["database_session"]
