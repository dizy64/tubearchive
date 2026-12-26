"""여러 클립의 정보를 동시에 읽을 때의 순서·오류·중단 테스트."""

from __future__ import annotations

import json
import logging
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
from datetime import datetime
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from tubearchive.app.cli.pipeline import TranscodeOptions, _can_skip_transcoding
from tubearchive.domain.media import detector
from tubearchive.domain.media.ordering import SortKey, sort_videos
from tubearchive.domain.models.video import VideoFile, VideoMetadata

# 클립 파일에 적힌 ffprobe 출력을 그대로 보여 준다. 이름으로 손상과 멈춤을 흉내 낸다.
_FAKE_FFPROBE = """#!/bin/sh
for path; do :; done
case "$path" in
  *hang*) echo $$ > "$path.pid"; exec sleep 30 ;;
  *broken*)
    # 다른 클립의 조회가 시작될 때까지 잠시 기다린 뒤 실패한다.
    i=0; while [ $i -lt 50 ] && ! ls "$(dirname "$path")"/*.pid >/dev/null 2>&1; do
      sleep 0.02; i=$((i + 1))
    done
    exit 1 ;;
esac
cat "$path"
"""


_METADATA = VideoMetadata(
    width=3840,
    height=2160,
    duration_seconds=2.0,
    fps=30000 / 1001,
    codec="hevc",
    pixel_format="yuv420p10le",
    is_portrait=False,
    is_vfr=False,
    device_model=None,
    color_space=None,
    color_transfer=None,
    color_primaries=None,
    color_range="tv",
    has_audio=False,
)


def _probe_json(**video: object) -> str:
    stream: dict[str, object] = {
        "codec_type": "video",
        "codec_name": "hevc",
        "width": 3840,
        "height": 2160,
        "pix_fmt": "yuv420p10le",
        "r_frame_rate": "30000/1001",
        "avg_frame_rate": "30000/1001",
        "duration": "2.002",
        "color_range": "tv",
    }
    return json.dumps({"streams": [stream | video], "format": {"tags": {}}})


def _clips(folder: Path, *names: str, content: str | None = None) -> list[VideoFile]:
    clips = []
    for name in names:
        path = folder / name
        path.write_text(_probe_json() if content is None else content)
        clips.append(VideoFile(path, datetime(2026, 1, 1, 12), path.stat().st_size))
    return clips


def _judge(clips: list[VideoFile]) -> tuple[bool, str, dict[Path, VideoMetadata]]:
    return _can_skip_transcoding(clips, TranscodeOptions(), MagicMock(), None, None)


