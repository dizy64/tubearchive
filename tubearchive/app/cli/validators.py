"""CLI 검증 모듈 — ValidatedArgs dataclass 및 CLI 인자 검증."""

from __future__ import annotations

import argparse
import logging
import math
from dataclasses import dataclass, field
from pathlib import Path

from tubearchive.app.cli.audio_master_options import validate_audio_master_options
from tubearchive.app.cli.parser import DEFAULT_DUPLICATE_THRESHOLD, parse_schedule_datetime
from tubearchive.config import (
    HooksConfig,
    get_default_archive_destination,
    get_default_archive_policy,
    get_default_auto_lut,
    get_default_auto_portrait,
    get_default_auto_white_balance,
    get_default_backup_include_originals,
    get_default_backup_remote,
    get_default_bgm_loop,
    get_default_bgm_path,
    get_default_bgm_volume,
    get_default_codec,
    get_default_denoise,
    get_default_denoise_level,
    get_default_fade_duration,
    get_default_group_sequences,
    get_default_normalize_audio,
    get_default_notify,
    get_default_output_dir,
    get_default_parallel,
    get_default_portrait_background,
    get_default_stabilize,
    get_default_stabilize_crop,
    get_default_stabilize_strength,
    get_default_subtitle_burn,
    get_default_subtitle_format,
    get_default_subtitle_lang,
    get_default_subtitle_model,
    get_default_template_intro,
    get_default_template_outro,
    get_default_video_denoise,
    get_default_video_denoise_level,
    get_default_watch_log_path,
    get_default_watch_paths,
    get_default_watch_poll_interval,
    get_default_watch_stability_checks,
)
from tubearchive.domain.media.subtitle import (
    SUPPORTED_SUBTITLE_FORMATS,
    SUPPORTED_SUBTITLE_MODELS,
    SubtitleFormat,
    SubtitleModel,
)
from tubearchive.infra.ffmpeg.constants import WB_PRESETS
from tubearchive.infra.ffmpeg.effects import LUT_SUPPORTED_EXTENSIONS
from tubearchive.shared.validators import (
    ValidationError,
    parse_clip_adjust_list,
    parse_finite_float,
    validate_bgm_volume,
)

logger = logging.getLogger(__name__)

SUPPORTED_THUMBNAIL_EXTENSIONS = frozenset({".jpg", ".jpeg", ".png"})


@dataclass
class ValidatedArgs:
    """검증된 CLI 인자.

    ``argparse.Namespace`` 를 타입 안전하게 변환한 데이터클래스.
    :func:`validate_args` 에서 생성된다.
    """

    targets: list[Path]
    output: Path | None
    output_dir: Path | None
    no_resume: bool
    keep_temp: bool
    dry_run: bool
    denoise: bool = False
    denoise_level: str = "medium"
    normalize_audio: bool = False
    audio_master: Path | None = None
    audio_master_manifest: Path | None = None
    external_audio_path: Path | None = None
    external_audio_dir: Path | None = None
    external_audio_scope: str = "single"
    sync_audio_clap: bool = False
    external_audio_drift_correction: bool = False
    external_audio_offset: float = 0.0
    external_audio_mode: str = "replace"
    camera_audio_volume: float = 0.1
    external_audio_min_confidence: float = 0.6
    external_audio_match_window: float = 300.0
    external_audio_wav_offset: float = 0.0
    external_audio_clip_adjustments: dict[str, float] = field(default_factory=dict)
    group_sequences: bool = True
    fade_duration: float = 0.5
    upload: bool = False
    parallel: int = 1
    thumbnail: bool = False
    thumbnail_timestamps: list[str] | None = None
    thumbnail_quality: int = 2
    set_thumbnail: Path | None = None
    generated_thumbnail_paths: list[Path] | None = None
    detect_silence: bool = False
    trim_silence: bool = False
    silence_threshold: str = "-30dB"
    silence_min_duration: float = 2.0
    subtitle: bool = False
    subtitle_model: str = "tiny"
    subtitle_format: str = "srt"
    subtitle_lang: str | None = None
    subtitle_burn: bool = False
    bgm_path: Path | None = None
    bgm_volume: float = 0.2
    bgm_loop: bool = False
    exclude_patterns: list[str] | None = None
    include_only_patterns: list[str] | None = None
    sort_key: str = "time"
    reorder: bool = False
    split_duration: str | None = None
    split_size: str | None = None
    archive_originals: Path | None = None
    archive_force: bool = False
    backup_remote: str | None = None
    backup_all: bool = False
    timelapse_speed: int | None = None
    timelapse_audio: bool = False
    timelapse_resolution: str | None = None
    stabilize: bool = False
    stabilize_strength: str = "medium"
    stabilize_crop: str = "crop"
    project: str | None = None
    lut_path: Path | None = None
    auto_lut: bool = False
    lut_before_hdr: bool = False
    device_luts: dict[str, str] | None = None
    video_denoise: bool = False
    video_denoise_strength: str = "medium"
    wb_kelvin: int | None = None
    auto_white_balance: bool = False
    device_wb: dict[str, str] | None = None
    template_intro: Path | None = None
    template_outro: Path | None = None
    watermark: bool = False
    watermark_text: str | None = None
    watermark_pos: str = "bottom-right"
    watermark_size: int = 48
    watermark_color: str = "white"
    watermark_alpha: float = 0.85
    watch: bool = False
    watch_paths: list[Path] = field(default_factory=list)
    watch_poll_interval: float = 1.0
    watch_stability_checks: int = 2
    watch_log: Path | None = None
    notify: bool = False
    schedule: str | None = None
    quality_report: bool = False
    hooks: HooksConfig = field(default_factory=HooksConfig)
    upload_privacy: str = "unlisted"
    playlist: list[str] | None = None
    has_preset: bool = False
    skip_duplicates: bool = False
    duplicate_threshold: float = DEFAULT_DUPLICATE_THRESHOLD
    # 미지정 상태를 보존해 단일 파일 원본 업로드와 명시적 HEVC 변환을 구분한다.
    codec: str | None = None
    # 일반 처리에서는 정규화와 페이드가 기본으로 켜져 있어 명시한 경우만 구분한다.
    normalize_audio_requested: bool = False
    fade_requested: bool = False
    portrait_background: str = "blur"
    auto_portrait: bool = False


