"""메타데이터 기반 FFmpeg 인코딩 프로파일.

영상의 색 공간(BT.709 / BT.2020)과 전달 함수(SDR / HLG / PQ)를 기준으로
기본 HEVC 10-bit 프로파일과 코덱별 SDR 인코더를 제공한다.

프로파일:
    - ``PROFILE_SDR``: BT.709 SDR (기본, concat 호환)
    - ``PROFILE_HDR_HLG``: BT.2020 + HLG
    - ``PROFILE_HDR_PQ``: BT.2020 + PQ (HDR10)
    - ``PROFILE_FALLBACK_LIBX265``: VideoToolbox 실패 시 소프트웨어 폴백
"""

import subprocess
from dataclasses import dataclass, replace
from functools import lru_cache

from tubearchive.infra.ffmpeg.effects import HDR_TRANSFER_HLG, HDR_TRANSFER_PQ


@dataclass(frozen=True)
class EncodingProfile:
    """영상·오디오 인코딩 프로파일.

    코덱·비트레이트·색 공간 등을 하나의 프로파일로 묶어
    :meth:`to_ffmpeg_args` 로 FFmpeg 명령줄 인자를 생성한다.
    """

    name: str
    video_codec: str
    video_bitrate: str | None
    pixel_format: str
    audio_codec: str
    audio_bitrate: str
    audio_sample_rate: str = "48000"  # 출력 오디오 샘플레이트 고정 (loudnorm 96kHz 업샘플 방지)
    frame_rate: str = "30000/1001"  # 29.97fps (NTSC 표준, concat 호환성)
    color_primaries: str | None = None
    color_transfer: str | None = None
    color_space: str | None = None
    extra_args: tuple[str, ...] = ()

    def to_ffmpeg_args(self) -> list[str]:
        """영상과 AAC 오디오를 함께 인코딩한다."""
        return [
            *self.video_args(),
            "-c:a",
            self.audio_codec,
            "-b:a",
            self.audio_bitrate,
            "-ar",
            self.audio_sample_rate,
        ]

    def video_args(self) -> list[str]:
        """자막을 입힐 때도 같은 영상 설정을 사용하고 오디오는 복사한다."""
        args = ["-c:v", self.video_codec]
        if self.video_bitrate is not None:
            args.extend(["-b:v", self.video_bitrate])
        args.extend(["-pix_fmt", self.pixel_format, "-r", self.frame_rate])
        if self.color_primaries:
            args.extend(["-color_primaries", self.color_primaries])
        if self.color_transfer:
            args.extend(["-color_trc", self.color_transfer])
        if self.color_space:
            args.extend(["-colorspace", self.color_space])

        args.extend(self.extra_args)
        return args


# =============================================================================
# 메타데이터 기반 프로파일 (디바이스 무관)
# =============================================================================

# SDR 프로파일 (BT.709)
PROFILE_SDR = EncodingProfile(
    name="SDR (BT.709)",
    video_codec="hevc_videotoolbox",
    video_bitrate="50M",
    pixel_format="p010le",
    audio_codec="aac",
    audio_bitrate="256k",
    color_primaries="bt709",
    color_transfer="bt709",
    color_space="bt709",
    extra_args=("-tag:v", "hvc1", "-color_range", "tv"),
)

# HDR HLG 프로파일 (BT.2020 + HLG)
PROFILE_HDR_HLG = EncodingProfile(
    name="HDR HLG (BT.2020)",
    video_codec="hevc_videotoolbox",
    video_bitrate="50M",
    pixel_format="p010le",
    audio_codec="aac",
    audio_bitrate="256k",
    color_primaries="bt2020",
    color_transfer=HDR_TRANSFER_HLG,
    color_space="bt2020nc",
    extra_args=("-tag:v", "hvc1", "-color_range", "tv"),
)

# HDR PQ 프로파일 (BT.2020 + PQ/HDR10)
PROFILE_HDR_PQ = EncodingProfile(
    name="HDR PQ (BT.2020)",
    video_codec="hevc_videotoolbox",
    video_bitrate="50M",
    pixel_format="p010le",
    audio_codec="aac",
    audio_bitrate="256k",
    color_primaries="bt2020",
    color_transfer=HDR_TRANSFER_PQ,
    color_space="bt2020nc",
    extra_args=("-tag:v", "hvc1", "-color_range", "tv"),
)

