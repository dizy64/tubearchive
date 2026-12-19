"""Pipeline 탭 Phase 3 단위 테스트.

_TuiWriter, _TuiLogHandler 동작과 PipelinePane 실행 흐름을 검증한다.
실제 ffmpeg/run_pipeline 호출은 mock으로 대체한다.
"""

from __future__ import annotations

import logging
from pathlib import Path

import pytest

from tubearchive.app.tui.screens.pipeline import PipelinePane, _TuiLogHandler, _TuiWriter

# ---------------------------------------------------------------------------
# _TuiWriter 단위 테스트
# ---------------------------------------------------------------------------


def test_tui_writer_single_line() -> None:
    """줄바꿈이 있으면 콜백이 호출된다."""
    lines: list[str] = []
    writer = _TuiWriter(lines.append)
    writer.write("hello\n")
    assert lines == ["hello"]


def test_tui_writer_empty_line_skipped() -> None:
    """빈 줄은 콜백을 호출하지 않는다."""
    lines: list[str] = []
    writer = _TuiWriter(lines.append)
    writer.write("\n")
    assert lines == []


def test_tui_writer_multiple_lines() -> None:
    """한 번에 여러 줄 write 시 각 줄이 개별 콜백으로 호출된다."""
    lines: list[str] = []
    writer = _TuiWriter(lines.append)
    writer.write("a\nb\nc\n")
    assert lines == ["a", "b", "c"]


def test_tui_writer_partial_line_buffered() -> None:
    """줄바꿈 없이 write 한 내용은 버퍼에 보관된다."""
    lines: list[str] = []
    writer = _TuiWriter(lines.append)
    writer.write("partial")
    assert lines == []


def test_tui_writer_flush_drains_buffer() -> None:
    """flush() 시 버퍼에 남은 내용이 콜백으로 방출된다."""
    lines: list[str] = []
    writer = _TuiWriter(lines.append)
    writer.write("no newline")
    writer.flush()
    assert lines == ["no newline"]


def test_tui_writer_strips_trailing_whitespace() -> None:
    """줄 끝 공백은 제거된다."""
    lines: list[str] = []
    writer = _TuiWriter(lines.append)
    writer.write("hello   \n")
    assert lines == ["hello"]


# ---------------------------------------------------------------------------
# _TuiLogHandler 단위 테스트
# ---------------------------------------------------------------------------


def test_tui_log_handler_emits_formatted_message() -> None:
    """로그 레코드가 포맷돼 콜백으로 전달된다."""
    messages: list[str] = []
    handler = _TuiLogHandler(messages.append)
    record = logging.LogRecord(
        name="test",
        level=logging.INFO,
        pathname="",
        lineno=0,
        msg="hello world",
        args=(),
        exc_info=None,
    )
    handler.emit(record)
    assert len(messages) == 1
    assert "hello world" in messages[0]


def test_tui_log_handler_callback_exception_does_not_propagate() -> None:
    """콜백에서 예외가 발생해도 emit()이 전파하지 않는다."""

    def bad_callback(msg: str) -> None:
        raise RuntimeError("callback error")

    handler = _TuiLogHandler(bad_callback)
    record = logging.LogRecord(
        name="test",
        level=logging.WARNING,
        pathname="",
        lineno=0,
        msg="test",
        args=(),
        exc_info=None,
    )
    # handleError를 호출하지만 예외가 전파되지 않아야 한다
    handler.emit(record)  # should not raise


# ---------------------------------------------------------------------------
# PipelinePane 통합 테스트 (실제 run_pipeline mock)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_pipeline_run_button_disabled_initially() -> None:
    """파일 선택 전 실행 버튼이 비활성화 상태인지 확인한다."""
    from textual.widgets import Button

    from tubearchive.app.tui.app import TubeArchiveApp

    app = TubeArchiveApp()
    async with app.run_test(headless=True, size=(120, 40)):
        pane = app.query_one(PipelinePane)
        btn = pane.query_one("#run-button", Button)
        assert btn.disabled is True


@pytest.mark.asyncio
async def test_pipeline_on_done_updates_state() -> None:
    """_on_pipeline_done 호출 시 완료 상태로 전환된다."""
    from textual.widgets import Button

    from tubearchive.app.tui.app import TubeArchiveApp

    output_path = Path("/tmp/merged.mp4")

    app = TubeArchiveApp()
    async with app.run_test(headless=True, size=(120, 40)):
        pane = app.query_one(PipelinePane)
        pane._pipeline_active = True
        pane._show_progress_view()

        pane._on_pipeline_done(output_path)

        btn = pane.query_one("#run-button", Button)
        assert btn.disabled is False
        assert str(btn.label) == "다시 실행"


