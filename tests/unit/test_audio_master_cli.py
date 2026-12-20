"""PCM master CLI의 경로, 명시 설정, 부수효과 차단을 검증한다."""

from __future__ import annotations

import importlib
import json
import os
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import patch

import pytest

from tubearchive.app.cli.main import main
from tubearchive.app.cli.parser import create_parser
from tubearchive.app.cli.validators import ValidatedArgs, validate_args
from tubearchive.config import (
    AppConfig,
    GeneralConfig,
    HooksConfig,
    apply_config_to_env,
    load_config,
)


@pytest.fixture(autouse=True)
def isolated_master_environment(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[None]:
    monkeypatch.setattr(
        importlib.import_module("tubearchive.app.cli.main"),
        "get_default_config_path",
        lambda: tmp_path / "missing.toml",
    )
    clean_env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith("TUBEARCHIVE_") or key == "TUBEARCHIVE_DB_PATH"
    }
    with patch.dict(os.environ, clean_env, clear=True):
        yield


@pytest.fixture
def master_paths(tmp_path: Path) -> tuple[Path, Path]:
    master = tmp_path / "공연 마스터.wav"
    manifest = tmp_path / "공연 마스터.recordersync.json"
    master.write_bytes(b"unit fixture; no ffmpeg")
    manifest.write_text("{}", encoding="utf-8")
    return master, manifest


def _arguments(paths: tuple[Path, Path]) -> list[str]:
    return ["--audio-master", str(paths[0]), "--audio-master-manifest", str(paths[1])]


def _validate(argv: list[str], *, hooks: HooksConfig | None = None) -> ValidatedArgs:
    parser = create_parser()
    args = parser.parse_args(argv)
    return validate_args(args, hooks=hooks, provided_options=parser.provided_options)


def test_keeps_all_legacy_parser_defaults() -> None:
    """추가된 옵션의 미지정 값과 기존 무옵션 parser 값을 모두 확인한다."""
    baseline = Path(__file__).parents[1] / "fixtures" / "cli-defaults-0.6.3.json"
    expected = json.loads(baseline.read_text(encoding="utf-8"))
    actual = vars(create_parser().parse_args([]))
    assert actual.pop("auto_portrait") is None
    assert actual.pop("portrait_background") is None
    assert actual.pop("codec") is None
    assert actual.pop("progress") is None
    assert actual.pop("audio_master") is None
    assert actual.pop("audio_master_manifest") is None
    assert actual == expected
    normal = _validate([])
    assert normal.auto_portrait is False
    assert normal.portrait_background == "blur"
    assert normal.normalize_audio is True
    assert normal.fade_duration == 0.5


def test_accepts_pair_and_disables_only_implicit_audio_and_video_filters(
    master_paths: tuple[Path, Path],
) -> None:
    """두 경로를 전달하고 master 모드에서 기본 loudnorm과 fade만 비활성화한다."""
    result = _validate(_arguments(master_paths))
    assert result.audio_master == master_paths[0].resolve()
    assert result.audio_master_manifest == master_paths[1].resolve()
    assert result.normalize_audio is False
    assert result.fade_duration == 0.0


@pytest.mark.parametrize("index", [0, 1])
def test_requires_both_paths(master_paths: tuple[Path, Path], index: int) -> None:
    """한쪽 경로만 지정하면 두 master 옵션을 요구한다."""
    option = ("--audio-master", "--audio-master-manifest")[index]
    with pytest.raises(ValueError, match=r"--audio-master.*--audio-master-manifest"):
        _validate([option, str(master_paths[index])])


@pytest.mark.parametrize("index", [0, 1])
def test_rejects_non_files(master_paths: tuple[Path, Path], tmp_path: Path, index: int) -> None:
    """경로가 없거나 디렉터리이면 master 옵션 이름을 포함해 거부한다."""
    paths = list(master_paths)
    paths[index] = tmp_path if index else tmp_path / "missing.wav"
    with pytest.raises(ValueError, match=r"--audio-master.*file"):
        _validate(_arguments((paths[0], paths[1])))


