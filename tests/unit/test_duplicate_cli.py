"""중복 확인과 자동 제외 CLI의 실행 경계."""

import os
import sqlite3
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import pytest

from tubearchive.app.cli.main import main
from tubearchive.domain.media.fingerprint import Fingerprint
from tubearchive.infra.db.repository import TranscodingJobRepository
from tubearchive.infra.db.schema import init_database


@pytest.fixture
def source(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    for name in list(os.environ):
        if name.startswith("TUBEARCHIVE_"):
            monkeypatch.delenv(name)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("TUBEARCHIVE_DB_PATH", str(tmp_path / "state.db"))
    path = tmp_path / "a.mp4"
    path.write_bytes(b"source")
    return path


def invoke(*argv: str) -> None:
    with (
        patch.dict(os.environ),
        patch("sys.argv", ["tubearchive", *argv]),
        patch("tubearchive.app.cli.main.setup_logging"),
        patch("tubearchive.app.cli.main._upload_after_pipeline", side_effect=AssertionError),
        patch("tubearchive.app.cli.main._run_error_hook", side_effect=AssertionError),
        patch("tubearchive.app.cli.main._run_watch_mode", side_effect=AssertionError),
        patch("tubearchive.app.cli.pipeline._archive_originals", side_effect=AssertionError),
        patch("tubearchive.app.cli.pipeline.handle_single_file_upload", side_effect=AssertionError),
        patch("tubearchive.app.cli.pipeline._prepare_video_assembly", side_effect=AssertionError),
    ):
        main()


def fingerprint() -> Fingerprint:
    return Fingerprint(
        4000, (15, 240, 15, 240, 15), bytes([50, 100, 150] * 5), ("a" * 64, "b" * 64)
    )


def save_history(path: Path) -> None:
    with closing(init_database(path)) as db:
        with db:
            db.execute(
                "INSERT INTO videos (original_path, creation_time) VALUES ('old.mp4', '2026-01-01')"
            )
        jobs = TranscodingJobRepository(db)
        key = jobs.create(1)
        output = path.with_suffix(".mp4")
        jobs.mark_completed(key, output)
        jobs.mark_merged_results([(key, output)], fingerprints={key: fingerprint().serialize()})


@pytest.mark.parametrize("options", [["--check-duplicates"], ["--duplicate-threshold", "0.95"]])
def test_report_only_ignores_watch_hooks_and_never_creates_database(
    source: Path, options: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = source.with_name("test.toml")
    cfg.write_text(f"[watch]\npaths = ['{source.parent}']\n[hooks]\non_error = ['example']\n")
    other = source.with_name("b.mp4")
    other.write_bytes(source.read_bytes())
    with patch("tubearchive.domain.media.scanner.scan_fingerprint", return_value=fingerprint()):
        invoke(*options, "--config", str(cfg), "--sort", "name", str(source.parent))
    text = capsys.readouterr().out
    assert "a.mp4" in text and "b.mp4" in text and "100.0%" in text
    assert "중복" in text and not (source.parent / "state.db").exists()
    assert other.read_bytes() == source.read_bytes() == b"source"


def test_all_previous_duplicates_return_without_upload_or_archive(
    source: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    db = source.with_name("state.db")
    save_history(db)
    original = db.read_bytes()
    with patch("tubearchive.domain.media.scanner.scan_fingerprint", return_value=fingerprint()):
        invoke(
            "--skip-duplicates",
            "--upload",
            "--archive-originals",
            str(source.parent / "archive"),
            str(source),
        )
    out = capsys.readouterr().out
    assert "old.mp4" in out and "a.mp4" in out and "이전 처리" in out
    assert "모두 중복" in out and "출력 파일" not in out
    assert source.read_bytes() == b"source" and db.read_bytes() == original


@pytest.mark.parametrize("value", ["-1", "0", "1.001", "nan", "inf", "-inf", "bad"])
def test_invalid_threshold_never_reaches_pipeline(source: Path, value: str) -> None:
    with pytest.raises(SystemExit) as error:
        invoke("--skip-duplicates", f"--duplicate-threshold={value}", str(source))
    assert error.value.code == 2


@pytest.mark.parametrize(
    "action",
    [
        ["--skip-duplicates"],
        ["--upload"],
        ["--run-hook", "on_error"],
        ["--reset-build", "foo.mp4"],
        ["--init-config"],
        ["--notify-test"],
        ["--watch", "."],
        ["--preset-list"],
    ],
)
def test_report_cannot_run_an_action(source: Path, action: list[str]) -> None:
    with (
        patch("tubearchive.app.cli.main.run_hooks", side_effect=AssertionError),
        patch("tubearchive.app.cli.main.cmd_reset_build", side_effect=AssertionError),
        patch("tubearchive.app.cli.main.cmd_init_config", side_effect=AssertionError),
        pytest.raises(SystemExit) as error,
    ):
        invoke("--check-duplicates", *action, str(source))
    assert error.value.code == 2


def test_old_db_is_not_migrated_by_report(source: Path) -> None:
    db = source.with_name("state.db")
    with closing(sqlite3.connect(db)) as conn:
        conn.execute("CREATE TABLE videos (id INTEGER, original_path TEXT)")
    original = db.read_bytes()
    with patch("tubearchive.domain.media.scanner.scan_fingerprint", return_value=fingerprint()):
        invoke("--check-duplicates", str(source))
    assert db.read_bytes() == original


def test_dry_run_applies_threshold_and_excludes_before_sampling(
    source: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    for name in ("b.mp4", "ignore.mp4"):
        source.with_name(name).write_bytes(b"second")
    fp = fingerprint()
    near = replace(fp, hashes=(14, 240, 15, 240, 15))
    with patch(
        "tubearchive.domain.media.scanner.scan_fingerprint", side_effect=[fp, near, fp, near]
    ) as read:
        args = ("--skip-duplicates", "--dry-run", "--sort", "name", "--exclude", "ignore*")
        invoke(*args, str(source.parent))
        output = capsys.readouterr().out
        assert "filtered to 1" in output
        invoke(*args, "--duplicate-threshold", "1", str(source.parent))
        assert "filtered to 2" in capsys.readouterr().out
        assert all(call.args[0].name != "ignore.mp4" for call in read.call_args_list)
    assert not source.with_name("state.db").exists()


def test_unchanged_dry_run_does_not_fingerprint(source: Path) -> None:
    with patch("tubearchive.domain.media.scanner.scan_fingerprint", side_effect=AssertionError):
        invoke("--dry-run", str(source))


def test_report_conservatively_keeps_failed_and_different_audio(
    source: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    for name in ("dub.mp4", "error.mp4"):
        source.with_name(name).write_bytes(b"second")
    fp = fingerprint()
    with patch(
        "tubearchive.domain.media.scanner.scan_fingerprint",
        side_effect=[fp, replace(fp, streams=("a" * 64, "d" * 64)), ValueError("bad")],
    ):
        invoke("--skip-duplicates", "--dry-run", "--sort", "name", str(source.parent))
    out = capsys.readouterr().out
    assert "Video files found: 3" in out
    assert "확인 불가" in out and "자동 제외 안 함" in out


def test_duplicate_output_checks_hardlinks_before_transcoding(source: Path) -> None:
    from tubearchive.app.cli.pipeline import run_pipeline
    from tubearchive.app.cli.validators import ValidatedArgs

    output = source.with_name("merged.mp4")
    args = ValidatedArgs([source], output, None, False, False, False, skip_duplicates=True)
    with (
        patch("tubearchive.domain.media.scanner.scan_fingerprint", return_value=fingerprint()),
        patch.object(Path, "hardlink_to", side_effect=PermissionError("not supported")) as link,
        patch(
            "tubearchive.app.cli.pipeline._prepare_video_assembly", side_effect=AssertionError
        ) as prepare,
    ):
        invoke("--skip-duplicates", "--dry-run", "-o", str(output), str(source))
        link.assert_not_called()
        with pytest.raises(OSError, match="하드 링크"):
            run_pipeline(args)
        prepare.assert_not_called()
    assert not output.exists()
    assert not list(source.parent.glob(".tubearchive-*"))


def test_skipping_one_input_cannot_replace_existing_merge(source: Path) -> None:
    output = source.with_name("previous.mp4")
    output.write_bytes(b"merged")
    other = source.with_name("b.mp4")
    other.write_bytes(source.read_bytes())
    with (
        patch("tubearchive.domain.media.scanner.scan_fingerprint", return_value=fingerprint()),
        patch(
            "tubearchive.app.cli.pipeline._prepare_video_assembly", side_effect=AssertionError
        ) as prepare,
        patch("tubearchive.app.cli.main.setup_logging"),
        patch("tubearchive.app.cli.main.run_hooks"),
        patch(
            "sys.argv",
            ["tubearchive", "--skip-duplicates", "-o", str(output), str(source), str(other)],
        ),
        pytest.raises(SystemExit) as error,
    ):
        main()
    prepare.assert_not_called()
    assert error.value.code == 1
    assert output.read_bytes() == b"merged"
    assert not source.with_name("state.db").exists()


@pytest.mark.parametrize("from_env", [False, True])
def test_report_uses_the_configured_database_without_writing(
    source: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    from_env: bool,
) -> None:
    config = source.with_name("config.toml")
    db = source.with_name("state.db" if from_env else "configured.db")
    if not from_env:
        monkeypatch.delenv("TUBEARCHIVE_DB_PATH")
    config.write_text(f"[general]\ndb_path = '{source.with_name('configured.db')}'\n")
    save_history(db)
    before = db.read_bytes()
    with patch("tubearchive.domain.media.scanner.scan_fingerprint", return_value=fingerprint()):
        invoke("--check-duplicates", "--config", str(config), str(source))
    assert "이전 처리" in capsys.readouterr().out
    assert db.read_bytes() == before


@pytest.mark.parametrize(
    "extra, existing",
    [
        ([], "out.mp4"),
        (["--timelapse", "2x"], "out_timelapse_2x.mp4"),
        (["--subtitle", "--subtitle-burn"], "out_subtitled.mp4"),
    ],
)
@pytest.mark.parametrize("preview", [False, True])
def test_duplicate_run_protects_existing_video_even_when_every_input_is_new(
    source: Path, extra: list[str], existing: str, preview: bool
) -> None:
    old = source.with_name(existing)
    old.write_bytes(b"older merge")
    args = ["--skip-duplicates", "-o", str(source.with_name("out.mp4")), *extra, str(source)]
    if preview:
        args.insert(0, "--dry-run")
    with (
        patch("tubearchive.domain.media.scanner.scan_fingerprint", return_value=fingerprint()),
        patch(
            "tubearchive.app.cli.pipeline._prepare_video_assembly", side_effect=AssertionError
        ) as prepare,
        patch("tubearchive.app.cli.main.setup_logging"),
        patch("tubearchive.app.cli.main.run_hooks"),
        patch("sys.argv", ["tubearchive", *args]),
        pytest.raises(SystemExit) as error,
    ):
        main()
    prepare.assert_not_called()
    assert error.value.code == 1
    assert old.read_bytes() == b"older merge"
    assert not source.with_name("state.db").exists()


def test_equal_timestamps_keep_the_same_first_copy(
    source: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from datetime import datetime

    for i in range(10):
        source.with_name(f"clip{i}.mp4").write_bytes(source.read_bytes())
    with (
        patch(
            "tubearchive.domain.media.scanner._get_creation_time", return_value=datetime(2026, 1, 1)
        ),
        patch("tubearchive.domain.media.scanner.scan_fingerprint", return_value=fingerprint()),
    ):
        for options in (["--check-duplicates"], ["--skip-duplicates", "--dry-run"]):
            invoke(*options, str(source.parent))
            assert f"그룹 1 · {source.resolve()} " in capsys.readouterr().out


@pytest.mark.parametrize("from_config", [True, False])
def test_reject_watch_before_two_inputs_can_share_an_output(
    source: Path,
    from_config: bool,
) -> None:
    folder = str(source.parent)
    args = ["--watch", folder]
    if from_config:
        cfg = source.with_name("settings.toml")
        cfg.write_text(f"[watch]\npaths = ['{folder}']\n")
        args = ["--config", str(cfg)]
    with (
        patch.dict(os.environ),
        patch("tubearchive.app.cli.main._run_watch_mode") as start,
        patch("tubearchive.app.cli.main.run_hooks"),
        patch("tubearchive.app.cli.main.setup_logging"),
        patch("sys.argv", ["tubearchive", "--skip-duplicates", *args]),
        pytest.raises(SystemExit) as error,
    ):
        main()
    start.assert_not_called()
    assert error.value.code != 0


def test_skip_duplicates_stops_when_source_stamp_is_unavailable(source: Path) -> None:
    from tubearchive.app.cli.duplicates import find_duplicates
    from tubearchive.app.cli.pipeline.io_utils import _to_video_file

    video = _to_video_file(source)
    with (
        patch("tubearchive.app.cli.duplicates._stamp", side_effect=OSError("disconnected")),
        pytest.raises(OSError, match="disconnected"),
    ):
        find_duplicates([video], 0.9, skip=True)
