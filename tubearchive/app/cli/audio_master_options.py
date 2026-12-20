"""CLI 전용 PCM master의 경로 및 상충 옵션 검증."""

from __future__ import annotations

import argparse
import math
import os
from pathlib import Path

from tubearchive import config
from tubearchive.app.queries.catalog import normalize_status_filter

_ALLOWED_OPTIONS = frozenset(
    {
        "--audio-master",
        "--audio-master-manifest",
        "--config",
        "--output",
        "-o",
        "--output-dir",
        "--dry-run",
        "--verbose",
        "-v",
        "--no-fade",
        "--fade-duration",
        "--no-auto-lut",
        "--no-auto-wb",
        "--subtitle",
        "--subtitle-model",
        "--subtitle-format",
        "--subtitle-lang",
        "--catalog",
        "--search",
        "--device",
        "--status",
        "--status-detail",
        "--json",
        "--csv",
        "--stats",
        "--period",
        "--project-list",
        "--project-detail",
    }
)
_BOOLEAN_EFFECTS = (
    config.ENV_NORMALIZE_AUDIO,
    config.ENV_AUTO_PORTRAIT,
    config.ENV_DENOISE,
    config.ENV_TRIM_SILENCE,
    config.ENV_STABILIZE,
    config.ENV_SUBTITLE_BURN,
    config.ENV_BGM_LOOP,
    config.ENV_BACKUP_INCLUDE_ORIGINALS,
    config.ENV_VIDEO_DENOISE,
    config.ENV_AUTO_LUT,
    config.ENV_AUTO_WHITE_BALANCE,
    config.ENV_NOTIFY,
    config.ENV_NOTIFY_MACOS,
    config.ENV_NOTIFY_TELEGRAM,
    config.ENV_NOTIFY_DISCORD,
    config.ENV_NOTIFY_SLACK,
)
_VALUE_EFFECTS = (
    config.ENV_PORTRAIT_BACKGROUND,
    config.ENV_DENOISE_LEVEL,
    config.ENV_STABILIZE_STRENGTH,
    config.ENV_STABILIZE_CROP,
    config.ENV_BGM_PATH,
    config.ENV_BGM_VOLUME,
    config.ENV_BACKUP_REMOTE,
    config.ENV_VIDEO_DENOISE_LEVEL,
    config.ENV_TEMPLATE_INTRO,
    config.ENV_TEMPLATE_OUTRO,
    config.ENV_WATCH_PATHS,
    config.ENV_SILENCE_THRESHOLD,
    config.ENV_SILENCE_MIN_DURATION,
    config.ENV_PARALLEL,
    config.ENV_CODEC,
)
_FORBIDDEN_FIELDS = (
    "codec",
    "normalize_audio",
    "auto_portrait",
    "portrait_background",
    "denoise",
    "denoise_level",
    "external_audio",
    "external_audio_dir",
    "sync_audio_clap",
    "external_audio_drift_correction",
    "external_audio_clip_adjust",
    "bgm",
    "bgm_loop",
    "bgm_volume",
    "detect_silence",
    "trim_silence",
    "stabilize",
    "stabilize_strength",
    "stabilize_crop",
    "timelapse",
    "timelapse_audio",
    "timelapse_resolution",
    "lut",
    "auto_lut",
    "lut_before_hdr",
    "video_denoise",
    "video_denoise_level",
    "wb_kelvin",
    "wb_preset",
    "auto_white_balance",
    "watermark",
    "template_intro",
    "template_outro",
    "subtitle_burn",
    "upload",
    "upload_only",
    "archive_originals",
    "archive_force",
    "backup",
    "backup_all",
    "notify",
    "notify_test",
    "run_hook",
    "init_config",
    "watch",
    "split_duration",
    "split_size",
    "reorder",
    "sort",
    "exclude",
    "include_only",
    "project",
    "reset_build",
    "reset_upload",
    "fix_device_models",
    "export_db",
    "import_db",
    "youtube_auth",
    "setup_youtube",
    "list_playlists",
    "schedule",
    "thumbnail",
    "thumbnail_at",
    "quality_report",
)


def audio_master_requested(args: argparse.Namespace) -> bool:
    """미완성/빈 설정도 요청으로 인식하여 일반 pipeline으로 빠지지 않게 한다."""
    return (
        getattr(args, "audio_master", None) is not None
        or getattr(args, "audio_master_manifest", None) is not None
        or config.ENV_AUDIO_MASTER in os.environ
        or config.ENV_AUDIO_MASTER_MANIFEST in os.environ
    )


def _environment_bool(name: str) -> bool:
    value = os.environ[name].strip().lower()
    if value not in {"true", "false", "1", "0", "yes", "no", "on", "off"}:
        raise ValueError(f"--audio-master: invalid boolean in {name}")
    return value in {"true", "1", "yes", "on"}


