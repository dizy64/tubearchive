"""FFmpeg 필터 체인 생성기.

영상·오디오 효과에 필요한 FFmpeg ``-filter_complex`` 문자열을 구성한다.

지원 효과:
    - **세로 영상 레이아웃**: 블러·단색 배경 또는 세로 출력
    - **HDR → SDR**: BT.2020 → BT.709 색공간 변환
    - **Dip-to-Black**: 클립 시작/끝 페이드 인·아웃
    - **오디오 노이즈 제거**: afftdn 기반 (light/medium/heavy)
    - **영상 노이즈 제거**: hqdn3d 기반 (light/medium/heavy)
    - **화이트밸런스**: colortemperature 기반 (ffmpeg 5.0+, Kelvin 직접 지정 / 기기 프리셋)
    - **무음 구간 감지/제거**: silencedetect, trim, atrim 필터
    - **라우드니스 정규화**: EBU R128 loudnorm 2-pass
    - **영상 안정화**: vidstab detect + transform
    - **타임랩스**: setpts 기반 배속 조절 (2x ~ 60x)
"""

from __future__ import annotations

from enum import Enum
from pathlib import Path
from typing import NamedTuple

from tubearchive.infra.ffmpeg.constants import WB_DEVICE_DEFAULTS, WB_PRESETS  # noqa: F401

# 기존 effects import를 사용하는 호출자도 동일한 결과 타입과 파서를 받는다.
from tubearchive.infra.ffmpeg.parsers import (
    LoudnormAnalysis as LoudnormAnalysis,
)
from tubearchive.infra.ffmpeg.parsers import (
    SilenceSegment as SilenceSegment,
)
from tubearchive.infra.ffmpeg.parsers import (
    parse_loudnorm_stats as parse_loudnorm_stats,
)
from tubearchive.infra.ffmpeg.parsers import (
    parse_silence_segments as parse_silence_segments,
)
from tubearchive.shared.validators import validate_bgm_volume

# HDR 색공간 식별자 (FFmpeg color_transfer 값)
HDR_TRANSFER_HLG = "arib-std-b67"
HDR_TRANSFER_PQ = "smpte2084"
HDR_COLOR_TRANSFERS = {HDR_TRANSFER_HLG, HDR_TRANSFER_PQ}

# HDR → SDR 변환 필터 (BT.2020 → BT.709)
HDR_TO_SDR_FILTER = "colorspace=all=bt709:iall=bt2020:dither=fsb,format=yuv420p10le"

# 오디오 노이즈 제거 강도 (afftdn 기준)
DENOISE_AFFTDN_LEVELS = {
    "light": 6,
    "medium": 12,
    "heavy": 18,
}

# EBU R128 라우드니스 정규화 기본 타겟값
LOUDNORM_TARGET_I = -14.0
"""통합 라우드니스 (Integrated Loudness) 목표 (LUFS)."""
LOUDNORM_TARGET_TP = -1.5
"""트루피크 (True Peak) 상한 (dBTP)."""
LOUDNORM_TARGET_LRA = 11.0
"""라우드니스 범위 (Loudness Range) 목표 (LU)."""

# 두 패스에서 클립 경계의 빈 구간을 무음으로 채워 샘플 수에 반영한다.
# 기본 보정 기준(100ms)보다 짧은 AAC 한 패킷의 간격도 보존한다.
_LOUDNORM_INPUT = "aresample=async=1:min_hard_comp=0.001"

# 세로 영상 배경 블러 반경 (출력 크기 기준 픽셀)
PORTRAIT_BLUR_RADIUS = 20
# 배경은 반경이 이 값에 가까워지는 크기로 줄여서 흐리게 한다. 더 줄이면 정수 반경의 오차가 커진다.
_REDUCED_BLUR_RADIUS = 5

# 타임랩스 배속 범위
TIMELAPSE_MIN_SPEED = 2
"""타임랩스 최소 배속."""
TIMELAPSE_MAX_SPEED = 60
"""타임랩스 최대 배속."""
ATEMPO_MAX = 2.0
"""FFmpeg atempo 필터 최대 배속 (단일 필터 제약)."""

# FFmpeg lut3d는 .cube/.3dl 외에도 .dat 등을 지원하지만,
# 실무에서 거의 쓰이지 않으므로 이 두 형식만 허용한다.
LUT_SUPPORTED_EXTENSIONS = {".cube", ".3dl"}


class StabilizeStrength(Enum):
    """vidstab 영상 안정화 강도.

    ``shakiness`` (흔들림 감지 민감도)와 ``smoothing`` (보정 윈도우 크기)
    파라미터를 함께 결정한다. 강도가 높을수록 안정적이지만 크롭 영역이 넓어진다.

    Values:
        LIGHT: shakiness=4, smoothing=10 — 가벼운 손떨림 보정
        MEDIUM: shakiness=6, smoothing=15 — 일반적인 핸드헬드 촬영 보정
        HEAVY: shakiness=8, smoothing=30 — 심한 흔들림·이동 촬영 보정
    """

    LIGHT = "light"
    MEDIUM = "medium"
    HEAVY = "heavy"


