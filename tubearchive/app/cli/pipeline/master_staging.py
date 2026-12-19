"""Master의 flat staging을 pathname이 아닌 열린 directory identity로 정리한다."""

from __future__ import annotations

import os
import secrets
import stat
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from types import TracebackType

_DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
FileState = tuple[int, int, int, int]


def file_state(value: os.stat_result) -> FileState:
    # Hardlink publication changes ctime, not the completed contents or ownership.
    return value.st_dev, value.st_ino, value.st_size, value.st_mtime_ns


class MasterStaging:
    """부모 rename/symlink 교체 뒤에도 원래 staging의 파일만 fd로 회수한다."""

    def __init__(self, parent: Path) -> None:
        self.parent = parent
        self.name = ""
        self.parent_fd = -1
        self.directory_fd = -1
        self.identity: tuple[int, int] | None = None
        self._files: dict[str, FileState | None] = {}

    @property
    def path(self) -> Path:
        return self.parent / self.name

    def __enter__(self) -> MasterStaging:
        self.parent_fd = os.open(self.parent, _DIRECTORY_FLAGS)
        try:
            for _ in range(10):
                name = ".audio-master-" + secrets.token_hex(8)
                try:
                    os.mkdir(name, mode=0o700, dir_fd=self.parent_fd)
                except FileExistsError:
                    continue
                self.name = name
                created = os.stat(name, dir_fd=self.parent_fd, follow_symlinks=False)
                self.identity = created.st_dev, created.st_ino
                self.directory_fd = os.open(name, _DIRECTORY_FLAGS, dir_fd=self.parent_fd)
                opened = os.fstat(self.directory_fd)
                if (opened.st_dev, opened.st_ino) != self.identity:
                    raise ValueError("audio-master staging directory changed during creation")
                self.assert_location()
                return self
            raise FileExistsError("audio-master: cannot allocate private staging directory")
        except BaseException:
            self._cleanup()
            raise

    def assert_location(self) -> None:
        """바뀐 pathname을 통해 새 파일/실패 marker를 다른 디렉터리에 쓰지 않는다."""
        if self.parent_fd < 0 or self.directory_fd < 0:
            raise ValueError("audio-master staging is already closed")
        expected = os.fstat(self.parent_fd)
        actual = self.parent.stat(follow_symlinks=False)
        if (actual.st_dev, actual.st_ino) != (expected.st_dev, expected.st_ino):
            raise ValueError("audio-master staging parent directory changed")
        child = os.stat(self.name, dir_fd=self.parent_fd, follow_symlinks=False)
        if (child.st_dev, child.st_ino) != self.identity:
            raise ValueError("audio-master staging directory changed")

    def _declare_output(self, name: str) -> Path:
        self.assert_location()
        if Path(name).name != name or name in {"", ".", ".."}:
            raise ValueError("audio-master staging requires a flat filename")
        if name in self._files:
            raise FileExistsError("audio-master staging output was already declared")
        try:
            os.stat(name, dir_fd=self.directory_fd, follow_symlinks=False)
        except FileNotFoundError:
            self._files[name] = None
        else:
            raise FileExistsError("audio-master staging output already exists")
        return self.path / name

    def write_text(self, name: str, content: str, *, encoding: str) -> Path:
        """텍스트는 열린 private directory fd에서 배타 생성하고 같은 파일 fd로 쓴다."""
        with (
            self.output(name) as (path, descriptor),
            os.fdopen(descriptor, "w", encoding=encoding, closefd=False) as stream,
        ):
            stream.write(content)
        return path

    @contextmanager
    def output(self, name: str) -> Iterator[tuple[Path, int]]:
        """파일을 먼저 배타 생성하고 쓰기 실패 시에도 열린 파일의 상태만 기록한다."""
        path = self._declare_output(name)
        descriptor = os.open(
            name,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
            0o600,
            dir_fd=self.directory_fd,
        )
        try:
            self.assert_location()
            yield path, descriptor
        finally:
            try:
                owned = file_state(os.fstat(descriptor))
                self._files[name] = owned
                current = os.stat(name, dir_fd=self.directory_fd, follow_symlinks=False)
                if not stat.S_ISREG(current.st_mode):
                    raise OSError("audio-master staging output is not a regular file")
                if file_state(current) != owned:
                    raise OSError("audio-master staging output changed; foreign file preserved")
            finally:
                os.close(descriptor)
        self.assert_location()

    def _read_state(self, source: Path) -> tuple[int, int]:
        self.assert_location()
        entry = os.stat(source.name, dir_fd=self.directory_fd, follow_symlinks=False)
        if source.parent != self.path or file_state(entry) != self._files.get(source.name):
            raise ValueError("audio-master staging file changed")
        return entry.st_ctime_ns, os.fstat(self.directory_fd).st_ctime_ns

    @contextmanager
    def guard_read(self, source: Path) -> Iterator[None]:
        """외부 도구가 경로를 다시 여는 동안 파일이 교체 후 복원된 경우도 검사한다."""
        before = self._read_state(source)
        yield
        if self._read_state(source) != before:
            raise ValueError("audio-master staging file changed during validation")

    @contextmanager
    def pin_for_publication(self, source: Path) -> Iterator[tuple[str, FileState]]:
        """연결이 끝날 때까지 검증한 파일을 열어 두고 같은 파일의 참조만 허용한다."""
        self.assert_location()
        expected = self._files.get(source.name)
        if source.parent != self.path or expected is None:
            raise ValueError("audio-master publication source is not owned")
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        descriptor = os.open(source.name, flags, dir_fd=self.directory_fd)
        try:
            current = os.fstat(descriptor)
            if not stat.S_ISREG(current.st_mode) or file_state(current) != expected:
                raise ValueError("audio-master publication source changed")
            os.fsync(descriptor)
            # link 직전 이름이 바뀔 수 있다. 검증한 inode가 아닌 경로로 폴백하지 않는다.
            if sys.platform == "darwin":
                reference = f"/.vol/{current.st_dev}/{current.st_ino}"
            elif sys.platform == "linux":
                reference = f"/proc/self/fd/{descriptor}"
            else:
                raise OSError("audio-master needs file identity links on macOS or Linux")
            synced = Path(reference).stat()
            if file_state(synced) != expected or synced.st_ctime_ns != current.st_ctime_ns:
                raise ValueError("audio-master publication source changed")
            yield reference, expected
            try:
                entry = os.stat(source.name, dir_fd=self.directory_fd, follow_symlinks=False)
            except FileNotFoundError as exc:
                raise ValueError("audio-master publication source changed") from exc
            if file_state(entry) != expected:
                raise ValueError("audio-master publication source changed")
            self.assert_location()
        finally:
            os.close(descriptor)

    def remove(self, name: str) -> None:
        """조립 clip/첫 후보는 완료 뒤 캡처한 동일 파일일 때만 회수한다."""
        if name not in self._files:
            raise ValueError("audio-master staging output is not owned")
        current = os.stat(name, dir_fd=self.directory_fd, follow_symlinks=False)
        if not stat.S_ISREG(current.st_mode) or file_state(current) != self._files[name]:
            raise OSError("audio-master staging output changed; foreign file preserved")
        os.unlink(name, dir_fd=self.directory_fd)
        del self._files[name]

    def cleanup(self) -> None:
        """공개 transaction을 확정하기 전에 정리 성공을 요구한다."""
        self._cleanup()

    def _cleanup(self) -> None:
        error: OSError | None = None
        try:
            if (
                self.directory_fd >= 0
                and file_state(os.fstat(self.directory_fd))[:2] == self.identity
            ):
                # Never enumerate-and-delete unknown names, follow symlinks, or remove a
                # completed output replaced by an external actor. rmdir reports leftovers.
                for name, identity in self._files.items():
                    try:
                        entry = os.stat(name, dir_fd=self.directory_fd, follow_symlinks=False)
                        if not stat.S_ISREG(entry.st_mode) or file_state(entry) != identity:
                            raise OSError("audio-master: foreign staging file preserved")
                        os.unlink(name, dir_fd=self.directory_fd)
                    except FileNotFoundError:
                        continue
                    except OSError as exc:
                        error = exc
            if self.name and self.parent_fd >= 0:
                try:
                    current = os.stat(self.name, dir_fd=self.parent_fd, follow_symlinks=False)
                    if (current.st_dev, current.st_ino) == self.identity:
                        os.rmdir(self.name, dir_fd=self.parent_fd)
                    else:
                        raise OSError(
                            "audio-master: staging identity changed; foreign directory preserved"
                        )
                except FileNotFoundError:
                    if self.directory_fd >= 0 and os.fstat(self.directory_fd).st_nlink:
                        error = OSError("audio-master: moved staging directory remains")
                except OSError as exc:
                    error = exc
        finally:
            if self.directory_fd >= 0:
                os.close(self.directory_fd)
                self.directory_fd = -1
            if self.parent_fd >= 0:
                os.close(self.parent_fd)
                self.parent_fd = -1
        if error is not None:
            raise OSError("audio-master staging cleanup was incomplete") from error

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self._cleanup()
