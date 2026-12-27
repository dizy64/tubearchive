"""영상 메타데이터 감지기.

ffprobe를 서브프로세스로 실행하여 영상 파일의 기술 메타데이터를 추출한다.

추출 항목:
    - **해상도**: width x height (예: 3840x2160)
    - **코덱**: codec_name (hevc, h264 등)
    - **프레임레이트**: r_frame_rate → float 변환 (분수 ``30000/1001`` 지원)
    - **픽셀 포맷**: pix_fmt (yuv420p, yuv420p10le 등)
    - **색 정보**: color_transfer, color_primaries, color_space, color_range
    - **길이**: duration (초)
    - **비트레이트**: bit_rate (bps)

반환:
    :class:`~tubearchive.domain.models.video.VideoMetadata` 데이터클래스
"""

import _thread
import contextlib
import hashlib
import json
import logging
import math
import re
import subprocess
import threading
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextvars import ContextVar
from datetime import UTC, datetime, timedelta
from fractions import Fraction
from pathlib import Path
from typing import Any

from tubearchive.domain.models.video import VideoMetadata

logger = logging.getLogger(__name__)

# 조회 하나가 CPU 코어 하나를 쓰므로 더 늘려도 CPU 시간만 늘고 거의 빨라지지 않는다.
_MAX_CONCURRENT_PROBES = 8

_ISO6709_RE = re.compile(
    r"(?P<lat>[+-]\d+(?:\.\d+)?)(?P<lon>[+-]\d+(?:\.\d+)?)(?:[+-]\d+(?:\.\d+)?)?/?"
)
_LATITUDE_RE = re.compile(r"\blat(?:itude)?\s*[:=]\s*(?P<lat>[+-]?\d+(?:\.\d+)?)", re.IGNORECASE)
_LONGITUDE_RE = re.compile(r"\blon(?:gitude)?\s*[:=]\s*(?P<lon>[+-]?\d+(?:\.\d+)?)", re.IGNORECASE)
_NSEW_COORD_RE = re.compile(
    r"\b(?P<lat_dir>[NS])\s*(?P<lat>\d+(?:\.\d+)?)\s*,?\s*(?P<lon_dir>[EW])\s*(?P<lon>\d+(?:\.\d+)?)",
    re.IGNORECASE,
)


def _coerce_tag_text(value: Any) -> str | None:
    """메타데이터 태그 값을 문자열로 정규화."""
    if not isinstance(value, str):
        return None
    text = value.strip()
    return text or None


def _is_valid_lat_lon(lat: float, lon: float) -> bool:
    """위도/경도 범위를 검증한다."""
    return -90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0


def _format_coordinate_pair(lat: float, lon: float) -> str:
    """좌표를 워터마크 표시용 문자열로 변환."""
    return f"{lat:.6f}, {lon:.6f}"


def _parse_iso6709(value: str) -> tuple[float, float] | None:
    """ISO6709 형식 문자열에서 위도/경도 추출."""
    match = _ISO6709_RE.search(value)
    if not match:
        return None

    try:
        lat = float(match.group("lat"))
        lon = float(match.group("lon"))
    except TypeError, ValueError:
        return None

    if not _is_valid_lat_lon(lat, lon):
        logger.warning(
            "Invalid ISO6709 coordinate ignored: %s (parsed lat=%s, lon=%s)",
            value,
            lat,
            lon,
        )
        return None
    return lat, lon


def _parse_nsew(value: str) -> tuple[float, float] | None:
    """N/S/E/W 표기 좌표(`N 35.12, E 129.31`)를 파싱."""
    match = _NSEW_COORD_RE.search(value)
    if not match:
        return None

    try:
        lat = float(match.group("lat"))
        lon = float(match.group("lon"))
    except TypeError, ValueError:
        return None

    lat = -abs(lat) if match.group("lat_dir").upper() == "S" else abs(lat)
    lon = -abs(lon) if match.group("lon_dir").upper() == "W" else abs(lon)

    if not _is_valid_lat_lon(lat, lon):
        return None
    return lat, lon


