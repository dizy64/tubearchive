"""TUI 상태 → ValidatedArgs 브릿지.

``TuiOptionState`` (TUI 위젯 상태)를 ``ValidatedArgs`` (frozen dataclass)로 변환한다.
``run_pipeline()`` 은 변경 없이 그대로 사용된다.
"""

from __future__ import annotations

import math
from pathlib import Path

from tubearchive.app.cli.validators import ValidatedArgs, validate_edit_options
from tubearchive.app.tui.models import TuiOptionState
from tubearchive.config import get_default_codec
from tubearchive.shared.validators import parse_clip_adjust_list, validate_bgm_volume


def build_validated_args(
    targets: list[Path],
    state: TuiOptionState,
    *,
    device_luts: dict[str, str] | None = None,
) -> ValidatedArgs:
    """TUI 상태에서 ValidatedArgs를 생성한다.

    Args:
        targets: 파일 브라우저에서 선택된 대상 경로 목록.
        state: 옵션 패널에서 수집된 TUI 옵션 상태.
        device_luts: 앱 설정에서 읽은 기기별 LUT 경로.

    Returns:
        실행 준비된 :class:`ValidatedArgs` 인스턴스.

    Raises:
        ValueError: targets가 비어있거나 유효하지 않은 값이 있을 경우.
    """
    from tubearchive.config import get_default_fade_duration, get_default_normalize_audio

    if not targets:
        raise ValueError("처리할 파일이나 디렉토리를 선택하세요.")

    validate_edit_options(
        fade_duration=state.fade_duration,
        upload=state.upload,
        subtitle=state.subtitle,
        subtitle_burn=state.subtitle_burn,
    )
    output_dir = _to_path_or_none(state.output_dir)
    external_audio_path = _to_path_or_none(state.external_audio_path)
    external_audio_dir = _to_path_or_none(state.external_audio_dir)
    bgm_path = _to_path_or_none(state.bgm_path)
    validate_bgm_volume(state.bgm_volume)
    lut_path = _to_path_or_none(state.lut_path)
    template_intro = _to_path_or_none(state.template_intro)
    template_outro = _to_path_or_none(state.template_outro)
    archive_originals = _to_path_or_none(state.archive_originals)
    _validate_external_audio_options(
        external_audio_path=external_audio_path,
        external_audio_dir=external_audio_dir,
        external_audio_scope=state.external_audio_scope,
        sync_audio_clap=state.sync_audio_clap,
        external_audio_drift_correction=state.external_audio_drift_correction,
        external_audio_mode=state.external_audio_mode,
        camera_audio_volume=state.camera_audio_volume,
        external_audio_min_confidence=state.external_audio_min_confidence,
        external_audio_match_window=state.external_audio_match_window,
    )

    timelapse_speed: int | None = None
    if state.timelapse_speed.strip():
        try:
            timelapse_speed = int(state.timelapse_speed.strip())
        except ValueError as exc:
            raise ValueError(f"타임랩스 배속은 정수여야 합니다: {state.timelapse_speed!r}") from exc

    timelapse_resolution: str | None = state.timelapse_resolution or None

    external_audio_clip_adjustments = parse_clip_adjust_list(
        [item for item in state.external_audio_clip_adjustments_raw.split(",") if item.strip()],
        context="클립별 수동 보정",
    )

    # TUI 입력은 CLI validator를 우회하므로 wav offset의 유한성을 여기서 보장한다.
    # NaN/inf가 타임스탬프 정렬 계산에 전파되면 동작이 정의되지 않는다.
    if not math.isfinite(state.external_audio_wav_offset):
        raise ValueError("WAV 시작 보정 값이 유한한 수여야 합니다.")
    if state.external_audio_scope == "single" and (
        state.external_audio_wav_offset != 0.0 or external_audio_clip_adjustments
    ):
        raise ValueError("WAV 시작 보정과 클립별 수동 보정은 long 범위에서만 사용할 수 있습니다.")

    exclude_patterns: list[str] | None = None
    if state.exclude_patterns.strip():
        exclude_patterns = [p.strip() for p in state.exclude_patterns.split(",") if p.strip()]

    include_only: list[str] | None = None
    if state.include_only_patterns.strip():
        include_only = [p.strip() for p in state.include_only_patterns.split(",") if p.strip()]

    return ValidatedArgs(
        targets=targets,
        output=None,
        output_dir=output_dir,
        no_resume=state.no_resume,
        keep_temp=state.keep_temp,
        dry_run=state.dry_run,
        auto_portrait=state.auto_portrait,
        portrait_background=state.portrait_background,
        # Audio
        normalize_audio=state.normalize_audio,
        normalize_audio_requested=state.normalize_audio and not get_default_normalize_audio(),
        denoise=state.denoise,
        denoise_level=state.denoise_level,
        external_audio_path=external_audio_path,
        external_audio_dir=external_audio_dir,
        external_audio_scope=state.external_audio_scope,
        sync_audio_clap=state.sync_audio_clap,
        external_audio_drift_correction=state.external_audio_drift_correction,
        external_audio_offset=state.external_audio_offset,
        external_audio_wav_offset=state.external_audio_wav_offset,
        external_audio_mode=state.external_audio_mode,
        camera_audio_volume=state.camera_audio_volume,
        external_audio_min_confidence=state.external_audio_min_confidence,
        external_audio_match_window=state.external_audio_match_window,
        external_audio_clip_adjustments=external_audio_clip_adjustments,
        # BGM
        bgm_path=bgm_path,
        bgm_volume=state.bgm_volume,
        bgm_loop=state.bgm_loop,
        # Silence
        trim_silence=state.trim_silence,
        detect_silence=state.detect_silence,
        silence_threshold=state.silence_threshold,
        silence_min_duration=state.silence_min_duration,
        # Video Effects
        stabilize=state.stabilize,
        stabilize_strength=state.stabilize_strength,
        stabilize_crop=state.stabilize_crop,
        fade_duration=state.fade_duration,
        # TUI는 CLI와 달리 변경하지 않은 페이드 시간도 전달한다.
        fade_requested=state.fade_duration > 0
        and state.fade_duration != get_default_fade_duration(),
        # Color
        lut_path=lut_path,
        auto_lut=state.auto_lut,
        device_luts=device_luts or None,
        lut_before_hdr=state.lut_before_hdr,
        # Watermark
        watermark=state.watermark,
        watermark_text=state.watermark_text or None,
        watermark_pos=state.watermark_pos,
        watermark_size=state.watermark_size,
        watermark_color=state.watermark_color,
        watermark_alpha=state.watermark_alpha,
        # Sequence
        group_sequences=state.group_sequences,
        sort_key=state.sort_key,
        reorder=state.reorder,
        exclude_patterns=exclude_patterns,
        include_only_patterns=include_only,
        # Split
        split_duration=state.split_duration or None,
        split_size=state.split_size or None,
        # Timelapse
        timelapse_speed=timelapse_speed,
        timelapse_audio=state.timelapse_audio,
        timelapse_resolution=timelapse_resolution,
        # Thumbnail
        thumbnail=state.thumbnail,
        thumbnail_quality=state.thumbnail_quality,
        # Subtitle
        subtitle=state.subtitle,
        subtitle_model=state.subtitle_model,
        subtitle_format=state.subtitle_format,
        subtitle_burn=state.subtitle_burn,
        # Template
        template_intro=template_intro,
        template_outro=template_outro,
        # Archive
        archive_originals=archive_originals,
        archive_force=state.archive_force,
        # Upload / Project
        upload=state.upload,
        project=state.project or None,
        notify=state.notify,
        # YouTube
        upload_privacy=state.upload_privacy,
        # None은 설정값을 사용하고, 빈 목록은 사용자가 모두 해제한 선택을 보존한다.
        playlist=(
            [item.strip() for item in state.upload_playlists if item.strip()]
            if state.upload_playlists is not None
            else None
        ),
        parallel=state.parallel,
        # 대시보드에 코덱 선택기가 없어 설정 파일과 환경변수 값을 사용한다.
        codec=get_default_codec(),
    )


