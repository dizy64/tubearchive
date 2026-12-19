"""TOML 설정 파일 및 환경변수 기본값 관리.

``~/.tubearchive/config.toml`` 에서 사용자 설정을 로드하고,
환경변수 Shim 패턴으로 기존 모듈의 ``os.environ.get()`` 코드를
변경하지 않고 설정값을 주입한다.

우선순위::

    CLI 옵션 > 환경변수 > config.toml > 기본값

또한 환경변수에서 개별 기본값을 읽어오는 헬퍼 함수
(``get_default_parallel``, ``get_default_denoise`` 등)도 이 모듈에서 제공한다.
"""

from __future__ import annotations

import contextlib
import logging
import math
import os
import stat
import sys
import tempfile
import tomllib
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field, fields, is_dataclass
from functools import cache
from pathlib import Path
from typing import Any, get_args, get_origin, get_type_hints

from tubearchive.infra.ffmpeg.constants import WB_PRESETS

logger = logging.getLogger(__name__)

# 환경변수 매핑
ENV_OUTPUT_DIR = "TUBEARCHIVE_OUTPUT_DIR"
ENV_PARALLEL = "TUBEARCHIVE_PARALLEL"
ENV_DB_PATH = "TUBEARCHIVE_DB_PATH"
ENV_YOUTUBE_CLIENT_SECRETS = "TUBEARCHIVE_YOUTUBE_CLIENT_SECRETS"
ENV_YOUTUBE_TOKEN = "TUBEARCHIVE_YOUTUBE_TOKEN"
ENV_YOUTUBE_PLAYLIST = "TUBEARCHIVE_YOUTUBE_PLAYLIST"
ENV_UPLOAD_CHUNK_MB = "TUBEARCHIVE_UPLOAD_CHUNK_MB"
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


_LEVELS = ("light", "medium", "heavy")
_CROPS = ("crop", "expand")
_MODELS = ("tiny", "base", "small", "medium", "large")
_FORMATS = ("srt", "vtt")
_POLICIES = ("keep", "move", "delete")


def _setting[T](
    default: T,
    env: str | None = None,
    *,
    choices: tuple[str, ...] = (),
    minimum: int | None = None,
    maximum: int | None = None,
    positive: bool = False,
) -> T:
    """타입과 기본값은 dataclass에 두고 TOML의 제약과 환경변수 이름을 함께 선언한다."""
    return field(
        default=default,
        metadata={
            "env": env,
            "choices": choices,
            "minimum": minimum,
            "maximum": maximum,
            "positive": positive,
        },
    )


@dataclass(frozen=True)
class GeneralConfig:
    output_dir: str | None = _setting(None, ENV_OUTPUT_DIR)
    parallel: int | None = _setting(None, ENV_PARALLEL)
    db_path: str | None = _setting(None, ENV_DB_PATH)
    denoise: bool | None = _setting(None, ENV_DENOISE)
    denoise_level: str | None = _setting(None, ENV_DENOISE_LEVEL, choices=_LEVELS)
    normalize_audio: bool | None = _setting(None, ENV_NORMALIZE_AUDIO)
    audio_master: str | None = _setting(None, ENV_AUDIO_MASTER)
    audio_master_manifest: str | None = _setting(None, ENV_AUDIO_MASTER_MANIFEST)
    group_sequences: bool | None = _setting(None, ENV_GROUP_SEQUENCES)
    fade_duration: float | None = _setting(None, ENV_FADE_DURATION, minimum=0)
    trim_silence: bool | None = _setting(None, ENV_TRIM_SILENCE)
    silence_threshold: str | None = _setting(None, ENV_SILENCE_THRESHOLD)
    silence_min_duration: float | None = _setting(None, ENV_SILENCE_MIN_DURATION, positive=True)
    stabilize: bool | None = _setting(None, ENV_STABILIZE)
    stabilize_strength: str | None = _setting(None, ENV_STABILIZE_STRENGTH, choices=_LEVELS)
    stabilize_crop: str | None = _setting(None, ENV_STABILIZE_CROP, choices=_CROPS)
    subtitle_lang: str | None = _setting(None, ENV_SUBTITLE_LANG)
    subtitle_model: str | None = _setting(None, ENV_SUBTITLE_MODEL, choices=_MODELS)
    subtitle_format: str | None = _setting(None, ENV_SUBTITLE_FORMAT, choices=_FORMATS)
    subtitle_burn: bool | None = _setting(None, ENV_SUBTITLE_BURN)