def _extract_location_from_tags(tags: dict[str, Any]) -> tuple[float, float] | None:  # noqa: C901
    """메타데이터 태그에서 ISO6709 또는 lat/lon 키-값을 추출."""
    # 1) ISO6709 우선 탐색
    for value in tags.values():
        value_str = _coerce_tag_text(value)
        if not value_str:
            continue

        if parsed := _parse_iso6709(value_str):
            return parsed

        if parsed := _parse_nsew(value_str):
            return parsed

    # 키가 lat/lon 형태인 필드에서 개별 추출
    lat = None
    lon = None
    for key, value in tags.items():
        value_str = _coerce_tag_text(value)
        if not value_str:
            continue

        key_lower = str(key).lower()
        if lat is None and key_lower.startswith("lat"):
            match = _LATITUDE_RE.search(value_str)
            if match:
                try:
                    lat = float(match.group("lat"))
                except ValueError:
                    lat = None
        elif lon is None and key_lower.startswith("lon"):
            match = _LONGITUDE_RE.search(value_str)
            if match:
                try:
                    lon = float(match.group("lon"))
                except ValueError:
                    lon = None

    # 3) 키와 무관하게 값에서 'lat:'/'lon:' 패턴 폴백
    if lat is None or lon is None:
        for value in tags.values():
            value_str = _coerce_tag_text(value)
            if not value_str:
                continue

            if lat is None:
                lat_match = _LATITUDE_RE.search(value_str)
                if lat_match:
                    try:
                        lat = float(lat_match.group("lat"))
                    except ValueError:
                        lat = None
            if lon is None:
                lon_match = _LONGITUDE_RE.search(value_str)
                if lon_match:
                    try:
                        lon = float(lon_match.group("lon"))
                    except ValueError:
                        lon = None

            if lat is not None and lon is not None:
                break

    if lat is None or lon is None:
        return None
    if not _is_valid_lat_lon(lat, lon):
        return None
    return lat, lon


def _extract_location_from_sidecar(video_path: Path) -> tuple[float, float] | None:
    """동일한 이름의 .srt sidecar에서 위도/경도 추출."""
    sidecar_path = video_path.with_suffix(".srt")
    if not sidecar_path.is_file():
        return None

    try:
        text = sidecar_path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return None

    return _parse_coordinates_from_text(text)


def _extract_freeform_location(tags: dict[str, Any]) -> str | None:
    """lat/lon 외 위치 텍스트 태그에서 문자열 위치를 추출."""
    for key, value in tags.items():
        key_lower = str(key).lower()
        if not any(token in key_lower for token in ("location", "gps", "address", "venue", "geo")):
            continue
        value_str = _coerce_tag_text(value)
        if value_str:
            return value_str
    return None


def _find_metadata_location(
    video_path: Path, probe_data: dict[str, Any]
) -> tuple[float, float] | str | None:
    """ffprobe 출력에서 위치 문자열/좌표 쌍을 안전하게 추출."""
    tags = probe_data.get("format", {}).get("tags", {})
    stream_tags: dict[str, Any] = {}
    for stream in probe_data.get("streams", []):
        if isinstance(stream, dict) and stream.get("codec_type") == "video":
            stream_tags = stream.get("tags", {})
            break

    if isinstance(tags, dict):
        coordinates = _extract_location_from_tags(tags)
        if coordinates:
            return coordinates

    if isinstance(stream_tags, dict):
        coordinates = _extract_location_from_tags(stream_tags)
        if coordinates:
            return coordinates

    if isinstance(tags, dict):
        location_text = _extract_freeform_location(tags)
        if location_text:
            return location_text

    if isinstance(stream_tags, dict):
        location_text = _extract_freeform_location(stream_tags)
        if location_text:
            return location_text

    sidecar_location = _extract_location_from_sidecar(video_path)
    if sidecar_location:
        return sidecar_location

    return None


def _coerce_str(value: Any) -> str | None:
    if isinstance(value, str):
        value = value.strip()
        return value or None
    if isinstance(value, (int, float)):
        return str(value)
    return None


def _parse_geo_float(value: str | None) -> float | None:
    if not value:
        return None

    try:
        return float(value)
    except ValueError:
        return None


def _parse_hemisphere_coordinate(text: str) -> tuple[float, float] | None:
    match = re.search(
        r"([NS])\s*([+-]?\d+(?:\.\d+)?).*?([EW])\s*([+-]?\d+(?:\.\d+)?)",
        text,
        re.IGNORECASE,
    )
    if not match:
        return None

    ns, lat_txt, ew, lon_txt = match.groups()
    lat = _parse_geo_float(lat_txt)
    lon = _parse_geo_float(lon_txt)
    if lat is None or lon is None:
        return None

    lat = -abs(lat) if ns.upper() == "S" else abs(lat)
    lon = -abs(lon) if ew.upper() == "W" else abs(lon)

    return lat, lon


