"""진행 화면 선택과 비대화형 실행 계약."""

from pathlib import Path
from unittest.mock import patch

import pytest

from tubearchive.app.cli.context import (
    FileDoneEvent,
    FileProgressEvent,
    FileStartEvent,
    StageEvent,
)
from tubearchive.app.cli.main import main
from tubearchive.shared.progress import ProgressInfo


@pytest.mark.parametrize("options", [["--tui"], ["--progress", "tui"], []])
def test_dashboard_opens_selection_without_starting_pipeline(
    tmp_path: Path, options: list[str]
) -> None:
    config = tmp_path / "config.toml"
    configured = "simple" if options else "tui"
    config.write_text(f'[general]\nprogress = "{configured}"\n')
    with (
        patch("sys.argv", ["tubearchive", *options, str(tmp_path), "--config", str(config)]),
        patch("sys.stdin.isatty", return_value=True),
        patch("sys.stdout.isatty", return_value=True),
        patch("sys.stderr.isatty", return_value=True),
        patch("tubearchive.app.tui.launch_tui") as launch,
        patch("tubearchive.app.cli.main.run_pipeline") as run,
    ):
        main()
    launch.assert_called_once()
    assert launch.call_args.kwargs["initial_path"] == str(tmp_path)
    assert launch.call_args.kwargs["config"].general.progress == configured
    run.assert_not_called()


@pytest.mark.parametrize(
    "options",
    [
        ["--tui", "--upload"],
        ["--tui", "-oexport.mp4"],
        ["--tui", "-vj2"],
        ["--progress", "tui", "first", "second"],
        ["--tui", "--progress", "simple"],
        ["--tui", "--dry-run"],
        ["--progress", "other"],
    ],
)
def test_invalid_modes_do_not_ignore_other_arguments(options: list[str]) -> None:
    with (
        patch("sys.argv", ["tubearchive", *options]),
        patch("sys.stdin.isatty", return_value=True),
        patch("sys.stdout.isatty", return_value=True),
        patch("sys.stderr.isatty", return_value=True),
        patch("tubearchive.app.tui.launch_tui") as launch,
        patch("tubearchive.app.cli.main.run_pipeline") as run,
        pytest.raises(SystemExit) as error,
    ):
        main()
    assert error.value.code == 2
    launch.assert_not_called()
    run.assert_not_called()


@pytest.mark.parametrize("redirect", ["stdin", "stdout", "stderr"])
def test_explicit_dashboard_cannot_start_unattended(capsys, redirect: str) -> None:
    with (
        patch("sys.argv", ["tubearchive", "--tui"]),
        patch("sys.stdin.isatty", return_value=redirect != "stdin"),
        patch("sys.stdout.isatty", return_value=redirect != "stdout"),
        patch("sys.stderr.isatty", return_value=redirect != "stderr"),
        patch("tubearchive.app.tui.launch_tui") as launch,
        patch("tubearchive.app.cli.main.run_pipeline") as run,
        pytest.raises(SystemExit) as error,
    ):
        main()
    assert error.value.code == 2
    assert "터미널" in capsys.readouterr().err
    launch.assert_not_called()
    run.assert_not_called()


@pytest.mark.parametrize(
    ("mode", "options", "tty"),
    [
        ("tui", ["--progress", "simple"], True),
        ("tui", ["-j2"], True),
        ("tui", [], False),
        ("rich", [], False),
        ("simple", ["--progress", "rich"], False),
    ],
)
def test_plain_output_for_override_or_redirect(
    tmp_path: Path, mode: str, options: list[str], tty: bool, capsys
) -> None:
    config = tmp_path / "config.toml"
    config.write_text(f'[general]\nprogress = "{mode}"\n')
    video = tmp_path / "clip.mp4"
    video.touch()
    with (
        patch("sys.argv", ["tubearchive", *options, str(video), "--config", str(config)]),
        patch("sys.stdin.isatty", return_value=tty),
        patch("sys.stdout.isatty", return_value=tty),
        patch("sys.stderr.isatty", return_value=tty),
        patch("tubearchive.app.tui.launch_tui") as launch,
        patch("tubearchive.app.cli.main.run_pipeline", return_value=video) as run,
    ):
        main()
    launch.assert_not_called()
    assert run.call_args.kwargs["context"].on_progress is None
    captured = capsys.readouterr()
    assert "완료" in captured.out and "\x1b[" not in captured.err + captured.out


