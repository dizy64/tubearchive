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


@pytest.mark.asyncio
async def test_single_upload_preserves_zero_fade_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tubearchive.app.cli.validators import direct_upload_if_single
    from tubearchive.app.tui.app import TubeArchiveApp
    from tubearchive.app.tui.bridge import build_validated_args
    from tubearchive.app.tui.widgets.option_panels import OptionsPane

    monkeypatch.setenv("TUBEARCHIVE_FADE_DURATION", "0")
    monkeypatch.delenv("TUBEARCHIVE_CODEC", raising=False)
    app = TubeArchiveApp(initial_path=tmp_path)
    async with app.run_test(headless=True, size=(120, 40)):
        options = app.query_one(OptionsPane)
        options.set_field_value("upload", True)
        args = build_validated_args([tmp_path / "clip.mp4"], options.collect_state())

    assert args.fade_duration == 0
    assert direct_upload_if_single(args)


@pytest.mark.asyncio
@pytest.mark.parametrize("value", ["abc", ""])
async def test_single_upload_rejects_invalid_fade_before_worker(tmp_path: Path, value: str) -> None:
    from unittest.mock import patch

    from textual.widgets import Label

    from tubearchive.app.tui.app import TubeArchiveApp
    from tubearchive.app.tui.widgets.file_browser import FileBrowserPane
    from tubearchive.app.tui.widgets.option_panels import OptionsPane

    app = TubeArchiveApp(initial_path=tmp_path)
    async with app.run_test(headless=True, size=(120, 40)):
        pane = app.query_one(PipelinePane)
        browser = pane.query_one(FileBrowserPane)
        options = pane.query_one(OptionsPane)
        options.set_field_value("upload", True)
        options.set_field_value("fade_duration", value)
        with (
            patch.object(browser, "get_selected_targets", return_value=[tmp_path / "clip.mp4"]),
            patch.object(pane, "_run_pipeline_worker") as worker,
        ):
            pane._refresh_run_button()
            pane._launch_pipeline()
        worker.assert_not_called()
        assert "페이드" in str(pane.query_one("#pipeline-status", Label).render())


@pytest.mark.asyncio
async def test_single_upload_passes_device_luts_for_auto_lut(tmp_path: Path) -> None:
    """파일이 없는 매핑도 기기 확인 후 누락을 감지할 수 있도록 전달한다."""
    from unittest.mock import patch

    from tubearchive.app.tui.app import TubeArchiveApp
    from tubearchive.app.tui.widgets.file_browser import FileBrowserPane
    from tubearchive.app.tui.widgets.option_panels import OptionsPane
    from tubearchive.config import AppConfig, ColorGradingConfig

    device_luts = {"nikon": str(tmp_path / "missing.cube")}
    config = AppConfig(color_grading=ColorGradingConfig(device_luts=device_luts))
    app = TubeArchiveApp(initial_path=tmp_path, config=config)
    async with app.run_test(headless=True, size=(120, 40)):
        pane = app.query_one(PipelinePane)
        browser = pane.query_one(FileBrowserPane)
        options = pane.query_one(OptionsPane)
        options.set_field_value("upload", True)
        options.set_field_value("auto_lut", True)
        with (
            patch.object(browser, "get_selected_targets", return_value=[tmp_path / "clip.mp4"]),
            patch.object(pane, "_run_pipeline_worker") as worker,
        ):
            pane._launch_pipeline()
        args = worker.call_args.args[0]
        assert args.auto_lut
        assert args.device_luts == device_luts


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


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["done", "cancelled", "failed"])
async def test_pipeline_worker_finishes_only_after_selected_upload(
    tmp_path: Path, outcome: str
) -> None:
    from unittest.mock import patch

    from textual.widgets import Label

    from tubearchive.app.cli.context import PipelineCancelledError
    from tubearchive.app.tui.app import TubeArchiveApp
    from tubearchive.app.tui.bridge import build_validated_args
    from tubearchive.app.tui.models import TuiOptionState

    source = tmp_path / "input.mov"
    output = tmp_path / "movie.mp4"
    source.touch()
    state = TuiOptionState(upload=True, upload_privacy="private")
    options = build_validated_args([source], state)

    def produce(*args, context, **kwargs):
        context.merge_job_id = 91
        return output

    def send(path, opts, **kwargs):
        assert path == output and opts.upload_privacy == "private"
        assert kwargs["merge_job_id"] == 91
        if outcome == "cancelled":
            raise PipelineCancelledError("취소")
        if outcome == "failed":
            raise RuntimeError("전송 실패")
        return ["new-id"]

    app = TubeArchiveApp(initial_path=source)
    async with app.run_test(size=(120, 40)) as pilot:
        pane = app.query_one(PipelinePane)
        with (
            patch("tubearchive.app.tui.screens.pipeline.run_pipeline", side_effect=produce),
            patch("tubearchive.app.cli.main._upload_after_pipeline", side_effect=send) as upload,
        ):
            pane._show_progress_view()
            await pane._run_pipeline_worker(options, None).wait()
            await pilot.pause()
        upload.assert_called_once()
        status = str(pane.query_one("#pipeline-status", Label).render())
        assert {"cancelled": "취소", "failed": "전송 실패", "done": "완료"}[outcome] in status
        assert ("완료" in status) == (outcome == "done")