class StabilizeCrop(Enum):
    """vidstab 안정화 후 프레임 테두리 처리 방식.

    안정화로 인해 빈 영역이 발생할 때 해당 부분을 어떻게 처리할지 결정한다.

    Values:
        CROP: 빈 영역을 잘라내어 유효 영역만 유지 (``keep``)
        EXPAND: 빈 영역을 검은색으로 채움 (``black``)
    """

    CROP = "crop"
    EXPAND = "expand"


class VidstabParams(NamedTuple):
    """vidstab 필터 파라미터.

    Attributes:
        shakiness: 흔들림 감지 민감도 (1-10, 높을수록 민감)
        accuracy: 모션 벡터 추정 정확도 (1-15, 높을수록 정확)
        smoothing: 보정 윈도우 프레임 수 (높을수록 부드러움)
    """

    shakiness: int
    accuracy: int
    smoothing: int


# vidstab 강도별 파라미터 매핑
_VIDSTAB_PARAMS: dict[StabilizeStrength, VidstabParams] = {
    StabilizeStrength.LIGHT: VidstabParams(shakiness=4, accuracy=9, smoothing=10),
    StabilizeStrength.MEDIUM: VidstabParams(shakiness=6, accuracy=12, smoothing=15),
    StabilizeStrength.HEAVY: VidstabParams(shakiness=8, accuracy=15, smoothing=30),
}

# vidstab crop 모드 매핑
_VIDSTAB_CROP: dict[StabilizeCrop, str] = {
    StabilizeCrop.CROP: "keep",
    StabilizeCrop.EXPAND: "black",
}


# 영상 노이즈 제거 (hqdn3d) 강도별 파라미터
# 파라미터 순서: luma_spatial:chroma_spatial:luma_tmp:chroma_tmp
VIDEO_DENOISE_HQDN3D_LEVELS: dict[str, str] = {
    "light": "hqdn3d=2:1.5:6:4.5",
    "medium": "hqdn3d=4:3:9:6.75",
    "heavy": "hqdn3d=6:4.5:12:9",
}


def _escape_filter_value(value: str, *, escape_comma: bool) -> str:
    """FFmpeg 필터 파서에 넘기는 값의 기존 문자별 이스케이프 규칙을 유지한다."""
    for ch in ("\\", "'", ":", ";"):
        value = value.replace(ch, f"\\{ch}")
    return value.replace(",", "\\,") if escape_comma else value


def create_lut_filter(lut_path: str) -> str:
    """
    LUT(Look-Up Table) 적용 필터 생성.

    .cube 또는 .3dl 형식의 LUT 파일을 FFmpeg lut3d 필터로 적용한다.

    Args:
        lut_path: LUT 파일 경로

    Returns:
        FFmpeg lut3d 필터 문자열

    Raises:
        FileNotFoundError: 파일이 존재하지 않는 경우
        ValueError: 지원하지 않는 확장자인 경우
    """
    path = Path(lut_path).resolve()
    if not path.is_file():
        raise FileNotFoundError(f"LUT file not found: {lut_path}")

    ext = path.suffix.lower()
    if ext not in LUT_SUPPORTED_EXTENSIONS:
        supported = ", ".join(sorted(LUT_SUPPORTED_EXTENSIONS))
        raise ValueError(f"Unsupported LUT format: {ext} (supported: {supported})")

    return f"lut3d=file={_escape_filter_value(str(path), escape_comma=False)}"


def create_video_denoise_filter(level: str = "medium") -> str:
    """영상 노이즈 제거 필터 생성 (hqdn3d).

    Args:
        level: 강도 (light/medium/heavy)

    Returns:
        hqdn3d 필터 문자열

    Raises:
        ValueError: 지원하지 않는 강도
    """
    key = level.lower()
    if key not in VIDEO_DENOISE_HQDN3D_LEVELS:
        raise ValueError(f"Unsupported video denoise level: {level!r}")
    return VIDEO_DENOISE_HQDN3D_LEVELS[key]


_WB_KELVIN_MIN = 1000
_WB_KELVIN_MAX = 40_000