def test_reports_path_resolution_errors_with_master_option(master_paths: tuple[Path, Path]) -> None:
    """접근 실패나 symlink 해석 오류도 master 옵션 오류로 전달한다."""
    with (
        patch.object(Path, "resolve", side_effect=OSError("inaccessible")),
        pytest.raises(ValueError, match=r"--audio-master.*file path"),
    ):
        _validate(_arguments(master_paths))


@pytest.mark.parametrize(
    "conflict",
    [
        ["--external-audio", "missing.wav"],
        ["--external-audio-dir", "."],
        ["--external-audio-scope", "single"],
        ["--external-audio-s=single"],
        ["--external-audio-offset=0"],
        ["--external-audio-mode", "replace"],
        ["--external-audio-min-confidence", "0.6"],
        ["--external-audio-match-window", "300"],
        ["--external-audio-wav-offset", "0"],
        ["--external-audio-clip-adjust", "clip:0"],
        ["--external-audio-drift-correction"],
        ["--sync-audio-clap"],
        ["--camera-audio-volume", "0.1"],
        ["--normalize-audio"],
        ["--denoise"],
        ["--denoise-level", "medium"],
        ["--bgm", "missing.wav"],
        ["--bgm-volume", "0.2"],
        ["--bgm-loop"],
        ["--detect-silence"],
        ["--trim-silence"],
        ["--stabilize-strength", "medium"],
        ["--timelapse", "2x"],
        ["--lut", "missing.cube"],
        ["--auto-lut"],
        ["--video-denoise-level", "medium"],
        ["--wb-kelvin", "6500"],
        ["--auto-wb"],
        ["--watermark"],
        ["--template-intro", "missing.mp4"],
        ["--subtitle-burn"],
        ["--upload"],
        ["--upload-only", "missing.mp4"],
        ["--archive-originals", "."],
        ["--archive-force"],
        ["--backup", "remote:path"],
        ["--backup-all"],
        ["--notify"],
        ["--notify-test"],
        ["--run-hook", "on_error"],
        ["--init-config"],
        ["--watch", "."],
        ["--split-duration", "1h"],
        ["--reorder"],
    ],
)
def test_rejects_explicit_conflicting_options(
    master_paths: tuple[Path, Path], conflict: list[str]
) -> None:
    """기본값과 같은 명시 옵션 및 축약형도 master 상충 오류로 거부한다."""
    with pytest.raises(ValueError, match=r"--audio-master.*conflicts with --"):
        _validate(_arguments(master_paths) + conflict)


@pytest.mark.parametrize("value", ["true", "1", "yes", "on", "invalid", ""])
def test_rejects_enabled_or_invalid_normalization_environment(
    master_paths: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    """명시된 normalize 환경값 true와 잘못된 값을 조용히 기본값으로 바꾸지 않는다."""
    monkeypatch.setenv("TUBEARCHIVE_NORMALIZE_AUDIO", value)
    with pytest.raises(ValueError, match=r"--audio-master.*TUBEARCHIVE_NORMALIZE_AUDIO"):
        _validate(_arguments(master_paths))


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("TUBEARCHIVE_TRIM_SILENCE", "true"),
        ("TUBEARCHIVE_DENOISE_LEVEL", "medium"),
        ("TUBEARCHIVE_DENOISE_LEVEL", "typo"),
        ("TUBEARCHIVE_BGM_PATH", "missing.wav"),
        ("TUBEARCHIVE_STABILIZE_CROP", "expand"),
        ("TUBEARCHIVE_SUBTITLE_BURN", "true"),
        ("TUBEARCHIVE_ARCHIVE_POLICY", "move"),
        ("TUBEARCHIVE_ARCHIVE_POLICY", "delete"),
        ("TUBEARCHIVE_ARCHIVE_POLICY", "typo"),
        ("TUBEARCHIVE_BACKUP_REMOTE", "remote:path"),
        ("TUBEARCHIVE_NOTIFY", "true"),
        ("TUBEARCHIVE_NOTIFY_TELEGRAM", "true"),
        ("TUBEARCHIVE_AUTO_LUT", "invalid"),
        ("TUBEARCHIVE_FADE_DURATION", "0.5"),
        ("TUBEARCHIVE_FADE_DURATION", "nan"),
        ("TUBEARCHIVE_FADE_DURATION", "-1"),
        ("TUBEARCHIVE_WATCH_PATHS", "."),
    ],
)
def test_rejects_effects_from_environment(
    master_paths: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch, name: str, value: str
) -> None:
    """환경변수에서 활성화된 영상·오디오 처리와 외부 작업도 거부한다."""
    monkeypatch.setenv(name, value)
    with pytest.raises(ValueError, match=f"--audio-master.*{name}"):
        _validate(_arguments(master_paths))