@pytest.fixture
def fake_tools(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """PATH 앞에 둔 가짜 ffprobe·exiftool 폴더를 반환한다."""
    tools = tmp_path / "bin"
    tools.mkdir()
    for name, script in {
        "ffprobe": _FAKE_FFPROBE,
        "exiftool": '#!/bin/sh\necho \'[{"Make": "Canon", "Model": "R5"}]\'\n',
    }.items():
        (tools / name).write_text(script)
        (tools / name).chmod(0o755)
    monkeypatch.setenv("PATH", f"{tools}{os.pathsep}{os.environ['PATH']}")
    return tools


def _is_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def _assert_stopped(folder: Path) -> None:
    """멈춘 척한 ffprobe가 한 개도 남지 않았는지 확인한다."""
    pids = [int(pid) for file in folder.glob("*.pid") if (pid := file.read_text().strip())]
    # 종료된 프로세스도 운영체제가 정리하기 전에는 살아 있는 것처럼 보인다.
    deadline = time.monotonic() + 5
    while (left := [pid for pid in pids if _is_alive(pid)]) and time.monotonic() < deadline:
        time.sleep(0.02)
    assert left == []


class TestCopyJudgement:
    """복사 병합 판정이 클립 정보를 읽는 방식."""

    def test_reads_clips_at_the_same_time(self, tmp_path: Path) -> None:
        both_started = threading.Barrier(2, timeout=5)

        def probe(_path: Path) -> VideoMetadata:
            both_started.wait()
            return _METADATA

        with patch("tubearchive.app.cli.pipeline.transcode.detect_metadata", side_effect=probe):
            can_skip, reason, cache = _judge(_clips(tmp_path, "a.mp4", "b.mp4"))

        assert can_skip, reason
        assert len(cache) == 2

    def test_limits_simultaneous_reads(self, tmp_path: Path) -> None:
        lock = threading.Lock()
        running = 0
        most = 0

        def probe(_path: Path) -> VideoMetadata:
            nonlocal running, most
            with lock:
                running += 1
                most = max(most, running)
            time.sleep(0.01)
            with lock:
                running -= 1
            return _METADATA

        with patch("tubearchive.app.cli.pipeline.transcode.detect_metadata", side_effect=probe):
            _judge(_clips(tmp_path, *(f"{i:02d}.mp4" for i in range(40))))

        assert most <= 8

    def test_keeps_input_order(self, tmp_path: Path, fake_tools: Path) -> None:
        """먼저 넣은 클립이 늦게 끝나도 순서와 클립별 정보가 바뀌지 않는다."""
        clips = [
            _clips(tmp_path, f"{9 - i}.mp4", content=_probe_json(duration=str(i + 1)))[0]
            for i in range(10)
        ]
        real = detector.detect_metadata

        def probe(path: Path) -> VideoMetadata:
            time.sleep(0.05 if path == clips[0].path else 0)
            return real(path)

        with patch("tubearchive.app.cli.pipeline.transcode.detect_metadata", side_effect=probe):
            can_skip, reason, cache = _judge(clips)

        assert can_skip, reason
        assert list(cache) == [clip.path for clip in clips]
        assert [m.duration_seconds for m in cache.values()] == [float(i + 1) for i in range(10)]
        assert {m.device_model for m in cache.values()} == {"Canon R5"}

    def test_reports_first_failure_in_input_order(self, tmp_path: Path) -> None:
        """뒤쪽 클립이 먼저 실패해도 차례로 읽을 때와 같은 오류를 알린다."""

        def probe(path: Path) -> VideoMetadata:
            if path.name == "a.mp4":
                return _METADATA
            if path.name == "b.mp4":
                time.sleep(0.05)
            raise RuntimeError(f"cannot read {path.name}")

        with patch("tubearchive.app.cli.pipeline.transcode.detect_metadata", side_effect=probe):
            result = _judge(_clips(tmp_path, "a.mp4", "b.mp4", "c.mp4", "d.mp4"))

        assert result == (False, "metadata probe failed: cannot read b.mp4", {})

    @pytest.mark.parametrize("position", [0, 1, 11])
    def test_damaged_clip_keeps_reason(
        self, tmp_path: Path, fake_tools: Path, position: int
    ) -> None:
        names = [f"{i:02d}.mp4" for i in range(12)]
        names[position] = "broken.mp4"
        assert _judge(_clips(tmp_path, *names)) == (
            False,
            "metadata probe failed: ffprobe failed: broken.mp4",
            {},
        )

    def test_failure_does_not_wait_for_stuck_clip(self, tmp_path: Path, fake_tools: Path) -> None:
        """앞의 클립이 실패하면 멈춘 다른 조회를 기다리지 않고 종료한다."""
        started = time.monotonic()
        result = _judge(_clips(tmp_path, "broken.mp4", "hang1.mp4", "hang2.mp4"))

        assert result == (False, "metadata probe failed: ffprobe failed: broken.mp4", {})
        assert time.monotonic() - started < 15
        _assert_stopped(tmp_path)

    def test_interrupt_stops_running_probes(self, tmp_path: Path, fake_tools: Path) -> None:
        """이 프로그램만 중단 신호를 받아도 멈춘 조회를 남기거나 기다리지 않는다."""
        _clips(tmp_path, *(f"hang{i}.mp4" for i in range(12)))
        script = (
            "import signal, sys\n"
            # 셸의 백그라운드 작업에서 실행하면 SIGINT를 무시하는 설정을 물려받는다.
            "signal.signal(signal.SIGINT, signal.default_int_handler)\n"
            "from datetime import datetime\n"
            "from pathlib import Path\n"
            "from tubearchive.app.cli.pipeline import TranscodeOptions, _can_skip_transcoding\n"
            "from tubearchive.domain.models.video import VideoFile\n"
            "clips = [VideoFile(p, datetime(2026, 1, 1), 1)"
            " for p in sorted(Path(sys.argv[1]).glob('*.mp4'))]\n"
            "try:\n"
            "    _can_skip_transcoding(clips, TranscodeOptions(), None, None, None)\n"
            "except KeyboardInterrupt:\n"
            "    sys.exit(130)\n"
        )
        process = subprocess.Popen([sys.executable, "-c", script, str(tmp_path)])
        try:
            deadline = time.monotonic() + 15
            while not list(tmp_path.glob("*.pid")) and time.monotonic() < deadline:
                time.sleep(0.02)
            process.send_signal(signal.SIGINT)
            assert process.wait(timeout=10) == 130
        finally:
            process.kill()
            process.wait()
        _assert_stopped(tmp_path)


class TestExiftool:
    """태그에 기기 이름이 없는 클립의 exiftool 조회."""

    def test_missing_tool_warns_once(
        self,
        tmp_path: Path,
        fake_tools: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        (fake_tools / "exiftool").unlink()
        # /usr/bin에 exiftool이 설치된 환경에서도 찾지 못하도록 가짜 ffprobe가 쓰는 cat만 남긴다.
        cat = shutil.which("cat")
        assert cat is not None
        (fake_tools / "cat").symlink_to(cat)
        monkeypatch.setenv("PATH", str(fake_tools))
        monkeypatch.setattr(detector, "_exiftool_missing_warned", False)

        class SlowHandler(logging.Handler):
            """경고를 쓰는 동안 다른 스레드가 같은 검사를 지나게 한다."""

            def emit(self, record: logging.LogRecord) -> None:
                time.sleep(0.05)

        slow = SlowHandler()
        detector.logger.addHandler(slow)
        try:
            can_skip, reason, cache = _judge(_clips(tmp_path, *(f"{i}.mp4" for i in range(8))))
        finally:
            detector.logger.removeHandler(slow)

        assert can_skip, reason
        assert {m.device_model for m in cache.values()} == {None}
        assert sum("exiftool" in r.getMessage() for r in caplog.records) == 1

    def test_failure_leaves_device_unknown(self, tmp_path: Path, fake_tools: Path) -> None:
        (fake_tools / "exiftool").write_text("#!/bin/sh\nexit 1\n")
        can_skip, reason, cache = _judge(_clips(tmp_path, "a.mp4", "b.mp4"))
        assert can_skip, reason
        assert {m.device_model for m in cache.values()} == {None}


class TestDeviceSort:
    """기기 이름으로 정렬할 때의 조회."""

    def test_reads_devices_at_the_same_time(self, tmp_path: Path) -> None:
        both_started = threading.Barrier(2, timeout=5)

        def device(path: Path) -> str:
            both_started.wait()
            return {"a.mp4": "Sony", "b.mp4": "Canon"}[path.name]

        clips = _clips(tmp_path, "a.mp4", "b.mp4")
        result = sort_videos(clips, SortKey.DEVICE, device_detector=device)
        assert [clip.path.name for clip in result] == ["b.mp4", "a.mp4"]

    def test_unreadable_clip_sorts_as_unknown(self, tmp_path: Path, fake_tools: Path) -> None:
        clips = _clips(tmp_path, "a.mp4", "broken.mp4", "c.mp4")
        result = sort_videos(clips, SortKey.DEVICE)
        assert [clip.path.name for clip in result] == ["broken.mp4", "a.mp4", "c.mp4"]