def create_wb_filter(kelvin: int) -> str:
    """화이트밸런스 필터 생성 (colortemperature).

    ffmpeg 5.0+ 필요. 미지원 ffmpeg는 transcoder에서 graceful skip 처리.

    Args:
        kelvin: 색온도 (K, 1000-40000 범위)

    Returns:
        colortemperature 필터 문자열

    Raises:
        ValueError: 유효하지 않은 Kelvin 값
    """
    if not (_WB_KELVIN_MIN <= kelvin <= _WB_KELVIN_MAX):
        raise ValueError(f"Kelvin must be {_WB_KELVIN_MIN}-{_WB_KELVIN_MAX}, got: {kelvin}")
    return f"colortemperature=temperature={kelvin}"


def create_hdr_to_sdr_filter(color_transfer: str | None) -> str:
    """
    HDR→SDR 변환 필터 생성.

    BT.2020 색공간의 HDR 영상을 BT.709 SDR로 변환합니다.

    Args:
        color_transfer: 소스 영상의 color_transfer 메타데이터

    Returns:
        HDR인 경우 colorspace 필터 문자열, SDR이면 빈 문자열
    """
    if color_transfer is None or color_transfer not in HDR_COLOR_TRANSFERS:
        return ""

    # colorspace 필터: BT.2020 → BT.709 변환
    # all=bt709: 출력 색공간 (primaries, transfer, matrix 모두 bt709)
    # iall=bt2020: 입력 색공간 (BT.2020)
    # dither=fsb: Floyd-Steinberg 디더링 (색상 밴딩/노이즈 감소)
    # Note: format 옵션은 colorspace 필터에서 지원하지 않음 (별도 format 필터 사용)
    # Note: fast=1 제거 - 색상 정확도 우선 (iPhone 포트레이트 노이즈 방지)
    return HDR_TO_SDR_FILTER


def create_portrait_layout_filter(
    source_width: int,
    source_height: int,
    target_width: int = 3840,
    target_height: int = 2160,
    blur_radius: int = PORTRAIT_BLUR_RADIUS,
) -> str:
    """
    세로 영상을 가로 레이아웃으로 변환하는 필터.

    블러 배경 + 중앙 전경 레이아웃.

    Args:
        source_width: 원본 영상 너비
        source_height: 원본 영상 높이
        target_width: 타겟 너비 (기본: 3840)
        target_height: 타겟 높이 (기본: 2160)
        blur_radius: 출력 크기 기준 배경 블러 반경 (기본: 20)

    Returns:
        FFmpeg filter_complex 문자열
    """
    layout = _portrait_layout(
        source_width, source_height, target_width, target_height, blur_radius, limited_range=False
    )
    return f"[0:v]{layout}[v_out]"


def _calculate_fade_params(
    total_duration: float,
    fade_in_duration: float = 0.5,
    fade_out_duration: float = 0.5,
) -> tuple[float, float, float]:
    """
    Fade 파라미터 계산 (짧은 영상 처리).

    Args:
        total_duration: 영상 전체 길이 (초)
        fade_in_duration: Fade In 지속 시간 (기본: 0.5초)
        fade_out_duration: Fade Out 지속 시간 (기본: 0.5초)

    Returns:
        (effective_fade_in, effective_fade_out, fade_out_start) 튜플
    """
    fade_in = max(fade_in_duration, 0.0)
    fade_out = max(fade_out_duration, 0.0)
    total_fade = fade_in + fade_out

    if total_duration <= 0.1 or total_fade <= 0:
        return 0.0, 0.0, 0.0

    if total_duration >= total_fade:
        effective_in = fade_in
        effective_out = fade_out
    else:
        scale = total_duration / total_fade
        effective_in = fade_in * scale
        effective_out = fade_out * scale

    fade_out_start = max(total_duration - effective_out, 0.0)
    return effective_in, effective_out, fade_out_start


def create_dip_to_black_video_filter(
    total_duration: float,
    fade_in_duration: float = 0.5,
    fade_out_duration: float = 0.5,
) -> str:
    """
    Dip-to-Black 비디오 필터 (Fade In/Out).

    Args:
        total_duration: 영상 전체 길이 (초)
        fade_in_duration: Fade In 지속 시간 (기본: 0.5초)
        fade_out_duration: Fade Out 지속 시간 (기본: 0.5초)

    Returns:
        FFmpeg -vf 필터 문자열
    """
    effective_in, effective_out, fade_out_start = _calculate_fade_params(
        total_duration,
        fade_in_duration,
        fade_out_duration,
    )

    filters: list[str] = []
    if effective_in > 0:
        filters.append(f"fade=t=in:st=0:d={effective_in}")
    if effective_out > 0:
        filters.append(f"fade=t=out:st={fade_out_start}:d={effective_out}")

    return ",".join(filters)