class PresetError(ValueError):
    """프리셋 정의나 조합에 한정된 입력 오류."""


def _check_watch_destination(watch_paths: list[Path], directory: Path) -> None:
    """아직 생성되지 않은 보관 폴더도 실제 상위 경로로 감시 루트와 대조한다."""
    directory = directory.resolve()
    for parent in (directory, *directory.parents):
        if parent.is_dir() and any(parent.samefile(root) for root in watch_paths):
            raise ValueError(f"영상을 다시 처리하지 않도록 감시 폴더 밖에 저장하세요: {directory}")


def direct_upload_if_single(args: ValidatedArgs) -> bool:
    """영상이 한 개일 때 변환을 건너뛰고 원본을 전송하는 조건."""
    # 프리셋 효과만으로 기존 단일 원본 업로드 금지 검사를 우회하지 않는다.
    if not args.has_preset and (
        args.watermark
        or args.trim_silence
        or args.bgm_path is not None
        or args.normalize_audio_requested
        or args.fade_requested
        or args.auto_portrait
        or args.portrait_background != "blur"
        or args.denoise
        or args.video_denoise
        or args.stabilize
        or args.lut_path is not None
        or args.auto_lut
        or args.wb_kelvin is not None
        or args.auto_white_balance
        or (args.subtitle and args.subtitle_burn)
    ):
        return False
    return (
        args.upload
        and args.codec is None
        and not args.skip_duplicates
        and args.external_audio_path is None
        and args.external_audio_dir is None
        and args.template_intro is None
        and args.template_outro is None
    )


def _validate_watch_outputs(args: ValidatedArgs) -> None:
    """감시 이벤트는 한 파일씩 처리하므로 원본 직접 전송 여부로 출력 위치를 판단한다."""
    if args.detect_silence:
        return

    # 다른 실행이 남긴 중간 영상도 감시 대상에 들어오면 원본으로 전송될 수 있다.
    from tubearchive.app.cli.pipeline.io_utils import TEMP_ROOT

    _check_watch_destination(args.watch_paths, TEMP_ROOT)
    direct = direct_upload_if_single(args)
    if not direct or args.split_duration or args.split_size:
        directory = args.output.parent if args.output else args.output_dir or Path.cwd()
        _check_watch_destination(args.watch_paths, directory)
    if direct:
        return

    if args.timelapse_speed and args.output and args.output_dir:
        _check_watch_destination(args.watch_paths, args.output_dir)
    archive = args.archive_originals
    if archive is None and get_default_archive_policy() == "move":
        archive = get_default_archive_destination()
    if archive is not None:
        _check_watch_destination(args.watch_paths, archive)
    if args.upload and args.output is not None:
        raise ValueError("감시 업로드에서는 파일별로 출력하므로 --output-dir을 사용하세요.")


def _resolve_set_thumbnail_path(
    set_thumbnail_arg: str | Path | None,
) -> Path | None:
    """`--set-thumbnail` 입력값을 정규화하고 검증한다.

    - 경로 확장: `~` 전개 + `resolve()`
    - 존재 여부 검증
    - 포맷 검증 (`.jpg`, `.jpeg`, `.png`)

    Args:
        set_thumbnail_arg: CLI 입력값(`--set-thumbnail`)

    Returns:
        검증된 Path 또는 미지정 시 None
    """
    if not set_thumbnail_arg:
        return None

    set_thumbnail = Path(set_thumbnail_arg).expanduser().resolve()
    if not set_thumbnail.is_file():
        raise FileNotFoundError(f"Thumbnail file not found: {set_thumbnail_arg}")

    if set_thumbnail.suffix.lower() not in SUPPORTED_THUMBNAIL_EXTENSIONS:
        raise ValueError(
            f"Unsupported thumbnail format: {set_thumbnail.suffix} (supported: .jpg, .jpeg, .png)"
        )

    return set_thumbnail


