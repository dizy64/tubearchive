"""TOML 설정 파일 및 환경변수 기본값 관리.

``~/.tubearchive/config.toml`` 에서 사용자 설정을 로드하고,
환경변수 Shim 패턴으로 기존 모듈의 ``os.environ.get()`` 코드를
변경하지 않고 설정값을 주입한다.

우선순위::

    CLI 옵션 > 선택한 프리셋 > 환경변수 > config.toml > 기본값

또한 환경변수에서 개별 기본값을 읽어오는 헬퍼 함수
(``get_default_parallel``, ``get_default_denoise`` 등)도 이 모듈에서 제공한다.
"""

from __future__ import annotations

import contextlib
import logging
import os
import stat
import sys
import tempfile
import tomllib
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field, fields, is_dataclass
from functools import cache
from importlib.resources import files
from pathlib import Path
from typing import Any, Literal, cast, get_args, get_origin, get_type_hints

from tubearchive.infra.ffmpeg.constants import WB_PRESETS
from tubearchive.infra.ffmpeg.profiles import CODEC_PROFILES

logger = logging.getLogger(__name__)

# 환경변수 매핑
ENV_OUTPUT_DIR = "TUBEARCHIVE_OUTPUT_DIR"
ENV_CODEC = "TUBEARCHIVE_CODEC"
ENV_PARALLEL = "TUBEARCHIVE_PARALLEL"
ENV_DB_PATH = "TUBEARCHIVE_DB_PATH"
ENV_YOUTUBE_CLIENT_SECRETS = "TUBEARCHIVE_YOUTUBE_CLIENT_SECRETS"
ENV_YOUTUBE_TOKEN = "TUBEARCHIVE_YOUTUBE_TOKEN"
ENV_YOUTUBE_PLAYLIST = "TUBEARCHIVE_YOUTUBE_PLAYLIST"
ENV_UPLOAD_CHUNK_MB = "TUBEARCHIVE_UPLOAD_CHUNK_MB"
PORTRAIT_BACKGROUNDS = ("blur", "black", "white")
ENV_PORTRAIT_BACKGROUND = "TUBEARCHIVE_PORTRAIT_BACKGROUND"
ENV_AUTO_PORTRAIT = "TUBEARCHIVE_AUTO_PORTRAIT"
ENV_DENOISE = "TUBEARCHIVE_DENOISE"
ENV_DENOISE_LEVEL = "TUBEARCHIVE_DENOISE_LEVEL"
ENV_NORMALIZE_AUDIO = "TUBEARCHIVE_NORMALIZE_AUDIO"
ENV_AUDIO_MASTER = "TUBEARCHIVE_AUDIO_MASTER"
ENV_AUDIO_MASTER_MANIFEST = "TUBEARCHIVE_AUDIO_MASTER_MANIFEST"
ENV_GROUP_SEQUENCES = "TUBEARCHIVE_GROUP_SEQUENCES"
ENV_FADE_DURATION = "TUBEARCHIVE_FADE_DURATION"
ENV_BACKUP_REMOTE = "TUBEARCHIVE_BACKUP_REMOTE"
ENV_BACKUP_INCLUDE_ORIGINALS = "TUBEARCHIVE_BACKUP_INCLUDE_ORIGINALS"
ENV_TRIM_SILENCE = "TUBEARCHIVE_TRIM_SILENCE"
ENV_SILENCE_THRESHOLD = "TUBEARCHIVE_SILENCE_THRESHOLD"
ENV_SILENCE_MIN_DURATION = "TUBEARCHIVE_SILENCE_MIN_DURATION"
ENV_BGM_PATH = "TUBEARCHIVE_BGM_PATH"
ENV_BGM_VOLUME = "TUBEARCHIVE_BGM_VOLUME"
ENV_BGM_LOOP = "TUBEARCHIVE_BGM_LOOP"
ENV_ARCHIVE_POLICY = "TUBEARCHIVE_ARCHIVE_POLICY"
ENV_ARCHIVE_DESTINATION = "TUBEARCHIVE_ARCHIVE_DESTINATION"
ENV_STABILIZE = "TUBEARCHIVE_STABILIZE"
ENV_STABILIZE_STRENGTH = "TUBEARCHIVE_STABILIZE_STRENGTH"
ENV_STABILIZE_CROP = "TUBEARCHIVE_STABILIZE_CROP"
ENV_AUTO_LUT = "TUBEARCHIVE_AUTO_LUT"
ENV_VIDEO_DENOISE = "TUBEARCHIVE_VIDEO_DENOISE"
ENV_VIDEO_DENOISE_LEVEL = "TUBEARCHIVE_VIDEO_DENOISE_LEVEL"
ENV_AUTO_WHITE_BALANCE = "TUBEARCHIVE_AUTO_WHITE_BALANCE"
ENV_WATCH_PATHS = "TUBEARCHIVE_WATCH_PATHS"
ENV_WATCH_POLL_INTERVAL = "TUBEARCHIVE_WATCH_POLL_INTERVAL"
ENV_WATCH_STABILITY_CHECKS = "TUBEARCHIVE_WATCH_STABILITY_CHECKS"
ENV_WATCH_LOG = "TUBEARCHIVE_WATCH_LOG_PATH"
ENV_TEMPLATE_INTRO = "TUBEARCHIVE_TEMPLATE_INTRO"
ENV_TEMPLATE_OUTRO = "TUBEARCHIVE_TEMPLATE_OUTRO"
ENV_SUBTITLE_LANG = "TUBEARCHIVE_SUBTITLE_LANG"
ENV_SUBTITLE_MODEL = "TUBEARCHIVE_SUBTITLE_MODEL"
ENV_SUBTITLE_FORMAT = "TUBEARCHIVE_SUBTITLE_FORMAT"
ENV_SUBTITLE_BURN = "TUBEARCHIVE_SUBTITLE_BURN"