@pytest.mark.asyncio
async def test_pipeline_on_error_updates_state() -> None:
    """_on_pipeline_error 호출 시 오류 상태로 전환된다."""
    from textual.widgets import Button

    from tubearchive.app.tui.app import TubeArchiveApp

    app = TubeArchiveApp()
    async with app.run_test(headless=True, size=(120, 40)):
        pane = app.query_one(PipelinePane)
        pane._pipeline_active = True
        pane._show_progress_view()

        pane._on_pipeline_error("파일을 찾을 수 없습니다")

        btn = pane.query_one("#run-button", Button)
        assert btn.disabled is False
        assert str(btn.label) == "다시 실행"


@pytest.mark.asyncio
async def test_pipeline_uses_file_progress_panel() -> None:
    """PipelinePane이 FileProgressPanel을 포함한다."""
    from tubearchive.app.tui.app import TubeArchiveApp
    from tubearchive.app.tui.widgets.file_progress_panel import FileProgressPanel

    app = TubeArchiveApp()
    async with app.run_test(headless=True, size=(120, 40)):
        pane = app.query_one(PipelinePane)
        panel = pane.query_one(FileProgressPanel)
        assert panel is not None


@pytest.mark.asyncio
async def test_pipeline_uses_audio_browser_panel() -> None:
    """외부 오디오 선택 패널은 OptionsPane의 Audio 섹션 안에 배치된다."""
    from tubearchive.app.tui.app import TubeArchiveApp
    from tubearchive.app.tui.widgets.audio_browser import AudioBrowserPane
    from tubearchive.app.tui.widgets.option_panels import OptionsPane

    app = TubeArchiveApp()
    async with app.run_test(headless=True, size=(120, 40)):
        pane = app.query_one(PipelinePane)
        options = pane.query_one(OptionsPane)
        panel = options.query_one(AudioBrowserPane)
        assert panel is not None


@pytest.mark.asyncio
async def test_audio_analysis_invalid_adjustment_keeps_modal_open(tmp_path: Path) -> None:
    """잘못된 수동 보정값은 조용히 무시하지 않고 수정할 수 있게 모달을 유지한다."""
    from textual.widgets import Input

    from tubearchive.app.tui.app import TubeArchiveApp
    from tubearchive.app.tui.widgets.audio_analysis_panel import AudioAnalysisPanel
    from tubearchive.domain.media.audio_sync import ExternalAudioSegment

    app = TubeArchiveApp()
    panel = AudioAnalysisPanel(
        {
            Path("DJI_0001.MP4"): ExternalAudioSegment(
                path=tmp_path / "audio.wav",
                start_seconds=0.0,
                duration_seconds=1.0,
                confidence=1.0,
            )
        }
    )
    async with app.run_test(headless=True, size=(120, 40)) as pilot:
        app.push_screen(panel)
        await pilot.pause()
        app.screen.query_one(Input).value = "5.o"

        await pilot.click("#apply-btn")
        await pilot.pause()

        assert app.screen is panel


@pytest.mark.asyncio
async def test_audio_analysis_cancel_returns_none(tmp_path: Path) -> None:
    """취소와 빈 보정값 적용을 구분한다."""
    from tubearchive.app.tui.app import TubeArchiveApp
    from tubearchive.app.tui.widgets.audio_analysis_panel import AudioAnalysisPanel

    results: list[str | None] = []
    app = TubeArchiveApp()
    panel = AudioAnalysisPanel({})
    async with app.run_test(headless=True, size=(120, 40)) as pilot:
        app.push_screen(panel, results.append)
        await pilot.pause()

        await pilot.click("#cancel-btn")
        await pilot.pause()

    assert results == [None]


@pytest.mark.parametrize("analysis_fails", [False, True])
def test_audio_analysis_worker_always_removes_temp_dir(
    tmp_path: Path,
    analysis_fails: bool,
) -> None:
    """사전 분석 성공·실패 모두 실행별 임시 디렉터리를 제거한다."""
    from unittest.mock import MagicMock, patch

    from tubearchive.app.tui.screens.pipeline import PipelinePane

    temp_dir = tmp_path / "analysis"
    temp_dir.mkdir()
    (temp_dir / "span.wav").write_bytes(b"temporary")
    pane = MagicMock()
    pane.app = MagicMock()
    worker = PipelinePane.__dict__["_run_audio_analysis_worker"].__wrapped__
    outcome: object = RuntimeError("analysis failed") if analysis_fails else {}

    with patch(
        "tubearchive.app.tui.screens.pipeline.analyze_long_audio_segments",
        side_effect=outcome if isinstance(outcome, Exception) else None,
        return_value=outcome,
    ):
        worker(
            pane,
            [],
            tmp_path,
            temp_dir,
            [],
            [],
            0.0,
        )

    assert not temp_dir.exists()