def create_dip_to_black_audio_filter(
    total_duration: float,
    fade_in_duration: float = 0.5,
    fade_out_duration: float = 0.5,
) -> str:
    """
    Dip-to-Black 오디오 필터 (Audio Fade In/Out).

    Args:
        total_duration: 영상 전체 길이 (초)
        fade_in_duration: Fade In 지속 시간 (기본: 0.5초)
        fade_out_duration: Fade Out 지속 시간 (기본: 0.5초)

    Returns:
        FFmpeg -af 필터 문자열
    """
    effective_in, effective_out, fade_out_start = _calculate_fade_params(
        total_duration,
        fade_in_duration,
        fade_out_duration,
    )

    filters: list[str] = []
    if effective_in > 0:
        filters.append(f"afade=t=in:st=0:d={effective_in}")
    if effective_out > 0:
        filters.append(f"afade=t=out:st={fade_out_start}:d={effective_out}")

    return ",".join(filters)


def create_denoise_audio_filter(level: str = "medium") -> str:
    """
    오디오 노이즈 제거 필터 생성 (afftdn).

    Args:
        level: 강도 (light/medium/heavy)

    Returns:
        FFmpeg -af 필터 문자열
    """
    key = level.lower()
    if key not in DENOISE_AFFTDN_LEVELS:
        raise ValueError(f"Unsupported denoise level: {level}")
    nr = DENOISE_AFFTDN_LEVELS[key]
    return f"afftdn=nr={nr}"


def create_silence_detect_filter(
    threshold: str = "-30dB",
    min_duration: float = 2.0,
) -> str:
    """
    무음 구간 감지 필터 생성 (silencedetect).

    Args:
        threshold: 무음 기준 데시벨 (예: "-30dB")
        min_duration: 최소 무음 길이 (초)

    Returns:
        FFmpeg -af 필터 문자열
    """
    return f"silencedetect=noise={threshold}:d={min_duration}"


def create_trim_filters(start: float, end: float | None) -> tuple[str, str]:
    """이미 분석한 한 구간을 두 스트림에서 같은 시각에 자른다."""
    bounds = []
    if start:
        bounds.append(f"start={start:.12g}")
    if end is not None:
        bounds.append(f"end={end:.12g}")
    if not bounds:
        return "", ""
    args = ":".join(bounds)
    # 두 트랙의 첫 프레임이 서로 다른 시각에 있어도 같은 절단 시각만 뺀다.
    video = f"trim={args}" + (f",setpts=PTS-round({start:.12g}/TB)" if start else "")
    audio = f"atrim={args}" + (f",asetpts=PTS-round({start:.12g}/TB)" if start else "")
    return video, audio


def create_loudnorm_analysis_filter(
    target_i: float = LOUDNORM_TARGET_I,
    target_tp: float = LOUDNORM_TARGET_TP,
    target_lra: float = LOUDNORM_TARGET_LRA,
) -> str:
    """1st pass: loudnorm 분석용 필터 문자열 생성."""
    return (
        f"{_LOUDNORM_INPUT},loudnorm=I={target_i}:TP={target_tp}:LRA={target_lra}:print_format=json"
    )


def create_loudnorm_filter(
    analysis: LoudnormAnalysis,
    target_i: float = LOUDNORM_TARGET_I,
    target_tp: float = LOUDNORM_TARGET_TP,
    target_lra: float = LOUDNORM_TARGET_LRA,
) -> str:
    """2nd pass: loudnorm 적용 필터 문자열 생성 (measured 값 포함)."""
    # 동적 loudnorm은 끝의 짧은 블록에도 100ms 간격을 줄 수 있다.
    # 첫 시각을 유지하고 이후 시각은 실제 출력 샘플 수로 계산한다.
    return (
        f"{_LOUDNORM_INPUT},loudnorm=I={target_i}:TP={target_tp}:LRA={target_lra}"
        f":measured_I={analysis.input_i}"
        f":measured_TP={analysis.input_tp}"
        f":measured_LRA={analysis.input_lra}"
        f":measured_thresh={analysis.input_thresh}"
        f":offset={analysis.target_offset}"
        ":linear=true,asetpts=STARTPTS+N/SR/TB"
    )