def _to_path_or_none(value: str) -> Path | None:
    """빈 문자열이면 None, 아니면 expanduser 적용 후 Path 반환."""
    stripped = value.strip()
    if not stripped:
        return None
    return Path(stripped).expanduser()


def _validate_external_audio_options(
    *,
    external_audio_path: Path | None,
    external_audio_dir: Path | None,
    external_audio_scope: str,
    sync_audio_clap: bool,
    external_audio_drift_correction: bool,
    external_audio_mode: str,
    camera_audio_volume: float,
    external_audio_min_confidence: float,
    external_audio_match_window: float,
) -> None:
    """TUI에서 조합 가능한 외부 오디오 옵션을 CLI 검증 규칙과 맞춘다."""
    if external_audio_scope not in {"single", "long"}:
        raise ValueError("외부 오디오 범위는 single 또는 long이어야 합니다.")
    if external_audio_path is not None and external_audio_dir is not None:
        raise ValueError("외부 오디오 파일과 디렉터리는 동시에 지정할 수 없습니다.")
    has_external = external_audio_path is not None or external_audio_dir is not None
    if external_audio_scope == "long" and not has_external:
        raise ValueError("긴 녹음 범위는 외부 오디오 파일 또는 WAV 디렉토리가 필요합니다.")
    if sync_audio_clap and external_audio_path is None and external_audio_dir is None:
        raise ValueError("박수/피크 자동 싱크는 외부 오디오 파일 또는 후보 디렉토리가 필요합니다.")
    if (
        external_audio_drift_correction
        and external_audio_path is None
        and external_audio_dir is None
    ):
        raise ValueError("장시간 Drift 보정은 외부 오디오 파일 또는 후보 디렉토리가 필요합니다.")
    if external_audio_drift_correction and not sync_audio_clap:
        raise ValueError("장시간 Drift 보정은 박수/피크 자동 싱크가 필요합니다.")
    if external_audio_mode not in {"replace", "mix"}:
        raise ValueError("외부 오디오 합성 방식은 replace 또는 mix여야 합니다.")
    if not (0.0 <= camera_audio_volume <= 1.0):
        raise ValueError("카메라 오디오 볼륨은 0.0 이상 1.0 이하여야 합니다.")
    if not (0.0 < external_audio_min_confidence <= 1.0):
        raise ValueError("자동 싱크 최소 신뢰도는 0.0 초과 1.0 이하여야 합니다.")
    if external_audio_match_window <= 0:
        raise ValueError("외부 오디오 후보 매칭 시간 창은 0보다 커야 합니다.")
