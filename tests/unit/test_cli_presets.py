"""CLI 프리셋을 실제 설정 로드부터 dry-run 직전까지 검증한다."""

import os
from pathlib import Path
from unittest.mock import patch

import pytest

from tubearchive import config
from tubearchive.app.cli.main import main
from tubearchive.app.cli.validators import ValidatedArgs

PRESETS = """
[general]
parallel = 2
normalize_audio = true

[presets.travel]
normalize_audio = true
stabilize = true
stabilize_strength = "medium"
auto_lut = true
thumbnail = true

[presets.vlog]
normalize_audio = false
denoise = true
bgm_path = "~/music.mp3"
bgm_volume = 0.15

[presets.drone]
stabilize = true
stabilize_strength = "heavy"
timelapse = "5x"
timelapse_resolution = "1080p"
"""


@pytest.fixture
def settings(tmp_path: Path) -> Path:
    path = tmp_path / "config.toml"
    path.write_text(PRESETS)
    (tmp_path / "music.mp3").touch()
    return path


def _invoke(path: Path, *argv: str, **env: str) -> None:
    with (
        patch.dict(os.environ, {"HOME": str(path.parent), **env}, clear=True),
        patch("sys.argv", ["tubearchive", "--config", str(path), *argv]),
        patch("tubearchive.app.cli.main.setup_logging"),
        patch("tubearchive.app.cli.main.run_pipeline", side_effect=AssertionError),
        patch("tubearchive.app.cli.main._run_error_hook", side_effect=AssertionError),
    ):
        main()


def _dry_run(path: Path, *argv: str, **env: str) -> ValidatedArgs:
    with patch("tubearchive.app.cli.main._cmd_dry_run") as run:
        _invoke(path, *argv, "--dry-run", str(path.parent), **env)
    run.assert_called_once()
    result = run.call_args.args[0]
    assert isinstance(result, ValidatedArgs)
    return result


def test_combine_left_to_right_and_override_with_cli(settings: Path) -> None:
    args = _dry_run(settings, "--bgm-volume=0.3", "--preset", "travel, vlog,drone", "--no-auto-lut")
    assert args.thumbnail and args.denoise and args.stabilize
    assert args.stabilize_strength == "heavy"
    assert not args.auto_lut and not args.normalize_audio
    assert args.bgm_path == settings.parent / "music.mp3"
    assert args.bgm_volume == 0.3
    assert (args.timelapse_speed, args.timelapse_resolution) == (5, "1080p")


def test_existing_precedence_without_preset(settings: Path) -> None:
    env = {config.ENV_PARALLEL: "3", config.ENV_NORMALIZE_AUDIO: "false"}
    args = _dry_run(settings, **env)
    assert not args.normalize_audio and args.parallel == 3
    assert not args.stabilize and not args.thumbnail and args.bgm_path is None
    assert _dry_run(settings, "--preset=travel", **env).normalize_audio


def test_false_and_zero_override_environment_and_implied_effect(settings: Path) -> None:
    with settings.open("a") as file:
        file.write("\n[presets.off]\nstabilize=false\ndenoise=false\nbgm_volume=0\n")
    env = {config.ENV_DENOISE_LEVEL: "heavy", config.ENV_STABILIZE: "true"}
    args = _dry_run(settings, "--preset", "vlog,travel,off", **env)
    assert not args.denoise and not args.stabilize and args.bgm_volume == 0
    args = _dry_run(settings, "--preset", "travel,off", "--stabilize-strength=light", **env)
    assert args.stabilize and args.stabilize_strength == "light"