def create_bgm_filter(
    bgm_duration: float,
    video_duration: float,
    bgm_volume: float = 0.2,
    bgm_loop: bool = False,
    fade_out_duration: float = 3.0,
    has_audio: bool = True,
) -> str:
    """
    배경음악(BGM) 믹싱 필터 생성.

    Args:
        bgm_duration: BGM 파일의 길이 (초, > 0)
        video_duration: 영상 파일의 길이 (초, > 0)
        bgm_volume: BGM 상대 볼륨 (0.0~1.0, 기본: 0.2)
        bgm_loop: BGM 루프 재생 여부 (기본: False)
        fade_out_duration: 자동 페이드 아웃 시간 (초, 기본: 3.0)
        has_audio: 영상에 오디오 트랙이 있는지 여부 (기본: True)

    Returns:
        filter_complex 문자열 (BGM 입력은 [1:a], 원본 오디오는 [0:a])

    Raises:
        ValueError: 길이가 0 이하이거나 bgm_volume이 [0, 1] 범위를 벗어난 경우

    Examples:
        BGM 길이 < 영상: 루프 재생
        BGM 길이 > 영상: 마지막 3초 페이드 아웃
        BGM 길이 = 영상: 그대로 믹싱
    """
    if bgm_duration <= 0:
        raise ValueError(f"BGM duration must be > 0, got: {bgm_duration}")
    if video_duration <= 0:
        raise ValueError(f"Video duration must be > 0, got: {video_duration}")
    validate_bgm_volume(bgm_volume)

    bgm_filters: list[str] = []

    # BGM 길이가 영상보다 짧고 루프가 활성화된 경우
    # loop=-1 (무한 루프) + atrim으로 정확한 길이 보장
    if bgm_duration < video_duration and bgm_loop:
        bgm_filters.append("aloop=loop=-1:size=2000000000")
        bgm_filters.append(f"atrim=end={video_duration}")

    # BGM 길이가 영상보다 긴 경우: 페이드 아웃
    elif bgm_duration > video_duration:
        bgm_filters.append(f"atrim=end={video_duration}")
        # 짧은 영상: fade_out_duration을 video_duration에 맞춤
        effective_fade = min(fade_out_duration, video_duration)
        fade_start = video_duration - effective_fade
        if effective_fade > 0:
            bgm_filters.append(f"afade=t=out:st={fade_start}:d={effective_fade}")

    # 볼륨 조절
    bgm_filters.append(f"volume={bgm_volume}")

    bgm_chain = ",".join(bgm_filters)

    if not has_audio:
        # 오디오 트랙 없는 영상: BGM만 단독 출력
        return f"[1:a]{bgm_chain}[a_out]"

    # 상대 볼륨은 위에서 적용했다. 두 신호의 합산 피크를 제한하고 BGM 종료 후에도
    # 본편 음량을 유지하도록 amix의 자동 정규화 대신 같은 고정 가중치를 쓴다.
    # 정규화 이후의 본편 전체를 20·log10(1 + bgm_volume) dB만큼 낮춘다(기본 약 1.58dB).
    weight = 1.0 / (1.0 + bgm_volume)
    amix = f"amix=inputs=2:duration=first:weights={weight} {weight}:normalize=0"
    return f"[1:a]{bgm_chain}[bgm_out];[0:a][bgm_out]{amix}[a_out]"


def create_audio_filter_chain(
    total_duration: float,
    fade_duration: float = 0.5,
    fade_in_duration: float | None = None,
    fade_out_duration: float | None = None,
    denoise: bool = False,
    denoise_level: str = "medium",
    audio_trim: str = "",
    loudnorm_analysis: LoudnormAnalysis | None = None,
) -> str:
    """
    오디오 필터 체인 생성.

    순서: denoise -> audio_trim -> fade -> loudnorm
    """
    filters: list[str] = []
    if denoise:
        # afftdn은 48kHz에서 1,200샘플 늦게 출력한다. 끝의 발음까지 내보내고
        # 필터 지연만 빼서 입력 트랙의 시작 시각과 외부 녹음 오프셋은 보존한다.
        filters.extend(
            [
                "aresample=48000",
                "apad=pad_len=1200",
                create_denoise_audio_filter(denoise_level),
                "atrim=start_sample=1200",
                "asetpts=PTS-1200",
            ]
        )

    if audio_trim:
        filters.append(audio_trim)

    effective_fade_in = fade_duration if fade_in_duration is None else fade_in_duration
    effective_fade_out = fade_duration if fade_out_duration is None else fade_out_duration
    fade_filter = create_dip_to_black_audio_filter(
        total_duration,
        effective_fade_in,
        effective_fade_out,
    )
    if fade_filter:
        filters.append(fade_filter)

    if loudnorm_analysis is not None:
        filters.append(create_loudnorm_filter(loudnorm_analysis))

    return ",".join(filters)