# 알림 설정
ENV_NOTIFY = "TUBEARCHIVE_NOTIFY"
ENV_NOTIFY_MACOS = "TUBEARCHIVE_NOTIFY_MACOS"
ENV_NOTIFY_MACOS_SOUND = "TUBEARCHIVE_NOTIFY_MACOS_SOUND"
ENV_NOTIFY_TELEGRAM = "TUBEARCHIVE_NOTIFY_TELEGRAM"
ENV_TELEGRAM_BOT_TOKEN = "TUBEARCHIVE_TELEGRAM_BOT_TOKEN"
ENV_TELEGRAM_CHAT_ID = "TUBEARCHIVE_TELEGRAM_CHAT_ID"
ENV_NOTIFY_DISCORD = "TUBEARCHIVE_NOTIFY_DISCORD"
ENV_DISCORD_WEBHOOK_URL = "TUBEARCHIVE_DISCORD_WEBHOOK_URL"
ENV_NOTIFY_SLACK = "TUBEARCHIVE_NOTIFY_SLACK"
ENV_SLACK_WEBHOOK_URL = "TUBEARCHIVE_SLACK_WEBHOOK_URL"


OUTPUT_CODECS = tuple(CODEC_PROFILES)
PROGRESS_MODES = ("simple", "rich", "tui")
_LEVELS = ("light", "medium", "heavy")
_CROPS = ("crop", "expand")
_MODELS = ("tiny", "base", "small", "medium", "large")
_FORMATS = ("srt", "vtt")
_POLICIES = ("keep", "move", "delete")


def _valid_workers(value: object) -> bool:
    return type(value) is int and value > 0


def _path(raw: str) -> Path:
    return Path(raw).expanduser()


def _file(raw: str) -> Path:
    path = _path(raw)
    if not path.is_file():
        raise ValueError
    return path


def _directory(raw: str) -> Path:
    # 출력 디렉터리만 확장 실패 시 기본값을 사용한다. watch 경로 오류는 PCM 검증에 전달한다.
    try:
        path = _path(raw)
    except RuntimeError as exc:
        raise ValueError from exc
    if not path.is_dir():
        raise ValueError
    return path


def _language(raw: str) -> str | None:
    return raw.strip().lower() or None


def _valid_commands(raw: object) -> bool:
    items = raw if isinstance(raw, list) else [raw]
    return all(isinstance(item, str) and item.strip() for item in items)


def _valid_paths(raw: object) -> bool:
    return isinstance(raw, list) and all(
        isinstance(item, str) and item.strip() and "\x00" not in item for item in raw
    )


def _setting[T](
    default: T,
    env: str | None = None,
    *,
    choices: tuple[str, ...] = (),
    strict_choices: bool = False,
    int_keywords: tuple[str, ...] = (),
    minimum: int | None = None,
    maximum: int | None = None,
    positive: bool = False,
    pcm: bool | Callable[[object], bool] = False,
    normalize: Callable[[str], str | None] | None = None,
    allow_scalar: bool = True,
    strip_items: bool = False,
    fallback: object = None,
    env_parse: Callable[[str], object] | None = None,
    env_check: Callable[[object], bool] | None = None,
) -> T:
    """default는 파일에서 생략한 값, fallback은 환경변수 조회에서 쓸 기본값이다."""
    return field(
        default=default,
        metadata={
            "env": env,
            "choices": choices,
            "strict_choices": strict_choices,
            "int_keywords": int_keywords,
            "minimum": minimum,
            "maximum": maximum,
            "positive": positive,
            "pcm": pcm,
            "normalize": normalize,
            "allow_scalar": allow_scalar,
            "strip_items": strip_items,
            "fallback": fallback,
            "env_parse": env_parse,
            "env_check": env_check,
        },
    )


