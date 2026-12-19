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


@pytest.mark.parametrize(
    "path", ["~/missing/music.mp3", "~tubearchive-no-such-test-home/music.mp3"]
)
def test_missing_preset_bgm_fails_without_error_hook(
    settings: Path, capsys: pytest.CaptureFixture[str], path: str
) -> None:
    settings.write_text(PRESETS.replace("~/music.mp3", path))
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


@pytest.mark.parametrize("override", ["invalid", "253x192", "192x253"])
def test_preset_validates_final_resolution(settings: Path, override: str) -> None:
    with pytest.raises(SystemExit) as error:
        _dry_run(settings, "--preset", "drone", "--timelapse-resolution", override)
    assert error.value.code == 2


def test_preset_rejects_silence_analysis_before_upload(settings: Path) -> None:
    with pytest.raises(SystemExit) as error:
        _invoke(
            settings, "--preset", "travel", "--detect-silence", "--upload", str(settings.parent)
        )
    assert error.value.code == 2


@pytest.mark.parametrize("preset", [[], ["--preset", "travel"]])
@pytest.mark.parametrize("cause", [None, ValueError("excluded"), RuntimeError("read")])
def test_common_failures_keep_exit_code_and_error_hook(
    settings: Path, preset: list[str], cause: Exception | None
) -> None:
    args = ["--dry-run", str(settings.parent)] if cause else [str(settings.parent / "missing")]
    with (
        patch.dict(os.environ, {"HOME": str(settings.parent)}, clear=True),
        patch("sys.argv", ["tubearchive", "--config", str(settings), *preset, *args]),
        patch("tubearchive.app.cli.main.setup_logging"),
        patch("tubearchive.app.cli.main._cmd_dry_run", side_effect=cause),
        patch("tubearchive.app.cli.main.run_hooks") as hooks,
        pytest.raises(SystemExit) as error,
    ):
        main()
    assert error.value.code == 1
    hooks.assert_called_once()
    assert hooks.call_args.args[1] == "on_error"
    assert hooks.call_args.kwargs["context"].error_message == (
        str(cause) if cause else f"Target not found: {args[0]}"
    )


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


def test_available_names_exclude_empty_tables_and_scalars(
    settings: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    settings.write_text(
        "[presets]\nscalar=1\n[presets.empty]\n[presets.wrong]\nupload=true\n[presets.ok]\nthumbnail=true\n"
    )
    _invoke(settings, "--preset-list")
    assert capsys.readouterr().out.strip() == "ok"


@pytest.mark.parametrize("no_resume", [False, True])
def test_preset_and_equivalent_flags_have_same_execution_options(
    settings: Path, no_resume: bool
) -> None:
    from dataclasses import asdict

    common = ["--no-resume"] if no_resume else []
    preset = _dry_run(settings, "--preset", "travel", *common)
    explicit = _dry_run(
        settings,
        "--normalize-audio",
        "--thumbnail",
        "--stabilize",
        "--stabilize-strength",
        "medium",
        "--auto-lut",
        *common,
    )
    assert preset.no_resume == explicit.no_resume == no_resume
    assert {k: v for k, v in asdict(preset).items() if k != "has_preset"} == {
        k: v for k, v in asdict(explicit).items() if k != "has_preset"
    }


def test_single_direct_upload_never_sends_source_instead_of_preset(settings: Path) -> None:
    from tubearchive.app.cli.pipeline import run_pipeline

    source = settings.parent / "one.mp4"
    source.write_bytes(b"original")
    args = _dry_run(settings, "--preset", "travel", "--upload")
    args.dry_run = False
    args.targets = [source]
    with (
        patch("tubearchive.app.cli.pipeline.handle_single_file_upload", side_effect=AssertionError),
        patch("tubearchive.app.cli.pipeline._prepare_video_assembly", side_effect=AssertionError),
        pytest.raises(ValueError, match="--upload-only"),
    ):
        run_pipeline(args)
    assert source.read_bytes() == b"original"


def test_preset_watch_rejects_direct_upload_before_starting(
    settings: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    with (
        patch("tubearchive.app.cli.main._run_watch_mode") as watch,
        pytest.raises(SystemExit) as err,
    ):
        _invoke(settings, "--preset", "travel", "--watch", str(settings.parent), "--upload")
    assert err.value.code == 2
    assert "--upload" in capsys.readouterr().err
    watch.assert_not_called()


@pytest.mark.parametrize(
    "option, filename", [("--external-audio", "a.wav"), ("--template-intro", "i.mp4")]
)
def test_preset_watch_allows_processed_upload(settings: Path, option: str, filename: str) -> None:
    extra = settings.parent / filename
    extra.touch()
    with patch("tubearchive.app.cli.main._run_watch_mode") as watch:
        _invoke(
            settings,
            "--preset",
            "travel",
            "--watch",
            str(settings.parent),
            "--upload",
            option,
            str(extra),
        )
    watch.assert_called_once()
    args = watch.call_args.args[1]
    assert args.upload and args.stabilize