def create_watermark_filter(
    text: str,
    position: str = "bottom-right",
    font_size: int = 48,
    color: str = "white",
    alpha: float = 1.0,
    font: str = "monospace",
    fontfile: str | None = None,
) -> str:
    """영상 오버레이용 워터마크 drawtext 필터 문자열을 생성한다."""
    if not text:
        return ""
    if font_size <= 0:
        raise ValueError(f"Watermark font_size must be > 0, got: {font_size}")
    if not (0.0 <= alpha <= 1.0):
        raise ValueError(f"Watermark alpha must be in [0.0, 1.0], got: {alpha}")

    normalized_color = color.split("@", 1)[0].strip() or "white"

    escaped_text = _escape_filter_value(text, escape_comma=True).replace("%", "%%")
    font_key = "fontfile" if fontfile else "font"
    font_value = _escape_filter_value(fontfile or font or "monospace", escape_comma=True)
    font_expression = f"{font_key}='{font_value}'"

    normalized_position = position.strip().lower().replace("_", "-")
    padding = 24
    if normalized_position == "top-left":
        x_expr = str(padding)
        y_expr = str(padding)
    elif normalized_position == "top-right":
        x_expr = f"W-text_w-{padding}"
        y_expr = str(padding)
    elif normalized_position == "bottom-left":
        x_expr = str(padding)
        y_expr = f"H-text_h-{padding}"
    elif normalized_position == "center":
        x_expr = "(W-text_w)/2"
        y_expr = "(H-text_h)/2"
    else:
        x_expr = f"W-text_w-{padding}"
        y_expr = f"H-text_h-{padding}"

    return (
        f"drawtext=text='{escaped_text}':"
        f"{font_expression}:"
        f"x={x_expr}:y={y_expr}:"
        f"fontsize={font_size}:"
        f"fontcolor={normalized_color}@{alpha:.2f}"
    )


def create_vidstab_detect_filter(
    strength: StabilizeStrength = StabilizeStrength.MEDIUM,
    trf_path: str = "",
    include_fileformat: bool = True,
) -> str:
    """
    vidstab 분석 패스 필터 생성 (Pass 1).

    Args:
        strength: 안정화 강도
        trf_path: transform 파일 저장 경로
        include_fileformat: fileformat=ascii 옵션 포함 여부

    Returns:
        vidstabdetect 필터 문자열
    """
    params = _VIDSTAB_PARAMS[strength]
    base = (
        f"vidstabdetect=shakiness={params.shakiness}:accuracy={params.accuracy}:result={trf_path}"
    )
    if include_fileformat:
        return f"{base}:fileformat=ascii"
    return base


def create_vidstab_transform_filter(
    strength: StabilizeStrength = StabilizeStrength.MEDIUM,
    crop: StabilizeCrop = StabilizeCrop.CROP,
    trf_path: str = "",
) -> str:
    """
    vidstab 변환 필터 생성 (Pass 2).

    Args:
        strength: 안정화 강도
        crop: 테두리 처리 방식
        trf_path: transform 파일 경로

    Returns:
        vidstabtransform 필터 문자열
    """
    params = _VIDSTAB_PARAMS[strength]
    crop_value = _VIDSTAB_CROP[crop]
    return f"vidstabtransform=input={trf_path}:smoothing={params.smoothing}:crop={crop_value}"


def create_timelapse_video_filter(speed: int) -> str:
    """
    타임랩스 비디오 필터 생성 (setpts 방식).

    프레임 타임스탬프를 조정하여 재생 속도를 변경합니다.
    예: 10배속 → setpts=PTS/10

    Args:
        speed: 배속 (2-60 범위)

    Returns:
        FFmpeg -vf 필터 문자열

    Raises:
        ValueError: speed가 범위를 벗어난 경우
    """
    if speed < TIMELAPSE_MIN_SPEED or speed > TIMELAPSE_MAX_SPEED:
        raise ValueError(
            f"Speed must be between {TIMELAPSE_MIN_SPEED} and {TIMELAPSE_MAX_SPEED}, got {speed}"
        )
    return f"setpts=PTS/{speed}"


def create_timelapse_audio_filter(speed: int) -> str:
    """
    타임랩스 오디오 필터 생성 (atempo 체인).

    FFmpeg atempo 필터는 0.5-2.0 범위만 지원하므로,
    높은 배속은 여러 atempo를 체인으로 연결하여 구현합니다.
    예: 10배속 → atempo=2.0,atempo=2.0,atempo=2.5

    Args:
        speed: 배속 (2-60 범위)

    Returns:
        FFmpeg -af 필터 문자열

    Raises:
        ValueError: speed가 범위를 벗어난 경우
    """
    if speed < TIMELAPSE_MIN_SPEED or speed > TIMELAPSE_MAX_SPEED:
        raise ValueError(
            f"Speed must be between {TIMELAPSE_MIN_SPEED} and {TIMELAPSE_MAX_SPEED}, got {speed}"
        )

    # atempo는 0.5-2.0 범위만 지원, 체인으로 높은 배속 구현
    filters: list[str] = []
    remaining = float(speed)

    while remaining > ATEMPO_MAX:
        filters.append(f"atempo={ATEMPO_MAX}")
        remaining /= ATEMPO_MAX

    if remaining > 1.0:
        filters.append(f"atempo={remaining:.1f}")

    return ",".join(filters)