@dataclass(frozen=True)
class BGMConfig:
    bgm_path: str | None = _setting(None, ENV_BGM_PATH)
    bgm_volume: float | None = _setting(None, ENV_BGM_VOLUME, minimum=0, maximum=1)
    bgm_loop: bool | None = _setting(None, ENV_BGM_LOOP)


@dataclass(frozen=True)
class YouTubeConfig:
    client_secrets: str | None = _setting(None, ENV_YOUTUBE_CLIENT_SECRETS)
    token: str | None = _setting(None, ENV_YOUTUBE_TOKEN)
    playlist: list[str] = field(default_factory=list, metadata={"env": ENV_YOUTUBE_PLAYLIST})
    upload_chunk_mb: int | None = _setting(None, ENV_UPLOAD_CHUNK_MB, minimum=1, maximum=256)
    upload_privacy: str | None = _setting(None, choices=("public", "unlisted", "private"))


@dataclass(frozen=True)
class TemplateConfig:
    intro: str | None = _setting(None, ENV_TEMPLATE_INTRO)
    outro: str | None = _setting(None, ENV_TEMPLATE_OUTRO)


@dataclass(frozen=True)
class ArchiveConfig:
    policy: str | None = _setting(None, ENV_ARCHIVE_POLICY, choices=_POLICIES)
    destination: str | None = _setting(None, ENV_ARCHIVE_DESTINATION)


@dataclass(frozen=True)
class BackupConfig:
    remote: str | None = _setting(None, ENV_BACKUP_REMOTE)
    include_originals: bool = _setting(False, ENV_BACKUP_INCLUDE_ORIGINALS)


@dataclass(frozen=True)
class ColorGradingConfig:
    auto_lut: bool | None = _setting(None, ENV_AUTO_LUT)
    device_luts: dict[str, str] = field(default_factory=dict)
    auto_white_balance: bool | None = _setting(None, ENV_AUTO_WHITE_BALANCE)
    device_wb: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class WatchConfig:
    paths: tuple[str, ...] = _setting((), ENV_WATCH_PATHS)
    poll_interval: float | None = _setting(None, ENV_WATCH_POLL_INTERVAL, positive=True)
    stability_checks: int | None = _setting(None, ENV_WATCH_STABILITY_CHECKS, positive=True)
    log_path: str | None = _setting(None, ENV_WATCH_LOG)


@dataclass(frozen=True)
class MacOSNotifyConfig:
    enabled: bool | None = _setting(None, ENV_NOTIFY_MACOS)
    sound: bool | None = _setting(None, ENV_NOTIFY_MACOS_SOUND)


@dataclass(frozen=True)
class TelegramConfig:
    enabled: bool | None = _setting(None, ENV_NOTIFY_TELEGRAM)
    bot_token: str | None = _setting(None, ENV_TELEGRAM_BOT_TOKEN)
    chat_id: str | None = _setting(None, ENV_TELEGRAM_CHAT_ID)


@dataclass(frozen=True)
class DiscordConfig:
    enabled: bool | None = _setting(None, ENV_NOTIFY_DISCORD)
    webhook_url: str | None = _setting(None, ENV_DISCORD_WEBHOOK_URL)


@dataclass(frozen=True)
class SlackConfig:
    enabled: bool | None = _setting(None, ENV_NOTIFY_SLACK)
    webhook_url: str | None = _setting(None, ENV_SLACK_WEBHOOK_URL)


@dataclass(frozen=True)
class HooksConfig:
    on_transcode: tuple[str, ...] = ()
    on_merge: tuple[str, ...] = ()
    on_upload: tuple[str, ...] = ()
    on_error: tuple[str, ...] = ()
    timeout_sec: int = _setting(60, positive=True)