@pytest.mark.asyncio
@pytest.mark.parametrize("quit_key", [True, False])
async def test_pipeline_cancel_button_stops_before_upload(tmp_path: Path, quit_key: bool) -> None:
    import asyncio
    from threading import Event
    from unittest.mock import patch

    from textual.widgets import Label

    from tubearchive.app.tui.app import TubeArchiveApp
    from tubearchive.app.tui.bridge import build_validated_args
    from tubearchive.app.tui.models import TuiOptionState

    source = tmp_path / "sample.mov"
    source.touch()
    args = build_validated_args([source], TuiOptionState(upload=True))
    started, resume = Event(), Event()

    def run(*args, context, **kwargs):
        with context.stage("transcode"):
            started.set()
            assert resume.wait(timeout=5)
        return source

    app = TubeArchiveApp(initial_path=source)
    async with app.run_test(size=(110, 34)) as pilot, asyncio.timeout(10):
        pane = app.query_one(PipelinePane)
        with (
            patch("tubearchive.app.tui.screens.pipeline.run_pipeline", side_effect=run),
            patch("tubearchive.app.cli.main._upload_after_pipeline") as upload,
        ):
            pane._pipeline_active = True
            pane._show_progress_view()
            worker = pane._run_pipeline_worker(args, None)
            try:
                assert await asyncio.to_thread(started.wait, 3)
                if quit_key:
                    await pilot.press("q")
                else:
                    await pilot.click("#run-button")
            finally:
                resume.set()
            await worker.wait()
            await pilot.pause()
            upload.assert_not_called()
        assert "취소" in str(pane.query_one("#pipeline-status", Label).render())


@pytest.mark.asyncio
async def test_upload_warning_uses_modal_and_escape_cancels(tmp_path: Path) -> None:
    import asyncio
    from unittest.mock import patch

    from textual.widgets import Label

    from tubearchive.app.tui.app import TubeArchiveApp
    from tubearchive.app.tui.bridge import build_validated_args
    from tubearchive.app.tui.models import TuiOptionState
    from tubearchive.app.tui.screens.pipeline import _PipelinePrompt

    source = tmp_path / "clip.mov"
    source.touch()
    args = build_validated_args([source], TuiOptionState(upload=True))
    app = TubeArchiveApp(initial_path=source)
    async with app.run_test(size=(110, 34)) as pilot, asyncio.timeout(10):
        pane = app.query_one(PipelinePane)
        with (
            patch("tubearchive.app.tui.screens.pipeline.run_pipeline", return_value=source),
            patch("tubearchive.infra.youtube.uploader.validate_upload") as validate,
            patch("tubearchive.infra.youtube.auth.check_auth_status") as auth,
            patch("tubearchive.app.cli.main.safe_input", side_effect=AssertionError),
        ):
            validate.return_value.warnings = ["확인 필요"]
            validate.return_value.get_summary.return_value = "업로드 크기 확인"
            pane._show_progress_view()
            worker = pane._run_pipeline_worker(args, None)
            for _ in range(20):
                await pilot.pause(0.05)
                if isinstance(app.screen, _PipelinePrompt) or worker.is_finished:
                    break
            assert isinstance(app.screen, _PipelinePrompt)
            assert "YouTube" in app.screen.message
            await pilot.press("y", "enter")
            for _ in range(20):
                await pilot.pause(0.05)
                if isinstance(app.screen, _PipelinePrompt) or worker.is_finished:
                    break
            assert isinstance(app.screen, _PipelinePrompt)
            assert "업로드 크기 확인" in app.screen.message
            await pilot.press("escape")
            await worker.wait()
            auth.assert_not_called()
        assert "취소" in str(pane.query_one("#pipeline-status", Label).render())