def _parse_iso6709_coordinates(text: str) -> tuple[float, float] | None:
    cleaned = text.strip().strip("/")
    match = re.match(
        r"^([+-]?\d+(?:\.\d+)?)([+-]\d+(?:\.\d+)?)([NS]?)([EW]?)$",
        cleaned,
    )
    if not match:
        return None

    lat_txt, lon_txt, ns, ew = match.groups()
    lat = _parse_geo_float(lat_txt)
    lon = _parse_geo_float(lon_txt)
    if lat is None or lon is None:
        return None

    if ns and ns.upper() == "S":
        lat = -abs(lat)
    if ew and ew.upper() == "W":
        lon = -abs(lon)

    return lat, lon


def _parse_coordinates_from_text(text: str) -> tuple[float, float] | None:
    # 1) ISO6709 / NSEW 형식 문자열이 전체 텍스트에 존재하면 우선 사용
    if parsed := _parse_iso6709(text):
        return parsed

    if parsed := _parse_nsew(text):
        return parsed

    # 2) 줄 단위 검사로 타임스탬프(예: 00:00:00,000) 오검출 방지
    for line in text.splitlines():
        line = line.strip()
        if not line or line == "-->":
            continue
        if line.isdigit() or "-->" in line:
            continue

        if parsed := _parse_iso6709(line):
            return parsed

        if parsed := _parse_nsew(line):
            return parsed

        pair_match = re.search(
            r"([+-]?\d+(?:\.\d+)?)\s*[ ,;/|]\s*([+-]?\d+(?:\.\d+)?)",
            line,
        )
        if pair_match:
            lat = _parse_geo_float(pair_match.group(1))
            lon = _parse_geo_float(pair_match.group(2))
            if lat is not None and lon is not None:
                return lat, lon

    return None


def _extract_location_from_mapping(tags: Mapping[str, Any]) -> str | None:
    lat: float | None = None
    lon: float | None = None

    for key, raw_value in tags.items():
        value = _coerce_str(raw_value)
        if value is None:
            continue

        key_l = key.lower()

        if "lat" in key_l and lat is None:
            lat = _parse_geo_float(value)
            continue

        if any(t in key_l for t in ["lon", "lng"]) and lon is None:
            lon = _parse_geo_float(value)
            continue

        if "location" in key_l or "iso6709" in key_l:
            coords = _parse_coordinates_from_text(value)
            if coords:
                return f"{coords[0]:.6f}, {coords[1]:.6f}"

    if lat is None or lon is None:
        return None

    return f"{lat:.6f}, {lon:.6f}"


def _extract_location(probe_data: dict[str, Any]) -> str | None:
    format_tags = probe_data.get("format", {}).get("tags", {})
    if isinstance(format_tags, Mapping):
        location = _extract_location_from_mapping(format_tags)
        if location:
            return location

    for stream in probe_data.get("streams", []):
        tags = stream.get("tags", {})
        if isinstance(tags, Mapping):
            location = _extract_location_from_mapping(tags)
            if location:
                return location

    return None