@dataclass(frozen=True)
class NotificationConfig:
    enabled: bool | None = _setting(None, ENV_NOTIFY)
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


def _strings(name: str, raw: object) -> list[str] | None:
    if isinstance(raw, str) and name != "watch.paths":
        return [raw]
    if not isinstance(raw, list):
        _warn_type(name, "list[str]" if name == "watch.paths" else "str|list[str]", raw)
        return None
    items = [v for v in raw if isinstance(v, str)]
    if len(items) != len(raw):
        logger.warning("config: %s 비문자열 항목 %d개 무시됨", name, len(raw) - len(items))
    if name == "watch.paths":
        return [item.strip() for item in items if item.strip()]
    return items


def _device_map(name: str, raw: object) -> dict[str, str] | None:
    if not isinstance(raw, dict):
        _warn_type(name, "table", raw)
        return None
    result = {}
    for key, value in raw.items():
        if not isinstance(value, str):
            _warn_type(f"{name}.{key}", "str", value)
        elif name == "color_grading.device_wb" and value not in WB_PRESETS:
            logger.warning("config: %s.%s is not a valid WB preset: %r", name, key, value)
        else:
            result[key] = value
    return result


def _parse_value(name: str, raw: object, kind: type[object], spec: Mapping[str, Any]) -> object:
    if kind in (list, tuple):
        items = _strings(name, raw)
        return tuple(items) if kind is tuple and items is not None else items
    if kind is dict:
        return _device_map(name, raw)
    if kind is float and isinstance(raw, (int, float)) and not isinstance(raw, bool):
        try:
            raw = float(raw)
        except OverflowError:
            logger.warning("config: %s 범위 초과", name)
            return None

    # bool은 int의 하위 타입이지만 TOML에서는 서로 바꿔 쓸 수 없다.
    if type(raw) is not kind:
        _warn_type(name, kind.__name__, raw)
        return None
    if isinstance(raw, (int, float)):
        lower = spec.get("minimum")
        upper = spec.get("maximum")
        if (
            (isinstance(raw, float) and not math.isfinite(raw))
            or (spec.get("positive") and raw <= 0)
            or (lower is not None and raw < lower)
            or (upper is not None and raw > upper)
        ):
            logger.warning("config: %s 범위 초과", name)
            return None
    if spec.get("choices") and raw not in spec["choices"]:
        logger.warning("config: %s 값 오류: %r", name, raw)
        return None
    if name == "general.subtitle_lang" and isinstance(raw, str):
        return raw.strip().lower() or None
    return raw


def _parse_section[T](model: type[T], raw: dict[str, object], prefix: str = "") -> T:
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
        kind = kinds[item.name]
        if is_dataclass(kind):
            if isinstance(value, dict):
                values[item.name] = _parse_section(kind, value, name)
            else:
                logger.warning("config: [%s] 섹션이 테이블이 아닙니다", name)
        else:
            parsed = _parse_value(name, value, kind, item.metadata)
            if parsed is not None:
                values[item.name] = parsed
    return model(**values)


def _parse_bgm(data: dict[str, object]) -> BGMConfig:
    """단독 BGM 설정을 읽는 기존 호출도 같은 검증을 거친다."""
    return _parse_section(BGMConfig, data, "bgm")


def get_default_config_path() -> Path:
    """기본 설정 파일 경로 반환."""
    return Path.home() / ".tubearchive" / "config.toml"


def _master_config_value(raw: dict[str, object], location: str) -> object:
    value: object = raw
    for key in location.split("."):
        if not isinstance(value, dict):
            raise ValueError(f"--audio-master: invalid config table for {location}")
        if key not in value:
            return None
        value = value[key]
    return value


