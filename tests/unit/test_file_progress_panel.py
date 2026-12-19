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
    from textual.app import App, ComposeResult

    from tubearchive.app.tui.widgets.file_progress_panel import FileProgressPanel, _FileRow
    from tubearchive.shared.progress import ProgressInfo

    class TestApp(App):
        def compose(self) -> ComposeResult:
            yield FileProgressPanel(id="panel")

    info = ProgressInfo(50, 1, 2, 0.0)

    async with TestApp().run_test(headless=True, size=(120, 40)) as pilot:
        panel = pilot.app.query_one(FileProgressPanel)
        panel.handle_event(FileStartEvent(filename="a.mov", file_index=0, total_files=1))
        panel.handle_event(FileProgressEvent(filename="a.mov", file_index=0, info=info))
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


@pytest.mark.asyncio
async def test_stage_speed_disk_and_pending_server_confirmation() -> None:
    from types import SimpleNamespace
    from unittest.mock import patch

    from textual.app import App, ComposeResult
    from textual.widgets import Label

    from tubearchive.app.cli.context import StageEvent
    from tubearchive.app.tui.widgets.file_progress_panel import FileProgressPanel, _FileRow
    from tubearchive.shared.progress import ProgressInfo

    class TestApp(App[None]):
        def compose(self) -> ComposeResult:
            yield FileProgressPanel()

    async with TestApp().run_test(size=(100, 30)) as pilot:
        panel = pilot.app.query_one(FileProgressPanel)
        with patch("shutil.disk_usage", return_value=SimpleNamespace(used=3 << 30, total=10 << 30)):
            panel.start(upload=True)
            panel.handle_event(StageEvent("scan", "done"))
            panel.handle_event(StageEvent("transcode", "running"))
            panel.handle_event(FileStartEvent("공연.mov", 0, 1))
            info = ProgressInfo(50, 1, 2, 42.5)
            panel.handle_event(FileProgressEvent("공연.mov", 0, info))
            await pilot.pause()
            assert "42.5 fps" in str(panel.query_one(_FileRow).render())
            metrics = str(panel.query_one("#fp-metrics", Label).render())
            assert "3.0 GB" in metrics and "10.0 GB" in metrics
        panel.handle_event(FileDoneEvent("공연.mov", 0, True))
        panel.handle_event(StageEvent("transcode", "done"))
        panel.handle_event(StageEvent("merge", "done"))
        panel.handle_event(StageEvent("upload", "running", 100))
        stages = panel.query_one("#fp-stages", Label)
        assert "업로드 확인 중" in str(stages.render())
        panel.handle_event(StageEvent("upload", "cancelled"))
        assert "업로드 취소" in str(stages.render())
        assert "업로드 완료" not in str(stages.render())


@pytest.mark.asyncio
async def test_compact_dashboard_shows_latest_rows_and_file_count() -> None:
    from textual.widgets import Label

    from tubearchive.app.tui.app import TubeArchiveApp
    from tubearchive.app.tui.screens.pipeline import PipelinePane
    from tubearchive.app.tui.widgets.file_progress_panel import FileProgressPanel, _FileRow
    from tubearchive.shared.progress import ProgressInfo, format_time

    app = TubeArchiveApp()
    async with app.run_test(size=(80, 24)) as pilot:
        pane = app.query_one(PipelinePane)
        pane._show_progress_view()
        panel = pane.query_one(FileProgressPanel)
        panel.start()
        for index in range(14):
            name = "촬영" * 20 + f"-{index}.mp4"
            panel.handle_event(FileStartEvent(name, index, 14))
            if index < 12:
                panel.handle_event(FileDoneEvent(f"video-{index}.mp4", index, True))
        info = ProgressInfo(30, 3000, 10000, 42.2)
        panel.handle_event(FileProgressEvent(name, 13, info))
        await pilot.pause()
        visible = panel.query(_FileRow).last().render_line(0).text
        assert f"42.2 fps  ETA {format_time(info.calculate_eta())}" in visible
        count = panel.query_one("#fp-file-count", Label)
        assert "12/14" in str(count.render())
        assert panel.query_one("#fp-log").region.height >= 3
        assert panel.query_one("#fp-overall-bar").region.bottom <= panel.region.bottom
        assert (
            panel.query(_FileRow).last().region.bottom <= panel.query_one("#fp-files").region.bottom
        )