def _resolve_template_path(template_arg: str | Path | None) -> Path | None:
    """`--template-*` 경로를 검증하고 Path로 변환한다.

    - `~` 확장
    - 존재 여부 검증

    Args:
        template_arg: 템플릿 파일 경로

    Returns:
        검증된 Path 또는 미지정 시 None
    """
    if template_arg is None:
        return None

    template = Path(template_arg).expanduser().resolve()
    if not template.is_file():
        raise FileNotFoundError(f"Template file not found: {template_arg}")
    return template


def parse_timelapse_speed(value: str) -> int:
    """CLI와 프리셋에서 같은 배속 범위와 숫자 형식을 적용한다."""
    from tubearchive.infra.ffmpeg.effects import TIMELAPSE_MAX_SPEED, TIMELAPSE_MIN_SPEED

    try:
        speed = int(value.lower().rstrip("x"))
    except ValueError:
        raise ValueError(f"Invalid timelapse speed format: {value}") from None
    if not TIMELAPSE_MIN_SPEED <= speed <= TIMELAPSE_MAX_SPEED:
        raise ValueError(
            f"Timelapse speed must be between {TIMELAPSE_MIN_SPEED}x and "
            f"{TIMELAPSE_MAX_SPEED}x, got {speed}x"
        )
    return speed


def validate_timelapse_resolution(resolution: str) -> None:
    """프리셋과 CLI 재정의 모두 타임랩스의 4:2:0 출력 조건을 만족해야 한다."""
    from tubearchive.domain.media.timelapse import TimelapseGenerator

    width, height = TimelapseGenerator.parse_resolution(resolution)
    if width % 2 or height % 2:
        raise ValueError("타임랩스 해상도의 너비와 높이는 짝수여야 합니다.")


def validate_edit_options(
    *, fade_duration: float, upload: bool, subtitle: bool, subtitle_burn: bool
) -> None:
    """CLI와 TUI에서 입력한 페이드 시간과 업로드용 자막 조합을 검증한다."""
    if not math.isfinite(fade_duration) or fade_duration < 0:
        raise ValueError(f"Fade duration must be finite and >= 0, got: {fade_duration}")
    if upload and subtitle_burn and not subtitle:
        raise ValueError(
            "업로드할 영상에 자막을 입히려면 --subtitle-burn과 --subtitle을 함께 지정하세요."
        )