def _validate_master_config(raw: dict[str, object]) -> None:
    """master 충돌 설정의 잘못된 값이 기존 관용 파서에서 사라지지 않게 한다."""
    bool_fields = (
        "general.normalize_audio",
        "general.denoise",
        "general.trim_silence",
        "general.stabilize",
        "general.subtitle_burn",
        "general.group_sequences",
        "bgm.bgm_loop",
        "backup.include_originals",
        "color_grading.auto_lut",
        "color_grading.auto_white_balance",
        "notification.enabled",
        "notification.macos.enabled",
        "notification.telegram.enabled",
        "notification.discord.enabled",
        "notification.slack.enabled",
    )
    string_fields = (
        "general.audio_master",
        "general.audio_master_manifest",
        "general.silence_threshold",
        "general.output_dir",
        "bgm.bgm_path",
        "backup.remote",
        "archive.destination",
        "template.intro",
        "template.outro",
        "general.subtitle_lang",
        "watch.log_path",
    )
    for location in bool_fields + string_fields:
        value = _master_config_value(raw, location)
        if value is None:
            continue
        valid = (
            isinstance(value, bool)
            if location in bool_fields
            else (isinstance(value, str) and bool(value.strip()) and "\x00" not in value)
        )
        if not valid:
            raise ValueError(f"--audio-master: invalid config value at {location}")
    parallel = _master_config_value(raw, "general.parallel")
    if parallel is not None and (type(parallel) is not int or parallel < 1):
        raise ValueError("--audio-master: invalid config value at general.parallel")
    enum_fields = {
        "general.denoise_level": _LEVELS,
        "general.stabilize_strength": _LEVELS,
        "general.stabilize_crop": _CROPS,
        "general.subtitle_model": _MODELS,
        "general.subtitle_format": _FORMATS,
        "archive.policy": _POLICIES,
    }
    for location, choices in enum_fields.items():
        value = _master_config_value(raw, location)
        if value is not None and (not isinstance(value, str) or value not in choices):
            raise ValueError(f"--audio-master: invalid config value at {location}")
    for location, minimum, maximum in (
        ("general.fade_duration", 0.0, math.inf),
        ("general.silence_min_duration", 0.0, math.inf),
        ("bgm.bgm_volume", 0.0, 1.0),
        ("watch.poll_interval", 0.0, math.inf),
    ):
        value = _master_config_value(raw, location)
        if value is not None and (
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not minimum <= value <= min(maximum, sys.float_info.max)
            or (location in {"general.silence_min_duration", "watch.poll_interval"} and value == 0)
        ):
            raise ValueError(f"--audio-master: invalid config value at {location}")
    for event in ("on_transcode", "on_merge", "on_upload", "on_error"):
        location = f"hooks.{event}"
        value = _master_config_value(raw, location)
        if value is not None and not (
            (isinstance(value, str) and bool(value.strip()))
            or (
                isinstance(value, list)
                and all(isinstance(item, str) and item.strip() for item in value)
            )
        ):
            raise ValueError(f"--audio-master: invalid config value at {location}")
    paths = _master_config_value(raw, "watch.paths")
    if paths is not None and not (
        isinstance(paths, list)
        and all(isinstance(path, str) and path.strip() and "\x00" not in path for path in paths)
    ):
        raise ValueError("--audio-master: invalid config value at watch.paths")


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
    sections = general_data if isinstance(general_data, list) else [general_data]
    config_master = any(
        isinstance(section, dict)
        and ("audio_master" in section or "audio_master_manifest" in section)
        for section in sections
    )
    if strict_audio_master or config_master:
        _validate_master_config(raw)
    return _parse_section(AppConfig, raw)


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
    for key, value in _env_values(config):
        if overwrite or key not in os.environ:
            os.environ[key] = value