# libx265 폴백 (VideoToolbox 실패 시)
PROFILE_FALLBACK_LIBX265 = EncodingProfile(
    name="libx265 Fallback",
    video_codec="libx265",
    video_bitrate="50M",
    pixel_format="yuv420p10le",
    audio_codec="aac",
    audio_bitrate="256k",
    extra_args=("-preset", "medium", "-tag:v", "hvc1", "-color_range", "tv"),
)


def select_profile(
    color_transfer: str | None,
    color_space: str | None,
) -> EncodingProfile:
    """
    영상 메타데이터를 기반으로 프로파일 선택.

    디바이스에 상관없이 영상의 실제 색공간 특성에 맞는 프로파일을 반환합니다.

    Args:
        color_transfer: 컬러 전송 특성 (예: bt709, arib-std-b67, smpte2084)
        color_space: 컬러 스페이스 (예: bt709, bt2020nc)

    Returns:
        적합한 EncodingProfile
    """
    # HDR HLG 감지 (아이폰 HDR, 일부 카메라)
    if color_transfer == HDR_TRANSFER_HLG:
        return PROFILE_HDR_HLG

    # HDR PQ/HDR10 감지 (Nikon N-Log, Sony S-Log, 일부 HDR 카메라)
    if color_transfer == HDR_TRANSFER_PQ:
        return PROFILE_HDR_PQ

    # BT.2020 색공간이지만 transfer가 불명확한 경우 → HLG로 처리
    if color_space in ("bt2020nc", "bt2020c"):
        return PROFILE_HDR_HLG

    # 기본값: SDR (BT.709)
    return PROFILE_SDR


# 앞에서부터 시도하며, 하드웨어 가속이 실패해도 같은 코덱으로만 재시도한다.
CODEC_PROFILES: dict[str, tuple[EncodingProfile, ...]] = {
    "hevc": (PROFILE_SDR, PROFILE_FALLBACK_LIBX265),
    "av1": (
        replace(
            PROFILE_SDR,
            name="AV1 VideoToolbox",
            video_codec="av1_videotoolbox",
            extra_args=("-color_range", "tv"),
        ),
        replace(
            PROFILE_SDR,
            name="SVT-AV1",
            video_codec="libsvtav1",
            video_bitrate=None,
            pixel_format="yuv420p10le",
            extra_args=("-crf", "30", "-preset", "6", "-color_range", "tv"),
        ),
    ),
    "vp9": (
        replace(
            PROFILE_SDR,
            name="VP9",
            video_codec="libvpx-vp9",
            video_bitrate="0",
            pixel_format="yuv420p",
            extra_args=("-crf", "31", "-cpu-used", "2", "-color_range", "tv"),
        ),
    ),
    "h264": (
        replace(
            PROFILE_SDR,
            name="H.264 VideoToolbox",
            video_codec="h264_videotoolbox",
            pixel_format="yuv420p",
            extra_args=("-color_range", "tv"),
        ),
        replace(
            PROFILE_SDR,
            name="H.264 libx264",
            video_codec="libx264",
            video_bitrate=None,
            pixel_format="yuv420p",
            extra_args=("-crf", "23", "-preset", "medium", "-color_range", "tv"),
        ),
    ),
}


@lru_cache(maxsize=8)
def _av1_hardware_available(ffmpeg_path: str) -> bool:
    """목록에 있는 인코더도 장치 초기화에 실패할 수 있어 한 프레임으로 확인한다."""
    cmd = [
        ffmpeg_path,
        "-nostdin",
        "-v",
        "error",
        "-f",
        "lavfi",
        "-i",
        "color=s=3840x2160:r=30000/1001",
        "-frames:v",
        "1",
        *CODEC_PROFILES["av1"][0].video_args(),
        "-f",
        "null",
        "-",
    ]
    try:
        return subprocess.run(cmd, capture_output=True, timeout=5).returncode == 0
    except subprocess.TimeoutExpired:
        return False


def get_profiles(codec: str, *, ffmpeg_path: str = "ffmpeg") -> tuple[EncodingProfile, ...]:
    """지원되는 인코더를 시도할 순서로 반환한다."""
    profiles = CODEC_PROFILES[codec]
    if codec == "av1" and not _av1_hardware_available(ffmpeg_path):
        return profiles[1:]
    return profiles


def get_fallback_profile(codec: str = "hevc") -> EncodingProfile:
    """선택한 코덱의 소프트웨어 프로파일을 반환한다."""
    return CODEC_PROFILES[codec][-1]