@dataclass(frozen=True)
class GeneralConfig:
    # 잘못된 코덱을 미지정으로 처리하면 단일 파일을 원본 그대로 전송할 수 있다.
    codec: str | None = _setting(
        None, ENV_CODEC, choices=OUTPUT_CODECS, strict_choices=True, pcm=True
    )
    progress: str | None = _setting(None, choices=PROGRESS_MODES, pcm=True)
    output_dir: str | None = _setting(None, ENV_OUTPUT_DIR, env_parse=_directory, pcm=True)
    # 일반 TOML은 기존대로 정수를 보존하고 작업자 수를 결정할 때와 PCM 검증에서만 양수를 요구한다.
    parallel: int | None = _setting(
        None, ENV_PARALLEL, fallback=1, env_check=_valid_workers, pcm=_valid_workers
    )
    db_path: str | None = _setting(None, ENV_DB_PATH)
    portrait_background: str | None = _setting(
        None,
        ENV_PORTRAIT_BACKGROUND,
        choices=PORTRAIT_BACKGROUNDS,
        fallback="blur",
        strict_choices=True,
        pcm=True,
    )
    auto_portrait: bool | None = _setting(None, ENV_AUTO_PORTRAIT, fallback=False, pcm=True)
    denoise: bool | None = _setting(None, ENV_DENOISE, fallback=False, pcm=True)
    denoise_level: str | None = _setting(None, ENV_DENOISE_LEVEL, choices=_LEVELS, pcm=True)
    normalize_audio: bool | None = _setting(None, ENV_NORMALIZE_AUDIO, fallback=True, pcm=True)
    audio_master: str | None = _setting(None, ENV_AUDIO_MASTER, pcm=True)
    audio_master_manifest: str | None = _setting(None, ENV_AUDIO_MASTER_MANIFEST, pcm=True)
    group_sequences: bool | None = _setting(None, ENV_GROUP_SEQUENCES, fallback=True, pcm=True)
    fade_duration: float | None = _setting(
        None, ENV_FADE_DURATION, fallback=0.5, minimum=0, pcm=True
    )
    trim_silence: bool | None = _setting(None, ENV_TRIM_SILENCE, pcm=True)
    silence_threshold: str | None = _setting(None, ENV_SILENCE_THRESHOLD, pcm=True)
    silence_min_duration: float | None = _setting(
        None, ENV_SILENCE_MIN_DURATION, positive=True, pcm=True
    )
    stabilize: bool | None = _setting(None, ENV_STABILIZE, fallback=False, pcm=True)
    stabilize_strength: str | None = _setting(
        None, ENV_STABILIZE_STRENGTH, choices=_LEVELS, pcm=True
    )
    stabilize_crop: str | None = _setting(None, ENV_STABILIZE_CROP, choices=_CROPS, pcm=True)
    subtitle_lang: str | None = _setting(None, ENV_SUBTITLE_LANG, normalize=_language, pcm=True)
    subtitle_model: str | None = _setting(None, ENV_SUBTITLE_MODEL, choices=_MODELS, pcm=True)
    subtitle_format: str | None = _setting(None, ENV_SUBTITLE_FORMAT, choices=_FORMATS, pcm=True)
    subtitle_burn: bool | None = _setting(None, ENV_SUBTITLE_BURN, fallback=False, pcm=True)


@dataclass(frozen=True)
class BGMConfig:
    bgm_path: str | None = _setting(None, ENV_BGM_PATH, env_parse=_file, pcm=True)
    bgm_volume: float | None = _setting(None, ENV_BGM_VOLUME, minimum=0, maximum=1, pcm=True)
    bgm_loop: bool | None = _setting(None, ENV_BGM_LOOP, fallback=False, pcm=True)


type UploadChunk = int | Literal["single"]
MIN_CHUNK_MB = 1


@dataclass(frozen=True)
class YouTubeConfig:
    client_secrets: str | None = _setting(None, ENV_YOUTUBE_CLIENT_SECRETS)
    token: str | None = _setting(None, ENV_YOUTUBE_TOKEN)
    playlist: list[str] = field(default_factory=list, metadata={"env": ENV_YOUTUBE_PLAYLIST})
    upload_chunk_mb: int | Literal["single"] | None = _setting(
        None,
        ENV_UPLOAD_CHUNK_MB,
        minimum=MIN_CHUNK_MB,
        int_keywords=("single",),
    )
    upload_privacy: str | None = _setting(None, choices=("public", "unlisted", "private"))


@dataclass(frozen=True)
class TemplateConfig:
    intro: str | None = _setting(None, ENV_TEMPLATE_INTRO, env_parse=_file, pcm=True)
    outro: str | None = _setting(None, ENV_TEMPLATE_OUTRO, env_parse=_file, pcm=True)


@dataclass(frozen=True)
class ArchiveConfig:
    policy: str | None = _setting(
        None, ENV_ARCHIVE_POLICY, fallback="keep", choices=_POLICIES, pcm=True
    )
    destination: str | None = _setting(None, ENV_ARCHIVE_DESTINATION, env_parse=_path, pcm=True)


@dataclass(frozen=True)
class BackupConfig:
    remote: str | None = _setting(None, ENV_BACKUP_REMOTE, env_parse=str.strip, pcm=True)
    include_originals: bool = _setting(
        False, ENV_BACKUP_INCLUDE_ORIGINALS, fallback=False, pcm=True
    )