@pytest.mark.asyncio
async def test_pipeline_audio_browser_long_selection_updates_options(tmp_path: Path) -> None:
    """긴 외부 녹음 선택은 경로와 scope=long을 옵션 패널에 반영한다."""
    from textual.widgets import Label

    from tubearchive.app.tui.app import TubeArchiveApp
    from tubearchive.app.tui.widgets.audio_browser import AudioBrowserPane
    from tubearchive.app.tui.widgets.option_panels import OptionsPane

    audio_path = tmp_path / "long.wav"
    app = TubeArchiveApp(initial_path=tmp_path)

    async with app.run_test(headless=True, size=(120, 40)):
        pane = app.query_one(PipelinePane)
        options = pane.query_one(OptionsPane)
        options.set_field_value("sync_audio_clap", True)

        pane.on_audio_browser_pane_audio_selected(
            AudioBrowserPane.AudioSelected(audio_path.resolve(), "long"),
        )

        state = options.collect_state()
        status = pane.query_one("#pipeline-status", Label)
        assert state.external_audio_path == str(audio_path.resolve())
        assert state.external_audio_dir == ""
        assert state.external_audio_scope == "long"
        assert state.sync_audio_clap is False
        assert "긴 외부 녹음 적용" in str(status.render())


@pytest.mark.asyncio
async def test_pipeline_audio_browser_long_directory_selection_sets_long_scope(
    tmp_path: Path,
) -> None:
    """긴 녹음 폴더 선택은 external_audio_dir와 scope=long을 함께 설정한다."""
    from tubearchive.app.tui.app import TubeArchiveApp
    from tubearchive.app.tui.widgets.audio_browser import AudioBrowserPane
    from tubearchive.app.tui.widgets.option_panels import OptionsPane

    app = TubeArchiveApp(initial_path=tmp_path)

    async with app.run_test(headless=True, size=(120, 40)):
        pane = app.query_one(PipelinePane)
        options = pane.query_one(OptionsPane)

        pane.on_audio_browser_pane_audio_selected(
            AudioBrowserPane.AudioSelected(tmp_path.resolve(), "long-dir"),
        )

        state = options.collect_state()
        assert state.external_audio_path == ""
        assert state.external_audio_dir == str(tmp_path.resolve())
        assert state.external_audio_scope == "long"


@pytest.mark.asyncio
async def test_pipeline_long_directory_selection_refreshes_analyze_button(
    tmp_path: Path,
) -> None:
    """영상 선택 후 긴 녹음 폴더를 고르면 사전 분석 버튼이 활성화된다."""
    from unittest.mock import patch

    from textual.widgets import Button

    from tubearchive.app.tui.app import TubeArchiveApp
    from tubearchive.app.tui.widgets.audio_browser import AudioBrowserPane
    from tubearchive.app.tui.widgets.file_browser import FileBrowserPane

    app = TubeArchiveApp(initial_path=tmp_path)

    async with app.run_test(headless=True, size=(120, 40)):
        pane = app.query_one(PipelinePane)
        browser = pane.query_one(FileBrowserPane)
        analyze = pane.query_one("#analyze-button", Button)

        with patch.object(browser, "get_selected_targets", return_value=[tmp_path / "clip.mp4"]):
            pane.on_audio_browser_pane_audio_selected(
                AudioBrowserPane.AudioSelected(tmp_path.resolve(), "long-dir"),
            )

        assert analyze.disabled is False


@pytest.mark.asyncio
async def test_pipeline_audio_browser_directory_selection_updates_options(tmp_path: Path) -> None:
    """후보 폴더 선택은 external_audio_dir에 반영하고 파일 경로를 비운다."""
    from tubearchive.app.tui.app import TubeArchiveApp
    from tubearchive.app.tui.widgets.audio_browser import AudioBrowserPane
    from tubearchive.app.tui.widgets.option_panels import OptionsPane

    old_audio_path = tmp_path / "old.wav"
    app = TubeArchiveApp(initial_path=tmp_path)

    async with app.run_test(headless=True, size=(120, 40)):
        pane = app.query_one(PipelinePane)
        options = pane.query_one(OptionsPane)
        options.set_field_value("external_audio_path", str(old_audio_path))
        options.set_field_value("external_audio_scope", "long")

        pane.on_audio_browser_pane_audio_selected(
            AudioBrowserPane.AudioSelected(tmp_path.resolve(), "dir"),
        )

        state = options.collect_state()
        assert state.external_audio_path == ""
        assert state.external_audio_dir == str(tmp_path.resolve())
        assert state.external_audio_scope == "single"


