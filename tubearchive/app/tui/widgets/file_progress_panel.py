"""파일별 트랜스코딩 진행률 패널 위젯.

파이프라인 실행 중 파일별 행(아이콘 + 파일명 + 퍼센트 + ETA)과
전체 진행 바, 실시간 로그를 표시한다.

``handle_event()``, ``append_log()``, ``finish()``, ``error()`` 는
worker 스레드에서 ``app.call_from_thread()`` 를 통해 안전하게 호출된다.
"""

from __future__ import annotations

import math
import time
from typing import Literal

from rich.markup import escape
from rich.text import Text
from textual.app import ComposeResult
from textual.containers import Vertical, VerticalScroll
from textual.widget import Widget
from textual.widgets import Label, ProgressBar, RichLog, Static

from tubearchive.app.cli.context import (
    FileDoneEvent,
    FileProgressEvent,
    FileStartEvent,
    ProgressEvent,
    Stage,
    StageEvent,
)
from tubearchive.app.cli.progress import STAGE_LABELS, disk_usage_text, stage_status
from tubearchive.shared.progress import ProgressInfo, format_time

_Status = Literal["pending", "processing", "done", "error"]

_ICONS: dict[_Status, str] = {
    "pending": "·",
    "processing": "→",
    "done": "✓",
    "error": "✗",
}

_COLORS: dict[_Status, str] = {
    "pending": "dim",
    "processing": "yellow",
    "done": "green",
    "error": "red",
}


class _FileRow(Static):
    """파일 한 줄 행 — 아이콘 + 파일명 + 진행률 + ETA."""

    # FFmpeg stderr는 10-25 Hz로 진행률 라인을 emit한다.
    # TUI 렌더링 루프 포화를 방지하기 위해 ~10 Hz로 스로틀한다.
    _REFRESH_INTERVAL = 0.1

    DEFAULT_CSS = """
    _FileRow {
        height: 1;
        padding: 0 1;
    }
    """

    def __init__(self, filename: str) -> None:
        super().__init__()
        self._filename = filename
        self._status: _Status = "pending"
        self._percent = 0
        self._eta = ""
        self._fps = ""
        self._last_refresh = 0.0

    def render(self) -> Text:
        color = _COLORS[self._status]
        if self._status == "processing":
            eta = f"  ETA {self._eta}" if self._eta else ""
            status = f"{self._percent:3d}%{self._fps}{eta}"
        else:
            status = {"done": "완료", "error": "오류", "pending": ""}[self._status]
        row = Text(f"{_ICONS[self._status]}  ", style=color, no_wrap=True)
        # 한글 파일명도 실제 터미널 칸 수로 잘라 속도와 ETA 자리를 남긴다.
        suffix = Text(f"  {status}", style=color)
        width = max(1, self.content_size.width - row.cell_len - suffix.cell_len)
        name = Text(self._filename, style="default")
        name.truncate(min(42, width), overflow="ellipsis", pad=True)
        row.append_text(name)
        row.append_text(suffix)
        return row

    def mark_processing(self) -> None:
        self._status = "processing"
        self.refresh()

    def update_progress(self, info: ProgressInfo) -> None:
        self._status = "processing"
        self._percent = info.percent
        self._eta = _format_eta(info)
        fps = info.fps
        self._fps = f"  {fps:.1f} fps" if math.isfinite(fps) and fps > 0 else ""
        now = time.monotonic()
        if now - self._last_refresh >= self._REFRESH_INTERVAL:
            self._last_refresh = now
            self.refresh()

    def mark_done(self, success: bool) -> None:
        self._status = "done" if success else "error"
        if success:
            self._percent = 100
        self.refresh()