@dataclass(frozen=True)
class ColorGradingConfig:
    auto_lut: bool | None = _setting(None, ENV_AUTO_LUT, fallback=False, pcm=True)
    device_luts: dict[str, str] = field(default_factory=dict)
    auto_white_balance: bool | None = _setting(
        None, ENV_AUTO_WHITE_BALANCE, fallback=False, pcm=True
    )
    device_wb: dict[str, str] = field(
        default_factory=dict, metadata={"value_choices": tuple(WB_PRESETS)}
    )


@dataclass(frozen=True)
class WatchConfig:
    paths: tuple[str, ...] = _setting(
        (), ENV_WATCH_PATHS, fallback=(), allow_scalar=False, strip_items=True, pcm=_valid_paths
    )
    poll_interval: float | None = _setting(
        None, ENV_WATCH_POLL_INTERVAL, fallback=1.0, positive=True, pcm=True
    )
    stability_checks: int | None = _setting(
        None, ENV_WATCH_STABILITY_CHECKS, fallback=2, positive=True
    )
    log_path: str | None = _setting(None, ENV_WATCH_LOG, env_parse=_path, pcm=True)


@dataclass(frozen=True)
class MacOSNotifyConfig:
    enabled: bool | None = _setting(None, ENV_NOTIFY_MACOS, pcm=True)
    sound: bool | None = _setting(None, ENV_NOTIFY_MACOS_SOUND)


@dataclass(frozen=True)
class TelegramConfig:
    enabled: bool | None = _setting(None, ENV_NOTIFY_TELEGRAM, pcm=True)
    bot_token: str | None = _setting(None, ENV_TELEGRAM_BOT_TOKEN)
    chat_id: str | None = _setting(None, ENV_TELEGRAM_CHAT_ID)


@dataclass(frozen=True)
class DiscordConfig:
    enabled: bool | None = _setting(None, ENV_NOTIFY_DISCORD, pcm=True)
    webhook_url: str | None = _setting(None, ENV_DISCORD_WEBHOOK_URL)


@dataclass(frozen=True)
class SlackConfig:
    enabled: bool | None = _setting(None, ENV_NOTIFY_SLACK, pcm=True)
    webhook_url: str | None = _setting(None, ENV_SLACK_WEBHOOK_URL)


@dataclass(frozen=True)
class HooksConfig:
    on_transcode: tuple[str, ...] = _setting((), pcm=_valid_commands)
    on_merge: tuple[str, ...] = _setting((), pcm=_valid_commands)
    on_upload: tuple[str, ...] = _setting((), pcm=_valid_commands)
    on_error: tuple[str, ...] = _setting((), pcm=_valid_commands)
    timeout_sec: int = _setting(60, positive=True)


@dataclass(frozen=True)
class NotificationConfig:
    enabled: bool | None = _setting(None, ENV_NOTIFY, fallback=False, pcm=True)
    on_transcode_complete: bool | None = None
    on_merge_complete: bool | None = None
    on_upload_complete: bool | None = None
    on_error: bool | None = None
    macos: MacOSNotifyConfig = field(default_factory=MacOSNotifyConfig)
    telegram: TelegramConfig = field(default_factory=TelegramConfig)
    discord: DiscordConfig = field(default_factory=DiscordConfig)
    slack: SlackConfig = field(default_factory=SlackConfig)


@dataclass(frozen=True)
class AppConfig:
    """설정이 없는 섹션에도 각 타입의 기본값을 제공한다."""

    general: GeneralConfig = field(default_factory=GeneralConfig)
    bgm: BGMConfig = field(default_factory=BGMConfig)
    youtube: YouTubeConfig = field(default_factory=YouTubeConfig)
    archive: ArchiveConfig = field(default_factory=ArchiveConfig)
    backup: BackupConfig = field(default_factory=BackupConfig)
    color_grading: ColorGradingConfig = field(default_factory=ColorGradingConfig)
    watch: WatchConfig = field(default_factory=WatchConfig)
    template: TemplateConfig = field(default_factory=TemplateConfig)
    hooks: HooksConfig = field(default_factory=HooksConfig)
    notification: NotificationConfig = field(default_factory=NotificationConfig)
    # CLI에서 선택한 항목만 검증한다. 기존 명령과 TUI 설정에는 주입하지 않는다.
    presets: dict[str, object] | None = field(
        default_factory=dict, repr=False, metadata={"deferred_table": True}
    )


def _warn_type(field_name: str, expected: str, value: object) -> None:
    """타입 불일치 경고 출력."""
    logger.warning(
        "config: %s 타입 오류 (expected %s, got %s)",
        field_name,
        expected,
        type(value).__name__,
    )


@cache
def _types(model: type[object]) -> dict[str, type[object]]:
    """선택 필드의 None을 제외한 실제 TOML 타입을 섹션별로 한 번만 읽는다."""
    result = {}
    for name, hint in get_type_hints(model).items():
        if type(None) in get_args(hint):
            hint = next(arg for arg in get_args(hint) if arg is not type(None))
        result[name] = get_origin(hint) or hint
    return result


