"""파이프라인 실행 컨텍스트 및 진행률 이벤트 타입."""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from threading import Event
from typing import TYPE_CHECKING, Literal

from tubearchive.app.cli.duplicates import AllVideosSkippedError

if TYPE_CHECKING:
    from tubearchive.infra.notification.notifier import Notifier
    from tubearchive.shared.progress import ProgressInfo


@dataclass(frozen=True)
class FileStartEvent:
    """파일 트랜스코딩 시작 이벤트."""

    filename: str
    file_index: int
    total_files: int


@dataclass(frozen=True)
class FileProgressEvent:
    """파일 트랜스코딩 진행률 이벤트."""

    filename: str
    file_index: int
    info: ProgressInfo


@dataclass(frozen=True)
class FileDoneEvent:
    """파일 트랜스코딩 완료 이벤트."""

    filename: str
    file_index: int
    success: bool


Stage = Literal["scan", "transcode", "merge", "upload"]
StageStatus = Literal["running", "done", "failed", "cancelled", "skipped"]


@dataclass(frozen=True)
class StageEvent:
    stage: Stage
    status: StageStatus
    percent: int | None = None


ProgressEvent = FileStartEvent | FileProgressEvent | FileDoneEvent | StageEvent


class PipelineCancelledError(Exception):
    """실행 중인 작업을 강제 종료하지 않고 다음 처리 경계에서 중단한다."""


@dataclass
class PipelineContext:
    """진행률, 알림 및 현재 실행의 업로드 대상 병합 작업을 전달한다."""

    notifier: Notifier | None = field(default=None)
    on_progress: Callable[[ProgressEvent], None] | None = field(default=None)
    merge_job_id: int | None = None
    cancel_event: Event | None = None
    prompt: Callable[[str], str] | None = None

    def emit(self, event: ProgressEvent) -> None:
        if self.on_progress is not None:
            try:
                self.on_progress(event)
            except Exception:
                logging.getLogger(__name__).debug("Progress callback failed", exc_info=True)

    @property
    def cancelled(self) -> bool:
        return self.cancel_event is not None and self.cancel_event.is_set()

    def check_cancelled(self) -> None:
        if self.cancelled:
            raise PipelineCancelledError("사용자가 작업을 취소했습니다.")

    @contextmanager
    def stage(self, name: Stage) -> Iterator[None]:
        """단계별로 성공·실패·취소 중 하나만 내보내고 예외를 그대로 전달한다."""
        try:
            self.check_cancelled()
            self.emit(StageEvent(name, "running"))
            yield
            self.check_cancelled()
        except AllVideosSkippedError:
            self.emit(StageEvent(name, "skipped"))
            raise
        except KeyboardInterrupt, PipelineCancelledError:
            self.emit(StageEvent(name, "cancelled"))
            raise
        except Exception:
            self.emit(StageEvent(name, "failed"))
            raise
        else:
            self.emit(StageEvent(name, "done"))
