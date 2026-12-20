"""Pipeline 탭 화면.

파일 선택 + 옵션 패널로 구성된 파이프라인 실행 화면.
실행 시 ``@work(thread=True)`` 로 동기 ``run_pipeline()`` 을 백그라운드에서 처리하고
``app.call_from_thread()`` 로 TUI를 안전하게 갱신한다.
"""

from __future__ import annotations

import io
import logging
import shutil
from collections.abc import Callable
from pathlib import Path
from threading import Event
from typing import ClassVar

from rich.markup import escape
from textual import work
from textual.app import ComposeResult
from textual.binding import BindingType
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widget import Widget
from textual.widgets import Button, Input, Label

from tubearchive.app.cli.context import PipelineCancelledError, PipelineContext, ProgressEvent
from tubearchive.app.cli.main import upload_pipeline_output
from tubearchive.app.cli.pipeline import run_pipeline
from tubearchive.app.cli.validators import ValidatedArgs
from tubearchive.app.tui.models import TuiOptionState
from tubearchive.app.tui.widgets.audio_analysis_panel import AudioAnalysisPanel
from tubearchive.app.tui.widgets.audio_browser import AudioBrowserPane
from tubearchive.app.tui.widgets.file_browser import FileBrowserPane
from tubearchive.app.tui.widgets.file_progress_panel import FileProgressPanel
from tubearchive.app.tui.widgets.option_panels import OptionsPane
from tubearchive.domain.services.external_audio import analyze_long_audio_segments
from tubearchive.infra.notification.notifier import Notifier

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# stdout/stderr 인터셉터
# ---------------------------------------------------------------------------


class _TuiWriter(io.TextIOBase):
    """print() 출력을 줄 단위로 캡처해 콜백으로 전달하는 writer."""

    def __init__(self, callback: Callable[[str], None]) -> None:
        super().__init__()
        self._callback = callback
        self._buf: str = ""

    def write(self, s: str) -> int:
        self._buf += s
        while "\n" in self._buf:
            line, self._buf = self._buf.split("\n", 1)
            stripped = line.rstrip()
            if stripped:
                self._callback(stripped)
        return len(s)

    def flush(self) -> None:
        if self._buf.strip():
            self._callback(self._buf.strip())
            self._buf = ""


class _TuiLogHandler(logging.Handler):
    """logging 출력을 TUI 로그 패널로 전달하는 핸들러."""

    def __init__(self, callback: Callable[[str], None]) -> None:
        super().__init__()
        self._callback = callback
        self.setFormatter(logging.Formatter("%(levelname)s  %(message)s"))

    def emit(self, record: logging.LogRecord) -> None:
        try:
            msg = self.format(record)
            self._callback(msg)
        except Exception:
            self.handleError(record)


# ---------------------------------------------------------------------------
# PipelinePane
# ---------------------------------------------------------------------------


class _PipelinePrompt(ModalScreen[str | None]):
    """실행 중 정렬 명령과 확인 응답을 화면에서 받는다."""

    DEFAULT_CSS = """
    _PipelinePrompt { align: center middle; }
    _PipelinePrompt > Vertical {
        width: 72; max-width: 98%; height: auto; max-height: 90%;
        border: round $accent; background: $surface; padding: 1 2; overflow-y: auto;
    }
    _PipelinePrompt VerticalScroll { height: auto; max-height: 50vh; }
    _PipelinePrompt Label { width: 1fr; }
    """
    AUTO_FOCUS = "Input"
    BINDINGS: ClassVar[list[BindingType]] = [("escape", "cancel", "취소")]

    def __init__(self, message: str) -> None:
        super().__init__()
        self.message = message

    def compose(self) -> ComposeResult:
        with Vertical():
            with VerticalScroll():
                yield Label(self.message, markup=False)
            yield Input(placeholder="입력 후 Enter · Esc로 작업 취소", select_on_focus=False)

    def on_input_submitted(self, event: Input.Submitted) -> None:
        self.dismiss(event.value.strip())

    def action_cancel(self) -> None:
        self.dismiss(None)


