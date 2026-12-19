"""SQLite 저장소의 쓰기 경계."""

import sqlite3
from abc import ABC, abstractmethod
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from functools import wraps
from typing import Any, ClassVar, Concatenate, LiteralString


class BaseRepository[T](ABC):
    """같은 연결의 저장소들이 하나의 트랜잭션에 참여한다."""

    # 식별자와 정렬식은 하위 클래스가 정의한 SQL 상수만 사용한다.
    _table: ClassVar[LiteralString]
    _order_by: ClassVar[LiteralString] = "id"

    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn

    @abstractmethod
    def _row_to_entity(self, row: sqlite3.Row) -> T:
        """저장된 한 행을 도메인 객체로 변환한다."""

    def get_by_id(self, record_id: int, /) -> T | None:
        row = self.conn.execute(
            f"SELECT * FROM {self._table} WHERE id = ?", (record_id,)
        ).fetchone()
        return self._row_to_entity(row) if row is not None else None

    def get_all(self) -> list[T]:
        rows = self.conn.execute(f"SELECT * FROM {self._table} ORDER BY {self._order_by}")
        return [self._row_to_entity(row) for row in rows]

    def count(self) -> int:
        row = self.conn.execute(f"SELECT COUNT(*) FROM {self._table}").fetchone()
        return int(row[0])

    count_all = count

    def delete(self, record_id: int, /) -> int:
        """삭제한 행 수를 반환한다."""
        with self.transaction():
            return self.conn.execute(
                f"DELETE FROM {self._table} WHERE id = ?", (record_id,)
            ).rowcount

    @contextmanager
    def transaction(self) -> Iterator[None]:
        """가장 바깥 쓰기만 확정하며, 중첩 호출 실패는 해당 작업만 되돌린다."""
        nested = self.conn.in_transaction
        # SQLite는 같은 이름의 SAVEPOINT 중 가장 최근 지점을 사용한다.
        # 조회 후 수정하는 작업은 읽기 전에 쓰기 잠금을 확보한다.
        self.conn.execute("SAVEPOINT repository_write" if nested else "BEGIN IMMEDIATE")
        try:
            yield
            self.conn.execute("RELEASE repository_write" if nested else "COMMIT")
        except BaseException:
            # 제약 조건이나 트리거가 이미 트랜잭션 전체를 취소했을 수 있다.
            if self.conn.in_transaction:
                if nested:
                    self.conn.execute("ROLLBACK TO repository_write")
                    self.conn.execute("RELEASE repository_write")
                else:
                    self.conn.execute("ROLLBACK")
            raise


def transactional[Repo: BaseRepository[Any], **P, Result](
    method: Callable[Concatenate[Repo, P], Result],
) -> Callable[Concatenate[Repo, P], Result]:
    """쓰기 메서드에 외부 트랜잭션과 조합할 수 있는 저장 경계를 적용한다."""

    @wraps(method)
    def save(self: Repo, /, *args: P.args, **kwargs: P.kwargs) -> Result:
        with self.transaction():
            return method(self, *args, **kwargs)

    return save