def detect_metadata(video_path: Path) -> VideoMetadata:
    """ffprobe로 영상 메타데이터를 감지한다.

    비디오 스트림에서 해상도·코덱·픽셀 포맷·색 공간·프레임 레이트를,
    ``format`` 태그에서 기기명·재생 시간을 추출하여
    :class:`~tubearchive.domain.models.video.VideoMetadata` 로 반환한다.

    Args:
        video_path: 분석할 영상 파일 경로.

    Returns:
        추출된 메타데이터 (해상도, 코덱, 색 공간, 기기명 등).

    Raises:
        RuntimeError: ffprobe 실행 실패 또는 비디오 스트림 없음.
    """
    probe_data = _run_ffprobe(video_path)

    # 비디오 스트림 찾기
    video_stream = None
    for stream in probe_data.get("streams", []):
        if stream.get("codec_type") == "video":
            video_stream = stream
            break

    if not video_stream:
        raise RuntimeError(f"No video stream found in {video_path}")

    # 기본 정보 추출
    width = video_stream["width"]
    height = video_stream["height"]
    codec = video_stream["codec_name"]
    pixel_format = video_stream.get("pix_fmt", "unknown")

    # FPS 계산
    r_frame_rate = video_stream.get("r_frame_rate", "0/1")
    avg_frame_rate = video_stream.get("avg_frame_rate", "0/1")
    fps = _parse_frame_rate(r_frame_rate)

    # VFR 감지 (r_frame_rate != avg_frame_rate)
    is_vfr = _parse_frame_rate(r_frame_rate) != _parse_frame_rate(avg_frame_rate)

    # Duration
    duration_seconds = float(
        video_stream.get("duration") or probe_data.get("format", {}).get("duration", "0")
    )

    # 컨테이너 길이로 대체한 경우에는 영상이 시작되기 전의 시간도 이미 포함되어 있다.
    video_start_offset = 0.0
    if video_stream.get("duration"):
        with contextlib.suppress(KeyError, TypeError, ValueError, OverflowError):
            offset = float(video_stream["start_time"]) - float(probe_data["format"]["start_time"])
            if math.isfinite(offset) and 0 < offset < 1e9:
                video_start_offset = offset

    # 표시 행렬이 이전 rotate 태그보다 우선한다. DB와 복사 판정에는 원본 크기를 유지한다.
    rotation = next(
        (item["rotation"] for item in video_stream.get("side_data_list", []) if "rotation" in item),
        video_stream.get("tags", {}).get("rotate", "0"),
    )
    is_portrait = width > height if int(rotation) % 180 == 90 else width < height

    # 기기 모델 감지
    device_model = _extract_device_model(probe_data, video_path)

    # 위치 감지: ISO6709 / Lat/Lon 개별 필드
    location = _extract_location(probe_data)

    # 컬러 정보
    color_space = video_stream.get("color_space")
    color_transfer = video_stream.get("color_transfer")
    color_primaries = video_stream.get("color_primaries")
    color_range = video_stream.get("color_range")
    # tags와 stream_tags는 _find_metadata_location 내부에서 재사용

    location_raw = _find_metadata_location(video_path, probe_data)
    location = None
    location_latitude = None
    location_longitude = None
    if isinstance(location_raw, tuple):
        latitude, longitude = location_raw
        if _is_valid_lat_lon(latitude, longitude):
            location = _format_coordinate_pair(latitude, longitude)
            location_latitude = latitude
            location_longitude = longitude
    elif location_raw:
        location = location_raw

    # SAR(Sample Aspect Ratio) — concat 호환성 판정에 필요
    sar = video_stream.get("sample_aspect_ratio")
    if sar in ("0:1", "0/1", ""):  # ffprobe가 미정 시 반환하는 값
        sar = None

    # 오디오 스트림: 첫 번째 스트림의 코덱·샘플레이트·채널 수 추출 + 전체 개수.
    # 다중 오디오 트랙(외부 마이크 + 내장 마이크 등)은 stream-copy concat 호환성에
    # 영향을 주므로 ``audio_stream_count`` 도 같이 노출한다.
    audio_streams = [s for s in probe_data.get("streams", []) if s.get("codec_type") == "audio"]
    audio_stream_count = len(audio_streams)
    audio_stream = audio_streams[0] if audio_streams else None
    has_audio = audio_stream is not None
    audio_codec: str | None = None
    audio_sample_rate: int | None = None
    audio_channels: int | None = None
    audio_start_offset: float | None = None
    if audio_stream is not None:
        audio_codec = audio_stream.get("codec_name")
        # FFmpeg는 -copyts 없이 읽을 때 각 입력의 format.start_time을 뺀다.
        with contextlib.suppress(KeyError, TypeError, ValueError, OverflowError):
            offset = float(audio_stream["start_time"]) - float(probe_data["format"]["start_time"])
            if math.isfinite(offset) and abs(offset) < 1e9:
                audio_start_offset = offset
        sample_rate_raw = audio_stream.get("sample_rate")
        if sample_rate_raw is not None:
            try:
                audio_sample_rate = int(sample_rate_raw)
            except TypeError, ValueError:
                audio_sample_rate = None
        channels_raw = audio_stream.get("channels")
        if channels_raw is not None:
            try:
                audio_channels = int(channels_raw)
            except TypeError, ValueError:
                audio_channels = None

    return VideoMetadata(
        width=width,
        height=height,
        duration_seconds=duration_seconds,
        video_start_offset=video_start_offset,
        fps=fps,
        codec=codec,
        pixel_format=pixel_format,
        is_portrait=is_portrait,
        is_vfr=is_vfr,
        device_model=device_model,
        location_latitude=location_latitude,
        location_longitude=location_longitude,
        color_space=color_space,
        color_transfer=color_transfer,
        color_primaries=color_primaries,
        color_range=color_range,
        location=location,
        has_audio=has_audio,
        sar=sar,
        audio_codec=audio_codec,
        audio_sample_rate=audio_sample_rate,
        audio_channels=audio_channels,
        audio_start_offset=audio_start_offset,
        audio_stream_count=audio_stream_count,
        decoder_config=_hevc_decoder_config(video_stream) if codec == "hevc" else None,
    )


