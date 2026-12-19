# tests/unit/test_file_progress_panel.py
from __future__ import annotations

import pytest

from tubearchive.app.cli.context import (
    FileDoneEvent,
    FileProgressEvent,
    FileStartEvent,
)


@pytest.mark.asyncio
async def test_file_progress_panel_shows_file_rows_on_start() -> None:
    """FileStartEvent 수신 시 파일 행이 추가된다."""
    from textual.app import App, ComposeResult

    from tubearchive.app.tui.widgets.file_progress_panel import FileProgressPanel

    class TestApp(App):
        def compose(self) -> ComposeResult:
            yield FileProgressPanel(id="panel")

    async with TestApp().run_test(headless=True, size=(120, 40)) as pilot:
        panel = pilot.app.query_one(FileProgressPanel)
        panel.handle_event(FileStartEvent(filename="a.mov", file_index=0, total_files=2))
        panel.handle_event(FileStartEvent(filename="b.mov", file_index=1, total_files=2))
        await pilot.pause()

        from tubearchive.app.tui.widgets.file_progress_panel import _FileRow

        rows = panel.query(_FileRow)
        assert len(rows) == 2


@pytest.mark.asyncio
async def test_file_progress_panel_marks_done() -> None:
    """FileDoneEvent 수신 시 해당 행이 완료 상태로 전환된다."""
    from textual.app import App, ComposeResult

    from tubearchive.app.tui.widgets.file_progress_panel import FileProgressPanel

    class TestApp(App):
        def compose(self) -> ComposeResult:
            yield FileProgressPanel(id="panel")

    async with TestApp().run_test(headless=True, size=(120, 40)) as pilot:
        panel = pilot.app.query_one(FileProgressPanel)
        panel.handle_event(FileStartEvent(filename="a.mov", file_index=0, total_files=1))
        panel.handle_event(FileDoneEvent(filename="a.mov", file_index=0, success=True))
        await pilot.pause()

        from tubearchive.app.tui.widgets.file_progress_panel import _FileRow

        row = panel.query(_FileRow).first()
        assert row._status == "done"


@pytest.mark.asyncio
async def test_file_progress_panel_finish_updates_status() -> None:
    """finish() 호출 시 상태 라벨이 완료로 갱신된다."""
    from textual.app import App, ComposeResult

    from tubearchive.app.tui.widgets.file_progress_panel import FileProgressPanel

    class TestApp(App):
        def compose(self) -> ComposeResult:
            yield FileProgressPanel(id="panel")

    async with TestApp().run_test(headless=True, size=(120, 40)) as pilot:
        panel = pilot.app.query_one(FileProgressPanel)
        panel.finish("/output/merged.mp4")
        await pilot.pause()
        from textual.widgets import Label

        label = pilot.app.query_one("#fp-header", Label)
        label_text = str(label.render())
        # render()는 markup을 벗긴 plain text 반환
        assert "완료" in label_text
        assert "/output/merged.mp4" in label_text


@pytest.mark.asyncio
async def test_file_progress_panel_updates_progress_on_event() -> None:
    """FileProgressEvent 수신 시 해당 행의 진행률이 갱신된다."""
    from unittest.mock import MagicMock

    from textual.app import App, ComposeResult

    from tubearchive.app.tui.widgets.file_progress_panel import FileProgressPanel, _FileRow

    class TestApp(App):
        def compose(self) -> ComposeResult:
            yield FileProgressPanel(id="panel")

    mock_info = MagicMock()
    mock_info.percent = 50
    mock_info.calculate_eta = MagicMock(return_value=None)

    async with TestApp().run_test(headless=True, size=(120, 40)) as pilot:
        panel = pilot.app.query_one(FileProgressPanel)
        panel.handle_event(FileStartEvent(filename="a.mov", file_index=0, total_files=1))
        panel.handle_event(FileProgressEvent(filename="a.mov", file_index=0, info=mock_info))
        await pilot.pause()

        row = panel.query(_FileRow).first()
        assert row._percent == 50
        assert row._status == "processing"


@pytest.mark.asyncio
async def test_failure_does_not_count_as_completed_and_retry_resets_the_bar() -> None:
    from textual.app import App, ComposeResult
    from textual.widgets import ProgressBar

    from tubearchive.app.tui.widgets.file_progress_panel import FileProgressPanel

    class TestApp(App[None]):
        def compose(self) -> ComposeResult:
            yield FileProgressPanel()

    async with TestApp().run_test() as pilot:
        panel = pilot.app.query_one(FileProgressPanel)
        bar = panel.query_one("#fp-overall-bar", ProgressBar)
        panel.start()
        panel.handle_event(FileStartEvent("ok.mov", 0, 2))
        panel.handle_event(FileDoneEvent("ok.mov", 0, True))
        panel.handle_event(FileStartEvent("bad.mov", 1, 2))
        panel.handle_event(FileDoneEvent("bad.mov", 1, False))
        panel.error("인코딩 오류")
        await pilot.pause()
        assert bar.progress == 1 and bar.total == 2
        panel.start()
        panel.handle_event(FileStartEvent("again.mov", 0, 1))
        await pilot.pause()
        assert bar.progress == 0 and bar.total == 1
