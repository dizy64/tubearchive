"""CLI와 TUI의 단계와 디스크 사용량 표시."""

from __future__ import annotations

import logging
import shutil
import sys
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from typing import TYPE_CHECKING

from tubearchive.app.cli.context import (
    FileDoneEvent,
    FileProgressEvent,
    FileStartEvent,
    ProgressEvent,
    Stage,
    StageEvent,
    StageStatus,
)
from tubearchive.shared.progress import format_size, format_time

if TYPE_CHECKING:
    from rich.progress import Progress

_active_progress: ContextVar[Progress | None] = ContextVar("cli_progress", default=None)

STAGE_LABELS: dict[Stage, str] = {
    "scan": "스캔",
    "transcode": "변환",
    "merge": "병합",
    "upload": "업로드",
}
_STATUS_LABELS: dict[StageStatus, str] = {
    "running": "진행 중",
    "done": "완료",
    "failed": "실패",
    "cancelled": "취소",
    "skipped": "생략",
}


def stage_status(event: StageEvent) -> str:
    if event.status == "running" and event.percent is not None:
        # 단일 요청은 파일을 다 읽은 뒤에도 서버 응답을 기다려야 한다.
        return "확인 중" if event.percent >= 100 else f"{event.percent}%"
    return _STATUS_LABELS[event.status]


def disk_usage_text() -> str:
    """임시 파일이 저장되는 볼륨 전체의 사용량을 표시한다."""
    from tubearchive.app.cli.pipeline.io_utils import TEMP_ROOT

    try:
        usage = shutil.disk_usage(TEMP_ROOT.parent)
    except OSError:
        return "임시 디스크 조회 불가"
    return f"임시 디스크 사용 {format_size(usage.used)} / {format_size(usage.total)}"


@contextmanager
def pause_cli_progress() -> Iterator[None]:
    """키보드 입력 동안 Live가 프롬프트를 지우지 않도록 터미널을 돌려준다."""
    progress = _active_progress.get()
    if progress is None:
        yield
        return

    progress.stop()
    try:
        yield
    finally:
        progress.start()


@contextmanager
def cli_progress(mode: str) -> Iterator[Callable[[ProgressEvent], None] | None]:
    """터미널에서 Rich를 선택한 경우에만 기본 텍스트 출력을 대체한다."""
    if mode != "rich" or not (sys.stdout.isatty() and sys.stderr.isatty()):
        yield None
        return

    from rich.console import Console
    from rich.progress import BarColumn, Progress, TaskID, TextColumn, TimeElapsedColumn

    stderr = sys.stderr
    with (
        Progress(
            TextColumn("{task.description}", markup=False),
            BarColumn(),
            TextColumn("{task.fields[status]}", markup=False),
            TimeElapsedColumn(),
            console=Console(stderr=True),
        ) as progress,
        ExitStack() as restore,
    ):
        # 로깅은 Rich가 표준 오류를 교체하기 전에 설정되므로 진행 막대 위에 출력하도록 연결한다.
        for handler in logging.getLogger().handlers:
            if isinstance(handler, logging.StreamHandler) and handler.stream is stderr:
                handler.setStream(sys.stderr)
                restore.callback(handler.setStream, stderr)
        files: dict[int, TaskID] = {}
        stage = progress.add_task("준비", status="대기", total=None)
        completed = 0
        total = 0

        def update(event: ProgressEvent) -> None:
            nonlocal completed, total
            if isinstance(event, StageEvent):
                status = stage_status(event)
                if event.status == "running" and event.percent is None:
                    progress.reset(
                        stage, description=STAGE_LABELS[event.stage], total=100, status=status
                    )
                elif event.stage == "transcode" and total:
                    progress.update(stage, status=f"{completed}/{total} {status}")
                else:
                    progress.update(
                        stage,
                        description=STAGE_LABELS[event.stage],
                        total=100,
                        # 각 파트가 100%를 보내도 전체 완료 전에는 Rich의 시계를 멈추지 않는다.
                        completed=100 if event.status == "done" else min(event.percent or 0, 99),
                        status=status,
                    )
                # 짧은 단계는 주기적인 화면 갱신 전에 끝날 수 있다.
                if event.percent is None:
                    progress.refresh()
            elif isinstance(event, FileStartEvent):
                total = event.total_files
                progress.update(stage, total=total, status=f"{completed}/{total}")
                files[event.file_index] = progress.add_task(event.filename, status="0%")
            elif isinstance(event, FileProgressEvent):
                info = event.info
                eta = info.calculate_eta()
                speed = f" {info.fps:.1f} fps" if info.fps > 0 else ""
                remaining = f" ETA {format_time(eta)}" if eta and eta > 0 else ""
                progress.update(
                    files[event.file_index],
                    completed=info.percent,
                    status=f"{info.percent}%{speed}{remaining}",
                )
            elif isinstance(event, FileDoneEvent):
                task = files.pop(event.file_index, None)
                if event.success:
                    completed += 1
                    progress.update(stage, completed=completed, status=f"{completed}/{total}")
                    if task is not None:
                        progress.remove_task(task)
                elif task is not None:
                    progress.update(task, status="실패")

        with _active_progress.set(progress):
            yield update
