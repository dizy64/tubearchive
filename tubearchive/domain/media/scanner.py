"""영상 파일 스캐너.

지정된 파일·디렉토리 목록에서 영상 파일을 재귀 탐색하고,
각 파일의 메타데이터(크기, 생성 시간)를 수집하여
:class:`~tubearchive.domain.models.video.VideoFile` 리스트로 반환한다.

지원 확장자:
    ``VIDEO_EXTENSIONS`` 에 정의된 컨테이너
    (``.mp4``, ``.mov``, ``.mkv``, ``.avi`` 등)

생성 시간 감지:
    macOS는 ``st_birthtime``, 그 외 환경은 ``st_ctime`` 사용
"""

import logging
import os
import stat
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Final

from tubearchive.domain.media.fingerprint import Fingerprint, frame_hash
from tubearchive.domain.models.video import VideoFile
from tubearchive.infra.storage import network_mounts
from tubearchive.shared.validators import VIDEO_EXTENSIONS

logger = logging.getLogger(__name__)

SPLIT_PARTS_MARKER: Final = ".tubearchive-parts"
# 볼륨 관리 폴더와 공유 휴지통은 읽기 권한이 없거나 삭제된 영상을 포함할 수 있다.
_SYSTEM_DIRECTORIES: Final = frozenset(
    {".Spotlight-V100", ".Trashes", ".fseventsd", ".DocumentRevisions-V100", "#recycle"}
)
REMOTE_MOUNT_PREFIXES: Final[tuple[Path, ...]] = (Path("/Volumes"), Path("/mnt"))
NETWORK_SPEED_WARNING_THRESHOLD_MBPS: Final[float] = 30.0
SPEED_CHECK_SAMPLE_BYTES: Final[int] = 8 * 1024 * 1024
SPEED_CHECK_CHUNK_BYTES: Final[int] = 1024 * 1024


def _get_remote_source_root(path: Path) -> Path | None:
    """스캔에서 확정한 절대 경로에서 원격/외장 볼륨을 찾는다."""
    for prefix in REMOTE_MOUNT_PREFIXES:
        if path.is_relative_to(prefix):
            parts = path.relative_to(prefix).parts
            return prefix / parts[0] if parts else prefix
    return None


def _measure_source_read_speed(path: Path) -> float | None:
    """선택한 영상에서 최대 8 MiB를 읽어 초당 바이트 수를 구한다."""
    start = time.perf_counter()
    read_total = 0
    with path.open("rb") as fh:
        while read_total < SPEED_CHECK_SAMPLE_BYTES:
            chunk = fh.read(min(SPEED_CHECK_CHUNK_BYTES, SPEED_CHECK_SAMPLE_BYTES - read_total))
            if not chunk:
                break
            read_total += len(chunk)

    elapsed = time.perf_counter() - start
    return read_total / elapsed if read_total and elapsed > 0 else None


def check_source_speeds(videos: list[VideoFile]) -> None:
    """필터·정렬 후 남은 영상 중 볼륨별 가장 큰 파일로 한 번만 측정한다."""
    samples: dict[Path, VideoFile] = {}
    mounts = network_mounts() if videos else []
    for video in videos:
        root = next((m for m in mounts if video.path.is_relative_to(m)), None)
        root = root or _get_remote_source_root(video.path)
        if root is None:
            continue
        if root not in samples or video.size_bytes > samples[root].size_bytes:
            samples[root] = video

    for root, sample in samples.items():
        logger.info("원격/외장 스토리지 감지: %s", root)
        try:
            speed = _measure_source_read_speed(sample.path)
        except OSError as exc:
            logger.warning("원격/외장 스토리지 접근 확인 실패: %s (속도 검사 생략)", exc)
            continue
        if speed is None:
            logger.warning("속도 측정에 실패했습니다: %s", sample.path)
            continue
        speed_mib = speed / (1024 * 1024)
        if speed_mib < NETWORK_SPEED_WARNING_THRESHOLD_MBPS:
            logger.warning(
                "원격/외장 경로 읽기 속도: %.1f MiB/s (권장 임계값 %.1f MiB/s). "
                "로컬 복사 후 처리하는 것을 권장합니다.",
                speed_mib,
                NETWORK_SPEED_WARNING_THRESHOLD_MBPS,
            )