def test_listing_and_show_are_read_only_and_separate_from_tui(
    settings: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from tubearchive.app.tui.models import TuiOptionState, load_preset, save_preset

    presets = settings.parent / ".tubearchive" / "presets"
    state = TuiOptionState(upload=True, archive_force=True)
    existing = save_preset("travel", state, presets_dir=presets)
    save_preset("tui-only", state, presets_dir=presets)
    content = existing.read_bytes()
    _invoke(settings, "--preset-list")
    output = capsys.readouterr().out
    assert "tui-only" not in output
    assert output.index("drone") < output.index("travel") < output.index("vlog")
    _invoke(settings, "--preset-show", "travel")
    output = capsys.readouterr().out
    assert "normalize_audio = true" in output and "upload" not in output
    assert not _dry_run(settings, "--preset", "travel").upload
    assert existing.read_bytes() == content
    assert load_preset(existing) == state


@pytest.mark.parametrize("option", ["--preset", "--preset-show"])
def test_unknown_name_lists_available(
    settings: Path, option: str, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit) as error:
        _invoke(settings, option, "unknown")
    assert error.value.code == 2
    assert "drone, travel, vlog" in capsys.readouterr().err


@pytest.mark.parametrize(
    "bad",
    [
        "upload = true",
        'archive_originals = "private-value"',
        "archive_force = true",
        'hooks.on_error = "private-value"',
        "notify = true",
        "thumbnail = 1",
        "denoise = 'false'",
        'stabilize_strength = "private-value"',
        "bgm_volume = inf",
        "bgm_volume = nan",
        "bgm_volume = true",
        "bgm_volume = 1.001",
        "bgm_volume = " + "9" * 400,
        'bgm_path = "private-value\\u0000"',
        'timelapse = "0x"',
        'timelapse_resolution = "0x1"',
        'timelapse_resolution = "255x144"',
        'timelapse_resolution = "256x143"',
        'timelapse_resolution = "321x181"',
        "thumbnail_quality = 32",
        "parallel = 0",
        "parallel = false",
        "fade_duration = -1",
    ],
)
def test_invalid_preset_fails_before_any_command(
    settings: Path, bad: str, capsys: pytest.CaptureFixture[str]
) -> None:
    settings.write_text(f"[presets.bad]\n{bad}\n")
    for option in ("--preset", "--preset-show"):
        with pytest.raises(SystemExit) as error:
            _invoke(settings, option, "bad")
        assert error.value.code == 2
        captured = capsys.readouterr()
        assert "presets.bad" in captured.err
        assert "private-value" not in captured.out + captured.err


def test_unused_preset_does_not_change_existing_commands(settings: Path) -> None:
    with settings.open("a") as file:
        file.write("\n[presets.bad]\nnotify = true\n")
    assert _dry_run(settings).parallel == 2
    assert _dry_run(settings, "--preset", "travel").stabilize


@pytest.mark.parametrize(
    "args",
    [
        ["--preset", ""],
        ["--preset", "travel,"],
        ["--preset", "travel,,drone"],
        ["--preset", "travel", "--preset-list"],
        ["--preset-list", "--init-config"],
        ["--preset-show", "travel", "--notify-test"],
        ["--preset", "vlog", "--reset-build"],
        ["--preset-list", "target"],
        ["--preset-show", "travel,vlog"],
    ],
)
def test_rejects_ambiguous_invocations(settings: Path, args: list[str]) -> None:
    with (
        patch("tubearchive.app.cli.main.cmd_init_config", side_effect=AssertionError),
        patch("tubearchive.app.cli.main.cmd_reset_build", side_effect=AssertionError),
        pytest.raises(SystemExit) as error,
    ):
        _invoke(settings, *args)
    assert error.value.code == 2


@pytest.mark.parametrize("source", ["env", "config", "cli"])
@pytest.mark.parametrize("arguments", [["--preset-list"], ["--preset", "travel"]])
def test_pcm_conflict_is_not_bypassed(
    settings: Path, source: str, arguments: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    env = {}
    if source == "config":
        settings.write_text(PRESETS.replace("[general]", '[general]\naudio_master = "master.wav"'))
    elif source == "cli":
        arguments = ["--audio-master", "master.wav", *arguments]
    else:
        env[config.ENV_AUDIO_MASTER] = "master.wav"
    with pytest.raises(SystemExit) as error:
        _invoke(settings, *arguments, **env)
    assert error.value.code == 2
    assert "--audio-master" in capsys.readouterr().err.split("error:")[-1]


def test_cli_equal_to_default_short_options_and_aliases_win(settings: Path) -> None:
    with settings.open("a") as file:
        file.write("""
[presets.detail]
parallel = 3
thumbnail_quality = 15
fade_duration = 2
bgm_path = "unused.mp3"
group_sequences = true
""")
    chosen = settings.parent / "music.mp3"
    args = _dry_run(
        settings,
        "--thumbnail-quality",
        "2",
        "--preset",
        "detail",
        "-j1",
        "--no-fade",
        "--no-group",
        "--bgm",
        str(chosen),
    )
    assert args.parallel == 1 and args.thumbnail_quality == 2
    assert not args.group_sequences and args.fade_duration == 0
    assert args.bgm_path == chosen


@pytest.mark.parametrize("option", ["-j2", "-v", "-voother.mp4", "-oout.mp4"])
def test_queries_reject_combined_short_options(settings: Path, option: str) -> None:
    with pytest.raises(SystemExit) as error:
        _invoke(settings, "--preset-list", option)
    assert error.value.code == 2


def test_missing_preset_bgm_fails_without_error_hook(
    settings: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (settings.parent / "music.mp3").unlink()
    with pytest.raises(SystemExit) as error:
        _invoke(settings, "--preset", "vlog", "--dry-run", str(settings.parent))
    assert error.value.code == 2
    assert "music.mp3" not in capsys.readouterr().err


def test_show_unicode_preset_round_trips(
    settings: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    import tomllib

    settings.write_text('[presets."제주 여행"]\nnormalize_audio = true\nthumbnail = true\n')
    _invoke(settings, "--preset-show", "제주 여행")
    assert tomllib.loads(capsys.readouterr().out) == tomllib.loads(settings.read_text())


def test_preset_can_disable_environment_effects_and_cli_can_enable(settings: Path) -> None:
    settings.write_text("""
[presets.off]
auto_lut = false
auto_white_balance = false
video_denoise = false
bgm_loop = false
denoise = false
normalize_audio = false
""")
    env = {
        config.ENV_AUTO_LUT: "true",
        config.ENV_AUTO_WHITE_BALANCE: "true",
        config.ENV_VIDEO_DENOISE_LEVEL: "heavy",
        config.ENV_BGM_LOOP: "true",
        config.ENV_DENOISE: "true",
        config.ENV_NORMALIZE_AUDIO: "true",
    }
    off = _dry_run(settings, "--preset=off", **env)
    assert not off.auto_lut and not off.auto_white_balance and not off.video_denoise
    assert not off.bgm_loop and not off.denoise and not off.normalize_audio
    on = _dry_run(
        settings,
        "--auto-lut",
        "--auto-wb",
        "--video-denoise",
        "--bgm-loop",
        "--denoise-level=light",
        "--normalize-audio",
        "--preset=off",
        **env,
    )
    assert on.auto_lut and on.auto_white_balance and on.video_denoise
    assert on.bgm_loop and on.denoise and on.normalize_audio


def test_later_preset_level_reenables_effect(settings: Path) -> None:
    settings.write_text("""
[presets.off]
stabilize = false
denoise = false
video_denoise = false

[presets.detail]
stabilize_crop = "expand"
denoise_level = "light"
video_denoise_level = "heavy"
""")
    args = _dry_run(settings, "--preset=off", "--preset=detail")
    assert args.stabilize and args.stabilize_crop == "expand"
    assert args.denoise and args.denoise_level == "light"
    assert args.video_denoise and args.video_denoise_strength == "heavy"


def test_timelapse_speed_matches_cli_for_zero_padded_value(settings: Path) -> None:
    settings.write_text('[presets.quick]\ntimelapse = "005X"\n')
    direct = _dry_run(settings, "--timelapse", "005X")
    assert _dry_run(settings, "--preset", "quick").timelapse_speed == direct.timelapse_speed == 5


@pytest.mark.parametrize("source", ["cli", "env", "toml"])
def test_preset_dry_run_cannot_start_watcher(settings: Path, source: str) -> None:
    folder = str(settings.parent)
    extra = ["--watch", folder] if source == "cli" else []
    env = {config.ENV_WATCH_PATHS: folder} if source == "env" else {}
    if source == "toml":
        with settings.open("a") as file:
            file.write(f"\n[watch]\npaths = ['{folder}']\n")
    with patch("tubearchive.app.cli.main._run_watch_mode", side_effect=AssertionError):
        with pytest.raises(SystemExit) as error:
            _invoke(settings, "--preset", "travel", "--dry-run", "--upload", *extra, **env)
        assert error.value.code == 2


@pytest.mark.parametrize("option", ["--output-dir", "-o"])
def test_preset_cannot_watch_its_own_outputs(settings: Path, option: str) -> None:
    inbox = settings.parent / "inbox"
    inbox.mkdir()
    output = (inbox if option == "-o" else settings.parent) / "final.mp4"
    extra = ["--output-dir", str(inbox)] if option == "--output-dir" else []
    with patch("tubearchive.app.cli.main._run_watch_mode", side_effect=AssertionError):
        with pytest.raises(SystemExit) as error:
            _invoke(settings, "--preset", "drone", "--watch", str(inbox), "-o", str(output), *extra)
        assert error.value.code == 2


@pytest.mark.parametrize(
    "collision",
    [
        "final.mp4",
        "final_timelapse_5x.mp4",
        "final_thumb_01.jpg",
        "final.srt",
        "final_subtitled.mp4",
    ],
)
def test_preset_rejects_existing_outputs_before_render(settings: Path, collision: str) -> None:
    from tubearchive.app.cli.pipeline import run_pipeline

    out = settings.parent / "final.mp4"
    source = settings.parent / "original.mp4"
    source.write_bytes(b"original")
    existing = settings.parent / collision
    existing.symlink_to(source)
    args = _dry_run(
        settings, "--preset", "travel,drone", "--subtitle", "--subtitle-burn", "-o", str(out)
    )
    args.dry_run = False
    args.targets = [source]
    with (
        patch("tubearchive.app.cli.pipeline._prepare_video_assembly", side_effect=AssertionError),
        pytest.raises(ValueError, match="출력"),
    ):
        run_pipeline(args)
    assert existing.is_symlink() and source.read_bytes() == b"original"


@pytest.mark.parametrize("override", ["invalid", "253x192", "192x253"])
def test_preset_validates_final_resolution(settings: Path, override: str) -> None:
    with pytest.raises(SystemExit) as error:
        _dry_run(settings, "--preset", "drone", "--timelapse-resolution", override)
    assert error.value.code == 2


def test_preset_never_reuses_previous_render(settings: Path) -> None:
    assert _dry_run(settings, "--preset", "drone", "--upload").no_resume
    assert not _dry_run(settings).no_resume


def test_preset_rejects_silence_analysis_before_upload(settings: Path) -> None:
    with pytest.raises(SystemExit) as error:
        _invoke(
            settings, "--preset", "travel", "--detect-silence", "--upload", str(settings.parent)
        )
    assert error.value.code == 2


@pytest.mark.parametrize("cause", [ValueError("excluded"), RuntimeError("read")])
def test_preset_dry_run_error_never_runs_hook(settings: Path, cause: Exception) -> None:
    with (
        patch("tubearchive.app.cli.main._cmd_dry_run", side_effect=cause),
        pytest.raises(SystemExit) as error,
    ):
        _invoke(settings, "--preset", "travel", "--dry-run", str(settings.parent))
    assert error.value.code == 1


def test_preset_watch_rejects_fixed_output(settings: Path) -> None:
    inbox = settings.parent / "inbox"
    inbox.mkdir()
    with (
        patch("tubearchive.app.cli.main._run_watch_mode", side_effect=AssertionError),
        pytest.raises(SystemExit) as error,
    ):
        _invoke(
            settings,
            "--preset",
            "drone",
            "--watch",
            str(inbox),
            "-o",
            str(settings.parent / "fixed.mp4"),
        )
    assert error.value.code == 2


def test_preset_watch_each_event_uses_distinct_output(settings: Path) -> None:
    from tubearchive.app.cli.pipeline import _resolve_output_path
    from tubearchive.app.cli.watch import _run_watch_pipeline

    inbox = settings.parent / "inbox"
    inbox.mkdir()
    out = settings.parent / "out"
    out.mkdir()
    with patch("tubearchive.app.cli.main._run_watch_mode") as watcher:
        _invoke(settings, "--preset", "drone", "--watch", str(inbox), "--output-dir", str(out))
    namespace, options = watcher.call_args.args
    with patch("tubearchive.app.cli.watch.run_pipeline") as pipeline:
        for name in ("one.mp4", "two.mp4", "one.mp4"):
            _run_watch_pipeline(inbox / name, namespace, options)
    paths = [_resolve_output_path(call.args[0]) for call in pipeline.call_args_list]
    assert len(set(paths)) == 3
    assert all(path.parent == out and path.suffix == ".mp4" for path in paths)


@pytest.mark.parametrize(
    "source",
    ["archive", "env", "toml", "link", "backup", "backup-toml", "backup-local", "backup-options"],
)
def test_watch_never_reimports_moved_or_backed_up_files(settings: Path, source: str) -> None:
    inbox = settings.parent / "inbox"
    inbox.mkdir()
    target = inbox / "new" / "done"
    env = {}
    extra = []
    if source == "env":
        env = {config.ENV_ARCHIVE_POLICY: "move", config.ENV_ARCHIVE_DESTINATION: str(inbox)}
    elif source == "toml":
        with settings.open("a") as cfg:
            cfg.write(f"\n[archive]\npolicy='move'\ndestination='{target}'\n")
    elif source == "backup-toml":
        with settings.open("a") as cfg:
            cfg.write(f"\n[backup]\nremote='{target}'\n")
    elif source.startswith("backup"):
        prefix = ":local:" if source == "backup-local" else ""
        if source == "backup-options":
            prefix = ":local,copy_links:"
        extra = ["--backup", prefix + str(target)]
    else:
        if source == "link":
            link = settings.parent / "link"
            link.symlink_to(inbox, target_is_directory=True)
            target = link / "new"
        extra = ["--archive-originals", str(target)]
    with (
        patch("tubearchive.app.cli.main._run_watch_mode", side_effect=AssertionError),
        pytest.raises(SystemExit) as error,
    ):
        _invoke(
            settings,
            "--preset",
            "travel",
            "--watch",
            str(inbox),
            "--output-dir",
            str(settings.parent),
            *extra,
            **env,
        )
    assert error.value.code == 2 and not target.exists()


def test_watch_checks_effective_destination_only(settings: Path) -> None:
    inbox = settings.parent / "inbox"
    inbox.mkdir()
    with settings.open("a") as cfg:
        cfg.write(f"\n[archive]\npolicy='move'\ndestination='{inbox}'\n")
    args = ("--preset", "travel", "--watch", str(inbox), "--output-dir", str(settings.parent))
    with patch("tubearchive.app.cli.main._run_watch_mode") as watcher:
        _invoke(settings, *args, **{config.ENV_ARCHIVE_POLICY: "keep"})
        _invoke(settings, *args, "--archive-originals", str(settings.parent / "outside"))
    assert watcher.call_count == 2


def test_watch_preserves_startup_settings_until_restart(settings: Path) -> None:
    from unittest.mock import MagicMock

    from tubearchive.app.cli.watch import _run_watch_mode

    inbox = settings.parent / "inbox"
    inbox.mkdir()
    with patch("tubearchive.app.cli.main._run_watch_mode") as watcher:
        _invoke(
            settings,
            "--preset",
            "drone",
            "--watch",
            str(inbox),
            "--output-dir",
            str(settings.parent),
        )
    ns, opts = watcher.call_args.args
    stop = MagicMock()
    stop.is_set.side_effect = [False, False, False, True, True]
    reload_event = MagicMock()
    reload_event.is_set.side_effect = [True, False]
    with (
        patch("tubearchive.app.cli.watch.Event", side_effect=[stop, reload_event]),
        patch("tubearchive.app.cli.watch.signal.signal"),
        patch("tubearchive.app.cli.main.setup_logging"),
        patch("tubearchive.app.cli.watch._setup_file_observer", return_value=(MagicMock(), None)),
        patch("tubearchive.app.cli.watch.apply_config_to_env") as apply,
    ):
        _run_watch_mode(ns, opts, config_path=settings)
    apply.assert_not_called()
    reload_event.clear.assert_called_once()


def test_invalid_name_does_not_mask_other_presets(
    settings: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    with settings.open("a") as cfg:
        cfg.write('\n[presets."bad,name"]\nthumbnail=false\n')
    _invoke(settings, "--preset-list")
    captured = capsys.readouterr()
    assert "travel" in captured.out and "bad,name" not in captured.out
    assert _dry_run(settings, "--preset", "travel").thumbnail
    _invoke(settings, "--preset-show", "travel")
    assert "thumbnail = true" in capsys.readouterr().out
    with pytest.raises(SystemExit):
        _invoke(settings, "--preset-show", "bad,name")
    assert "drone, travel, vlog" in capsys.readouterr().err


def test_preset_file_protocol_is_a_literal_path(
    settings: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(settings.parent)
    Path("file:music.mp3").write_bytes(b"literal")
    Path("file:out").mkdir()
    options = _dry_run(
        settings,
        "--preset",
        "travel",
        "-o",
        "file:final.mp4",
        "--output-dir",
        "file:out",
        "--bgm",
        "file:music.mp3",
    )
    assert options.output == settings.parent / "file:final.mp4"
    assert options.output_dir == settings.parent / "file:out"
    assert options.bgm_path == settings.parent / "file:music.mp3"


def test_watch_coalesces_duplicate_notices_but_handles_replaced_file(settings: Path) -> None:
    from unittest.mock import MagicMock

    from tubearchive.app.cli.watch import _run_watch_mode

    inbox = settings.parent / "inbox"
    inbox.mkdir()
    video = inbox / "one.mp4"
    video.write_bytes(b"first")
    with patch("tubearchive.app.cli.main._run_watch_mode") as watcher:
        _invoke(
            settings,
            "--preset",
            "drone",
            "--watch",
            str(inbox),
            "--output-dir",
            str(settings.parent),
        )
    ns, opts = watcher.call_args.args
    observer = MagicMock()
    stop = MagicMock()
    stop.is_set.return_value = False
    reload_event = MagicMock()
    reload_event.is_set.return_value = False

    def observe(paths, callback):
        callback(video)
        return observer, None

    def stable(*args, **kwargs):
        if stable_mock.call_count == 1:
            setup.call_args.args[1](video)
        return True

    def tick(*args):
        if stop.wait.call_count == 1:
            video.write_bytes(b"new content")
            setup.call_args.args[1](video)
        else:
            stop.is_set.return_value = True

    stop.wait.side_effect = tick
    with (
        patch("tubearchive.app.cli.watch.Event", side_effect=[stop, reload_event]),
        patch("tubearchive.app.cli.watch.signal.signal"),
        patch("tubearchive.app.cli.main.setup_logging"),
        patch("tubearchive.app.cli.watch._setup_file_observer", side_effect=observe) as setup,
        patch("tubearchive.app.cli.watch._wait_for_stable_file", side_effect=stable) as stable_mock,
        patch("tubearchive.app.cli.watch._run_watch_pipeline") as process,
    ):
        _run_watch_mode(ns, opts, config_path=settings)
    assert process.call_count == 2


def test_interrupted_preset_output_is_not_a_normal_resume_candidate(settings: Path) -> None:
    from tubearchive.app.cli.pipeline import _prepare_video_assembly
    from tubearchive.domain.media.scanner import scan_videos
    from tubearchive.infra.db import database_session
    from tubearchive.infra.db.repository import TranscodingJobRepository
    from tubearchive.infra.db.resume import ResumeManager

    source = settings.parent / "input.mp4"
    source.touch()
    opts = _dry_run(settings, "--preset", "travel")
    opts.dry_run = False
    temp = settings.parent / "temp"
    temp.mkdir()
    with patch("tubearchive.app.cli.pipeline.get_temp_dir", return_value=temp):
        assembly = _prepare_video_assembly(opts, scan_videos([source]))
    completed = assembly.temp_dir / "transcoded_1.mp4"
    completed.write_bytes(b"preset")
    with (
        patch.dict(os.environ, {"TUBEARCHIVE_DB_PATH": str(settings.parent / "test.db")}),
        database_session() as db,
    ):
        with db:
            db.execute(
                "INSERT INTO videos(original_path,creation_time) VALUES(?,?)",
                (str(source), "2026-01-01"),
            )
        jobs = TranscodingJobRepository(db)
        job = jobs.create(1)
        jobs.mark_completed(job, completed)
        assert ResumeManager(db).find_existing_result(1, source) is None
    assert completed.read_bytes() == b"preset"


def test_preset_dry_run_shows_final_effects(
    settings: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    source = settings.parent / "clip.mp4"
    source.touch()
    _invoke(
        settings,
        "--preset",
        "travel,drone",
        "--timelapse-resolution",
        "720p",
        "--dry-run",
        str(source),
    )
    out = capsys.readouterr().out
    assert "Timelapse: 5x (720p)" in out and "Auto LUT: True" in out
    assert "Auto white balance: False" in out and "Video denoise: False" in out


def test_preset_watch_cannot_include_internal_temp(settings: Path) -> None:
    with (
        patch("tubearchive.app.cli.main._run_watch_mode", side_effect=AssertionError),
        pytest.raises(SystemExit) as error,
    ):
        _invoke(
            settings,
            "--preset",
            "travel",
            "--watch",
            str(Path("/tmp")),
            "--output-dir",
            str(settings.parent),
            "--keep-temp",
        )
    assert error.value.code == 2


def test_preset_prevents_output_from_becoming_subtitles(settings: Path) -> None:
    with pytest.raises(SystemExit) as error:
        _dry_run(
            settings, "--preset", "travel", "--subtitle", "-o", str(settings.parent / "out.srt")
        )
    assert error.value.code == 2


@pytest.mark.parametrize("target", ["input", "output", "empty"])
def test_preset_local_backup_cannot_overwrite_media(settings: Path, target: str) -> None:
    from tubearchive.app.cli.pipeline.archive import _run_backup

    for name in ("input", "output", "empty"):
        (settings.parent / name).mkdir()
    source = settings.parent / "input" / "clip.mp4"
    source.write_bytes(b"original")
    final = settings.parent / "output" / "clip.mp4"
    final.write_bytes(b"rendered")
    extra = ["--backup-all"] if target != "input" else []
    opts = _dry_run(
        settings, "--preset", "travel", "--backup", str(settings.parent / target), *extra
    )
    opts.dry_run = False
    with (
        patch("tubearchive.domain.media.backup.BackupExecutor.copy", side_effect=AssertionError),
        pytest.raises(ValueError, match="백업"),
    ):
        _run_backup(
            final_path=final,
            split_files=[],
            timelapse_path=None,
            original_paths_for_backup=[source] if extra else [],
            validated_args=opts,
            merge_job_id=None,
        )
    assert source.read_bytes() == b"original" and final.read_bytes() == b"rendered"


@pytest.mark.parametrize("artifact", ["thumbnail", "timelapse", "subtitle"])
def test_preset_auxiliary_file_created_during_render_is_preserved(
    settings: Path, artifact: str
) -> None:
    from types import SimpleNamespace

    from tubearchive.app.cli.pipeline.postprocess import (
        _apply_post_merge_processing,
        _generate_thumbnails,
        _generate_timelapse,
    )
    from tubearchive.infra.ffmpeg.thumbnail import generate_thumbnail_paths

    video = settings.parent / "clip.mp4"
    video.write_bytes(b"media")
    cfg = _dry_run(settings, "--preset", "travel,drone", "--subtitle", "-o", str(video))
    cfg.normalize_audio = False
    cfg.dry_run = False
    protected = settings.parent / "original.mp4"
    protected.write_bytes(b"own")
    paths = {
        "thumbnail": "clip_thumb_01.jpg",
        "timelapse": "clip_timelapse_5x.mp4",
        "subtitle": "clip.srt",
    }
    conflict = settings.parent / paths[artifact]

    def generate(output: Path) -> Path:
        conflict.symlink_to(protected)
        output.write_bytes(b"new")
        return output

    def image(video_path: Path, **kwargs):
        return [generate(generate_thumbnail_paths(video_path, 1, kwargs["output_dir"])[0])]

    def subtitle(*args, **kwargs):
        return SimpleNamespace(
            subtitle_path=generate(kwargs["output_path"]), detected_language="ko"
        )

    def timelapse(**kwargs):
        return generate(kwargs["output_path"])

    with (
        patch("tubearchive.infra.ffmpeg.thumbnail.extract_thumbnails", side_effect=image),
        patch(
            "tubearchive.domain.media.timelapse.TimelapseGenerator.generate", side_effect=timelapse
        ),
        patch("tubearchive.domain.media.subtitle.generate_subtitles", side_effect=subtitle),
        pytest.raises(FileExistsError),
    ):
        if artifact == "thumbnail":
            _generate_thumbnails(video, cfg)
        elif artifact == "timelapse":
            _generate_timelapse(video, cfg)
        else:
            _apply_post_merge_processing(video, settings.parent, cfg, [], [], [])
    assert conflict.is_symlink() and protected.read_bytes() == b"own"


def test_available_names_exclude_empty_tables_and_scalars(
    settings: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    settings.write_text(
        "[presets]\nscalar=1\n[presets.empty]\n[presets.wrong]\nupload=true\n[presets.ok]\nthumbnail=true\n"
    )
    _invoke(settings, "--preset-list")
    assert capsys.readouterr().out.strip() == "ok"