@pytest.mark.parametrize("value", ["false", "0", "no", "off"])
def test_accepts_explicit_disabled_normalization(
    master_paths: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    """환경변수에서 명시적으로 비활성화한 normalize는 허용한다."""
    monkeypatch.setenv("TUBEARCHIVE_NORMALIZE_AUDIO", value)
    result = _validate(
        [*_arguments(master_paths), "--no-fade", "--subtitle", "--subtitle-lang", "ko"]
    )
    assert not result.normalize_audio
    assert result.subtitle and result.subtitle_lang == "ko"


def test_keeps_cli_env_config_precedence(
    master_paths: tuple[Path, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """CLI 경로는 env보다 우선하고 env false는 config normalize true보다 우선한다."""
    monkeypatch.setenv("TUBEARCHIVE_AUDIO_MASTER", str(tmp_path / "missing-env.wav"))
    monkeypatch.setenv("TUBEARCHIVE_NORMALIZE_AUDIO", "false")
    config = AppConfig(
        general=GeneralConfig(
            audio_master="missing-config.wav",
            audio_master_manifest=str(master_paths[1]),
            normalize_audio=True,
        )
    )
    apply_config_to_env(config)
    result = _validate(["--audio-master", str(master_paths[0])])
    assert result.audio_master == master_paths[0]
    assert result.audio_master_manifest == master_paths[1]
    assert not result.normalize_audio


@pytest.mark.parametrize("field", ["on_transcode", "on_merge", "on_upload", "on_error"])
def test_rejects_configured_hooks(master_paths: tuple[Path, Path], field: str) -> None:
    """설정된 hook이 어떤 이벤트에서도 master 작업으로 실행되지 않게 거부한다."""
    hooks = HooksConfig(**{field: ("do-not-run",)})
    with pytest.raises(ValueError, match=f"--audio-master.*hooks.{field}"):
        _validate(_arguments(master_paths), hooks=hooks)


@pytest.mark.parametrize(
    "text",
    [
        '[general]\nnormalize_audio = "false"',
        "[general]\nfade_duration = nan",
        '[general]\ndenoise_level = "typo"',
        "[general]\naudio_master = 123",
        "[general]\nsilence_threshold = false",
        '[general]\nparallel = "oops"',
        '[archive]\npolicy = "typo"',
        "[hooks]\non_error = 123",
        '[notification]\nenabled = "false"',
        'general = "invalid"',
        "[broken",
    ],
)
def test_rejects_invalid_master_config(tmp_path: Path, text: str) -> None:
    """master 모드에서 상충 설정의 타입·범위·구문 오류를 무시하지 않는다."""
    path = tmp_path / "config.toml"
    path.write_text(text, encoding="utf-8")
    with pytest.raises(ValueError, match=r"--audio-master.*config"):
        load_config(path, strict_audio_master=True)


def test_config_only_pair_enters_master_mode(
    master_paths: tuple[Path, Path], tmp_path: Path
) -> None:
    """config만으로 두 master 경로를 전달하고 비활성 기본값을 적용한다."""
    config_path = tmp_path / "config.toml"
    config_path.write_text(
        "[general]\n"
        f"audio_master = {json.dumps(str(master_paths[0]), ensure_ascii=False)}\n"
        f"audio_master_manifest = {json.dumps(str(master_paths[1]), ensure_ascii=False)}\n",
        encoding="utf-8",
    )
    apply_config_to_env(load_config(config_path))
    result = _validate([])
    assert result.audio_master == master_paths[0]
    assert result.audio_master_manifest == master_paths[1]
    assert not result.normalize_audio


@pytest.mark.parametrize(
    "conflict",
    [["--notify-test"], ["--run-hook", "on_error"], ["--upload-only", "x.mp4"], ["--init-config"]],
)
def test_main_rejects_before_any_side_effect(
    master_paths: tuple[Path, Path], conflict: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    """조기 분기의 부수효과와 오류 hook 모두 실행 전에 exit 2로 막는다."""
    with (
        patch("sys.argv", ["tubearchive", *_arguments(master_paths), *conflict]),
        patch("tubearchive.app.cli.main.run_hooks") as hooks,
        patch("tubearchive.app.cli.main.cmd_upload_only") as upload,
        patch("tubearchive.app.cli.main.cmd_init_config") as initialize,
        patch("tubearchive.infra.notification.Notifier") as notifier,
        patch("tubearchive.app.cli.main.run_pipeline") as pipeline,
        pytest.raises(SystemExit) as exc,
    ):
        main()
    assert exc.value.code == 2
    assert "--audio-master" in capsys.readouterr().err
    for effect in (hooks, upload, initialize, notifier, pipeline):
        effect.assert_not_called()


def test_main_missing_pair_does_not_execute_error_hook(master_paths: tuple[Path, Path]) -> None:
    """쌍 검증 실패가 설정의 on_error hook을 호출하지 않는다."""
    config = AppConfig(hooks=HooksConfig(on_error=("do-not-run",)))
    with (
        patch("sys.argv", ["tubearchive", "--audio-master", str(master_paths[0])]),
        patch("tubearchive.app.cli.main.load_config", return_value=config),
        patch("tubearchive.app.cli.main.run_hooks") as hooks,
        pytest.raises(SystemExit) as exc,
    ):
        main()
    assert exc.value.code == 2
    hooks.assert_not_called()


def test_main_passes_master_options_to_pipeline(master_paths: tuple[Path, Path]) -> None:
    """검증된 경로와 sidecar 옵션을 후속 pipeline 경계에 전달한다."""
    with (
        patch("sys.argv", ["tubearchive", *_arguments(master_paths), "--subtitle"]),
        patch("tubearchive.app.cli.main.run_pipeline", return_value=Path("result.mp4")) as pipeline,
        patch("tubearchive.app.cli.main.run_hooks") as hooks,
        patch("tubearchive.app.cli.main._upload_after_pipeline") as upload,
    ):
        main()
    actual = pipeline.call_args.args[0]
    assert actual.audio_master == master_paths[0]
    assert actual.audio_master_manifest == master_paths[1]
    assert actual.subtitle
    hooks.assert_not_called()
    upload.assert_not_called()


def test_master_runtime_failure_does_not_execute_hooks(master_paths: tuple[Path, Path]) -> None:
    """pipeline 실패도 일반 사용자 hook 경계로 보내지 않는다."""
    with (
        patch("sys.argv", ["tubearchive", *_arguments(master_paths)]),
        patch("tubearchive.app.cli.main.run_pipeline", side_effect=RuntimeError("failed")),
        patch("tubearchive.app.cli.main.run_hooks") as hooks,
        pytest.raises(SystemExit) as exc,
    ):
        main()
    assert exc.value.code == 1
    hooks.assert_not_called()


def test_master_dry_run_is_read_only(
    master_paths: tuple[Path, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    """dry-run은 master 옵션을 표시하고 렌더를 호출하지 않는다."""
    with (
        patch("sys.argv", ["tubearchive", *_arguments(master_paths), "--dry-run"]),
        patch("tubearchive.app.cli.main.run_pipeline") as pipeline,
        patch("tubearchive.app.cli.pipeline.scan_videos") as scan,
    ):
        main()
    output = capsys.readouterr().err
    assert str(master_paths[0]) in output
    assert "stream-copy" in output
    pipeline.assert_not_called()
    scan.assert_not_called()


def test_allows_metadata_queries_with_master_options(master_paths: tuple[Path, Path]) -> None:
    """catalog를 읽기 전용 router로 보내고 일반 DB 경로나 master 렌더는 실행하지 않는다."""
    with (
        patch("sys.argv", ["tubearchive", *_arguments(master_paths), "--catalog"]),
        patch("tubearchive.app.cli.main.cmd_catalog") as catalog,
        patch(
            "tubearchive.app.cli.audio_master_queries.run_audio_master_query", return_value=True
        ) as query,
        patch("tubearchive.app.cli.main.run_pipeline") as pipeline,
    ):
        main()
    query.assert_called_once()
    assert query.call_args.args[0].catalog
    catalog.assert_not_called()
    pipeline.assert_not_called()


def test_tui_rejects_master_options(master_paths: tuple[Path, Path]) -> None:
    """TUI는 master 옵션을 무시하거나 실행하지 않고 CLI 전용임을 알린다."""
    with (
        patch("sys.argv", ["tubearchive", "tui", *_arguments(master_paths)]),
        patch("tubearchive.app.tui.launch_tui") as launch,
        pytest.raises(SystemExit) as exc,
    ):
        main()
    assert exc.value.code == 2
    launch.assert_not_called()


def test_normal_init_config_does_not_inject_environment() -> None:
    """일반 init-config는 이전처럼 환경변수 주입 없이 실행한다."""
    with (
        patch("sys.argv", ["tubearchive", "--init-config"]),
        patch("tubearchive.app.cli.main.cmd_init_config") as initialize,
        patch("tubearchive.app.cli.main.apply_config_to_env") as apply,
    ):
        main()
    initialize.assert_called_once()
    apply.assert_not_called()


@pytest.mark.parametrize("option", ["--no-auto-lut", "--no-auto-wb", "--no-fade"])
def test_respects_explicit_filter_disable_over_environment(
    master_paths: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch, option: str
) -> None:
    """명시 비활성 옵션이 유효한 env filter 설정보다 우선한다."""
    name, value = {
        "--no-auto-lut": ("TUBEARCHIVE_AUTO_LUT", "true"),
        "--no-auto-wb": ("TUBEARCHIVE_AUTO_WHITE_BALANCE", "true"),
        "--no-fade": ("TUBEARCHIVE_FADE_DURATION", "0.5"),
    }[option]
    monkeypatch.setenv(name, value)
    result = _validate([*_arguments(master_paths), option])
    assert result.fade_duration == 0.0
    assert not result.auto_lut and not result.auto_white_balance


def test_option_provenance_respects_argument_separator_and_parser_reuse(
    master_paths: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """-- 뒤의 파일명을 옵션으로 오인하지 않고 parser 재사용 시 provenance를 초기화한다."""
    named_like_option = tmp_path / "--normalize-audio"
    named_like_option.write_bytes(b"unit fixture")
    monkeypatch.chdir(tmp_path)
    parser = create_parser()
    parser.parse_args(["--normalize-audio"])
    args = parser.parse_args([*_arguments(master_paths), "--", named_like_option.name])
    result = validate_args(args, provided_options=parser.provided_options)
    assert result.targets == [Path(named_like_option.name)]
    assert "--normalize-audio" not in parser.provided_options


def test_tui_rejects_config_master_pair(master_paths: tuple[Path, Path]) -> None:
    """config에서 받은 master 경로도 TUI 진입 전에 거부한다."""
    config = AppConfig(
        general=GeneralConfig(
            audio_master=str(master_paths[0]), audio_master_manifest=str(master_paths[1])
        )
    )
    with (
        patch("sys.argv", ["tubearchive", "tui"]),
        patch("tubearchive.app.cli.main.load_config", return_value=config),
        patch("tubearchive.app.tui.launch_tui") as launch,
        pytest.raises(SystemExit) as exc,
    ):
        main()
    assert exc.value.code == 2
    launch.assert_not_called()


def test_master_existing_output_reports_conflict_without_traceback(
    master_paths: tuple[Path, Path],
) -> None:
    """기존 출력과의 충돌은 사용자에게 파일명과 오류만 알려준다."""
    output = master_paths[0].parent / "existing.mp4"
    output.write_bytes(b"preserve")
    with (
        patch("sys.argv", ["tubearchive", *_arguments(master_paths), "-o", str(output)]),
        patch("tubearchive.app.cli.main.logger") as logger,
        pytest.raises(SystemExit) as exc,
    ):
        main()
    assert exc.value.code == 1
    assert output.read_bytes() == b"preserve"
    assert not output.with_suffix(".audio-master.json").exists()
    logger.exception.assert_not_called()
    assert output.name in str(logger.error.call_args)


@pytest.mark.parametrize("args", [["-j2"], ["-vj2"], ["-j0"], ["--period", "2026"]])
def test_master_rejects_compact_options_and_orphan_filters_before_render(
    args: list[str], master_paths: tuple[Path, Path]
) -> None:
    with (
        patch("sys.argv", ["tubearchive", *_arguments(master_paths), *args]),
        patch("tubearchive.app.cli.main.run_pipeline", return_value=Path("out.mp4")) as pipeline,
        pytest.raises(SystemExit) as exc,
    ):
        main()
    assert exc.value.code == 2
    pipeline.assert_not_called()


def test_broken_config_only_master_never_runs_ordinary_pipeline(
    master_paths: tuple[Path, Path], tmp_path: Path
) -> None:
    config = tmp_path / "invalid.toml"
    config.write_text(
        f'[general]\naudio_master="{master_paths[0]}"\naudio_master_manifest="{master_paths[1]}"\n[broken'
    )
    with (
        patch("sys.argv", ["tubearchive", "--config", str(config)]),
        patch("tubearchive.app.cli.main.run_pipeline", return_value=Path("out.mp4")) as pipeline,
        patch("tubearchive.app.cli.main.run_hooks") as hooks,
        pytest.raises(SystemExit) as exc,
    ):
        main()
    assert exc.value.code == 2
    pipeline.assert_not_called()
    hooks.assert_not_called()


@pytest.mark.parametrize("source", ["env", "config"])
def test_master_home_output_matches_dry_run_and_render(
    master_paths: tuple[Path, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    source: str,
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    output = tmp_path / "videos"
    output.mkdir()
    argv = ["tubearchive", *_arguments(master_paths)]
    if source == "env":
        monkeypatch.setenv("TUBEARCHIVE_OUTPUT_DIR", "~/videos")
    else:
        config = tmp_path / "test.toml"
        config.write_text('[general]\noutput_dir = "~/videos"')
        argv.extend(["--config", str(config)])
    with patch("sys.argv", [*argv, "--dry-run"]):
        main()
    assert str(output) in capsys.readouterr().err
    with (
        patch("sys.argv", argv),
        patch("tubearchive.app.cli.main.run_pipeline", return_value=Path("out.mp4")) as pipeline,
    ):
        main()
    assert pipeline.call_args.args[0].output_dir == output


def test_master_rejects_unknown_home_directory(
    master_paths: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TUBEARCHIVE_OUTPUT_DIR", "~tubearchive-nonexistent-home-12345")
    with (
        patch("sys.argv", ["tubearchive", *_arguments(master_paths)]),
        pytest.raises(SystemExit) as exc,
    ):
        main()
    assert exc.value.code == 2


@pytest.mark.parametrize("case", ["table-array", "nul", "huge", "missing", "directory", "empty"])
def test_bad_explicit_config_cannot_start_an_ordinary_job(case, master_paths, tmp_path):
    config = tmp_path / "job.toml"
    header = "[[general]]" if case == "table-array" else "[general]"
    master = str(master_paths[0]) + ("\0unsafe" if case == "nul" else "")
    text = (
        f"{header}\naudio_master={json.dumps(master)}\n"
        f"audio_master_manifest={json.dumps(str(master_paths[1]))}\n"
    )
    if case == "huge":
        text += "fade_duration=" + "9" * 400
    if case == "directory":
        config.mkdir()
    elif case != "missing":
        config.write_text(text)
    with (
        patch("sys.argv", ["tubearchive", "--config", "" if case == "empty" else str(config)]),
        patch("tubearchive.app.cli.main.run_pipeline", return_value=Path("out.mp4")) as pipeline,
        patch("tubearchive.app.cli.main.run_hooks") as hooks,
        pytest.raises(SystemExit) as exc,
    ):
        main()
    assert exc.value.code == 2
    pipeline.assert_not_called()
    hooks.assert_not_called()


@pytest.mark.parametrize(
    "option,value",
    [
        ("--output", ""),
        ("-o", "  "),
        ("--output-dir", ""),
        ("--output", "out.mov"),
        ("--output", "~tubearchive-nonexistent-home-12345/out.mp4"),
        ("--output-dir", "~tubearchive-nonexistent-home-12345"),
        ("--output", "file/out.mp4"),
    ],
)
def test_invalid_master_destination_rejected_even_in_dry_run(
    master_paths, tmp_path, monkeypatch, option, value
):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "file").touch()
    argv = ["tubearchive", *_arguments(master_paths), "--dry-run", option, value]
    with (
        patch("sys.argv", argv),
        patch("tubearchive.app.cli.main.run_pipeline") as pipeline,
        pytest.raises(SystemExit) as exc,
    ):
        main()
    assert exc.value.code == 2
    pipeline.assert_not_called()


@pytest.mark.parametrize("flag", ["--json", "--csv"])
def test_orphan_master_export_is_an_option_error(master_paths, flag):
    with (
        patch("sys.argv", ["tubearchive", *_arguments(master_paths), flag]),
        patch("tubearchive.app.cli.main.run_pipeline") as pipeline,
        patch("tubearchive.app.cli.main.run_hooks") as hooks,
        pytest.raises(SystemExit) as exc,
    ):
        main()
    assert exc.value.code == 2
    pipeline.assert_not_called()
    hooks.assert_not_called()


@pytest.mark.parametrize(
    "arguments",
    [
        ["--config", "job.toml"],
        [".", "--config=job.toml"],
        [".", "--config"],
        ["--config", "absent"],
    ],
)
def test_tui_cannot_ignore_explicit_master_or_missing_config(
    arguments, tmp_path, master_paths, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "job.toml").write_text(
        f'[general]\naudio_master="{master_paths[0]}"\naudio_master_manifest="{master_paths[1]}"'
    )
    with (
        patch("sys.argv", ["tubearchive", "tui", *arguments]),
        patch("tubearchive.app.tui.launch_tui") as launch,
        pytest.raises(SystemExit) as exc,
    ):
        main()
    assert exc.value.code == 2
    launch.assert_not_called()


@pytest.mark.parametrize(
    "arguments", [["--config=job.toml", "clips"], ["clips", "--config", "job.toml"]]
)
def test_tui_explicit_ordinary_config_keeps_initial_path(arguments, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "job.toml").write_text("[general]\nparallel = 3")
    with (
        patch("sys.argv", ["tubearchive", "tui", *arguments]),
        patch("tubearchive.app.tui.launch_tui") as launch,
    ):
        main()
    assert launch.call_args.kwargs["initial_path"] == "clips"
    assert launch.call_args.kwargs["config"].general.parallel == 3


@pytest.mark.parametrize("command", [[], ["tui"]])
@pytest.mark.parametrize("failure", [PermissionError("access denied"), OSError(5, "I/O error")])
def test_default_config_stat_error_never_starts_cli_or_tui(tmp_path, monkeypatch, command, failure):
    stat = Path.stat

    def fail_config(path, **kwargs):
        if path == tmp_path / "missing.toml":
            raise failure
        return stat(path, **kwargs)

    monkeypatch.setattr(Path, "stat", fail_config)
    with (
        patch("sys.argv", ["tubearchive", *command]),
        patch("tubearchive.app.cli.main.run_pipeline", return_value=Path("output.mp4")) as pipeline,
        patch("tubearchive.app.tui.launch_tui") as launch,
        pytest.raises(SystemExit) as exc,
    ):
        main()
    assert exc.value.code == 2
    pipeline.assert_not_called()
    launch.assert_not_called()


@pytest.mark.parametrize(
    "watch_option",
    ['paths=["abc\\u0000def"]', "poll_interval=" + "9" * 400, 'log_path="~no-such-home-12345/log"'],
)
def test_invalid_watch_settings_with_master_are_option_errors(tmp_path, master_paths, watch_option):
    config = tmp_path / "job.toml"
    config.write_text(f"[watch]\n{watch_option}\n")
    with (
        patch("sys.argv", ["tubearchive", *_arguments(master_paths), "--config", str(config)]),
        patch("tubearchive.app.cli.main.run_pipeline") as pipeline,
        pytest.raises(SystemExit) as exc,
    ):
        main()
    assert exc.value.code == 2
    pipeline.assert_not_called()
