"""
알림 시스템 E2E 테스트.

실제 ffmpeg 파이프라인을 실행하면서 알림이 올바른 시점에 발송되는지 검증한다.
Provider의 실제 외부 호출은 mock으로 대체하고, 이벤트 dispatch 흐름을 확인한다.

실행:
    uv run pytest tests/e2e/test_notification.py -v
"""

import shutil
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from tubearchive.app.cli.context import PipelineContext
from tubearchive.app.cli.main import ValidatedArgs, run_pipeline
from tubearchive.config import (
    DiscordConfig,
    MacOSNotifyConfig,
    NotificationConfig,
    SlackConfig,
    TelegramConfig,
)
from tubearchive.infra.notification.events import EventType
from tubearchive.infra.notification.notifier import Notifier

from .conftest import create_test_video

# ffmpeg 없으면 전체 모듈 스킵
pytestmark = [
    pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg not installed"),
    pytest.mark.e2e_shard3,
]


def _make_notifier_config(*, macos_enabled: bool = True) -> NotificationConfig:
    """테스트용 NotificationConfig 생성."""
    return NotificationConfig(
        enabled=True,
        on_transcode_complete=True,
        on_merge_complete=True,
        on_upload_complete=True,
        on_error=True,
        macos=MacOSNotifyConfig(enabled=macos_enabled),
        telegram=TelegramConfig(),
        discord=DiscordConfig(),
        slack=SlackConfig(),
    )


class TestNotificationDuringPipeline:
    """파이프라인 실행 중 알림 dispatch E2E 테스트."""

    def test_two_videos_merge_sends_events(
        self,
        e2e_video_dir: Path,
        e2e_output_dir: Path,
        e2e_db: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """영상 수와 무관하게 변환·병합 완료를 한 번씩 알리고 병합 알림에 출력 경로를 담는다."""
        monkeypatch.setenv("TUBEARCHIVE_DB_PATH", str(e2e_db))

        create_test_video(e2e_video_dir / "clip_001.mov", duration=1.0)
        create_test_video(e2e_video_dir / "clip_002.mov", duration=1.0)
        output_file = e2e_output_dir / "merged.mp4"

        config = _make_notifier_config()
        notifier = Notifier(config)

        mock_send = MagicMock(return_value=True)
        for provider in notifier._providers:
            provider.send = mock_send  # type: ignore[assignment]

        args = ValidatedArgs(
            targets=[e2e_video_dir],
            output=output_file,
            output_dir=None,
            no_resume=False,
            keep_temp=False,
            dry_run=False,
        )

        run_pipeline(args, context=PipelineContext(notifier=notifier))

        events = {call.args[0].event_type: call.args[0] for call in mock_send.call_args_list}
        assert mock_send.call_count == 2
        assert set(events) == {EventType.TRANSCODE_COMPLETE, EventType.MERGE_COMPLETE}
        assert "merged.mp4" in events[EventType.MERGE_COMPLETE].message