def generate_default_config() -> str:
    """주석 포함 기본 설정 파일 템플릿 반환."""
    return """\
# TubeArchive 설정 파일
# 위치: ~/.tubearchive/config.toml
#
# 우선순위: CLI 옵션 > 환경변수 > 이 파일 > 기본값
# 주석 해제 후 값을 수정하세요.

[general]
# output_dir = "~/Videos/output"            # TUBEARCHIVE_OUTPUT_DIR
# parallel = 1                              # TUBEARCHIVE_PARALLEL
# db_path = "~/.tubearchive/tubearchive.db" # TUBEARCHIVE_DB_PATH
# denoise = false                           # TUBEARCHIVE_DENOISE
# denoise_level = "medium"                  # light/medium/heavy (TUBEARCHIVE_DENOISE_LEVEL)
# normalize_audio = true                    # EBU R128 loudnorm (TUBEARCHIVE_NORMALIZE_AUDIO)
# audio_master = "/path/master.wav"          # CLI 전용 PCM master (TUBEARCHIVE_AUDIO_MASTER)
# audio_master_manifest = "/path/master.recordersync.json" # TUBEARCHIVE_AUDIO_MASTER_MANIFEST
# group_sequences = true                    # 연속 파일 시퀀스 그룹핑 (TUBEARCHIVE_GROUP_SEQUENCES)
# fade_duration = 0.5                       # 기본 페이드 시간 (초, TUBEARCHIVE_FADE_DURATION)
# trim_silence = false                      # 무음 구간 제거 (TUBEARCHIVE_TRIM_SILENCE)
# silence_threshold = "-30dB"               # 무음 기준 데시벨 (TUBEARCHIVE_SILENCE_THRESHOLD)
# silence_min_duration = 2.0                # 최소 무음 길이(초, TUBEARCHIVE_SILENCE_MIN_DURATION)
# stabilize = false                         # 영상 안정화 (TUBEARCHIVE_STABILIZE)
# stabilize_strength = "medium"             # light/medium/heavy (TUBEARCHIVE_STABILIZE_STRENGTH)
# stabilize_crop = "crop"                   # crop/expand (TUBEARCHIVE_STABILIZE_CROP)
# subtitle_lang = "en"                      # 자막 언어 코드 (TUBEARCHIVE_SUBTITLE_LANG)
# subtitle_model = "base"                   # tiny/base/small/medium/large
# subtitle_format = "srt"                  # srt/vtt (TUBEARCHIVE_SUBTITLE_FORMAT)
# subtitle_burn = false                     # 자막 하드코딩(burn) 기본값 (TUBEARCHIVE_SUBTITLE_BURN)

[bgm]
# bgm_path = "~/Music/bgm.mp3"              # 배경음악 파일 경로 (TUBEARCHIVE_BGM_PATH)
# bgm_volume = 0.2                          # 배경음악 볼륨 0.0~1.0 (TUBEARCHIVE_BGM_VOLUME)
# bgm_loop = false                          # BGM 루프 재생 (TUBEARCHIVE_BGM_LOOP)

[youtube]
# client_secrets = "~/.tubearchive/client_secrets.json"
# token = "~/.tubearchive/youtube_token.json"
# playlist = ["PLxxxxxxxx"]
# upload_chunk_mb = 32                      # 1-256 (TUBEARCHIVE_UPLOAD_CHUNK_MB)
# upload_privacy = "unlisted"               # public/unlisted/private

[archive]
# policy = "keep"                           # keep/move/delete (TUBEARCHIVE_ARCHIVE_POLICY)
# destination = "~/Videos/archive"          # move 시 이동 경로 (TUBEARCHIVE_ARCHIVE_DESTINATION)

[backup]
# remote = "s3:bucket/path"                # rclone remote 또는 경로 (TUBEARCHIVE_BACKUP_REMOTE)
# include_originals = false                # true: 결과물 + 원본 백업 (기본 false)

[color_grading]
# auto_lut = false                          # 기기별 자동 LUT 적용 (TUBEARCHIVE_AUTO_LUT)
# [color_grading.device_luts]
# nikon = "~/LUTs/nikon_nlog_to_rec709.cube"
# gopro = "~/LUTs/gopro_flat_to_rec709.cube"

[template]
# intro = "~/templates/intro.mov"         # 병합 맨 앞에 붙일 템플릿
# outro = "~/templates/outro.mov"         # 병합 맨 뒤에 붙일 템플릿
[notification]
# enabled = false                         # 전역 알림 활성화 (TUBEARCHIVE_NOTIFY)
# on_transcode_complete = true            # 트랜스코딩 완료 알림
# on_merge_complete = true                # 병합 완료 알림
# on_upload_complete = true               # 업로드 완료 알림
# on_error = true                         # 에러 알림

[notification.macos]
# enabled = true                          # macOS 알림센터 (TUBEARCHIVE_NOTIFY_MACOS)
# sound = true                            # 알림음 재생 (TUBEARCHIVE_NOTIFY_MACOS_SOUND)

[notification.telegram]
# enabled = false                         # Telegram Bot (TUBEARCHIVE_NOTIFY_TELEGRAM)
# bot_token = ""                          # Bot 토큰 (TUBEARCHIVE_TELEGRAM_BOT_TOKEN)
# chat_id = ""                            # 채팅 ID (TUBEARCHIVE_TELEGRAM_CHAT_ID)

[notification.discord]
# enabled = false                         # Discord Webhook (TUBEARCHIVE_NOTIFY_DISCORD)
# webhook_url = ""                        # Webhook URL (TUBEARCHIVE_DISCORD_WEBHOOK_URL)

[notification.slack]
# enabled = false                         # Slack Webhook (TUBEARCHIVE_NOTIFY_SLACK)
# webhook_url = ""                        # Webhook URL (TUBEARCHIVE_SLACK_WEBHOOK_URL)

[hooks]
# timeout_sec = 60                         # 훅 기본 타임아웃(초)
# on_transcode = ["/path/to/transcode_hook.sh"] # 트랜스코딩 완료 후 실행
# on_merge = ["/path/to/merge_hook.sh"]      # 병합 완료 후 실행
# on_upload = "/path/to/upload_hook.sh"      # 업로드 완료 후 실행
# on_error = "/path/to/error_hook.sh"        # 에러 발생 시 실행

[watch]
# paths = ["/Users/you/Videos/Incoming"]     # 감시 대상 디렉토리 목록
# poll_interval = 1.0                      # 파일 안정성 대기(초)
# stability_checks = 2                      # 동일 크기 반복 횟수
# log_path = "/Users/you/.tubearchive/watch.log" # watch 모드 로그 파일
"""