class _VideoFilterChain(NamedTuple):
    """필드 순서가 두 레이아웃의 실제 실행 순서다. 비어 있는 단계만 생략한다."""

    stabilize: str
    trim: str
    denoise: str
    lut_before_hdr: str
    hdr_to_sdr: str
    white_balance: str
    layout: str
    lut_after_layout: str
    watermark: str
    fade: str

    def render(self) -> str:
        return f"[0:v]{','.join(filter(None, self))}[v_out]"


def _portrait_layout(
    source_width: int,
    source_height: int,
    target_width: int,
    target_height: int,
    blur_radius: int,
    *,
    limited_range: bool,
) -> str:
    """세로 화면의 배경과 전경은 overlay에서 합친 뒤 다음 단계를 적용한다."""
    fg_width = int(source_width * (target_height / source_height))
    # 단독 레이아웃 API는 입력 범위를 유지하고 표준화 체인에서는 양쪽을 변환한다.
    out_range = ":out_range=tv" if limited_range else ""
    # 흐린 배경에는 세부가 남지 않으므로 작은 크기에서 흐리게 한 뒤 키워 처리할 화소를 줄인다.
    shrink = max(1, blur_radius // _REDUCED_BLUR_RADIUS)
    width, height = target_width // shrink, target_height // shrink
    # 화이트밸런스를 거친 RGB 입력도 색을 4:2:0에서 흐리게 해야 색 번짐의 세기가 유지된다.
    # setsar는 크기를 정수로 맞출 때 생긴 화소 비율 오차(5121:5120 등)를 가까운 단순 비율로 고친다.
    return (
        "split=2[bg][fg];"
        f"[bg]scale={width}:{height}:force_original_aspect_ratio=increase{out_range},"
        f"crop={width}:{height},format=yuv420p|yuv420p10le,"
        f"boxblur={round(blur_radius / shrink)}:1,"
        f"scale={target_width}:{target_height},setsar=sar[bg_blur];"
        f"[fg]scale={fg_width}:{target_height}{out_range}[fg_scaled];"
        "[bg_blur][fg_scaled]overlay=(W-w)/2:(H-h)/2"
    )


def _landscape_layout(target_width: int, target_height: int) -> str:
    # FFmpeg 6.0은 해상도와 픽셀 포맷이 같으면 -color_range tv만으로는 화소값을 변환하지 않는다.
    return (
        f"scale={target_width}:{target_height}:force_original_aspect_ratio=decrease:out_range=tv,"
        f"pad={target_width}:{target_height}:(ow-iw)/2:(oh-ih)/2"
    )


def create_combined_filter(
    source_width: int,
    source_height: int,
    total_duration: float,
    is_portrait: bool,
    target_width: int = 3840,
    target_height: int = 2160,
    fade_duration: float = 0.5,
    fade_in_duration: float | None = None,
    fade_out_duration: float | None = None,
    blur_radius: int = PORTRAIT_BLUR_RADIUS,
    color_transfer: str | None = None,
    stabilize_filter: str = "",
    denoise: bool = False,
    denoise_level: str = "medium",
    trim_bounds: tuple[float, float | None] | None = None,
    trim_frame_rate: str | None = None,
    loudnorm_analysis: LoudnormAnalysis | None = None,
    video_denoise: bool = False,
    video_denoise_strength: str = "medium",
    wb_kelvin: int | None = None,
    lut_path: str | None = None,
    lut_before_hdr: bool = False,
    watermark_text: str | None = None,
    watermark_position: str = "bottom-right",
    watermark_size: int = 48,
    watermark_color: str = "white",
    watermark_alpha: float = 1.0,
    portrait_background: str = "blur",
) -> tuple[str, str]:
    """영상·오디오 필터를 결합하여 최종 FFmpeg ``-filter_complex`` 문자열을 생성한다.

    영상은 _VideoFilterChain 순서로 조립한다. 노이즈 제거는 HDR 변환 전,
    화이트밸런스는 변환 후에 적용한다. LUT는 기본적으로 레이아웃 합성 후에,
    lut_before_hdr가 켜졌을 때는 HDR 변환 전에 한 번 적용한다.
    오디오는 노이즈 제거, 무음 제거, 페이드, loudnorm 순으로 조립한다.

    Args:
        source_width: 원본 영상 너비
        source_height: 원본 영상 높이
        total_duration: 영상 전체 길이 (초)
        is_portrait: 세로 영상 여부
        target_width: 타겟 너비 (기본: 3840)
        target_height: 타겟 높이 (기본: 2160)
        fade_duration: 페이드 기본 지속 시간 (기본: 0.5초)
        fade_in_duration: Fade In 지속 시간 (None이면 fade_duration 사용)
        fade_out_duration: Fade Out 지속 시간 (None이면 fade_duration 사용)
        blur_radius: 출력 크기 기준 배경 블러 반경 (기본: 20)
        color_transfer: 소스 영상의 color_transfer (HDR 변환 판단용)
        stabilize_filter: vidstabtransform 필터 문자열 (빈 문자열이면 미적용)
        denoise: 오디오 노이즈 제거 활성화 여부
        denoise_level: 노이즈 제거 강도 (light/medium/heavy)
        trim_frame_rate: 가변 프레임 영상을 자르기 전에 맞출 출력 프레임률.
        trim_bounds: 양쪽 무음 제거 후 남길 원본 구간 (시작, 끝). 끝이 None이면 시작만 자른다.
        loudnorm_analysis: EBU R128 loudnorm 분석 결과 (None이면 미적용)
        lut_path: LUT 파일 경로 (None이면 미적용)
        lut_before_hdr: LUT를 HDR 변환 앞에 적용할지 여부
        video_denoise: 영상 노이즈 제거(hqdn3d) 활성화 여부
        video_denoise_strength: 영상 노이즈 제거 강도 (light/medium/heavy)
        wb_kelvin: 화이트밸런스 색온도 (K). None이면 비활성화.

    Returns:
        (video_filter, audio_filter) 튜플
    """
    effective_fade_in = fade_duration if fade_in_duration is None else fade_in_duration
    effective_fade_out = fade_duration if fade_out_duration is None else fade_out_duration
    effective_fade_in, effective_fade_out, fade_out_start = _calculate_fade_params(
        total_duration,
        effective_fade_in,
        effective_fade_out,
    )
    hdr_filter = create_hdr_to_sdr_filter(color_transfer)

    # LUT 필터 생성
    lut_filter_str = ""
    if lut_path:
        lut_filter_str = create_lut_filter(lut_path)

    # 영상 노이즈 제거 필터 생성
    video_denoise_filter_str = ""
    if video_denoise:
        video_denoise_filter_str = create_video_denoise_filter(video_denoise_strength)

    # 화이트밸런스 필터 생성
    wb_filter_str = ""
    if wb_kelvin is not None:
        wb_filter_str = create_wb_filter(wb_kelvin)

    watermark_filter = ""
    if watermark_text:
        watermark_filter = create_watermark_filter(
            text=watermark_text,
            position=watermark_position,
            font_size=watermark_size,
            color=watermark_color,
            alpha=watermark_alpha,
        )

    fade_filters = ""
    if effective_fade_in > 0:
        fade_filters = f"fade=t=in:st=0:d={effective_fade_in}"
    if effective_fade_out > 0:
        fade_out_filter = f"fade=t=out:st={fade_out_start}:d={effective_fade_out}"
        fade_filters = ",".join(filter(None, [fade_filters, fade_out_filter]))

    if not is_portrait:
        layout = _landscape_layout(target_width, target_height)
    elif target_height > target_width or portrait_background != "blur":
        # 9:16 이외의 세로 원본도 자르지 않고 남는 공간만 검정으로 채운다.
        color = "black" if target_height > target_width else portrait_background
        if color not in ("black", "white"):
            raise ValueError(f"지원하지 않는 세로 영상 배경: {color}")
        layout = (
            f"scale={target_width}:{target_height}:force_original_aspect_ratio=decrease:"
            "force_divisible_by=2:out_range=tv,"
            f"pad={target_width}:{target_height}:(ow-iw)/2:(oh-ih)/2:color={color},setsar=1"
        )
    else:
        layout = _portrait_layout(
            source_width,
            source_height,
            target_width,
            target_height,
            blur_radius,
            limited_range=True,
        )
    # 안정화 모션은 원본 프레임 번호를 사용하므로 안정화가 끝난 후 자른다.
    video_trim, audio_trim = create_trim_filters(*trim_bounds) if trim_bounds else ("", "")
    # VFR에서 절단점이 두 프레임 사이에 있어도 표시 중이던 화면을 남긴다.
    if trim_frame_rate and video_trim:
        video_trim = f"fps={trim_frame_rate}:start_time=0:round=up,{video_trim}"
    video_filter = _VideoFilterChain(
        stabilize=stabilize_filter,
        trim=video_trim,
        denoise=video_denoise_filter_str,
        lut_before_hdr=lut_filter_str if lut_before_hdr else "",
        hdr_to_sdr=hdr_filter,
        white_balance=wb_filter_str,
        layout=layout,
        lut_after_layout="" if lut_before_hdr else lut_filter_str,
        watermark=watermark_filter,
        fade=fade_filters,
    ).render()

    audio_filter = create_audio_filter_chain(
        total_duration=total_duration,
        fade_duration=fade_duration,
        fade_in_duration=fade_in_duration,
        fade_out_duration=fade_out_duration,
        denoise=denoise,
        denoise_level=denoise_level,
        audio_trim=audio_trim,
        loudnorm_analysis=loudnorm_analysis,
    )
    return video_filter, audio_filter