@pytest.mark.parametrize("options", [[], ["--progress", "rich"]])
def test_rich_displays_concurrent_files_and_failure(
    tmp_path: Path, options: list[str], capsys, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TERM", "xterm-256color")
    config = tmp_path / "config.toml"
    configured = "simple" if options else "rich"
    config.write_text(f'[general]\nprogress = "{configured}"\n')
    video = tmp_path / "clip.mp4"
    video.touch()

    def render(*args, context, **kwargs):
        emit = context.on_progress
        emit(StageEvent("scan", "running"))
        emit(StageEvent("scan", "done"))
        emit(StageEvent("transcode", "running"))
        emit(FileStartEvent("[a].mp4", 0, 2))
        emit(FileStartEvent("b.mp4", 1, 2))
        emit(FileProgressEvent("[a].mp4", 0, ProgressInfo(50, 5, 10, 24.0)))
        emit(FileDoneEvent("b.mp4", 1, True))
        emit(FileDoneEvent("[a].mp4", 0, False))
        emit(StageEvent("transcode", "failed"))
        raise RuntimeError("변환 중단")

    with (
        patch("sys.argv", ["tubearchive", *options, str(video), "--config", str(config)]),
        patch("sys.stdout.isatty", return_value=True),
        patch("sys.stderr.isatty", return_value=True),
        patch("tubearchive.app.cli.main.run_pipeline", side_effect=render),
        pytest.raises(SystemExit) as error,
    ):
        main()
    assert error.value.code == 1
    captured = capsys.readouterr()
    assert "완료!" not in captured.out
    assert "스캔" in captured.err
    assert "변환" in captured.err and "실패" in captured.err
    assert "[a].mp4" in captured.err and "1/2" in captured.err


def test_configured_watch_takes_priority_over_default_dashboard(tmp_path: Path) -> None:
    config = tmp_path / "config.toml"
    config.write_text(f"[general]\nprogress = 'tui'\n[watch]\npaths = ['{tmp_path}']\n")
    with (
        patch.dict("os.environ"),
        patch("sys.argv", ["tubearchive", "--config", str(config)]),
        patch("sys.stdin.isatty", return_value=True),
        patch("sys.stdout.isatty", return_value=True),
        patch("sys.stderr.isatty", return_value=True),
        patch("tubearchive.app.tui.launch_tui") as launch,
        patch("tubearchive.app.cli.main._run_watch_mode") as watch,
    ):
        main()
    launch.assert_not_called()
    watch.assert_called_once()


def test_upload_elapsed_starts_after_merge() -> None:
    from io import StringIO

    from rich.console import Console

    from tubearchive.app.cli.progress import cli_progress

    seconds = 0.0
    text = StringIO()
    console = Console(file=text, get_time=lambda: seconds, width=100)
    with (
        patch("sys.stdout.isatty", return_value=True),
        patch("sys.stderr.isatty", return_value=True),
        patch("rich.console.Console", return_value=console),
        cli_progress("rich") as report,
    ):
        assert report is not None
        report(StageEvent("merge", "running"))
        seconds = 5
        report(StageEvent("merge", "done"))
        report(StageEvent("upload", "running"))
        seconds = 10
        report(StageEvent("upload", "running", 100))
        seconds = 12
        report(StageEvent("upload", "running", 0))
        seconds = 92
        report(StageEvent("upload", "done"))
    assert "0:01:27" in text.getvalue()


@pytest.mark.parametrize("prompt", ["reorder", "delete", "playlist", "warning"])
def test_rich_returns_terminal_to_prompt_and_resumes(
    tmp_path: Path, prompt: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sys
    from subprocess import CompletedProcess

    from tubearchive.app.cli import upload
    from tubearchive.app.cli.main import safe_input
    from tubearchive.app.cli.pipeline import _apply_ordering, _prompt_archive_delete_confirmation
    from tubearchive.app.cli.progress import cli_progress
    from tubearchive.app.cli.validators import ValidatedArgs
    from tubearchive.domain.media.scanner import scan_videos

    video = tmp_path / "clip.mp4"
    video.touch()
    videos = scan_videos([video])
    options = ValidatedArgs(
        targets=[video],
        output=None,
        output_dir=None,
        no_resume=True,
        keep_temp=False,
        dry_run=False,
        reorder=True,
    )
    monkeypatch.setenv("TERM", "xterm-256color")
    stdout, stderr = sys.stdout, sys.stderr
    with (
        patch("sys.stdout.isatty", return_value=True),
        patch("sys.stderr.isatty", return_value=True),
        cli_progress("rich") as report,
    ):
        assert report is not None
        report(StageEvent("scan", "running"))
        streams = []

        def read(*args, **kwargs):
            streams.append((sys.stdout, sys.stderr))
            if prompt == "playlist":
                return []
            return "n" if prompt == "delete" else CompletedProcess([], 0, "done")

        with (
            patch("subprocess.run", side_effect=read),
            patch("builtins.input", side_effect=read),
            patch("tubearchive.infra.youtube.auth.get_authenticated_service"),
            patch("tubearchive.infra.youtube.playlist.list_playlists", return_value=[]),
            patch(
                "tubearchive.infra.youtube.playlist.select_playlist_interactive", side_effect=read
            ),
        ):
            if prompt == "reorder":
                assert _apply_ordering(videos, options) == videos
            elif prompt == "delete":
                assert not _prompt_archive_delete_confirmation(1)
            elif prompt == "playlist":
                upload.resolve_playlist_ids([""])
            else:
                assert safe_input("계속? ") == "done"

        assert streams == [(stdout, stderr)]
        assert sys.stdout is not stdout and sys.stderr is not stderr
        report(StageEvent("scan", "done"))
    assert sys.stdout is stdout and sys.stderr is stderr