def _strings(name: str, raw: object, spec: Mapping[str, Any]) -> list[str] | None:
    allow_scalar = spec.get("allow_scalar", True)
    if isinstance(raw, str) and allow_scalar:
        return [raw]
    if not isinstance(raw, list):
        _warn_type(name, "str|list[str]" if allow_scalar else "list[str]", raw)
        return None
    items = [v for v in raw if isinstance(v, str)]
    if len(items) != len(raw):
        logger.warning("config: %s 비문자열 항목 %d개 무시됨", name, len(raw) - len(items))
    if spec.get("strip_items"):
        return [item.strip() for item in items if item.strip()]
    return items


def _device_map(name: str, raw: object, choices: tuple[str, ...]) -> dict[str, str] | None:
    if not isinstance(raw, dict):
        _warn_type(name, "table", raw)
        return None
    result = {}
    for key, value in raw.items():
        if not isinstance(value, str):
            _warn_type(f"{name}.{key}", "str", value)
        elif choices and value not in choices:
            logger.warning("config: %s.%s 값 오류: %r", name, key, value)
        else:
            result[key] = value
    return result


def _parse_value(name: str, raw: object, kind: type[object], spec: Mapping[str, Any]) -> object:
    if kind in (list, tuple):
        items = _strings(name, raw, spec)
        return tuple(items) if kind is tuple and items is not None else items
    if kind is dict:
        return _device_map(name, raw, spec.get("value_choices", ()))
    if kind is int and isinstance(raw, str) and raw in spec.get("int_keywords", ()):
        return raw
    if kind is float and isinstance(raw, (int, float)) and not isinstance(raw, bool):
        if not -sys.float_info.max <= raw <= sys.float_info.max:
            logger.warning("config: %s 범위 초과", name)
            return None
        raw = float(raw)

    if spec.get("strict_choices") and raw not in spec["choices"]:
        raise ValueError(f"{name}: {', '.join(spec['choices'])} 중 하나를 지정하세요.")
    # bool은 int의 하위 타입이지만 TOML에서는 서로 바꿔 쓸 수 없다.
    if type(raw) is not kind:
        _warn_type(name, kind.__name__, raw)
        return None
    if isinstance(raw, (int, float)):
        lower = spec.get("minimum")
        upper = spec.get("maximum")
        if (
            (spec.get("positive") and raw <= 0)
            or (lower is not None and raw < lower)
            or (upper is not None and raw > upper)
        ):
            logger.warning("config: %s 범위 초과", name)
            return None
    if spec.get("choices") and raw not in spec["choices"]:
        logger.warning("config: %s 값 오류", name)
        return None
    if isinstance(raw, str) and (normalize := spec.get("normalize")):
        return normalize(raw)
    return raw


def _check_master_value(
    name: str, raw: object, parsed: object, rule: bool | Callable[[object], bool]
) -> None:
    """PCM 모드에서는 원래 입력도 확인해 무시된 값으로 충돌 검사를 우회하지 못하게 한다."""
    valid = parsed is not None
    if callable(rule):
        valid = valid and rule(raw)
    elif isinstance(raw, str):
        valid = valid and bool(raw.strip()) and "\x00" not in raw
    if not valid:
        raise ValueError(f"--audio-master: invalid config value at {name}")


def _parse_section[T](
    model: type[T], raw: dict[str, object], prefix: str = "", *, master: bool = False
) -> T:
    """선언된 필드만 파싱하고 오류가 있는 필드는 dataclass 기본값을 유지한다."""
    if not is_dataclass(model):
        raise TypeError(f"Invalid configuration model: {model}")
    values: dict[str, object] = {}
    kinds = _types(model)
    for item in fields(model):
        if item.name not in raw:
            continue
        value = raw[item.name]
        name = f"{prefix}.{item.name}" if prefix else item.name
        if item.metadata.get("deferred_table"):
            values[item.name] = value if isinstance(value, dict) else None
            continue
        kind = kinds[item.name]
        if is_dataclass(kind):
            if isinstance(value, dict):
                values[item.name] = _parse_section(kind, value, name, master=master)
            elif master and any(f.metadata.get("pcm") for f in fields(kind)):
                raise ValueError(f"--audio-master: invalid config table for {name}")
            else:
                logger.warning("config: [%s] 섹션이 테이블이 아닙니다", name)
        else:
            parsed = _parse_value(name, value, kind, item.metadata)
            if master and (rule := item.metadata.get("pcm")):
                _check_master_value(name, value, parsed, rule)
            if parsed is not None:
                values[item.name] = parsed
    return model(**values)


