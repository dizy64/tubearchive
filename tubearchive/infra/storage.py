"""입력 마운트 조회와 출력 파일 권한 처리."""

import logging
import os
import stat
import subprocess
import sys
from pathlib import Path

logger = logging.getLogger(__name__)


def network_mounts() -> list[Path]:
    """macOS가 /Volumes 밖에 연결한 공유도 찾는다. 중첩된 경우 안쪽을 우선한다."""
    if sys.platform != "darwin":
        return []

    try:
        result = subprocess.run(
            ["/sbin/mount", "-t", "nfs,smbfs"], capture_output=True, check=True, timeout=3
        )
    except (OSError, subprocess.SubprocessError) as exc:
        logger.warning("네트워크 마운트 조회 실패, 기본 경로만 확인합니다: %s", exc)
        return []

    mounts = []
    for line in os.fsdecode(result.stdout).splitlines():
        # 공유 주소와 마운트 옵션에는 사용자 정보가 포함될 수 있어 경로만 사용한다.
        _, _, target = line.partition(" on /")
        path, _, options = target.rpartition(" (")
        if path and options.startswith(("nfs,", "smbfs,", "nfs)", "smbfs)")):
            mounts.append(Path("/" + path))
    return sorted(mounts, key=lambda p: len(p.parts), reverse=True)


def restrict_replacement_mode(previous: os.stat_result, candidate: Path) -> None:
    """교체 전 파일보다 새 파일의 POSIX 접근 권한을 넓히지 않는다."""
    current = candidate.stat(follow_symlinks=False)
    if not stat.S_ISREG(current.st_mode) or current.st_nlink != 1:
        raise ValueError("교체할 임시 결과는 링크가 없는 일반 파일이어야 합니다.")
    if previous.st_uid != current.st_uid:
        raise PermissionError("소유자가 다른 출력은 교체할 수 없습니다.")
    mode = previous.st_mode & current.st_mode & 0o777
    if previous.st_gid != current.st_gid:
        # 그룹이 바뀌면 이전 그룹과 그 밖의 사용자 양쪽에 허용된 권한만 남긴다.
        shared = (mode >> 3) & mode & 0o007
        mode = (mode & 0o700) | (shared << 3) | shared
    if mode != current.st_mode & 0o7777:
        candidate.chmod(mode, follow_symlinks=False)