@pytest.mark.asyncio
async def test_options_pane_preserves_zero_float_value() -> None:
    """input_float 필드에 0.0을 설정해도 빈 문자열로 손실하지 않는다."""
    from tubearchive.app.tui.app import TubeArchiveApp
    from tubearchive.app.tui.widgets.option_panels import OptionsPane

    app = TubeArchiveApp()

    async with app.run_test(headless=True, size=(120, 40)):
        options = app.query_one(OptionsPane)
        options.set_field_value("camera_audio_volume", 0.0)

        state = options.collect_state()

    assert state.camera_audio_volume == 0.0


# ---------------------------------------------------------------------------
# Notifier 조건부 생성 경로 테스트
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_launch_pipeline_creates_notifier_when_notify_enabled() -> None:
    """notify=True이고 Notifier 생성 성공 시 notifier 인스턴스가 worker에 전달된다."""
    from unittest.mock import MagicMock, patch

    from tubearchive.app.tui.app import TubeArchiveApp
    from tubearchive.app.tui.widgets.file_browser import FileBrowserPane
    from tubearchive.app.tui.widgets.option_panels import OptionsPane
    from tubearchive.config import AppConfig

    selected = AppConfig()
    app = TubeArchiveApp(config=selected)
    async with app.run_test(headless=True, size=(120, 40)):
        pane = app.query_one(PipelinePane)
        browser = pane.query_one(FileBrowserPane)
        options = pane.query_one(OptionsPane)

        mock_validated_args = MagicMock()
        mock_validated_args.notify = True
        mock_notifier = MagicMock()
        captured: list[object] = []

        def fake_worker(validated_args: object, notifier: object) -> None:
            captured.append(notifier)

        with (
            patch(
                "tubearchive.app.tui.bridge.build_validated_args",
                return_value=mock_validated_args,
            ),
            patch(
                "tubearchive.infra.notification.notifier.Notifier",
                return_value=mock_notifier,
            ) as create_notifier,
            patch("tubearchive.config.load_config", return_value=MagicMock()) as reload_config,
            patch.object(options, "collect_state", return_value=MagicMock()),
            patch.object(browser, "get_selected_targets", return_value=[Path("/tmp/a.mp4")]),
            patch.object(pane, "_run_pipeline_worker", side_effect=fake_worker),
            patch.object(pane, "_show_progress_view"),
        ):
            pane._launch_pipeline()

        assert len(captured) == 1
        # notifier가 None이 아닌 값(mock)으로 전달됐다
        assert captured[0] is mock_notifier
        create_notifier.assert_called_once_with(selected.notification)
        reload_config.assert_not_called()


@pytest.mark.asyncio
async def test_launch_pipeline_falls_back_to_none_notifier_on_error() -> None:
    """Notifier 생성 실패 시 notifier=None으로 폴백하고 경고 로그를 남긴다."""
    import logging
    from unittest.mock import MagicMock, patch

    from tubearchive.app.tui.app import TubeArchiveApp
    from tubearchive.app.tui.widgets.file_browser import FileBrowserPane
    from tubearchive.app.tui.widgets.option_panels import OptionsPane

    app = TubeArchiveApp()
    async with app.run_test(headless=True, size=(120, 40)):
        pane = app.query_one(PipelinePane)
        browser = pane.query_one(FileBrowserPane)
        options = pane.query_one(OptionsPane)

        mock_validated_args = MagicMock()
        mock_validated_args.notify = True
        captured: list[object] = []

        def fake_worker(validated_args: object, notifier: object) -> None:
            captured.append(notifier)

        with (
            patch(
                "tubearchive.app.tui.bridge.build_validated_args",
                return_value=mock_validated_args,
            ),
            patch(
                "tubearchive.infra.notification.notifier.Notifier",
                side_effect=RuntimeError("config error"),
            ),
            patch("tubearchive.config.load_config", return_value=MagicMock()),
            patch.object(options, "collect_state", return_value=MagicMock()),
            patch.object(browser, "get_selected_targets", return_value=[Path("/tmp/a.mp4")]),
            patch.object(pane, "_run_pipeline_worker", side_effect=fake_worker),
            patch.object(pane, "_show_progress_view"),
            patch.object(
                logging.getLogger("tubearchive.app.tui.screens.pipeline"),
                "warning",
            ) as mock_warn,
        ):
            pane._launch_pipeline()

        assert len(captured) == 1
        assert captured[0] is None
        mock_warn.assert_called_once()
        args = mock_warn.call_args[0]
        assert "Notifier" in args[0]