def validate_args(  # noqa: C901
    args: argparse.Namespace,
    device_luts: dict[str, str] | None = None,
    device_wb: dict[str, str] | None = None,
    hooks: HooksConfig | None = None,
    *,
    provided_options: frozenset[str] = frozenset(),
) -> ValidatedArgs:
    """CLI 인자를 검증하고 :class:`ValidatedArgs` 로 변환한다.

    각 설정의 우선순위: **CLI 옵션 > 프리셋 > 환경변수 > config.toml > 기본값**.
    ``get_default_*()`` 헬퍼가 환경변수·config.toml을 이미 반영하므로,
    여기서는 CLI 인자가 명시되었는지만 확인한다.

    Args:
        args: ``argparse`` 파싱 결과
        provided_options: CLI 파서에 명시된 옵션 이름. 기본값과 같은 입력도 구별한다.

    Returns:
        타입-안전하게 검증된 인자 데이터클래스

    Raises:
        FileNotFoundError: 대상 파일/디렉토리가 없을 때
        ValueError: fade_duration < 0 또는 thumbnail_quality 범위 초과
    """
    audio_master, audio_master_manifest = validate_audio_master_options(
        args, provided_options=provided_options, hooks=hooks
    )

    def expand_path(value: str, option: str) -> Path:
        if audio_master is not None and not value.strip():
            raise ValueError(f"--audio-master: empty path for {option}")
        try:
            return Path(value).expanduser()
        except RuntimeError as exc:
            raise ValueError(f"Cannot expand path for {option}") from exc

    # targets 검증
    targets: list[Path] = []
    if not args.targets:
        targets = [Path.cwd()]
    else:
        for target in args.targets:
            path = expand_path(target, "target")
            if not path.exists():
                raise FileNotFoundError(f"Target not found: {target}")
            targets.append(path)

    # output 검증
    output: Path | None = None
    if args.output or (audio_master is not None and args.output is not None):
        output = expand_path(args.output, "--output")
        if audio_master is not None and (
            output.suffix.lower() != ".mp4" or not output.parent.is_dir()
        ):
            raise ValueError("--audio-master: --output requires an MP4 in an existing directory")
        if not output.parent.exists():
            raise FileNotFoundError(f"Output directory not found: {output.parent}")

    # output_dir 검증 (CLI 인자 > 환경 변수 > None)
    output_dir: Path | None = None
    if args.output_dir or (audio_master is not None and args.output_dir is not None):
        output_dir = expand_path(args.output_dir, "--output-dir")
        if not output_dir.is_dir():
            raise FileNotFoundError(f"Output directory not found: {args.output_dir}")
    else:
        output_dir = get_default_output_dir()

    # watch 모드 경로 결정 (CLI > config)
    watch_arg = getattr(args, "watch", None)
    watch_paths_raw = watch_arg if watch_arg is not None else list(get_default_watch_paths())
    watch_mode = bool(watch_paths_raw)
    has_preset = bool(getattr(args, "preset", None))
    skip_duplicates = bool(getattr(args, "skip_duplicates", False))
    if watch_mode and skip_duplicates:
        raise ValueError(
            "감시 중 출력명이 겹칩니다. --skip-duplicates 실행 전 감시 경로를 해제하세요."
        )
    if watch_mode and has_preset and args.dry_run:
        raise PresetError("--preset --dry-run 실행 전 CLI와 설정의 감시 경로를 해제하세요.")
    watch_paths: list[Path] = []
    for watch_path in watch_paths_raw:
        watch_target = Path(watch_path).expanduser()
        if not watch_target.is_dir():
            raise FileNotFoundError(f"Watch path not found or not a directory: {watch_path}")
        watch_paths.append(watch_target)

    watch_poll_interval = get_default_watch_poll_interval()
    watch_stability_checks = get_default_watch_stability_checks()
    watch_log_arg = getattr(args, "watch_log", None)
    watch_log: Path | None = (
        Path(watch_log_arg).expanduser() if watch_log_arg else get_default_watch_log_path()
    )

    # upload 플래그 확인
    upload = getattr(args, "upload", False)

    # parallel 값 결정 (CLI 인자 > 환경 변수 > 기본값)
    parallel = args.parallel if args.parallel is not None else get_default_parallel()
    if parallel < 1:
        parallel = 1

    # 프리셋에서 직접 끈 효과는 이전 단계에서 물려받은 강도나 환경변수로 다시 켜지지 않는다.
    disabled: set[str] = getattr(args, "preset_disabled", set())

    # denoise 설정 (CLI 인자 > 환경 변수 > 기본값)
    denoise_flag = bool(getattr(args, "denoise", False))
    denoise_level = getattr(args, "denoise_level", None)
    env_denoise = get_default_denoise()
    env_denoise_level = get_default_denoise_level()
    if denoise_level is not None:
        denoise_flag = True
    resolved_denoise_level = denoise_level or env_denoise_level or "medium"
    if env_denoise_level is not None or env_denoise:
        denoise_flag = True

    if "denoise" in disabled:
        denoise_flag = False

    # normalize_audio 설정 (CLI 인자 > 환경 변수 > 기본값)
    normalize_audio_requested = bool(getattr(args, "normalize_audio", False))
    normalize_audio = normalize_audio_requested or get_default_normalize_audio()
    if audio_master is not None or "normalize_audio" in disabled:
        normalize_audio = False

    # 외부 마이크 오디오 치환/싱크 옵션
    external_audio_arg = getattr(args, "external_audio", None)
    external_audio_path: Path | None = None
    if external_audio_arg is not None:
        external_audio_path = Path(external_audio_arg).expanduser()
        if not external_audio_path.is_file():
            raise FileNotFoundError(f"External audio file not found: {external_audio_arg}")

    external_audio_dir_arg = getattr(args, "external_audio_dir", None)
    external_audio_dir: Path | None = None
    if external_audio_dir_arg is not None:
        external_audio_dir = Path(external_audio_dir_arg).expanduser()
        # Path("")는 현재 디렉토리이므로 명시한 빈 값은 경로와 별도로 검사한다.
        if not str(external_audio_dir_arg).strip() or not external_audio_dir.is_dir():
            raise FileNotFoundError(f"External audio directory not found: {external_audio_dir_arg}")
    if external_audio_path is not None and external_audio_dir is not None:
        raise ValueError("--external-audio and --external-audio-dir cannot both be specified")

    external_audio_scope = str(getattr(args, "external_audio_scope", "single") or "single")
    if external_audio_scope not in {"single", "long"}:
        raise ValueError("--external-audio-scope must be one of: single, long")
    has_external = external_audio_path is not None or external_audio_dir is not None
    if external_audio_scope == "long" and not has_external:
        raise ValueError(
            "--external-audio-scope long requires --external-audio or --external-audio-dir"
        )

    sync_audio_clap = bool(getattr(args, "sync_audio_clap", False))
    if sync_audio_clap and external_audio_path is None and external_audio_dir is None:
        raise ValueError("--sync-audio-clap requires --external-audio or --external-audio-dir")

    external_audio_drift_correction = bool(getattr(args, "external_audio_drift_correction", False))
    if (
        external_audio_drift_correction
        and external_audio_path is None
        and external_audio_dir is None
    ):
        raise ValueError(
            "--external-audio-drift-correction requires --external-audio or --external-audio-dir"
        )
    if external_audio_drift_correction and not sync_audio_clap:
        raise ValueError("--external-audio-drift-correction requires --sync-audio-clap")

    external_audio_offset = float(getattr(args, "external_audio_offset", 0.0) or 0.0)
    external_audio_mode = str(getattr(args, "external_audio_mode", "replace") or "replace")
    if external_audio_mode not in {"replace", "mix"}:
        raise ValueError("--external-audio-mode must be one of: replace, mix")

    camera_audio_volume = float(getattr(args, "camera_audio_volume", 0.1) or 0.0)
    if not (0.0 <= camera_audio_volume <= 1.0):
        raise ValueError(
            f"--camera-audio-volume must be in range [0.0, 1.0], got: {camera_audio_volume}"
        )

    external_audio_min_confidence = float(
        getattr(args, "external_audio_min_confidence", 0.6) or 0.6
    )
    if not (0.0 < external_audio_min_confidence <= 1.0):
        raise ValueError(
            "--external-audio-min-confidence must be in range (0.0, 1.0], "
            f"got: {external_audio_min_confidence}"
        )

    external_audio_match_window = float(
        getattr(args, "external_audio_match_window", 300.0) or 300.0
    )
    if external_audio_match_window <= 0:
        raise ValueError(
            f"--external-audio-match-window must be > 0, got: {external_audio_match_window}"
        )

    _wav_offset_raw = str(getattr(args, "external_audio_wav_offset", 0.0) or 0.0)
    external_audio_wav_offset = parse_finite_float(_wav_offset_raw, "--external-audio-wav-offset")

    external_audio_clip_adjustments = parse_clip_adjust_list(
        list(getattr(args, "external_audio_clip_adjust", None) or []),
        context="--external-audio-clip-adjust",
    )
    if external_audio_scope == "single" and (
        external_audio_wav_offset != 0.0 or external_audio_clip_adjustments
    ):
        raise ValueError(
            "--external-audio-wav-offset and --external-audio-clip-adjust "
            "require --external-audio-scope long"
        )

    # 그룹핑 설정 (CLI 인자 > 환경 변수 > 기본값)
    group_flag = bool(getattr(args, "group", False))
    no_group_flag = bool(getattr(args, "no_group", False))
    if group_flag:
        group_sequences = True
    elif no_group_flag:
        group_sequences = False
    else:
        group_sequences = get_default_group_sequences()

    # fade_duration 설정 (--no-fade > CLI 인자 > 환경 변수 > 기본값)
    no_fade = bool(getattr(args, "no_fade", False))
    fade_duration_arg = getattr(args, "fade_duration", None)
    if no_fade:
        fade_duration = 0.0
    else:
        fade_duration = (
            fade_duration_arg if fade_duration_arg is not None else get_default_fade_duration()
        )
    if audio_master is not None:
        fade_duration = 0.0

    # 썸네일 옵션 검증
    thumbnail = getattr(args, "thumbnail", False)
    thumbnail_at: list[str] | None = getattr(args, "thumbnail_at", None)
    thumbnail_quality: int = getattr(args, "thumbnail_quality", 2)
    set_thumbnail_arg = getattr(args, "set_thumbnail", None)
    set_thumbnail = _resolve_set_thumbnail_path(set_thumbnail_arg)

    # --thumbnail-at만 지정해도 암묵적 활성화
    if thumbnail_at and not thumbnail:
        thumbnail = True

    # quality 범위 검증
    if not 1 <= thumbnail_quality <= 31:
        raise ValueError(f"Thumbnail quality must be 1-31, got: {thumbnail_quality}")

    # 화질 리포트 옵션
    quality_report = bool(getattr(args, "quality_report", False))

    # 무음 관련 옵션
    detect_silence = getattr(args, "detect_silence", False)
    trim_silence = getattr(args, "trim_silence", False)
    silence_threshold = getattr(args, "silence_threshold", "-30dB")
    silence_min_duration = getattr(args, "silence_duration", 2.0)

    # silence_min_duration 범위 검증
    if silence_min_duration <= 0:
        raise ValueError(f"Silence duration must be > 0, got: {silence_min_duration}")

    # 자막 옵션
    subtitle = bool(getattr(args, "subtitle", False))
    subtitle_model = getattr(args, "subtitle_model", None)
    if isinstance(subtitle_model, SubtitleModel):
        subtitle_model = subtitle_model.value
    if subtitle_model is None:
        subtitle_model = get_default_subtitle_model() or "tiny"
    if subtitle_model not in SUPPORTED_SUBTITLE_MODELS:
        raise ValidationError(
            f"Invalid subtitle model: {subtitle_model!r} (supported: "
            f"{[m.value for m in SUPPORTED_SUBTITLE_MODELS]})"
        )

    subtitle_format = getattr(args, "subtitle_format", None)
    if isinstance(subtitle_format, SubtitleFormat):
        subtitle_format = subtitle_format.value
    if subtitle_format is None:
        subtitle_format = get_default_subtitle_format() or "srt"
    if subtitle_format not in SUPPORTED_SUBTITLE_FORMATS:
        raise ValidationError(
            f"Invalid subtitle format: {subtitle_format!r} (supported: "
            f"{[f.value for f in SUPPORTED_SUBTITLE_FORMATS]})"
        )

    subtitle_lang = getattr(args, "subtitle_lang", None)
    if subtitle_lang is None:
        subtitle_lang = get_default_subtitle_lang()
    if subtitle_lang is not None:
        subtitle_lang = subtitle_lang.strip().lower() or None

    subtitle_burn = bool(getattr(args, "subtitle_burn", False))
    validate_edit_options(
        fade_duration=fade_duration, upload=upload, subtitle=subtitle, subtitle_burn=subtitle_burn
    )
    if not subtitle_burn:
        subtitle_burn = get_default_subtitle_burn()

    # BGM 옵션 검증 (CLI 인자 > 환경 변수 > 기본값)
    bgm_path_arg = getattr(args, "bgm", None)
    bgm_path: Path | None = None
    if bgm_path_arg is not None:
        preset_bgm = getattr(args, "preset_bgm", False)
        try:
            bgm_path = expand_path(bgm_path_arg, "--bgm")
        except ValueError as exc:
            if preset_bgm:
                raise PresetError("프리셋의 bgm_path 경로를 확인하세요.") from exc
            raise
        if not bgm_path.is_file():
            if preset_bgm:
                raise PresetError("프리셋의 bgm_path 파일이 없습니다.")
            raise FileNotFoundError(f"BGM file not found: {bgm_path_arg}")
    else:
        # 환경변수/설정파일에서 기본값
        bgm_path = get_default_bgm_path()

    bgm_volume_arg = getattr(args, "bgm_volume", None)
    if bgm_volume_arg is not None:
        bgm_volume = bgm_volume_arg
    else:
        # 환경변수/설정파일에서 기본값, 없으면 0.2
        env_bgm_volume = get_default_bgm_volume()
        bgm_volume = env_bgm_volume if env_bgm_volume is not None else 0.2

    validate_bgm_volume(bgm_volume)
    bgm_loop_arg = getattr(args, "bgm_loop", False)
    bgm_loop = bgm_loop_arg or ("bgm_loop" not in disabled and get_default_bgm_loop())

    # stabilize 설정 (CLI 인자 > 환경 변수 > 기본값)
    # --stabilize-strength 또는 --stabilize-crop 지정 시 암묵적으로 활성화
    stabilize_strength_arg: str | None = getattr(args, "stabilize_strength", None)
    stabilize_crop_arg: str | None = getattr(args, "stabilize_crop", None)
    env_stabilize = get_default_stabilize()
    env_stabilize_strength = get_default_stabilize_strength()
    env_stabilize_crop = get_default_stabilize_crop()
    stabilize_flag = (
        bool(getattr(args, "stabilize", False))
        or stabilize_strength_arg is not None
        or stabilize_crop_arg is not None
        or env_stabilize
    )
    if "stabilize" in disabled:
        stabilize_flag = False
    resolved_stabilize_strength = stabilize_strength_arg or env_stabilize_strength or "medium"
    resolved_stabilize_crop = stabilize_crop_arg or env_stabilize_crop or "crop"

    exclude_patterns: list[str] | None = getattr(args, "exclude", None)
    include_only_patterns: list[str] | None = getattr(args, "include_only", None)
    sort_key_str: str = getattr(args, "sort", None) or "time"
    reorder_flag: bool = getattr(args, "reorder", False)

    # 자동 생성된 영상이 감시 입력으로 다시 들어가지 않도록 출력 경로를 확인한다.
    split_duration: str | None = getattr(args, "split_duration", None)
    split_size: str | None = getattr(args, "split_size", None)
    codec = getattr(args, "codec", None) or get_default_codec()
    # 아카이브 옵션
    archive_originals_arg = getattr(args, "archive_originals", None)
    archive_originals: Path | None = None
    if archive_originals_arg:
        archive_originals = Path(archive_originals_arg).expanduser().resolve()
        # 디렉토리가 존재하지 않으면 생성 예정이므로 검증 생략

    archive_force_flag: bool = getattr(args, "archive_force", False)

    # 클라우드 백업 옵션 (CLI > 환경변수 > 기본값)
    backup_remote_arg = getattr(args, "backup", None)
    backup_remote: str | None = (
        backup_remote_arg.strip() if backup_remote_arg else get_default_backup_remote()
    )
    backup_all: bool = bool(getattr(args, "backup_all", False)) or (
        get_default_backup_include_originals()
    )

    # 타임랩스 옵션 검증
    timelapse_speed: int | None = None
    if hasattr(args, "timelapse") and args.timelapse:
        timelapse_speed = parse_timelapse_speed(args.timelapse)

    timelapse_audio: bool = getattr(args, "timelapse_audio", False)
    timelapse_resolution: str | None = getattr(args, "timelapse_resolution", None)

    # LUT 옵션 검증 (CLI 인자 > 환경변수 > config > 기본값)
    lut_path_arg = getattr(args, "lut", None)
    lut_path: Path | None = None
    if lut_path_arg is not None:
        lut_path = Path(lut_path_arg).expanduser().resolve()
        if not lut_path.is_file():
            raise FileNotFoundError(f"LUT file not found: {lut_path_arg}")
        ext = lut_path.suffix.lower()
        if ext not in LUT_SUPPORTED_EXTENSIONS:
            raise ValueError(
                f"Unsupported LUT format: {ext} "
                f"(supported: {', '.join(sorted(LUT_SUPPORTED_EXTENSIONS))})"
            )

    auto_lut_flag = getattr(args, "auto_lut", None)
    no_auto_lut_flag = getattr(args, "no_auto_lut", False)
    # --no-auto-lut이 --auto-lut보다 우선 (명시적 비활성화)
    if no_auto_lut_flag or "auto_lut" in disabled:
        if auto_lut_flag:
            logger.warning("--auto-lut and --no-auto-lut both set; --no-auto-lut wins")
        auto_lut = False
    elif auto_lut_flag:
        auto_lut = True
    else:
        auto_lut = get_default_auto_lut()

    lut_before_hdr: bool = getattr(args, "lut_before_hdr", False)

    # 영상 노이즈 제거 (CLI > 환경변수 > 기본값)
    # 환경변수에서 level만 지정해도 활성화로 간주 (오디오 denoise와 동일 패턴)
    video_denoise_flag = bool(getattr(args, "video_denoise", False))
    video_denoise_level_arg = getattr(args, "video_denoise_level", None)
    env_video_denoise = get_default_video_denoise()
    env_video_denoise_level = get_default_video_denoise_level()
    video_denoise = video_denoise_flag or env_video_denoise or (env_video_denoise_level is not None)
    resolved_video_denoise_level = video_denoise_level_arg or env_video_denoise_level or "medium"
    if video_denoise_level_arg is not None:
        video_denoise = True
    if "video_denoise" in disabled:
        video_denoise = False

    # 화이트밸런스 (CLI > 환경변수 > 기본값)
    # --wb-preset 지정 시 Kelvin 변환, --wb-kelvin은 직접 사용
    wb_preset_arg: str | None = getattr(args, "wb_preset", None)
    wb_kelvin_arg: int | None = getattr(args, "wb_kelvin", None)
    resolved_wb_kelvin: int | None = None
    if wb_kelvin_arg is not None:
        if not (1000 <= wb_kelvin_arg <= 40000):
            raise ValueError(f"--wb-kelvin must be 1000-40000, got: {wb_kelvin_arg}")
        resolved_wb_kelvin = wb_kelvin_arg
    elif wb_preset_arg is not None:
        if wb_preset_arg not in WB_PRESETS:
            raise ValueError(
                f"--wb-preset {wb_preset_arg!r} is not valid. "
                f"Valid presets: {', '.join(sorted(WB_PRESETS))}"
            )
        resolved_wb_kelvin = WB_PRESETS[wb_preset_arg]

    auto_wb_flag = getattr(args, "auto_white_balance", None)
    no_auto_wb_flag = getattr(args, "no_auto_white_balance", False)
    # --no-auto-wb이 --auto-wb보다 우선 (명시적 비활성화)
    if no_auto_wb_flag or "auto_white_balance" in disabled:
        if auto_wb_flag:
            logger.warning("--auto-wb and --no-auto-wb both set; --no-auto-wb wins")
        auto_white_balance = False
    elif auto_wb_flag:
        auto_white_balance = True
    else:
        auto_white_balance = get_default_auto_white_balance()

    # 템플릿 옵션 (CLI > env/config)
    template_intro_env = get_default_template_intro()
    template_outro_env = get_default_template_outro()
    template_intro_arg = getattr(args, "template_intro", None)
    template_outro_arg = getattr(args, "template_outro", None)
    template_intro = (
        _resolve_template_path(template_intro_arg)
        if template_intro_arg is not None
        else _resolve_template_path(template_intro_env)
    )
    template_outro = (
        _resolve_template_path(template_outro_arg)
        if template_outro_arg is not None
        else _resolve_template_path(template_outro_env)
    )

    # 워터마크 옵션
    watermark_enabled: bool = bool(getattr(args, "watermark", False))
    watermark_pos: str = getattr(args, "watermark_pos", "bottom-right")
    watermark_size: int = getattr(args, "watermark_size", 48)
    watermark_color: str = getattr(args, "watermark_color", "white")
    watermark_alpha: float = float(getattr(args, "watermark_alpha", 0.85))
    if watermark_size <= 0:
        raise ValueError(f"Watermark size must be > 0, got: {watermark_size}")
    if not (0.0 <= watermark_alpha <= 1.0):
        raise ValueError(f"Watermark alpha must be in [0.0, 1.0], got: {watermark_alpha}")

    # 스케줄 옵션 검증
    schedule_arg: str | None = getattr(args, "schedule", None)
    schedule: str | None = None
    if schedule_arg:
        schedule = parse_schedule_datetime(schedule_arg)
        logger.info(f"Parsed schedule time: {schedule}")

    hooks_config = hooks if hooks is not None else HooksConfig()

    auto_portrait = getattr(args, "auto_portrait", None)
    validated = ValidatedArgs(
        auto_portrait=get_default_auto_portrait() if auto_portrait is None else auto_portrait,
        portrait_background=getattr(args, "portrait_background", None)
        or get_default_portrait_background(),
        targets=targets,
        output=output,
        output_dir=output_dir,
        # 중단된 임시 변환본에는 원본 지문이 없어 지금의 원본과 같은지 보장할 수 없다.
        no_resume=args.no_resume or skip_duplicates,
        skip_duplicates=skip_duplicates,
        duplicate_threshold=getattr(args, "duplicate_threshold", DEFAULT_DUPLICATE_THRESHOLD),
        keep_temp=args.keep_temp,
        codec=codec,
        dry_run=args.dry_run,
        denoise=denoise_flag,
        denoise_level=resolved_denoise_level,
        normalize_audio=normalize_audio,
        normalize_audio_requested=normalize_audio_requested,
        audio_master=audio_master,
        audio_master_manifest=audio_master_manifest,
        external_audio_path=external_audio_path,
        external_audio_dir=external_audio_dir,
        external_audio_scope=external_audio_scope,
        sync_audio_clap=sync_audio_clap,
        external_audio_drift_correction=external_audio_drift_correction,
        external_audio_offset=external_audio_offset,
        external_audio_mode=external_audio_mode,
        camera_audio_volume=camera_audio_volume,
        external_audio_min_confidence=external_audio_min_confidence,
        external_audio_match_window=external_audio_match_window,
        external_audio_wav_offset=external_audio_wav_offset,
        external_audio_clip_adjustments=external_audio_clip_adjustments,
        group_sequences=group_sequences,
        fade_duration=fade_duration,
        fade_requested=fade_duration_arg is not None and fade_duration > 0,
        upload=upload,
        parallel=parallel,
        thumbnail=thumbnail,
        thumbnail_timestamps=thumbnail_at,
        thumbnail_quality=thumbnail_quality,
        set_thumbnail=set_thumbnail,
        generated_thumbnail_paths=None,
        detect_silence=detect_silence,
        trim_silence=trim_silence,
        silence_threshold=silence_threshold,
        silence_min_duration=silence_min_duration,
        subtitle=subtitle,
        subtitle_model=subtitle_model,
        subtitle_format=subtitle_format,
        subtitle_lang=subtitle_lang,
        subtitle_burn=subtitle_burn,
        bgm_path=bgm_path,
        bgm_volume=bgm_volume,
        bgm_loop=bgm_loop,
        exclude_patterns=exclude_patterns,
        include_only_patterns=include_only_patterns,
        sort_key=sort_key_str,
        reorder=reorder_flag,
        split_duration=split_duration,
        split_size=split_size,
        archive_originals=archive_originals,
        archive_force=archive_force_flag,
        backup_remote=backup_remote,
        backup_all=backup_all,
        timelapse_speed=timelapse_speed,
        timelapse_audio=timelapse_audio,
        timelapse_resolution=timelapse_resolution,
        stabilize=stabilize_flag,
        stabilize_strength=resolved_stabilize_strength,
        stabilize_crop=resolved_stabilize_crop,
        project=getattr(args, "project", None),
        lut_path=lut_path,
        auto_lut=auto_lut,
        lut_before_hdr=lut_before_hdr,
        video_denoise=video_denoise,
        video_denoise_strength=resolved_video_denoise_level,
        wb_kelvin=resolved_wb_kelvin,
        auto_white_balance=auto_white_balance,
        device_wb=device_wb if device_wb else None,
        watermark=watermark_enabled,
        watermark_pos=watermark_pos,
        watermark_size=watermark_size,
        watermark_color=watermark_color,
        watermark_alpha=watermark_alpha,
        device_luts=device_luts if device_luts else None,
        template_intro=template_intro,
        template_outro=template_outro,
        has_preset=has_preset,
        watch=watch_mode,
        watch_paths=watch_paths,
        watch_poll_interval=watch_poll_interval,
        watch_stability_checks=watch_stability_checks,
        watch_log=watch_log,
        quality_report=quality_report,
        notify=bool(getattr(args, "notify", False)) or get_default_notify(),
        schedule=schedule,
        hooks=hooks_config,
        upload_privacy=getattr(args, "upload_privacy", None) or "unlisted",
        playlist=getattr(args, "playlist", None),
    )
    # 감시는 이벤트마다 한 파일을 처리하므로 모든 전송이 실패할 조합을 미리 거부한다.
    if watch_mode and has_preset and direct_upload_if_single(validated):
        raise PresetError(
            "감시 중 원본 직접 업로드에는 프리셋이 적용되지 않습니다. --upload를 해제하세요."
        )
    if watch_mode:
        _validate_watch_outputs(validated)
    return validated
