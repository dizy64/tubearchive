"""Master 산출물의 no-clobber 공개와 소유 inode 기반 rollback."""

from __future__ import annotations

import os
import stat
from dataclasses import dataclass
from pathlib import Path
from types import TracebackType

from tubearchive.app.cli.pipeline.master_staging import FileState, MasterStaging, file_state


@dataclass(frozen=True)
class OutputPaths:
    video: Path
    report: Path
    subtitle: Path | None


def output_paths(output: Path, *, subtitle_format: str | None = None) -> OutputPaths:
    path = output.expanduser()
    path = path.parent.resolve(strict=True) / path.name
    if path.suffix.lower() != ".mp4" or not path.parent.is_dir():
        raise ValueError("audio-master output: an MP4 in an existing directory is required")
    if subtitle_format not in {None, "srt", "vtt"}:
        raise ValueError("audio-master output: unsupported subtitle format")
    paths = OutputPaths(
        path,
        path.with_suffix(".audio-master.json"),
        path.with_suffix(f".{subtitle_format}") if subtitle_format else None,
    )
    for target in (paths.video, paths.report, paths.subtitle):
        if target is not None and os.path.lexists(target):
            raise FileExistsError(f"audio-master output already exists: {target.name}")
    return paths


class Publication:
    """등록을 link보다 먼저 하여 link 직후 KeyboardInterrupt도 rollback한다."""

    def __init__(self, staging: MasterStaging) -> None:
        self._staging = staging
        self._owned: list[tuple[Path, int, FileState]] = []
        self._committed = False

    def __enter__(self) -> Publication:
        return self

    def publish(self, source: Path, destination: Path) -> None:
        if destination.parent != self._staging.parent:
            raise ValueError("audio-master publication directory changed")
        with self._staging.pin_for_publication(source) as (reference, identity):
            self._link(reference, destination, identity)

    def _link(self, reference: str, destination: Path, identity: FileState) -> None:
        # staging 정리 후 commit이나 rollback을 할 때도 같은 부모 디렉터리를 사용한다.
        descriptor = os.dup(self._staging.parent_fd)
        try:
            # An existing same-inode path is not ours: reject before registering it.
            try:
                os.stat(destination.name, dir_fd=descriptor, follow_symlinks=False)
            except FileNotFoundError:
                pass
            else:
                raise FileExistsError(f"audio-master output already exists: {destination.name}")
        except BaseException:
            os.close(descriptor)
            raise
        # Keep the directory fd for link AND rollback, even if its pathname is swapped.
        self._owned.append((destination, descriptor, identity))
        try:
            # Linux에서는 /proc/self/fd를 역참조해야 하므로 linkat에 대상 폴더 fd를 준다.
            os.link(reference, destination.name, dst_dir_fd=descriptor, follow_symlinks=True)
        except FileNotFoundError as exc:
            raise ValueError("audio-master publication source changed") from exc
        except FileExistsError:
            # A competing same-inode link belongs to its creator, not this failed call.
            self._owned.pop()
            os.close(descriptor)
            raise
        self._verify_link(destination, descriptor, identity)
        os.fsync(descriptor)

    @staticmethod
    def _verify_link(path: Path, descriptor: int, identity: FileState) -> None:
        expected = os.fstat(descriptor)
        try:
            actual = path.parent.stat(follow_symlinks=False)
        except FileNotFoundError as exc:
            raise ValueError("audio-master publication directory changed") from exc
        if (actual.st_dev, actual.st_ino) != (expected.st_dev, expected.st_ino):
            raise ValueError("audio-master publication directory changed")
        try:
            entry = os.stat(path.name, dir_fd=descriptor, follow_symlinks=False)
        except FileNotFoundError as exc:
            raise ValueError("audio-master publication file changed") from exc
        if not stat.S_ISREG(entry.st_mode) or file_state(entry) != identity:
            raise ValueError("audio-master publication file changed")

    def commit(self) -> None:
        for path, descriptor, identity in self._owned:
            self._verify_link(path, descriptor, identity)
        self._committed = True

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        cleanup_error: OSError | None = None
        for path, descriptor, identity in reversed(self._owned):
            try:
                if not self._committed:
                    try:
                        current = os.stat(path.name, dir_fd=descriptor, follow_symlinks=False)
                    except FileNotFoundError:
                        continue
                    if file_state(current) == identity:
                        os.unlink(path.name, dir_fd=descriptor)
                        os.fsync(descriptor)
            except OSError as error:
                cleanup_error = error
            finally:
                os.close(descriptor)
        if cleanup_error is not None:
            raise OSError("audio-master publication rollback was incomplete") from cleanup_error