@dataclass(frozen=True)
class _MediaOptions:
    """일반 설정에 없는 CLI 프리셋 전용 필드."""

    thumbnail: bool | None = None
    thumbnail_quality: int | None = _setting(None, minimum=1, maximum=31)
    timelapse: str | None = None
    timelapse_audio: bool | None = None
    timelapse_resolution: str | None = None
    video_denoise: bool | None = None
    video_denoise_level: str | None = _setting(None, choices=_LEVELS)


# 허용 목록을 명시해 설정 필드를 추가해도 부수효과가 있는 옵션이 자동으로 열리지 않게 한다.
_PRESET_KEYS = {
    "parallel",
    "normalize_audio",
    "denoise",
    "denoise_level",
    "fade_duration",
    "group_sequences",
    "stabilize",
    "stabilize_strength",
    "stabilize_crop",
    "bgm_path",
    "bgm_volume",
    "bgm_loop",
    "auto_lut",
    "auto_white_balance",
    "thumbnail",
    "thumbnail_quality",
    "timelapse",
    "timelapse_audio",
    "timelapse_resolution",
    "video_denoise",
    "video_denoise_level",
}


def parse_preset(name: str, raw: object) -> dict[str, object]:
    """등록된 미디어 옵션만 허용하고 한 필드라도 잘못되면 적용 전에 중단한다."""
    if not isinstance(raw, dict) or not raw:
        raise ValueError(f"presets.{name}에 옵션을 정의하세요.")
    result: dict[str, object] = {}
    for model in (GeneralConfig, BGMConfig, ColorGradingConfig, _MediaOptions):
        for item in fields(model):
            key = item.name
            if key not in _PRESET_KEYS or key not in raw:
                continue
            label = f"presets.{name}.{key}"
            parsed = _parse_value(label, raw[key], _types(model)[key], item.metadata)
            if (
                parsed is None
                or (isinstance(parsed, str) and (not parsed.strip() or not parsed.isprintable()))
                or ((check := item.metadata.get("env_check")) and not check(parsed))
            ):
                raise ValueError(f"{label} 값을 확인하세요.")
            result[key] = parsed
    if result.keys() != raw.keys():
        raise ValueError(f"presets.{name}에 지원하지 않는 옵션이 있습니다.")
    return result


def get_default_config_path() -> Path:
    """기본 설정 파일 경로 반환."""
    return Path.home() / ".tubearchive" / "config.toml"


def load_config(
    path: Path | None = None,
    *,
    strict_audio_master: bool = False,
    strict_read: bool = False,
    required: bool = False,
) -> AppConfig:
    """
    TOML 설정 파일 로드.

    Args:
        path: 설정 파일 경로 (None이면 기본 경로 사용)
        strict_audio_master: 명시적 master 요청은 설정값과 상충 옵션을 엄격히 검사한다.
        strict_read: 파일을 읽거나 파싱하지 못하면 빈 설정으로 계속하지 않는다.
        required: 실행 시 명시한 설정 파일은 생략할 수 없다.

    Returns:
        파일이 없으면 빈 AppConfig, 있으면 파싱한 설정
    """
    config_path = path or get_default_config_path()

    if strict_read or required:
        # Python 3.14의 is_file()은 권한·I/O 오류와 파일 부재를 구분하지 않는다.
        try:
            entry = config_path.stat(follow_symlinks=False)
        except FileNotFoundError as exc:
            if not required:
                return AppConfig()
            raise ValueError("--config: 지정한 설정 파일이 없습니다.") from exc
        except OSError as exc:
            raise ValueError("--config: 설정 파일에 접근할 수 없습니다.") from exc
        if not stat.S_ISREG(entry.st_mode) and not (
            stat.S_ISLNK(entry.st_mode) and config_path.is_file()
        ):
            raise ValueError("--config: 읽을 수 있는 일반 파일을 지정하세요.")
    elif not config_path.is_file():
        return AppConfig()

    try:
        with config_path.open("rb") as f:
            raw = tomllib.load(f)
    except (tomllib.TOMLDecodeError, UnicodeDecodeError) as e:
        if strict_audio_master:
            raise ValueError("--audio-master: invalid config TOML syntax") from e
        if strict_read:
            raise ValueError("설정 파일의 TOML 문법 또는 인코딩이 잘못되었습니다.") from e
        logger.warning(f"config: TOML 문법 오류 ({config_path}): {e}")
        return AppConfig()
    except OSError as e:
        if strict_audio_master:
            raise ValueError("--audio-master: cannot read config file") from e
        if strict_read:
            raise ValueError("설정 파일을 읽을 수 없습니다.") from e
        logger.warning(f"config: 파일 읽기 실패 ({config_path}): {e}")
        return AppConfig()

    general_data = raw.get("general", {})
    # [[general]] 오타로 master 요청이 사라져 일반 병합에 진입하지 않게 한다.
    if isinstance(general_data, list) and any(
        isinstance(item, dict) and "codec" in item for item in general_data
    ):
        raise ValueError("codec은 [[general]] 대신 [general]에 지정하세요.")
    sections = general_data if isinstance(general_data, list) else [general_data]
    config_master = any(
        isinstance(section, dict)
        and ("audio_master" in section or "audio_master_manifest" in section)
        for section in sections
    )
    return _parse_section(AppConfig, raw, master=strict_audio_master or config_master)


