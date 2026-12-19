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
        patch("tubearchive.app.tui.launch_tui") as launch,
        patch("tubearchive.app.cli.main.run_pipeline") as run,
        pytest.raises(SystemExit) as error,
    ):
        main()
    assert error.value.code == 2
    launch.assert_not_called()
    run.assert_not_called()


def test_explicit_dashboard_cannot_start_unattended(capsys) -> None:
    with (
        patch("sys.argv", ["tubearchive", "--tui"]),
        patch("sys.stdin.isatty", return_value=False),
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