def _hevc_decoder_config(video_stream: Mapping[str, Any]) -> str | None:
    """MP4·MOV의 HEVC 설정값에서 VPS·SPS·PPS만 해시로 요약한다.

    x265처럼 인코더 옵션을 SEI로 함께 적는 파일이 있다. SEI는 화면 해석에 쓰이지 않으므로
    비교에서 제외한다. 형식이 다르거나 잘린 값은 ``None`` 을 반환한다.
    """
    # "00000000: 0102 2000 ...  ASCII" 형식에서 16진수 열만 읽는다.
    dump = video_stream.get("extradata", "").splitlines()
    try:
        data = bytes.fromhex("".join(line[10:50] for line in dump))
    except ValueError:
        return None
    # ISO/IEC 14496-15의 HEVCDecoderConfigurationRecord
    if len(data) < 23 or data[0] != 1:
        return None
    parameter_sets = hashlib.sha256()
    position = 23
    for _ in range(data[22]):
        header = data[position : position + 3]
        position += 3
        for _ in range(int.from_bytes(header[1:])):
            end = position + 2 + int.from_bytes(data[position : position + 2])
            if header[0] & 0x3F in (32, 33, 34):
                parameter_sets.update(data[position:end])
            position = end
    return parameter_sets.hexdigest() if position <= len(data) else None


_GOPRO_FIRMWARE_RE = re.compile(r"^HD(\d+)\.", re.IGNORECASE)
_APPLE_MODEL_LENS_RE = re.compile(r"\s+\d+mm$", re.IGNORECASE)

# exiftool Make 필드 정규화 테이블
_MAKE_OVERRIDES: dict[str, str] = {
    "NIKON CORPORATION": "Nikon",
    "NIKON": "Nikon",
    "CANON INC.": "Canon",
    "CANON": "Canon",
    "SONY": "Sony",
    "FUJIFILM": "Fujifilm",
    "PANASONIC": "Panasonic",
    "OM DIGITAL SOLUTIONS": "OM System",
    "OLYMPUS CORPORATION": "Olympus",
    "OLYMPUS IMAGING CORP.": "Olympus",
    "APPLE": "Apple",
}

# exiftool 미설치 경고는 여러 스레드가 동시에 조회해도 1회만 출력
_exiftool_missing_warned = False
_exiftool_warning_lock = threading.Lock()