# ---------------------------------------------------------------------------
# 환경변수 기본값 헬퍼
# ---------------------------------------------------------------------------


def parse_env_bool(value: str) -> bool:
    """빈 문자열을 포함해 명시적인 참 표현 이외에는 False로 해석한다."""
    return value.strip().lower() in {"1", "true", "yes", "y", "on"}


@dataclass(frozen=True)
class ConfigDefaults[T]:
    """환경변수는 호출 시점에 읽는다. 기존 호출부에서는 apply_config_to_env가 설정을 주입한다."""

    env_key: str
    parse: Callable[[str], T]
    fallback: T
    config_value: T | None = None

    def get(self) -> T:
        raw = os.environ.get(self.env_key)
        if raw is None:
            return self.fallback if self.config_value is None else self.config_value
        if raw == "" and self.parse is not parse_env_bool:
            return self.fallback
        try:
            return self.parse(raw)
        except (ValueError, OverflowError):
            logger.warning("%s 값 오류, 기본값 사용", self.env_key)
            return self.fallback


def _choice(options: tuple[str, ...]) -> Callable[[str], str]:
    def parse(raw: str) -> str:
        value = raw.strip().lower()
        if value not in options:
            raise ValueError
        return value

    return parse


def _positive_int(raw: str) -> int:
    value = int(raw)
    if value <= 0:
        raise ValueError
    return value


def _decimal(*, positive: bool = False, maximum: int | None = None) -> Callable[[str], float]:
    def parse(raw: str) -> float:
        value = float(raw)
        if not math.isfinite(value) or value < 0 or (positive and value == 0):
            raise ValueError
        if maximum is not None and value > maximum:
            raise ValueError
        return value

    return parse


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


def _watch_paths(raw: str) -> tuple[str, ...]:
    return tuple(p.strip() for p in raw.split(",") if p.strip())


def _language(raw: str) -> str | None:
    return raw.strip().lower() or None