class FileProgressPanel(Widget):
    """파이프라인 진행률 패널 — 파일별 행 + 전체 진행 바 + 로그."""

    DEFAULT_CSS = """
    FileProgressPanel {
        width: 1fr;
        height: 1fr;
        padding: 0 1;
    }
    #fp-header {
        height: auto;
        max-height: 2;
    }
    #fp-files {
        height: auto;
        max-height: 45%;
    }
    #fp-overall-bar {
        width: 1fr;
        margin-bottom: 1;
    }
    #fp-log {
        height: 1fr;
        border: solid $panel;
    }
    """

    def __init__(self, id: str | None = None) -> None:  # noqa: A002
        super().__init__(id=id)
        self._file_rows: dict[int, _FileRow] = {}
        self._done_count = 0
        self._total_files = 0
        self._stages: dict[Stage, str] = {}
        self._started = 0.0
        self._header: Label | None = None
        self._files_container: VerticalScroll | None = None
        self._bar: ProgressBar | None = None
        self._log_widget: RichLog | None = None

    def compose(self) -> ComposeResult:
        with Vertical():
            yield Label("준비 중...", id="fp-header")
            yield Label(id="fp-stages")
            yield Label(id="fp-metrics")
            yield VerticalScroll(id="fp-files")
            yield Label("변환한 파일", id="fp-file-count")
            yield ProgressBar(total=None, id="fp-overall-bar", show_eta=False)
            yield RichLog(id="fp-log", highlight=True, markup=False, max_lines=500)

    def on_mount(self) -> None:
        self._header = self.query_one("#fp-header", Label)
        self._files_container = self.query_one("#fp-files", VerticalScroll)
        self._bar = self.query_one("#fp-overall-bar", ProgressBar)
        self._log_widget = self.query_one("#fp-log", RichLog)
        self._clock = self.set_interval(1, self._update_metrics, pause=True)

    def _update_metrics(self) -> None:
        elapsed = format_time(time.monotonic() - self._started)
        self.query_one("#fp-metrics", Label).update(f"경과 {elapsed}    {disk_usage_text()}")

    def _show_stages(self) -> None:
        labels = [
            f"{name} {self._stages.get(stage, '대기')}" for stage, name in STAGE_LABELS.items()
        ]
        self.query_one("#fp-stages", Label).update("  ·  ".join(labels))

    # ------------------------------------------------------------------
    # 공개 API (call_from_thread 경유 호출)
    # ------------------------------------------------------------------

    def handle_event(self, event: ProgressEvent) -> None:
        if isinstance(event, StageEvent):
            self._stages[event.stage] = stage_status(event)
            self._show_stages()
        elif isinstance(event, FileStartEvent):
            self._total_files = event.total_files
            self._update_overall_bar()
            if self._header is None:
                self._header = self.query_one("#fp-header", Label)
            self._header.update(f"처리 중: {event.total_files}개 파일")
            row = _FileRow(filename=event.filename)
            self._file_rows[event.file_index] = row
            if self._files_container is None:
                self._files_container = self.query_one("#fp-files", VerticalScroll)
            self._files_container.mount(row)
            row.mark_processing()

        elif isinstance(event, FileProgressEvent):
            target = self._file_rows.get(event.file_index)
            if target is not None:
                target.update_progress(event.info)

        elif isinstance(event, FileDoneEvent):
            target = self._file_rows.get(event.file_index)
            if target is not None:
                target.mark_done(event.success)
            if event.success:
                self._done_count += 1
                self._update_overall_bar()

    def append_log(self, text: str) -> None:
        if self._log_widget is None:
            self._log_widget = self.query_one("#fp-log", RichLog)
        self._log_widget.write(text.rstrip())

    def start(self, label: str = "처리 중...", *, upload: bool = False) -> None:
        """실행 시작 상태로 초기화."""
        self._stages = {} if upload else {"upload": "생략"}
        self._show_stages()
        self._started = time.monotonic()
        self._update_metrics()
        self._clock.reset()
        self._file_rows.clear()
        self._done_count = 0
        self._total_files = 0
        if self._header is None:
            self._header = self.query_one("#fp-header", Label)
        self._header.update(escape(label))
        if self._files_container is None:
            self._files_container = self.query_one("#fp-files", VerticalScroll)
        self._files_container.remove_children()
        self._files_container.anchor()
        if self._bar is None:
            self._bar = self.query_one("#fp-overall-bar", ProgressBar)
        self._bar.display = False
        self.query_one("#fp-file-count").display = False
        self._bar.update(total=None, progress=0)
        if self._log_widget is None:
            self._log_widget = self.query_one("#fp-log", RichLog)
        self._log_widget.clear()

    def finish(self, output_path: str) -> None:
        """완료 상태로 갱신."""
        self._clock.pause()
        if self._bar is None:
            self._bar = self.query_one("#fp-overall-bar", ProgressBar)
        self._bar.update(total=100, progress=100.0)
        if self._header is None:
            self._header = self.query_one("#fp-header", Label)
        self._header.update(f"[green]완료:[/green] {escape(output_path)}")

    def cancel(self) -> None:
        self._clock.pause()
        self.query_one("#fp-header", Label).update("[yellow]취소됨[/]")

    def error(self, message: str) -> None:
        """오류 상태로 갱신."""
        self._clock.pause()
        if self._header is None:
            self._header = self.query_one("#fp-header", Label)
        self._header.update(f"[red]오류:[/red] {escape(message)}")

    def _update_overall_bar(self) -> None:
        if self._total_files == 0:
            return
        if self._bar is None:
            self._bar = self.query_one("#fp-overall-bar", ProgressBar)
        self._bar.display = True
        label = self.query_one("#fp-file-count", Label)
        label.display = True
        label.update(f"변환한 파일 {self._done_count}/{self._total_files}")
        self._bar.update(total=self._total_files, progress=float(self._done_count))


def _format_eta(info: ProgressInfo) -> str:
    eta_seconds = info.calculate_eta()
    if eta_seconds is None or eta_seconds <= 0:
        return ""
    return format_time(eta_seconds)
