"""영상 파일 및 메타데이터 도메인 모델.

트랜스코딩 파이프라인에서 사용하는 불변(frozen) 데이터클래스 정의.

클래스:
    - :class:`VideoFile`: 원본 영상 파일 경로·크기·생성 시간
    - :class:`FadeConfig`: 파일별 페이드인/아웃 시간 (초)
    - :class:`VideoMetadata`: ffprobe로 추출한 코덱·해상도·색 공간 등 기술 정보
"""

from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path


@dataclass(frozen=True)
class VideoFile:
    """원본 영상 파일 정보.

    Attributes:
        path: 영상 파일의 절대 경로 (존재 검증됨)
        creation_time: 파일 생성 시간 (macOS ``st_birthtime`` 기반)
        size_bytes: 파일 크기 (바이트)
    """

    path: Path
    creation_time: datetime
    size_bytes: int

    def __post_init__(self) -> None:
        """검증."""
        if not self.path.exists():
            raise FileNotFoundError(f"Video file not found: {self.path}")
        if not self.path.is_file():
            raise ValueError(f"Path is not a file: {self.path}")


@dataclass(frozen=True)
class FadeConfig:
    """파일별 Dip-to-Black 페이드 설정.

    그룹 경계에서는 페이드를 적용하고, 그룹 내부 연결부에서는
    ``0.0`` 으로 설정하여 끊김 없이 이어붙인다.

    Attributes:
        fade_in: 페이드인 시간 (초). ``0.0`` 이면 적용하지 않음.
        fade_out: 페이드아웃 시간 (초). ``0.0`` 이면 적용하지 않음.
    """

    fade_in: float = 0.5
    fade_out: float = 0.5


@dataclass(frozen=True)
class VideoMetadata:
    """ffprobe로 감지한 영상 기술 메타데이터.

    인코딩 프로파일 선택, 필터 체인 구성, HDR 판별 등에 사용된다.

    Attributes:
        width: 가로 해상도 (px)
        height: 세로 해상도 (px)
        duration_seconds: 영상 길이 (초)
        video_start_offset: 영상 스트림 길이에 더해 파일 기준 종료 시각을 구하는 값(초)
        fps: 프레임레이트 (예: 29.97)
        codec: 코덱명 (``hevc``, ``h264`` 등)
        pixel_format: 픽셀 포맷 (``yuv420p``, ``yuv420p10le`` 등)
        is_portrait: 세로 영상 여부 (height > width)
        is_vfr: VFR(가변 프레임레이트) 여부
        device_model: 촬영 기기명 (``com.apple.quicktime.model`` 등, 없으면 ``None``)
        color_space: 색 공간 (``bt709``, ``bt2020nc`` 등)
        color_transfer: 색 전달 함수 (``smpte2084``, ``arib-std-b67`` 등)
        color_primaries: 색 원색 (``bt709``, ``bt2020`` 등)
        color_range: 색 범위 (``tv`` 제한 범위, ``pc`` 전체 범위, 미보고 시 ``None``)
        has_audio: 오디오 스트림 존재 여부 (기본 ``True``)
        sar: 픽셀 종횡비(Sample Aspect Ratio, 예: ``"1:1"``). 감지 불가 시 ``None``
        audio_codec: 첫 오디오 스트림 코덱명 (``"aac"`` 등). 오디오 없으면 ``None``
        audio_sample_rate: 첫 오디오 스트림 샘플레이트(Hz). 오디오 없으면 ``None``
        audio_channels: 첫 오디오 스트림 채널 수. 오디오 없으면 ``None``
        audio_start_offset: 입력 기준 첫 오디오의 상대 시작 시각(초). 미보고 시 ``None``
        audio_stream_count: 오디오 스트림 개수. 다중 마이크/외부 녹음기 등 다중
            오디오 트랙 파일을 스킵 분기에서 안전하게 판정하기 위해 사용한다.
        decoder_config: HEVC 화면을 해석하는 설정(VPS·SPS·PPS)의 해시. 확인할 수 없으면 ``None``.
            이어 붙인 파일에는 첫 클립의 설정만 남으므로 원본끼리 같은지 비교한다.
        location: 위치 정보 문자열 (감지 시 값, 예: "37.500000, 127.000000")
        location_latitude: 위도 값 (있을 경우)
        location_longitude: 경도 값 (있을 경우)
    """

    width: int
    height: int
    duration_seconds: float
    video_start_offset: float = field(default=0.0, kw_only=True)
    fps: float
    codec: str
    pixel_format: str
    is_portrait: bool
    is_vfr: bool  # Variable Frame Rate
    device_model: str | None
    color_space: str | None
    color_transfer: str | None
    color_primaries: str | None
    has_audio: bool = True
    sar: str | None = None
    audio_codec: str | None = None
    audio_sample_rate: int | None = None
    audio_channels: int | None = None
    audio_stream_count: int = 0
    location_latitude: float | None = None
    location_longitude: float | None = None
    location: str | None = None
    color_range: str | None = None
    audio_start_offset: float | None = None
    decoder_config: str | None = None

    def __post_init__(self) -> None:
        """검증."""
        if self.width <= 0 or self.height <= 0:
            raise ValueError(f"Invalid dimensions: {self.width}x{self.height}")
        if self.duration_seconds <= 0:
            raise ValueError(f"Invalid duration: {self.duration_seconds}")
        if self.fps <= 0:
            raise ValueError(f"Invalid FPS: {self.fps}")
        if self.location_latitude is not None and not (-90.0 <= self.location_latitude <= 90.0):
            raise ValueError(f"Invalid latitude: {self.location_latitude}")
        if self.location_longitude is not None and not (-180.0 <= self.location_longitude <= 180.0):
            raise ValueError(f"Invalid longitude: {self.location_longitude}")

    @property
    def aspect_ratio(self) -> float:
        """종횡비."""
        return self.width / self.height

    @property
    def resolution(self) -> tuple[int, int]:
        """해상도 (width, height)."""
        return (self.width, self.height)