def scan_videos(targets: list[Path]) -> list[VideoFile]:
    """
    영상 파일 스캔.

    Args:
        targets: 스캔할 대상 (빈 리스트, 파일들, 디렉토리)

    Returns:
        생성 시간 순으로 정렬된 VideoFile 리스트

    Raises:
        OSError: 파일 또는 하위 디렉토리 탐색 실패
    """
    # Case 1: 빈 리스트 → 현재 디렉토리
    if not targets:
        targets = [Path.cwd()]

    # 모든 영상 파일 수집
    video_paths: set[Path] = set()
    for target in targets:
        mode = target.stat().st_mode
        if stat.S_ISREG(mode) and _is_video_file(target):
            video_paths.add(target.resolve(strict=True))
        elif stat.S_ISDIR(mode):
            for video_path in _scan_directory(target):
                video_paths.add(video_path.resolve(strict=True))

    # VideoFile 객체 생성
    videos = [_create_video_file(path) for path in video_paths]

    # 생성 시간이 같은 복사본도 조회와 실행에서 같은 파일을 먼저 선택한다.
    videos.sort(key=lambda v: (v.creation_time, v.path))

    return videos


def scan_fingerprint(path: Path) -> Fingerprint:
    """명시적인 중복 스캔에서만 영상 프레임과 오디오 스트림을 읽는다."""
    from tubearchive.infra.ffmpeg.sampling import sample_video

    duration_ms, frames, streams = sample_video(path)
    hashes, colors = zip(*(frame_hash(frame) for frame in frames), strict=True)
    return Fingerprint(duration_ms, hashes, b"".join(colors), streams)


def _is_video_file(path: Path) -> bool:
    """영상 파일 여부 확인."""
    return path.suffix.lower() in VIDEO_EXTENSIONS


def _scan_directory(directory: Path) -> list[Path]:
    """탐색 오류를 누락된 클립으로 오인하지 않도록 입출력 오류를 호출자에 전달한다."""
    video_files: list[Path] = []
    pending = [directory]
    while pending:
        root = pending.pop()
        with os.scandir(root) as entries:
            items = list(entries)
        # 자동 생성된 분할 폴더도 직접 지정하면 입력으로 사용할 수 있다.
        if root != directory and any(
            e.name == SPLIT_PARTS_MARKER and stat.S_ISREG(e.stat(follow_symlinks=False).st_mode)
            for e in items
        ):
            continue
        for entry in items:
            if entry.name in _SYSTEM_DIRECTORIES:
                continue
            path = Path(entry.path)
            if entry.is_dir(follow_symlinks=False):
                pending.append(path)
            elif _is_video_file(path):
                # 링크를 먼저 해석하면 선택 폴더 밖의 원본이 다른 이름으로 필터를 통과한다.
                mode = entry.stat(follow_symlinks=False).st_mode
                if stat.S_ISLNK(mode):
                    logger.warning("심볼릭 링크를 건너뜁니다. 필요하면 직접 지정하세요: %s", path)
                elif stat.S_ISREG(mode):
                    video_files.append(path)
    return video_files


def _create_video_file(path: Path) -> VideoFile:
    """VideoFile 객체 생성."""
    stat = path.stat()

    # 파일 생성 시간 추출
    creation_time = _get_creation_time(path)

    return VideoFile(
        path=path,
        creation_time=creation_time,
        size_bytes=stat.st_size,
    )


def _get_creation_time(path: Path) -> datetime:
    """
    파일 생성 시간 추출.

    macOS: st_birthtime 사용
    기타: st_ctime 폴백 (생성 시간이 아닌 메타데이터 변경 시간일 수 있음)
    """
    stat = path.stat()

    if sys.platform == "darwin":
        # macOS: st_birthtime (mypy recognizes sys.platform checks)
        timestamp = stat.st_birthtime
    else:
        # Linux/Windows: st_ctime 폴백 (메타데이터 변경 시간)
        timestamp = stat.st_ctime

    return datetime.fromtimestamp(timestamp)
