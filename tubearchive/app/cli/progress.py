"""CLI와 TUI의 단계와 디스크 사용량 표시."""

from __future__ import annotations

import shutil

from tubearchive.app.cli.context import Stage, StageEvent, StageStatus
from tubearchive.app.cli.pipeline.io_utils import TEMP_ROOT
from tubearchive.shared.progress import format_size

STAGE_LABELS: dict[Stage, str] = {
    "scan": "스캔",
    "transcode": "변환",
    "merge": "병합",
    "upload": "업로드",
}
_STATUS_LABELS: dict[StageStatus, str] = {
    "running": "진행 중",
    "done": "완료",
    "failed": "실패",
    "cancelled": "취소",
    "skipped": "생략",
}


def stage_status(event: StageEvent) -> str:
    if event.status == "running" and event.percent is not None:
        # 단일 요청은 파일을 다 읽은 뒤에도 서버 응답을 기다려야 한다.
        return "확인 중" if event.percent >= 100 else f"{event.percent}%"
    return _STATUS_LABELS[event.status]


def disk_usage_text() -> str:
    """임시 파일이 저장되는 볼륨 전체의 사용량을 표시한다."""
    try:
        usage = shutil.disk_usage(TEMP_ROOT.parent)
    except OSError:
        return "임시 디스크 조회 불가"
    return f"임시 디스크 사용 {format_size(usage.used)} / {format_size(usage.total)}"