def _validate_environment(args: argparse.Namespace) -> None:
    for name in _BOOLEAN_EFFECTS:
        if name not in os.environ:
            continue
        enabled = _environment_bool(name)
        if name == config.ENV_AUTO_LUT and getattr(args, "no_auto_lut", False):
            continue
        if name == config.ENV_AUTO_WHITE_BALANCE and getattr(args, "no_auto_white_balance", False):
            continue
        if enabled:
            raise ValueError(f"--audio-master conflicts with {name}")
    for name in _VALUE_EFFECTS:
        if name in os.environ:
            raise ValueError(f"--audio-master conflicts with {name}")
    if config.ENV_GROUP_SEQUENCES in os.environ:
        _environment_bool(config.ENV_GROUP_SEQUENCES)
    policy = os.environ.get(config.ENV_ARCHIVE_POLICY, "keep").strip().lower()
    if policy != "keep":
        raise ValueError(f"--audio-master conflicts with {config.ENV_ARCHIVE_POLICY}")
    for name, choices in (
        (config.ENV_SUBTITLE_MODEL, ("tiny", "base", "small", "medium", "large")),
        (config.ENV_SUBTITLE_FORMAT, ("srt", "vtt")),
    ):
        if name in os.environ and os.environ[name].strip().lower() not in choices:
            raise ValueError(f"--audio-master: invalid value in {name}")
    if config.ENV_WATCH_LOG in os.environ:
        try:
            config.get_default_watch_log_path()
        except (OSError, RuntimeError) as exc:
            raise ValueError(f"--audio-master: invalid path in {config.ENV_WATCH_LOG}") from exc
    if config.ENV_OUTPUT_DIR in os.environ and getattr(args, "output_dir", None) is None:
        directory = os.environ[config.ENV_OUTPUT_DIR]
        try:
            valid = bool(directory.strip()) and Path(directory).expanduser().is_dir()
        except OSError, RuntimeError:
            valid = False
        if not valid:
            raise ValueError(f"--audio-master: invalid directory in {config.ENV_OUTPUT_DIR}")


def _validate_fade(args: argparse.Namespace) -> None:
    raw: object = getattr(args, "fade_duration", None)
    label = "--fade-duration"
    if raw is None and config.ENV_FADE_DURATION in os.environ:
        raw = os.environ[config.ENV_FADE_DURATION]
        label = config.ENV_FADE_DURATION
    if raw is None:
        return
    try:
        if isinstance(raw, bool) or not isinstance(raw, (int, float, str)):
            raise ValueError
        value = float(raw)
    except ValueError as exc:
        raise ValueError(f"--audio-master: invalid finite number in {label}") from exc
    if not math.isfinite(value) or value < 0:
        raise ValueError(f"--audio-master: invalid finite non-negative number in {label}")
    if value > 0 and not getattr(args, "no_fade", False):
        raise ValueError(f"--audio-master conflicts with {label}")


def validate_audio_master_options(
    args: argparse.Namespace,
    *,
    provided_options: frozenset[str] = frozenset(),
    hooks: config.HooksConfig | None = None,
) -> tuple[Path | None, Path | None]:
    """CLI/env/config가 합성된 경로를 반환하며 media 내용 검증은 consumer에 맡긴다."""
    if not audio_master_requested(args):
        return None, None
    master_arg = getattr(args, "audio_master", None)
    manifest_arg = getattr(args, "audio_master_manifest", None)
    master_value = master_arg if master_arg is not None else os.environ.get(config.ENV_AUDIO_MASTER)
    manifest_value = (
        manifest_arg
        if manifest_arg is not None
        else os.environ.get(config.ENV_AUDIO_MASTER_MANIFEST)
    )
    if master_value is None or manifest_value is None:
        raise ValueError("--audio-master and --audio-master-manifest must be specified together")
    # argparse는 -j2, -vj2도 허용하므로 원본 인자 문자열 외에 파싱 결과를 검사한다.
    if getattr(args, "parallel", None) is not None:
        raise ValueError("--audio-master conflicts with --parallel")
    if getattr(args, "period", None) is not None and not getattr(args, "stats", False):
        raise ValueError("--audio-master: --period requires --stats")
    if (getattr(args, "json", False) or getattr(args, "csv", False)) and not (
        args.catalog
        or args.search is not None
        or args.device is not None
        or normalize_status_filter(args.status) is not None
        or (args.json and (args.project_list or args.project_detail is not None))
    ):
        raise ValueError("--audio-master: --json/--csv requires a compatible query")
    for option in sorted(provided_options - _ALLOWED_OPTIONS):
        raise ValueError(f"--audio-master conflicts with {option}")
    # Python 호출자가 Namespace를 직접 만들 때도 활성 부수효과는 거부한다.
    for field in _FORBIDDEN_FIELDS:
        if getattr(args, field, None):
            raise ValueError(f"--audio-master conflicts with --{field.replace('_', '-')}")
    for field, default in (
        ("external_audio_scope", "single"),
        ("external_audio_mode", "replace"),
        ("external_audio_offset", 0.0),
        ("external_audio_wav_offset", 0.0),
        ("external_audio_min_confidence", 0.6),
        ("external_audio_match_window", 300.0),
        ("camera_audio_volume", 0.1),
    ):
        if getattr(args, field, default) != default:
            raise ValueError(f"--audio-master conflicts with --{field.replace('_', '-')}")
    if hooks is not None:
        for event in ("on_transcode", "on_merge", "on_upload", "on_error"):
            if getattr(hooks, event):
                raise ValueError(f"--audio-master conflicts with config hooks.{event}")
    _validate_environment(args)
    _validate_fade(args)
    paths: list[Path] = []
    for option, value in (
        ("--audio-master", master_value),
        ("--audio-master-manifest", manifest_value),
    ):
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"{option}: expected non-empty file path")
        try:
            path = Path(value).expanduser().resolve()
            if not path.is_file():
                raise ValueError(f"{option}: file does not exist")
        except (OSError, RuntimeError) as exc:
            raise ValueError(f"{option}: cannot resolve file path") from exc
        paths.append(path)
    return paths[0], paths[1]