def _env_values(section: object) -> Iterator[tuple[str, str]]:
    if not is_dataclass(section):
        raise TypeError("Expected a configuration section")
    for item in fields(section):
        value = getattr(section, item.name)
        if is_dataclass(value):
            yield from _env_values(value)
            continue
        key = item.metadata.get("env")
        if key is None or value is None:
            continue
        if isinstance(value, (list, tuple)):
            if value:
                yield key, ",".join(value)
        else:
            yield key, str(value).lower() if isinstance(value, bool) else str(value)


def apply_config_to_env(config: AppConfig, *, overwrite: bool = False) -> None:
    """기존 환경변수는 보존하고 명시적 재로드 시에만 설정 파일 값으로 갱신한다."""
    # 잘못된 문자열 뒤에 오류가 나도 보관·백업 정책만 먼저 적용되는 일이 없도록 한다.
    pending = {
        key: value for key, value in _env_values(config) if overwrite or key not in os.environ
    }
    for key, value in pending.items():
        if "\x00" in value:
            raise ValueError(f"--config: {key} 값에 널 문자를 사용할 수 없습니다.")
    os.environ.update(pending)


def generate_default_config() -> str:
    """설치 패키지에 포함된 주석 있는 기본 설정을 반환한다."""
    return files("tubearchive").joinpath("default_config.toml").read_text(encoding="utf-8")


def parse_env_bool(value: str) -> bool:
    """빈 문자열을 포함해 명시적인 참 표현 이외에는 False로 해석한다."""
    return value.strip().lower() in {"1", "true", "yes", "y", "on"}


@dataclass(frozen=True)
class ConfigDefaults[T]:
    """필드 선언에서 조회 함수를 한 번 만들고 실행 시점의 환경변수를 읽는다."""

    env_key: str
    kind: type[object]
    spec: Mapping[str, Any]

    @classmethod
    def bind(cls, model: type[object], name: str) -> Callable[[], T]:
        if not is_dataclass(model):
            raise TypeError(f"Invalid configuration model: {model}")
        spec: Mapping[str, Any] | None = next(
            (item.metadata for item in fields(model) if item.name == name), None
        )
        if not spec or not spec.get("env"):
            raise ValueError(f"No environment variable for {model.__name__}.{name}")
        kind = _types(model)[name]
        # 쉼표로 구분한 환경변수만 공백과 빈 항목을 제거한다. TOML은 저장할 원래 목록을 유지한다.
        if kind in (list, tuple):
            spec = {**spec, "strip_items": True}
        return cls(spec["env"], kind, spec).get

    def get(self) -> T:
        raw = os.environ.get(self.env_key)
        fallback = cast(T, self.spec.get("fallback"))
        if raw is None or (
            raw == "" and self.kind is not bool and not self.spec.get("strict_choices")
        ):
            return fallback

        # 환경변수 문자열을 TOML과 같은 타입으로 바꾼 후 동일한 제약을 적용한다.
        try:
            value: object = raw
            if self.kind is bool:
                value = parse_env_bool(raw)
            elif self.kind is int and raw not in self.spec.get("int_keywords", ()):
                value = int(raw)
            elif self.kind is float:
                value = float(raw)
            elif self.kind in (list, tuple):
                value = raw.split(",")
            elif self.spec.get("choices"):
                value = raw.strip().lower()
            parsed = _parse_value(self.env_key, value, self.kind, self.spec)
            if parsed is None:
                return fallback
            if (check := self.spec.get("env_check")) and not check(parsed):
                raise ValueError
            if isinstance(parsed, str) and (convert := self.spec.get("env_parse")):
                return cast(T, convert(parsed))
            return cast(T, parsed)
        except ValueError, OverflowError:
            if self.spec.get("strict_choices"):
                raise
            logger.warning("%s 값 오류, 기본값 사용", self.env_key)
            return fallback