class _ProbeProcesses:
    """동시 조회에서 실행 중인 ffprobe·exiftool을 모아 한꺼번에 종료한다."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._running: set[subprocess.Popen[str]] = set()
        self._stopped = False

    def run(self, cmd: list[str], timeout: float | None) -> subprocess.CompletedProcess[str]:
        """``subprocess.run(check=True)`` 과 같은 결과와 예외를 낸다."""
        with self._lock:
            if self._stopped:
                raise RuntimeError("probe stopped")
            process = subprocess.Popen(
                cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True
            )
            self._running.add(process)
        try:
            with process:
                try:
                    stdout, stderr = process.communicate(timeout=timeout)
                except BaseException:
                    process.kill()
                    raise
        finally:
            with self._lock:
                self._running.discard(process)
        result = subprocess.CompletedProcess(cmd, process.returncode, stdout, stderr)
        result.check_returncode()
        return result

    def stop(self) -> None:
        """실행 중인 조회를 종료하고 새 조회를 막는다."""
        with self._lock:
            self._stopped = True
            for process in self._running:
                process.kill()


_probe_processes: ContextVar[_ProbeProcesses | None] = ContextVar("_probe_processes", default=None)


def probe_concurrently[T](probe: Callable[[Path], T], paths: Sequence[Path]) -> list[T]:
    """여러 파일을 동시에 조회하고 입력 순서대로 결과를 반환한다.

    실패하면 차례로 조회할 때 처음 만났을 예외를 전파한다. 실패나 Ctrl-C로 끝날 때는
    응답하지 않는 파일을 기다리지 않도록 실행 중인 ffprobe·exiftool을 종료한다.

    Args:
        probe: 파일 하나를 조회하는 함수. 여러 스레드에서 호출된다.
        paths: 조회할 파일 경로.

    Returns:
        ``paths`` 와 같은 순서의 조회 결과.
    """
    if len(paths) < 2:
        return [probe(path) for path in paths]
    processes = _ProbeProcesses()
    results: list[T] = []
    failure: BaseException | None = None
    finished = threading.Lock()
    finished.acquire()

    def read_all() -> None:
        nonlocal failure
        try:
            with ThreadPoolExecutor(
                max_workers=min(len(paths), _MAX_CONCURRENT_PROBES),
                initializer=_probe_processes.set,
                initargs=(processes,),
            ) as pool:
                try:
                    results.extend(pool.map(probe, paths))
                finally:
                    processes.stop()
        except BaseException as exc:
            failure = exc
        finally:
            finished.release()

    # Thread와 스레드 풀은 파이썬으로 만든 잠금을 쓴다. 메인 스레드가 그 안에서 Ctrl-C를 받으면
    # 잠금이 풀리지 않아 멈추거나 중단 신호가 다른 오류로 바뀐다. 그래서 풀은 별도 스레드에서만
    # 다루고, 여기서는 기본 잠금만 기다리며 신호를 놓치지 않도록 주기적으로 깨어난다.
    try:
        _thread.start_new_thread(read_all, ())
        while not finished.acquire(timeout=0.2):
            pass
    except BaseException:
        processes.stop()
        raise
    if failure is not None:
        raise failure
    return results


def _run_probe_command(
    cmd: list[str], *, timeout: float | None = None
) -> subprocess.CompletedProcess[str]:
    """ffprobe나 exiftool을 실행한다. 동시 조회 중이면 함께 종료할 수 있게 등록한다."""
    processes = _probe_processes.get()
    if processes is not None:
        return processes.run(cmd, timeout)
    return subprocess.run(cmd, capture_output=True, text=True, check=True, timeout=timeout)


def _normalize_apple_model(raw: str) -> str:
    """iPhone/iPad 모델명을 정규화한다.

    - ``"Apple "`` 접두사 제거 (Blackmagic Camera 앱 등)
    - `` NNmm`` 렌즈 접미사 제거 (Blackmagic Camera 촬영 파일)

    Examples::

        "Apple iPhone 17 Pro Max 100mm" → "iPhone 17 Pro Max"
        "iPhone 17 Pro"                 → "iPhone 17 Pro"
    """
    model = raw.strip()
    if model.startswith("Apple "):
        model = model[6:].strip()
    return _APPLE_MODEL_LENS_RE.sub("", model).strip()


def _normalize_make(raw_make: str) -> str:
    """제조사 문자열을 표시용 이름으로 정규화한다."""
    upper = raw_make.strip().upper()
    for key, normalized in _MAKE_OVERRIDES.items():
        if upper == key:
            return normalized
    # 알 수 없는 제조사: 첫 단어를 Title Case로
    first = raw_make.strip().split()[0] if raw_make.strip() else ""
    return first.title() if first else raw_make.strip()


def _build_device_name(make: str | None, model: str | None) -> str | None:
    """exiftool Make + Model을 결합하여 표시용 기기명을 반환한다.

    - Make 정규화 후 Model의 중복 접두사 제거
    - GoPro는 Make 없이 Model만 있을 수 있어 "GoPro " 접두사를 보완
    """
    if not model:
        return None
    model = model.strip()
    if not model:
        return None

    # GoPro: Make 없이 Model이 "HERO"로 시작
    if not make and model.upper().startswith("HERO"):
        return f"GoPro {model}"

    if not make:
        return model

    norm_make = _normalize_make(make)

    # Model에 Make 접두사가 포함된 경우 제거 ("NIKON Z 8" → "Z 8" under make "Nikon")
    model_upper = model.upper()
    for prefix in (make.strip().upper(), norm_make.upper()):
        if prefix and model_upper.startswith(prefix):
            model = model[len(prefix) :].strip()
            break

    return f"{norm_make} {model}".strip() if model else norm_make


def _run_exiftool(video_path: Path) -> dict[str, Any]:
    """exiftool로 Make/Model 태그를 추출한다.

    exiftool이 설치되지 않은 경우 경고를 1회 출력하고 빈 dict를 반환한다.

    Args:
        video_path: 분석할 영상 파일 경로.

    Returns:
        ``{"Make": ..., "Model": ...}`` 형태의 dict. 태그가 없으면 빈 dict.
    """
    global _exiftool_missing_warned

    cmd = ["exiftool", "-j", "-Make", "-Model", str(video_path)]
    try:
        result = _run_probe_command(cmd, timeout=30)
        data: list[dict[str, Any]] = json.loads(result.stdout)
        return data[0] if data else {}
    except FileNotFoundError:
        with _exiftool_warning_lock:
            already_warned = _exiftool_missing_warned
            _exiftool_missing_warned = True
        if not already_warned:
            logger.warning(
                "exiftool을 찾을 수 없습니다. Nikon/Canon/Sony 등의 카메라 모델 감지가 "
                "제한됩니다. 설치: brew install exiftool  (https://exiftool.org)"
            )
        return {}
    except subprocess.CalledProcessError, json.JSONDecodeError, subprocess.TimeoutExpired:
        return {}


def _extract_device_model(probe_data: dict[str, Any], video_path: Path) -> str | None:
    """다양한 카메라 제조사 태그에서 기기 모델을 추출한다.

    우선순위:
    1. ``com.apple.quicktime.model`` — iPhone / iPad (정규화 적용)
    2. ``format.tags.encoder`` 가 "DJI"로 시작 — DJI 카메라
    3. ``format.tags.firmware`` "HD{n}.*" 패턴 — GoPro HERO {n}
    4. 비디오 스트림 ``handler_name`` 에 "gopro" 포함 — GoPro (모델 불명)
    5. exiftool Make + Model — Nikon / Canon / Sony / Fujifilm 등
    """
    format_tags = probe_data.get("format", {}).get("tags", {})

    # 1) Apple QuickTime (iPhone, iPad) — "Apple " 접두사·렌즈 접미사 정규화
    apple_model = format_tags.get("com.apple.quicktime.model")
    if isinstance(apple_model, str) and apple_model.strip():
        return _normalize_apple_model(apple_model)

    # 2) DJI: format.tags.encoder starts with "DJI"
    encoder = format_tags.get("encoder", "")
    if isinstance(encoder, str) and encoder.upper().startswith("DJI"):
        return encoder.strip()

    # 3) GoPro: format.tags.firmware "HD{n}.x.x" → "GoPro HERO {n}"
    firmware = format_tags.get("firmware", "")
    if isinstance(firmware, str):
        m = _GOPRO_FIRMWARE_RE.match(firmware)
        if m:
            return f"GoPro HERO {m.group(1)}"

    # 4) GoPro: video stream handler_name contains "gopro"
    for stream in probe_data.get("streams", []):
        if stream.get("codec_type") != "video":
            continue
        handler = stream.get("tags", {}).get("handler_name", "")
        if isinstance(handler, str) and "gopro" in handler.lower():
            return "GoPro"

    # 5) exiftool: Nikon / Canon / Sony 등 MakerNote 기반 카메라
    exif = _run_exiftool(video_path)
    return _build_device_name(exif.get("Make"), exif.get("Model"))


def _run_ffprobe(video_path: Path, *, ffprobe_path: str = "ffprobe") -> dict[str, Any]:
    """ffprobe를 실행하여 스트림·포맷 정보를 JSON으로 반환한다.

    ``-show_streams -show_format`` 옵션으로 모든 스트림과
    컨테이너 메타데이터를 한 번에 추출한다. ``-show_data`` 는 디코딩 설정값을 더한다.

    Args:
        video_path: 분석할 영상 파일 경로.

    Returns:
        ffprobe JSON 출력 (``streams``, ``format`` 키 포함).

    Raises:
        RuntimeError: ffprobe 실행 실패 또는 JSON 파싱 오류.
    """
    cmd = [
        ffprobe_path,
        "-v",
        "quiet",
        "-print_format",
        "json",
        "-show_streams",
        "-show_data",
        "-show_format",
        str(video_path),
    ]

    try:
        result = _run_probe_command(cmd)
        data: dict[str, Any] = json.loads(result.stdout)
        return data
    except subprocess.CalledProcessError as e:
        detail = (e.stderr or "").strip() or video_path.name
        raise RuntimeError(f"ffprobe failed: {detail}") from e
    except json.JSONDecodeError as e:
        raise RuntimeError(f"Failed to parse ffprobe output: {e}") from e


def probe_video_codec(video_path: Path, *, ffprobe_path: str = "ffprobe") -> str | None:
    """재개할 임시 영상의 코덱을 촬영 기기 분석 없이 확인한다."""
    data = _run_ffprobe(video_path, ffprobe_path=ffprobe_path)
    for stream in data.get("streams", []):
        if stream.get("codec_type") == "video":
            codec = stream.get("codec_name")
            return codec if isinstance(codec, str) else None
    return None


def probe_video_encoder(video_path: Path) -> str | None:
    """영상 스트림을 만든 FFmpeg 라이브러리 버전과 인코더 이름을 반환한다."""
    for stream in _run_ffprobe(video_path).get("streams", []):
        if stream.get("codec_type") == "video":
            encoder = stream.get("tags", {}).get("encoder")
            return encoder if isinstance(encoder, str) else None
    return None


def get_video_creation_time(video_path: Path) -> datetime | None:
    """영상 파일의 촬영 시각을 UTC datetime으로 반환한다.

    ffprobe ``format.tags.creation_time`` 을 우선 사용하고,
    실패 시 ``None`` 을 반환한다.
    """
    try:
        probe_data = _run_ffprobe(video_path)
    except RuntimeError:
        return None
    creation_time_str = probe_data.get("format", {}).get("tags", {}).get("creation_time")
    if not creation_time_str:
        return None
    try:
        # ISO 8601: "2026-06-05T10:08:11.000000Z"
        dt = datetime.fromisoformat(creation_time_str.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            # 타임존 정보가 없으면 ffprobe 표준에 따라 UTC로 간주
            dt = dt.replace(tzinfo=UTC)
        return dt.astimezone(UTC).replace(tzinfo=None)
    except ValueError:
        return None


_DJI_FILENAME_TS_PATTERN = re.compile(r"^DJI_(\d{14})_\d{4}_\w\.\w+$", re.IGNORECASE)


def detect_local_timezone_offset(video_path: Path) -> int | None:
    """DJI 파일명(로컬 시각)과 ffprobe UTC creation_time 비교로 timezone offset(초) 반환.

    DJI 파일명에는 로컬 촬영 시각이, ffprobe ``creation_time`` 태그에는 UTC가
    저장된다. 두 값의 차이를 15분 단위로 반올림해 timezone offset을 구한다.

    Returns:
        UTC+9(KST)이면 32400, 감지 실패 시 None
    """
    match = _DJI_FILENAME_TS_PATTERN.match(video_path.name)
    if not match:
        return None
    try:
        local_dt = datetime.strptime(match.group(1), "%Y%m%d%H%M%S")
    except ValueError:
        return None

    utc_dt = get_video_creation_time(video_path)
    if utc_dt is None:
        return None

    diff_seconds = (local_dt - utc_dt).total_seconds()
    # 15분(900초) 단위로 반올림해 clock drift 노이즈 제거
    return round(diff_seconds / 900) * 900


def get_audio_bext_start_utc(
    audio_path: Path,
    local_tz_offset_seconds: int,
    *,
    ffprobe_path: str = "ffprobe",
) -> datetime | None:
    """WAV BEXT time_reference + date 태그로 녹음 시작 시각(UTC naive datetime)을 반환.

    TASCAM 등 필드 레코더의 BWF BEXT 청크에서 ``time_reference`` (자정부터 샘플 수)와
    ``date`` 태그(YYYY-MM-DD)를 읽어 UTC datetime으로 변환한다.

    Args:
        audio_path: WAV 파일 경로
        local_tz_offset_seconds: 레코더 로컬 timezone offset(초). 예: KST(UTC+9) = 32400
        ffprobe_path: 사용할 ffprobe 실행 파일 경로.

    Returns:
        녹음 시작 UTC naive datetime, 실패 시 None
    """
    try:
        probe_data = _run_ffprobe(audio_path, ffprobe_path=ffprobe_path)
    except RuntimeError:
        return None

    tags = probe_data.get("format", {}).get("tags", {})
    date_str = tags.get("date")
    if isinstance(date_str, str):
        date_str = date_str.strip()
    time_ref_str = tags.get("time_reference")

    if not date_str or time_ref_str is None:
        return None

    sample_rate: float | None = None
    for stream in probe_data.get("streams", []):
        if stream.get("codec_type") == "audio":
            sr_str = stream.get("sample_rate")
            if sr_str is not None:
                with contextlib.suppress(ValueError):
                    sample_rate = float(sr_str)
            break

    if sample_rate is None or not math.isfinite(sample_rate) or sample_rate <= 0:
        return None

    try:
        time_reference = float(time_ref_str)
        if not math.isfinite(time_reference) or time_reference < 0:
            return None
        seconds_from_midnight = time_reference / sample_rate
        if not 0.0 <= seconds_from_midnight < 86400.0:
            return None
        wav_local_midnight = datetime.strptime(date_str, "%Y-%m-%d")
        wav_local_dt = wav_local_midnight + timedelta(seconds=seconds_from_midnight)
        return wav_local_dt - timedelta(seconds=local_tz_offset_seconds)
    except ValueError, OverflowError, OSError:
        return None


def _parse_frame_rate(frame_rate_str: str) -> float:
    """FFmpeg ``r_frame_rate`` 분수 문자열을 float FPS로 변환한다.

    ``"30000/1001"`` → ``29.97``, ``"60/1"`` → ``60.0`` 등
    분수 형식을 :class:`fractions.Fraction` 으로 파싱한다.

    Args:
        frame_rate_str: 분수 또는 정수 형식 프레임 레이트 문자열.

    Returns:
        초당 프레임 수. 파싱 실패 시 ``0.0``.
    """
    try:
        fraction = Fraction(frame_rate_str)
        return float(fraction)
    except ValueError, ZeroDivisionError:
        return 0.0