class PipelinePane(Widget):
    """파이프라인 실행 패널.

    - 좌측(40%): 파일 브라우저 (DirectoryTree + 선택 경로)
    - 우측(60%): 옵션 패널 (카테고리별 Collapsible)
    - 하단: Run 버튼 + 상태 메시지

    실행 버튼을 누르면 옵션 뷰가 FileProgressPanel 로 전환되고,
    처리 결과를 확인한 뒤 다시 실행 버튼으로 옵션 뷰에 복귀한다.
    """

    DEFAULT_CSS = """
    PipelinePane {
        height: 1fr;
    }
    #pipeline-body {
        height: 1fr;
        overflow: hidden;
    }
    #pipeline-progress {
        height: 1fr;
        display: none;
    }
    #pipeline-footer {
        height: auto;
        border-top: solid $accent;
        padding: 0 2;
    }
    #run-button {
        margin-right: 1;
    }
    #analyze-button {
        margin-right: 2;
    }
    #pipeline-status {
        color: $text-muted;
    }
    #pipeline-right {
        width: 1fr;
        height: 1fr;
        overflow: hidden;
    }
    """

    def __init__(
        self,
        initial_path: Path | None = None,
        initial_state: TuiOptionState | None = None,
    ) -> None:
        super().__init__()
        self.initial_path = initial_path
        self._initial_state = initial_state
        self._pipeline_active: bool = False
        self._cancel = Event()

    def compose(self) -> ComposeResult:
        with Vertical():
            with Horizontal(id="pipeline-body"):
                yield FileBrowserPane(initial_path=self.initial_path)
                with Vertical(id="pipeline-right"):
                    yield OptionsPane(
                        initial_state=self._initial_state,
                        initial_path=self.initial_path,
                    )
            yield FileProgressPanel(id="pipeline-progress")
            with Horizontal(id="pipeline-footer"):
                yield Button("실행", id="run-button", variant="primary", disabled=True)
                yield Button(
                    "사전 분석",
                    id="analyze-button",
                    variant="default",
                    disabled=True,
                )
                yield Label(
                    "파일을 선택한 후 실행 버튼을 누르세요.",
                    id="pipeline-status",
                )

    def on_mount(self) -> None:
        browser = self.query_one(FileBrowserPane)
        self.watch(browser, "target_count", self._on_target_count_changed)
        self._refresh_run_button()

    def _on_target_count_changed(self, count: int) -> None:
        """FileBrowserPane.target_count 변경 시 실행 버튼 갱신."""
        self._refresh_run_button()

    # ------------------------------------------------------------------
    # 프리셋 메시지 이벤트
    # ------------------------------------------------------------------

    def on_options_pane_preset_action(self, event: OptionsPane.PresetAction) -> None:
        """OptionsPane 프리셋 버튼 → 앱 레벨 액션으로 위임한다."""
        from tubearchive.app.tui.app import TubeArchiveApp

        app = self.app
        if not isinstance(app, TubeArchiveApp):
            return
        if event.action == "preset-save":
            app.action_save_preset()
        elif event.action == "preset-load":
            app.action_load_preset()
        elif event.action == "preset-save-defaults":
            app.action_save_defaults()

    def on_audio_browser_pane_audio_selected(
        self,
        event: AudioBrowserPane.AudioSelected,
    ) -> None:
        """AudioBrowserPane 선택값을 옵션 패널에 반영한다."""
        options = self.query_one(OptionsPane)
        if event.target == "single":
            options.set_field_value("external_audio_path", str(event.path))
            options.set_field_value("external_audio_dir", "")
            options.set_field_value("external_audio_scope", "single")
            message = f"외부 오디오 파일 적용: {event.path.name}"
        elif event.target == "long":
            options.set_field_value("external_audio_path", str(event.path))
            options.set_field_value("external_audio_dir", "")
            options.set_field_value("external_audio_scope", "long")
            options.set_field_value("sync_audio_clap", False)
            message = f"긴 외부 녹음 적용: {event.path.name}"
        elif event.target == "long-dir":
            options.set_field_value("external_audio_path", "")
            options.set_field_value("external_audio_dir", str(event.path))
            options.set_field_value("external_audio_scope", "long")
            message = f"긴 외부 오디오 폴더 적용: {event.path.name}"
        else:
            options.set_field_value("external_audio_path", "")
            options.set_field_value("external_audio_dir", str(event.path))
            options.set_field_value("external_audio_scope", "single")
            message = f"외부 오디오 후보 폴더 적용: {event.path}"

        self.query_one("#pipeline-status", Label).update(message)
        self._refresh_analyze_button(self.query_one(FileBrowserPane).get_selected_targets())

    # ------------------------------------------------------------------
    # 버튼 이벤트
    # ------------------------------------------------------------------

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "run-button":
            if self._pipeline_active:
                self.request_cancel()
            elif self.query_one("#pipeline-progress").display:
                self.query_one("#pipeline-progress").display = False
                self.query_one("#pipeline-body").display = True
                event.button.label = "실행"
                self._refresh_run_button()
            else:
                self._launch_pipeline()
        elif event.button.id == "analyze-button":
            self._launch_audio_analysis()

    # ------------------------------------------------------------------
    # 내부 헬퍼
    # ------------------------------------------------------------------

    def _refresh_run_button(self) -> None:
        if self._pipeline_active:
            return
        browser = self.query_one(FileBrowserPane)
        targets = browser.get_selected_targets()
        has_target = bool(targets)
        self.query_one("#run-button", Button).disabled = not has_target
        self._refresh_analyze_button(targets)
        status = self.query_one("#pipeline-status", Label)
        if has_target:
            status.update(f"준비됨 ({len(targets)}개): {escape(str(targets[0]))}")
        else:
            status.update("파일을 선택한 후 실행 버튼을 누르세요.")

    def _refresh_analyze_button(self, targets: list[Path]) -> None:
        """scope=long이고 외부 오디오 디렉토리가 설정된 경우에만 사전 분석 버튼 활성화."""
        options = self.query_one(OptionsPane)
        state = options.collect_state(validate_fade=False)
        can_analyze = (
            bool(targets)
            and state.external_audio_scope == "long"
            and bool(state.external_audio_dir.strip())
            and not self._pipeline_active
        )
        self.query_one("#analyze-button", Button).disabled = not can_analyze

    def request_cancel(self) -> bool:
        if not self._pipeline_active:
            return False
        self._cancel.set()
        self.query_one("#run-button", Button).disabled = True
        self.query_one("#pipeline-status", Label).update(
            "취소 요청됨 · 진행 중인 작업이 끝나면 중단합니다."
        )
        return True

    def _show_progress_view(self) -> None:
        """옵션 뷰 → 진행률 뷰로 전환."""
        self.query_one("#pipeline-body").display = False
        self.query_one("#pipeline-progress").display = True
        self._cancel.clear()
        run = self.query_one("#run-button", Button)
        run.label = "작업 취소"
        run.disabled = False
        self.query_one("#analyze-button", Button).disabled = True

    def _launch_audio_analysis(self) -> None:
        """외부 오디오 사전 분석 worker 실행."""
        from tubearchive.app.cli.pipeline import get_temp_dir

        browser = self.query_one(FileBrowserPane)
        options = self.query_one(OptionsPane)
        targets = browser.get_selected_targets()
        state = options.collect_state(validate_fade=False)
        wav_dir = Path(state.external_audio_dir.strip()).expanduser()
        temp_dir = get_temp_dir()
        # run_pipeline과 동일한 필터를 사전 분석에도 적용해 제외 대상(템플릿/타임랩스 등)이
        # 분석에 포함되지 않도록 한다.
        exclude_patterns = [p.strip() for p in state.exclude_patterns.split(",") if p.strip()]
        include_only_patterns = [
            p.strip() for p in state.include_only_patterns.split(",") if p.strip()
        ]

        status = self.query_one("#pipeline-status", Label)
        status.update("오디오 사전 분석 중…")
        self.query_one("#analyze-button", Button).disabled = True
        self._run_audio_analysis_worker(
            targets,
            wav_dir,
            temp_dir,
            exclude_patterns,
            include_only_patterns,
            state.external_audio_wav_offset,
        )

    @work(thread=True)
    def _run_audio_analysis_worker(
        self,
        targets: list[Path],
        wav_dir: Path,
        temp_dir: Path,
        exclude_patterns: list[str],
        include_only_patterns: list[str],
        wav_start_offset_seconds: float,
    ) -> None:
        """worker 스레드에서 외부 오디오 세그먼트 분석 실행."""
        try:
            segments = analyze_long_audio_segments(
                targets,
                wav_dir,
                temp_dir,
                exclude_patterns=exclude_patterns or None,
                include_only_patterns=include_only_patterns or None,
                wav_start_offset_seconds=wav_start_offset_seconds,
            )
            self.app.call_from_thread(self._on_analysis_done, segments)
        except Exception as exc:
            self.app.call_from_thread(self._on_analysis_error, str(exc))
        finally:
            try:
                shutil.rmtree(temp_dir)
            except FileNotFoundError:
                pass
            except OSError:
                logger.warning(
                    "오디오 사전 분석 임시 디렉터리 정리 실패: %s", temp_dir, exc_info=True
                )

    def _on_analysis_done(self, segments: object) -> None:
        from tubearchive.domain.media.audio_sync import ExternalAudioSegment

        status = self.query_one("#pipeline-status", Label)
        status.update("분석 완료 — 결과를 확인하세요.")
        self._refresh_analyze_button(self.query_one(FileBrowserPane).get_selected_targets())

        if not isinstance(segments, dict):
            return

        typed: dict[Path, ExternalAudioSegment] = {
            k: v for k, v in segments.items() if isinstance(v, ExternalAudioSegment)
        }

        def _apply(result: str | None) -> None:
            if result is not None:
                options = self.query_one(OptionsPane)
                options.set_field_value("external_audio_clip_adjustments_raw", result)
                self.query_one("#pipeline-status", Label).update(f"보정값 적용됨: {result}")

        self.app.push_screen(AudioAnalysisPanel(typed), _apply)

    def _on_analysis_error(self, message: str) -> None:
        self.query_one("#pipeline-status", Label).update(f"[red]분석 오류: {message}[/]")
        self._refresh_analyze_button(self.query_one(FileBrowserPane).get_selected_targets())

    def _launch_pipeline(self) -> None:
        """ValidatedArgs 빌드 → worker 실행."""
        from tubearchive.app.tui.app import TubeArchiveApp
        from tubearchive.app.tui.bridge import build_validated_args

        app = self.app
        config = app.config if isinstance(app, TubeArchiveApp) else None
        browser = self.query_one(FileBrowserPane)
        options = self.query_one(OptionsPane)
        targets = browser.get_selected_targets()

        try:
            state = options.collect_state()
            # YouTube 탭에서 Apply/Save한 값을 파이프라인 상태에 반영
            yt = getattr(app, "_youtube_applied", {})
            if "upload_privacy" in yt:
                state.upload_privacy = str(yt["upload_privacy"])
            if "upload_playlists" in yt:
                state.upload_playlists = list(yt["upload_playlists"])
            validated_args = build_validated_args(
                targets, state, device_luts=config.color_grading.device_luts if config else None
            )
        except ValueError as exc:
            self.query_one("#pipeline-status", Label).update(f"[red]{exc}[/]")
            return

        notifier = None
        if validated_args.notify and config is not None:
            try:
                from tubearchive.infra.notification.notifier import Notifier

                notifier = Notifier(config.notification)
            except Exception as exc:
                logger.warning("Notifier 초기화 실패, 알림 비활성화: %s", exc)

        self._pipeline_active = True
        self._show_progress_view()

        target_label = targets[0].name if targets else "?"
        panel = self.query_one(FileProgressPanel)
        panel.start(f"처리 중: {target_label}", upload=validated_args.upload)
        self.query_one("#pipeline-status", Label).update("실행 중...")

        self._run_pipeline_worker(validated_args, notifier)

    @work(thread=True, exclusive=True)
    def _run_pipeline_worker(
        self, validated_args: ValidatedArgs, notifier: Notifier | None
    ) -> None:
        """worker 스레드에서 run_pipeline() 실행.

        stdout/stderr를 캡처하고 logging 핸들러를 임시 추가해
        모든 출력을 FileProgressPanel.append_log() 로 전달한다.
        PipelineContext.on_progress 콜백으로 파일별 이벤트를 패널에 전달한다.
        """
        import contextlib

        panel = self.query_one(FileProgressPanel)

        def _safe_append(text: str) -> None:
            self.app.call_from_thread(panel.append_log, text)

        def _on_progress(event: ProgressEvent) -> None:
            self.app.call_from_thread(panel.handle_event, event)

        def _prompt(message: str) -> str:
            reply: str | None = self.app.call_from_thread(
                self.app.push_screen_wait, _PipelinePrompt(message)
            )
            if reply is None:
                raise PipelineCancelledError("작업을 취소했습니다.")
            return reply

        writer = _TuiWriter(_safe_append)
        log_handler = _TuiLogHandler(_safe_append)
        context = PipelineContext(
            notifier=notifier, on_progress=_on_progress, cancel_event=self._cancel, prompt=_prompt
        )

        root_logger = logging.getLogger()
        prev_level = root_logger.level
        root_logger.setLevel(logging.INFO)
        root_logger.addHandler(log_handler)
        try:
            with contextlib.redirect_stdout(writer), contextlib.redirect_stderr(writer):
                thumbnails: list[Path] = []
                subtitles: list[Path] = []
                output_path = run_pipeline(
                    validated_args,
                    context=context,
                    generated_thumbnail_paths=thumbnails,
                    generated_subtitle_paths=subtitles,
                )
                if validated_args.upload and output_path != Path():
                    upload_pipeline_output(
                        output_path, validated_args, context, thumbnails, subtitles
                    )
            self.app.call_from_thread(self._on_pipeline_done, output_path)
        except PipelineCancelledError, KeyboardInterrupt:
            self.app.call_from_thread(self._on_pipeline_cancelled)
        except Exception as exc:
            self.app.call_from_thread(self._on_pipeline_error, str(exc))
        finally:
            root_logger.removeHandler(log_handler)
            root_logger.setLevel(prev_level)

    # ------------------------------------------------------------------
    # 완료/오류 콜백 (call_from_thread 경유, 메인 스레드)
    # ------------------------------------------------------------------

    def _reset_after_pipeline(self) -> None:
        """파이프라인 완료/오류 후 공통 상태 초기화."""
        self._pipeline_active = False
        btn = self.query_one("#run-button", Button)
        btn.label = "다시 실행"
        btn.disabled = False

    def _on_pipeline_done(self, output_path: Path) -> None:
        panel = self.query_one(FileProgressPanel)
        output_str = str(output_path) if output_path != Path() else "실행 계획 또는 분석"
        panel.finish(output_str)
        self.query_one("#pipeline-status", Label).update(f"완료: {escape(output_str)}")
        self._reset_after_pipeline()

    def _on_pipeline_cancelled(self) -> None:
        self.query_one(FileProgressPanel).cancel()
        self.query_one("#pipeline-status", Label).update("작업 취소됨")
        self._reset_after_pipeline()

    def _on_pipeline_error(self, message: str) -> None:
        panel = self.query_one(FileProgressPanel)
        panel.error(message)
        self.query_one("#pipeline-status", Label).update(f"[red]오류: {escape(message)}[/]")
        self._reset_after_pipeline()