# 기존 이름과 반환 타입은 정적으로 내보내고 옵션의 규칙과 기본값은 필드에서만 읽는다.
get_default_output_dir = ConfigDefaults[Path | None].bind(GeneralConfig, "output_dir")
get_default_codec = ConfigDefaults[str | None].bind(GeneralConfig, "codec")
get_default_parallel = ConfigDefaults[int].bind(GeneralConfig, "parallel")
get_default_portrait_background = ConfigDefaults[str].bind(GeneralConfig, "portrait_background")
get_default_auto_portrait = ConfigDefaults[bool].bind(GeneralConfig, "auto_portrait")
get_default_denoise = ConfigDefaults[bool].bind(GeneralConfig, "denoise")
get_default_denoise_level = ConfigDefaults[str | None].bind(GeneralConfig, "denoise_level")
get_default_normalize_audio = ConfigDefaults[bool].bind(GeneralConfig, "normalize_audio")
get_default_group_sequences = ConfigDefaults[bool].bind(GeneralConfig, "group_sequences")
get_default_fade_duration = ConfigDefaults[float].bind(GeneralConfig, "fade_duration")
get_default_backup_remote = ConfigDefaults[str | None].bind(BackupConfig, "remote")
get_default_backup_include_originals = ConfigDefaults[bool].bind(BackupConfig, "include_originals")
get_default_archive_policy = ConfigDefaults[str].bind(ArchiveConfig, "policy")
get_default_archive_destination = ConfigDefaults[Path | None].bind(ArchiveConfig, "destination")
get_default_template_intro = ConfigDefaults[Path | None].bind(TemplateConfig, "intro")
get_default_template_outro = ConfigDefaults[Path | None].bind(TemplateConfig, "outro")
get_default_bgm_path = ConfigDefaults[Path | None].bind(BGMConfig, "bgm_path")
get_default_bgm_volume = ConfigDefaults[float | None].bind(BGMConfig, "bgm_volume")
get_default_bgm_loop = ConfigDefaults[bool].bind(BGMConfig, "bgm_loop")
get_default_stabilize = ConfigDefaults[bool].bind(GeneralConfig, "stabilize")
get_default_stabilize_strength = ConfigDefaults[str | None].bind(
    GeneralConfig, "stabilize_strength"
)
get_default_stabilize_crop = ConfigDefaults[str | None].bind(GeneralConfig, "stabilize_crop")
get_default_watch_paths = ConfigDefaults[tuple[str, ...]].bind(WatchConfig, "paths")
get_default_watch_poll_interval = ConfigDefaults[float].bind(WatchConfig, "poll_interval")
get_default_watch_stability_checks = ConfigDefaults[int].bind(WatchConfig, "stability_checks")
get_default_watch_log_path = ConfigDefaults[Path | None].bind(WatchConfig, "log_path")
get_default_auto_lut = ConfigDefaults[bool].bind(ColorGradingConfig, "auto_lut")
get_default_auto_white_balance = ConfigDefaults[bool].bind(ColorGradingConfig, "auto_white_balance")
get_default_notify = ConfigDefaults[bool].bind(NotificationConfig, "enabled")
get_default_youtube_playlist = ConfigDefaults[list[str] | None].bind(YouTubeConfig, "playlist")
get_default_upload_chunk = ConfigDefaults[UploadChunk | None].bind(YouTubeConfig, "upload_chunk_mb")
get_default_subtitle_lang = ConfigDefaults[str | None].bind(GeneralConfig, "subtitle_lang")
get_default_subtitle_model = ConfigDefaults[str | None].bind(GeneralConfig, "subtitle_model")
get_default_subtitle_format = ConfigDefaults[str | None].bind(GeneralConfig, "subtitle_format")
get_default_subtitle_burn = ConfigDefaults[bool].bind(GeneralConfig, "subtitle_burn")

# 영상 노이즈 제거는 TOML 필드 없이 CLI와 환경변수에만 있다.
get_default_video_denoise = ConfigDefaults[bool](ENV_VIDEO_DENOISE, bool, {"fallback": False}).get
get_default_video_denoise_level = ConfigDefaults[str | None](
    ENV_VIDEO_DENOISE_LEVEL, str, {"choices": _LEVELS}
).get


def save_config(config: AppConfig, path: Path | None = None) -> Path:
    """YouTube 설정을 config.toml에 저장한다.

    ``[youtube]`` 섹션의 ``upload_privacy`` / ``playlist`` 두 키만 갱신하고,
    그 외 섹션·주석·포맷은 tomlkit round-trip으로 보존한다.
    파일이 없으면 ``generate_default_config()`` 템플릿으로 신규 생성한다.
    임시 파일 → ``os.replace()`` atomic write로 부분 쓰기를 방지한다.

    Args:
        config: YouTube 설정이 담긴 AppConfig.
        path: 저장 경로. ``None`` 이면 기본 경로(``~/.tubearchive/config.toml``).

    Returns:
        저장된 파일 경로.
    """
    import tomlkit

    target = path or get_default_config_path()
    target.parent.mkdir(parents=True, exist_ok=True)

    if target.exists():
        doc = tomlkit.parse(target.read_text(encoding="utf-8"))
    else:
        doc = tomlkit.parse(generate_default_config())

    if "youtube" not in doc:
        doc.add("youtube", tomlkit.table())

    yt = doc["youtube"]

    if config.youtube.upload_privacy is not None:
        yt["upload_privacy"] = config.youtube.upload_privacy
    elif "upload_privacy" in yt:
        del yt["upload_privacy"]

    arr = tomlkit.array()
    for pid in config.youtube.playlist:
        arr.append(pid)
    yt["playlist"] = arr

    fd, tmp_name = tempfile.mkstemp(dir=target.parent, prefix=".config_", suffix=".toml")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(tomlkit.dumps(doc))
        Path(tmp_name).replace(target)
    except Exception:
        with contextlib.suppress(OSError):
            Path(tmp_name).unlink()
        raise

    return target