# 공개 함수의 인자와 반환 타입은 유지하되 변환·기본값은 이곳에만 선언한다.
get_default_output_dir = ConfigDefaults[Path | None](ENV_OUTPUT_DIR, _directory, None).get
get_default_parallel = ConfigDefaults(ENV_PARALLEL, _positive_int, 1).get
get_default_denoise = ConfigDefaults(ENV_DENOISE, parse_env_bool, False).get
get_default_denoise_level = ConfigDefaults[str | None](
    ENV_DENOISE_LEVEL, _choice(_LEVELS), None
).get
get_default_normalize_audio = ConfigDefaults(ENV_NORMALIZE_AUDIO, parse_env_bool, True).get
get_default_group_sequences = ConfigDefaults(ENV_GROUP_SEQUENCES, parse_env_bool, True).get
get_default_fade_duration = ConfigDefaults(ENV_FADE_DURATION, _decimal(), 0.5).get
get_default_backup_remote = ConfigDefaults[str | None](ENV_BACKUP_REMOTE, str.strip, None).get
get_default_backup_include_originals = ConfigDefaults(
    ENV_BACKUP_INCLUDE_ORIGINALS, parse_env_bool, False
).get
get_default_archive_policy = ConfigDefaults(ENV_ARCHIVE_POLICY, _choice(_POLICIES), "keep").get
get_default_archive_destination = ConfigDefaults[Path | None](
    ENV_ARCHIVE_DESTINATION, _path, None
).get
get_default_template_intro = ConfigDefaults[Path | None](ENV_TEMPLATE_INTRO, _file, None).get
get_default_template_outro = ConfigDefaults[Path | None](ENV_TEMPLATE_OUTRO, _file, None).get
get_default_bgm_path = ConfigDefaults[Path | None](ENV_BGM_PATH, _file, None).get
get_default_bgm_volume = ConfigDefaults[float | None](ENV_BGM_VOLUME, _decimal(maximum=1), None).get
get_default_bgm_loop = ConfigDefaults(ENV_BGM_LOOP, parse_env_bool, False).get
get_default_stabilize = ConfigDefaults(ENV_STABILIZE, parse_env_bool, False).get
get_default_stabilize_strength = ConfigDefaults[str | None](
    ENV_STABILIZE_STRENGTH, _choice(_LEVELS), None
).get
get_default_stabilize_crop = ConfigDefaults[str | None](
    ENV_STABILIZE_CROP, _choice(_CROPS), None
).get
get_default_watch_paths = ConfigDefaults[tuple[str, ...]](ENV_WATCH_PATHS, _watch_paths, ()).get
get_default_watch_poll_interval = ConfigDefaults(
    ENV_WATCH_POLL_INTERVAL, _decimal(positive=True), 1.0
).get
get_default_watch_stability_checks = ConfigDefaults(
    ENV_WATCH_STABILITY_CHECKS, _positive_int, 2
).get
get_default_watch_log_path = ConfigDefaults[Path | None](ENV_WATCH_LOG, _path, None).get
get_default_auto_lut = ConfigDefaults(ENV_AUTO_LUT, parse_env_bool, False).get
get_default_video_denoise = ConfigDefaults(ENV_VIDEO_DENOISE, parse_env_bool, False).get
get_default_video_denoise_level = ConfigDefaults[str | None](
    ENV_VIDEO_DENOISE_LEVEL, _choice(_LEVELS), None
).get
get_default_auto_white_balance = ConfigDefaults(ENV_AUTO_WHITE_BALANCE, parse_env_bool, False).get
get_default_notify = ConfigDefaults(ENV_NOTIFY, parse_env_bool, False).get
get_default_subtitle_lang = ConfigDefaults[str | None](ENV_SUBTITLE_LANG, _language, None).get
get_default_subtitle_model = ConfigDefaults[str | None](
    ENV_SUBTITLE_MODEL, _choice(_MODELS), None
).get
get_default_subtitle_format = ConfigDefaults[str | None](
    ENV_SUBTITLE_FORMAT, _choice(_FORMATS), None
).get
get_default_subtitle_burn = ConfigDefaults(ENV_SUBTITLE_BURN, parse_env_bool, False).get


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
        yt["upload_privacy"] = config.youtube.upload_privacy  # type: ignore[index]
    elif "upload_privacy" in yt:  # type: ignore[operator]
        del yt["upload_privacy"]  # type: ignore[union-attr]

    arr = tomlkit.array()
    for pid in config.youtube.playlist:
        arr.append(pid)
    yt["playlist"] = arr  # type: ignore[index]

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
