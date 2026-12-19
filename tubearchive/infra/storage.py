"""원격 입력의 속도 측정에 사용할 마운트 지점 조회."""

import logging
import os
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