@pytest.mark.asyncio
@pytest.mark.parametrize("dry_run", [True, False])
async def test_plan_or_analysis_never_uploads(tmp_path: Path, dry_run: bool) -> None:
    from unittest.mock import patch

    from tubearchive.app.tui.app import TubeArchiveApp
    from tubearchive.app.tui.bridge import build_validated_args
    from tubearchive.app.tui.models import TuiOptionState
    from tubearchive.app.tui.widgets.file_progress_panel import FileProgressPanel

    source = tmp_path / "original.mp4"
    source.touch()
    state = TuiOptionState(upload=True, dry_run=dry_run, detect_silence=not dry_run)
    args = build_validated_args([source], state)
    app = TubeArchiveApp(initial_path=source)
    async with app.run_test(size=(110, 34)):
        pane = app.query_one(PipelinePane)
        pane._show_progress_view()
        pane.query_one(FileProgressPanel).start(upload=True)
        with (
            patch("tubearchive.app.cli.pipeline._cmd_dry_run") as plan,
            patch("tubearchive.app.cli.pipeline._scan_inputs", return_value=([source], None)),
            patch("tubearchive.app.cli.pipeline._detect_silence_only") as analyze,
            patch("tubearchive.app.cli.pipeline._prepare_video_assembly") as prepare,
            patch("tubearchive.app.tui.screens.pipeline.upload_pipeline_output") as upload,
        ):
            await pane._run_pipeline_worker(args, None).wait()
        assert plan.called is dry_run
        assert analyze.called is (not dry_run)
        prepare.assert_not_called()
        upload.assert_not_called()
        assert "업로드 생략" in str(pane.query_one("#fp-stages").render())


@pytest.mark.asyncio
async def test_rerun_returns_to_options_before_submitting_again(tmp_path: Path) -> None:
    from unittest.mock import patch

    from tubearchive.app.tui.app import TubeArchiveApp

    app = TubeArchiveApp(initial_path=tmp_path)
    async with app.run_test(size=(110, 34)) as pilot:
        pane = app.query_one(PipelinePane)
        pane._show_progress_view()
        pane._on_pipeline_done(tmp_path / "output.mp4")
        with patch.object(pane, "_launch_pipeline") as launch:
            await pilot.click("#run-button")
            launch.assert_not_called()
        assert pane.query_one("#pipeline-body").display
        assert not pane.query_one("#pipeline-progress").display


@pytest.mark.asyncio
async def test_pipeline_prompt_scrolls_without_hiding_input() -> None:
    from textual.app import App
    from textual.containers import VerticalScroll
    from textual.widgets import Input, Label

    from tubearchive.app.tui.screens.pipeline import _PipelinePrompt

    app = App()
    async with app.run_test(size=(80, 24)) as pilot:
        answers = []
        names = "\n".join(f"{i}. {'A' * 69}{i}.mov" for i in range(1, 21))
        form = _PipelinePrompt(names)
        await app.push_screen(form, answers.append)
        await pilot.pause()
        listing = form.query_one(VerticalScroll)
        field = form.query_one(Input)
        assert field.has_focus and field.region.bottom <= 24
        await pilot.press("d", "o", "tab", "end")
        assert listing.scroll_y > 0
        assert form.query_one(Label).region.height >= 2 * len(names.splitlines())
        await pilot.press("tab", "n", "e", "enter")
        assert answers == ["done"]
