"""중단된 업로드를 다음 실행에서 이어 보내기. 실제 Google 클라이언트를 가짜 YouTube에 연결한다."""

import json
import logging
import os
import re
import signal
import stat
import subprocess
import sys
import textwrap
import threading
import time
from collections.abc import Callable, Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from googleapiclient.discovery import build
from httplib2 import Response, ServerNotFoundError
from textual.app import App, ComposeResult

from tubearchive.app.cli import upload as cli_upload
from tubearchive.app.cli.context import PipelineCancelledError, PipelineContext
from tubearchive.app.cli.parser import create_parser
from tubearchive.app.cli.status import cmd_reset_upload
from tubearchive.app.tui.screens.youtube import YouTubePane
from tubearchive.infra.db import database_session
from tubearchive.infra.db.repository import MergeJobRepository
from tubearchive.infra.youtube.uploader import UploadValidation, YouTubeUploadError

SECRET = "SECRET-UPLOAD-ID"
SIZE = 4 * 1024**2 + 123


class Killed(BaseException):
    """그 순간 프로그램이 끝난 상황. 제품 코드가 잡지 못해야 하므로 Exception이 아니다."""


class FakeYouTube:
    """세션마다 받은 바이트와 게시된 영상을 기억하는 재개 업로드 서버."""

    def __init__(self) -> None:
        self.credentials = SimpleNamespace(refresh_token="account-a")
        self.sessions: dict[str, bytearray] = {}
        self.sizes: dict[str, int] = {}
        self.bodies: list[dict[str, Any]] = []
        self.videos: dict[str, bytes] = {}
        self.sent = 0
        self.playlist: list[str] = []
        self.gone: int | None = None
        self.stop_at: int | None = None
        self.stop: BaseException = Killed()
        self.before_response: Callable[[], None] | None = None

    def request(
        self, uri: str, method: str, body: Any = None, headers: Any = None, **_: Any
    ) -> tuple[Response, bytes]:
        if "/playlistItems" in uri:
            self.playlist.append(json.loads(body)["snippet"]["resourceId"]["videoId"])
            return Response({"status": 200}), b'{"id": "item"}'
        if "/thumbnails/set" in uri:
            return Response({"status": 200}), b"{}"
        if method == "POST":
            session = f"https://upload.example.invalid/videos?upload_id={SECRET}-{len(self.bodies)}"
            self.bodies.append(json.loads(body))
            self.sessions[session] = bytearray()
            self.sizes[session] = int(headers["X-Upload-Content-Length"])
            return Response({"status": 200, "location": session}), b""
        return self._put(uri, body, headers)

    def _put(self, session: str, body: Any, headers: Any) -> tuple[Response, bytes]:
        if self.gone is not None and session == next(iter(self.sessions)):
            return Response({"status": self.gone}), b"{}"
        received, size = self.sessions[session], self.sizes[session]
        if body is not None:
            start = int(re.match(r"bytes (\d+)-", headers["Content-Range"])[1])  # type: ignore[index]
            assert start == len(received), "서버가 받은 위치와 다른 곳부터 전송함"
            left = int(headers["Content-Length"])
            while left and (block := body.read(min(8192, left))):
                left -= len(block)
                received += block
                self.sent += len(block)
                if self.stop_at is not None and len(received) >= self.stop_at:
                    self.stop_at = None
                    if len(received) == size:
                        self._publish(session)
                    raise self.stop
        if len(received) < size:
            reply = {"range": f"bytes=0-{len(received) - 1}"} if received else {}
            return Response({"status": 308, **reply}), b""
        return Response({"status": 200}), json.dumps({"id": self._publish(session)}).encode()

    def _publish(self, session: str) -> str:
        video_id = f"video-{session.rsplit('-', 1)[1]}"
        self.videos[video_id] = bytes(self.sessions[session])
        return video_id


@pytest.fixture
def youtube(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeYouTube]:
    """토큰과 DB 경로를 임시 폴더로 바꾸고 CLI 업로드를 가짜 서버에 연결한다."""
    monkeypatch.setenv("TUBEARCHIVE_YOUTUBE_TOKEN", str(tmp_path / "config" / "token.json"))
    monkeypatch.setenv("TUBEARCHIVE_DB_PATH", str(tmp_path / "test.db"))
    monkeypatch.delenv("TUBEARCHIVE_UPLOAD_CHUNK_MB", raising=False)
    fake = FakeYouTube()
    with (
        patch("tubearchive.infra.youtube.auth.check_auth_status"),
        patch(
            "tubearchive.infra.youtube.auth.get_authenticated_service",
            side_effect=lambda: build("youtube", "v3", http=fake, static_discovery=True),
        ),
        patch(
            "tubearchive.infra.youtube.uploader.validate_upload",
            side_effect=lambda path: UploadValidation(True, path.stat().st_size, 30, [], []),
        ),
        patch("tubearchive.infra.youtube.uploader.sleep"),
    ):
        yield fake


@pytest.fixture
def video(tmp_path: Path) -> Path:
    path = tmp_path / "video.mp4"
    path.write_bytes(os.urandom(SIZE))
    return path


def _records(tmp_path: Path) -> list[Path]:
    return sorted((tmp_path / "config").rglob("*.json"))


def _stop(youtube: FakeYouTube, video: Path, at: int = SIZE // 2, **options: Any) -> None:
    """업로드하다가 서버가 at 바이트를 받은 순간 프로그램이 끝난다."""
    youtube.stop_at = at
    with pytest.raises(Killed):
        cli_upload.upload_to_youtube(video, **options)


# --- 이어 보내기 ---------------------------------------------------------------


@pytest.mark.parametrize("ratio", [0.1, 0.5, 0.9])
@pytest.mark.parametrize("chunk", ["single", 1])
def test_next_run_sends_only_the_rest(
    tmp_path: Path, youtube: FakeYouTube, video: Path, ratio: float, chunk: Any
) -> None:
    _stop(youtube, video, int(SIZE * ratio), chunk_mb=chunk)
    assert cli_upload.upload_to_youtube(video, chunk_mb=chunk) == "video-0"
    assert youtube.sent == SIZE
    assert youtube.videos == {"video-0": video.read_bytes()}
    assert _records(tmp_path) == []


def test_resume_survives_repeated_stops_and_disconnects(
    tmp_path: Path, youtube: FakeYouTube, video: Path
) -> None:
    _stop(youtube, video, SIZE // 4)
    _stop(youtube, video, SIZE // 2)
    youtube.stop_at, youtube.stop = SIZE * 3 // 4, ServerNotFoundError("이름 찾기 실패")
    assert cli_upload.upload_to_youtube(video) == "video-0"
    assert youtube.sent == SIZE
    assert youtube.videos == {"video-0": video.read_bytes()}


def test_resumed_speed_counts_only_what_was_sent(
    youtube: FakeYouTube, video: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    video.write_bytes(os.urandom(2_000_000))
    _stop(youtube, video, 1_000_000)
    with patch("tubearchive.infra.youtube.uploader.monotonic", side_effect=[10.0, 11.0]):
        cli_upload.upload_to_youtube(video)
    # 서버는 8 KiB 단위로 읽으므로 앞선 실행이 1,007,616바이트를 보냈다.
    assert "1.0초 · 평균 7.9 Mbps" in capsys.readouterr().out


def test_each_file_keeps_its_own_session(tmp_path: Path, youtube: FakeYouTube, video: Path) -> None:
    """분할 업로드에서 한 파트만 끊기면 나머지는 끝내고, 그 파트만 이어 보낸다."""
    parts = [tmp_path / f"part_{n}.mp4" for n in range(3)]
    for part in parts:
        part.write_bytes(os.urandom(SIZE))
    original = FakeYouTube._put

    def fail_second(self: FakeYouTube, session: str, body: Any, headers: Any) -> Any:
        self.stop_at = SIZE // 2 if session.endswith("-1") and not self.sessions[session] else None
        self.stop = PermissionError("파트 하나만 실패")
        return original(self, session, body, headers)

    with (
        patch.object(cli_upload, "probe_duration", return_value=1.0),
        patch.object(FakeYouTube, "_put", fail_second),
    ):
        ids = cli_upload._upload_split_files(parts, "공연", None, "unlisted", None, None, None)
    assert ids == ["video-0", "video-2"]
    assert len(_records(tmp_path)) == 1
    assert cli_upload.upload_to_youtube(parts[1], title="공연 (Part 2/3)") == "video-1"
    assert youtube.sent == SIZE * 3
    assert list(youtube.videos.values()) == [parts[n].read_bytes() for n in (0, 2, 1)]


# --- 끝난 업로드를 다시 게시하지 않기 ------------------------------------------


def test_lost_final_response_is_not_uploaded_again(
    tmp_path: Path, youtube: FakeYouTube, video: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _stop(youtube, video, SIZE)
    assert cli_upload.upload_to_youtube(video) == "video-0"
    assert youtube.sent == SIZE
    assert list(youtube.videos) == ["video-0"]
    assert "이전 실행에서 전송을 마친 영상" in capsys.readouterr().out
    assert _records(tmp_path) == []


@pytest.mark.parametrize("moment", ["playlist", "saved"])
def test_stop_after_upload_finishes_the_remaining_steps(
    tmp_path: Path, youtube: FakeYouTube, video: Path, moment: str
) -> None:
    """영상 ID를 받은 뒤 끝났다면 다시 전송하지 않고 재생목록과 이력만 마무리한다."""
    with database_session() as conn:
        job_id = MergeJobRepository(conn).create(video, [], title="공연")
    save = MergeJobRepository.update_youtube_id

    def save_then_stop(self: MergeJobRepository, *args: Any) -> None:
        save(self, *args)
        raise Killed

    target = (
        patch("tubearchive.infra.youtube.playlist.add_to_playlist", side_effect=Killed)
        if moment == "playlist"
        else patch.object(MergeJobRepository, "update_youtube_id", save_then_stop)
    )
    with target, pytest.raises(Killed):
        cli_upload.upload_to_youtube(video, merge_job_id=job_id, playlist_ids=["PL"])
    records = _records(tmp_path)
    assert len(records) == 1
    assert SECRET not in records[0].read_text()

    result = cli_upload.upload_to_youtube(video, merge_job_id=job_id, playlist_ids=["PL"])
    assert result == "video-0"
    assert youtube.sent == SIZE
    assert list(youtube.videos) == ["video-0"]
    assert youtube.playlist[-1] == "video-0"
    with database_session() as conn:
        job = MergeJobRepository(conn).get_by_id(job_id)
    assert job is not None and job.youtube_id == "video-0"
    assert _records(tmp_path) == []


def test_next_upload_after_success_is_a_new_video(youtube: FakeYouTube, video: Path) -> None:
    """정상 완료 뒤 사용자가 다시 올리면 지금처럼 새 영상으로 올린다."""
    assert cli_upload.upload_to_youtube(video) == "video-0"
    assert cli_upload.upload_to_youtube(video) == "video-1"
    assert youtube.sent == SIZE * 2


@pytest.mark.parametrize("change", ["expired", "rejected", "touched"])
def test_unknown_result_stops_once_instead_of_uploading(
    tmp_path: Path, youtube: FakeYouTube, video: Path, change: str
) -> None:
    """끝까지 보냈지만 결과를 물어볼 수 없으면 중복 게시 대신 한 번 멈춰 알린다."""
    _stop(youtube, video, SIZE)
    if change == "touched":
        video.chmod(0o600)
    else:
        youtube.gone = {"expired": 404, "rejected": 400}[change]
    with pytest.raises(YouTubeUploadError, match="YouTube Studio"):
        cli_upload.upload_to_youtube(video)
    assert len(youtube.sessions) == 1
    assert _records(tmp_path) == []
    # 사용자가 영상이 없음을 확인하고 다시 실행하면 새로 올린다.
    youtube.gone = None
    assert cli_upload.upload_to_youtube(video) == "video-1"


# --- 이어 보내지 않는 조건 ------------------------------------------------------


def _change_middle(video: Path) -> None:
    """크기와 수정 시각은 그대로 두고 가운데만 바꾼다."""
    before = video.stat()
    with video.open("r+b") as stream:
        stream.seek(SIZE // 2)
        stream.write(b"changed")
    os.utime(video, ns=(before.st_atime_ns, before.st_mtime_ns))


def _replace_file(video: Path) -> None:
    video.unlink()
    video.write_bytes(os.urandom(SIZE))


def _corrupt(change: Callable[[bytes], bytes]) -> Callable[[Path], None]:
    def apply(video: Path) -> None:
        records = _records(video.parent)
        assert len(records) == 1
        records[0].write_bytes(change(records[0].read_bytes()))

    return apply


@pytest.mark.parametrize(
    "change",
    [
        pytest.param(_change_middle, id="content"),
        pytest.param(_replace_file, id="replaced"),
        pytest.param(lambda video: video.write_bytes(os.urandom(SIZE // 2)), id="size"),
        pytest.param(_corrupt(lambda _: b""), id="record-empty"),
        pytest.param(_corrupt(lambda raw: raw[:100]), id="record-truncated"),
        pytest.param(
            _corrupt(lambda raw: raw.replace(b"upload_id", b"upload-id")), id="record-uri"
        ),
        pytest.param(_corrupt(lambda _: b"\xff\x00[]"), id="record-garbage"),
    ],
)
def test_changed_file_or_record_starts_over(
    tmp_path: Path, youtube: FakeYouTube, video: Path, change: Callable[[Path], None]
) -> None:
    _stop(youtube, video)
    change(video)
    assert cli_upload.upload_to_youtube(video) == "video-1"
    assert youtube.videos == {"video-1": video.read_bytes()}
    assert _records(tmp_path) == []


def test_filesystem_without_change_time_compares_both_ends(
    youtube: FakeYouTube, video: Path
) -> None:
    """exFAT는 수정 시각을 되돌리면 상태 변경 시각도 같아지므로 앞뒤 내용까지 비교한다."""
    real = os.fstat

    def without_change_time(fd: int) -> Any:
        info = real(fd)
        return SimpleNamespace(
            **{name: getattr(info, name) for name in dir(info) if name.startswith("st_")}
            | {"st_ctime_ns": info.st_mtime_ns}
        )

    with patch("os.fstat", without_change_time):
        _stop(youtube, video)
        before = video.stat()
        with video.open("r+b") as stream:
            stream.seek(-100, os.SEEK_END)
            stream.write(b"changed")
        os.utime(video, ns=(before.st_atime_ns, before.st_mtime_ns))
        assert cli_upload.upload_to_youtube(video) == "video-1"


@pytest.mark.parametrize(
    "options",
    [
        {"title": "다른 제목"},
        {"description": "다른 설명"},
        {"privacy": "private"},
        {"publish_at": "2030-01-01T00:00:00+09:00"},
        {"playlist_ids": ["PL"]},
        {"subtitle_language": "ko"},
    ],
    ids=lambda options: next(iter(options)),
)
def test_changed_settings_start_over(
    youtube: FakeYouTube, video: Path, options: dict[str, Any]
) -> None:
    _stop(youtube, video)
    assert cli_upload.upload_to_youtube(video, **options) == "video-1"
    assert youtube.videos == {"video-1": video.read_bytes()}


def test_changed_thumbnail_content_starts_over(
    tmp_path: Path, youtube: FakeYouTube, video: Path
) -> None:
    thumbnail = tmp_path / "cover.jpg"
    thumbnail.write_bytes(b"old")
    _stop(youtube, video, thumbnail=thumbnail)
    thumbnail.write_bytes(b"new")
    assert cli_upload.upload_to_youtube(video, thumbnail=thumbnail) == "video-1"


def test_other_account_starts_over(youtube: FakeYouTube, video: Path) -> None:
    _stop(youtube, video)
    youtube.credentials.refresh_token = "account-b"
    assert cli_upload.upload_to_youtube(video) == "video-1"


@pytest.mark.parametrize("status", [404, 410])
def test_expired_session_starts_over(
    tmp_path: Path, youtube: FakeYouTube, video: Path, status: int
) -> None:
    _stop(youtube, video)
    youtube.gone = status
    assert cli_upload.upload_to_youtube(video) == "video-1"
    assert youtube.videos == {"video-1": video.read_bytes()}
    assert _records(tmp_path) == []


def test_rejected_session_does_not_block_next_run(
    tmp_path: Path, youtube: FakeYouTube, video: Path
) -> None:
    """서버가 세션을 거부하면 지금처럼 오류를 알리고, 같은 세션으로 계속 실패하지 않게 지운다."""
    _stop(youtube, video)
    youtube.gone = 400
    with pytest.raises(YouTubeUploadError, match="400"):
        cli_upload.upload_to_youtube(video)
    assert _records(tmp_path) == []
    assert cli_upload.upload_to_youtube(video) == "video-1"


# --- 동시에 실행 ----------------------------------------------------------------


def test_same_upload_running_elsewhere_is_refused(youtube: FakeYouTube, video: Path) -> None:
    errors: list[Exception] = []

    def second_run() -> None:
        try:
            cli_upload.upload_to_youtube(video)
        except YouTubeUploadError as error:
            errors.append(error)
        assert cli_upload.upload_to_youtube(video, title="다른 설정") == "video-1"

    original = FakeYouTube._put

    def run_second_during_first(self: FakeYouTube, *args: Any) -> Any:
        with patch.object(FakeYouTube, "_put", original):
            second_run()
        return original(self, *args)

    with patch.object(FakeYouTube, "_put", run_second_during_first):
        assert cli_upload.upload_to_youtube(video) == "video-0"
    assert "이미" in str(errors[0])
    assert youtube.videos == dict.fromkeys(["video-1", "video-0"], video.read_bytes())


def test_record_removed_while_opening_is_recreated(
    tmp_path: Path, youtube: FakeYouTube, video: Path
) -> None:
    """잠금을 기다리는 사이 앞선 실행이 기록을 지웠으면 지워진 파일에 저장하지 않는다."""
    import fcntl

    lock = fcntl.flock
    removed: list[Path] = []

    def finish_other_run_first(fd: int, operation: int) -> None:
        if not removed:
            removed.extend(_records(tmp_path))
            removed[0].unlink()
        lock(fd, operation)

    with patch("fcntl.flock", finish_other_run_first):
        _stop(youtube, video)
    assert cli_upload.upload_to_youtube(video) == "video-0"
    assert youtube.sent == SIZE


# --- 세션 주소 보호 --------------------------------------------------------------


def test_session_address_is_never_shown(
    tmp_path: Path,
    youtube: FakeYouTube,
    video: Path,
    capfd: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    failures: list[str] = []
    _stop(youtube, video)
    assert SECRET in _records(tmp_path)[0].read_text()
    youtube.stop_at, youtube.stop = SIZE * 3 // 4, PermissionError("전송 실패")
    with pytest.raises(PermissionError) as failed:
        cli_upload.upload_to_youtube(video)
    failures.append(str(failed.getrepr(style="native")))
    youtube.gone = 400
    with pytest.raises(YouTubeUploadError) as rejected:
        cli_upload.upload_to_youtube(video)
    failures.append(str(rejected.getrepr(style="native")))
    captured = capfd.readouterr()
    shown = "\n".join([captured.out, captured.err, caplog.text, *failures])
    assert "Uploading" in shown
    assert SECRET not in shown


def test_record_repr_hides_session_address(
    tmp_path: Path, youtube: FakeYouTube, video: Path
) -> None:
    from tubearchive.infra.youtube.upload_session import UploadSession

    _stop(youtube, video)
    session = UploadSession(_records(tmp_path)[0])
    assert session.uri is not None and SECRET in session.uri
    assert SECRET not in f"{session!r} {vars(session)!r}"
    session.close()


def test_record_is_private_even_if_umask_is_open(
    tmp_path: Path, youtube: FakeYouTube, video: Path
) -> None:
    previous = os.umask(0)
    try:
        _stop(youtube, video, SIZE // 4)
        record = _records(tmp_path)[0]
        assert stat.S_IMODE(record.stat().st_mode) == 0o600
        assert stat.S_IMODE(record.parent.stat().st_mode) == 0o700
        # 다른 도구가 권한을 넓혀도 다음 실행이 되돌린다.
        record.chmod(0o644)
        record.parent.chmod(0o755)
        _stop(youtube, video, SIZE // 2)
        assert stat.S_IMODE(record.stat().st_mode) == 0o600
        assert stat.S_IMODE(record.parent.stat().st_mode) == 0o700
    finally:
        os.umask(previous)


def _decline_warning(video: Path, answer: Any) -> None:
    with (
        patch(
            "tubearchive.infra.youtube.uploader.validate_upload",
            return_value=UploadValidation(True, SIZE, 30, [], ["확인 필요"]),
        ),
        patch("tubearchive.app.cli.main.safe_input", side_effect=[answer]),
    ):
        assert cli_upload.upload_to_youtube(video) is None


def _decline_pipeline(video: Path, answer: Any) -> None:
    """TUI에서 원본 업로드를 거절한다."""
    args = create_parser().parse_args(["--upload", str(video)])
    with pytest.raises(PipelineCancelledError):
        cli_upload._upload_after_pipeline(
            video, args, context=PipelineContext(prompt=lambda _: answer)
        )


DECLINES = [
    pytest.param(_decline_warning, "n", id="no"),
    pytest.param(_decline_warning, KeyboardInterrupt(), id="interrupt"),
    pytest.param(_decline_pipeline, "n", id="pipeline"),
]


@pytest.mark.parametrize(("decline", "answer"), DECLINES)
def test_declined_upload_removes_the_session(
    tmp_path: Path,
    youtube: FakeYouTube,
    video: Path,
    decline: Callable[[Path, Any], None],
    answer: Any,
) -> None:
    _stop(youtube, video)
    decline(video, answer)
    assert _records(tmp_path) == []


@pytest.mark.parametrize(("decline", "answer"), DECLINES)
def test_declined_upload_still_prevents_a_duplicate(
    tmp_path: Path,
    youtube: FakeYouTube,
    video: Path,
    decline: Callable[[Path, Any], None],
    answer: Any,
) -> None:
    """이미 게시됐을 수 있는 업로드는 취소해도 주소만 지우고, 다음 실행이 멈춰 알린다."""
    _stop(youtube, video, SIZE)
    decline(video, answer)
    assert SECRET not in _records(tmp_path)[0].read_text()
    with pytest.raises(YouTubeUploadError, match="YouTube Studio"):
        cli_upload.upload_to_youtube(video)
    assert list(youtube.videos) == ["video-0"]


@pytest.mark.parametrize("uploaded", [True, False])
def test_reset_upload_removes_the_session(
    tmp_path: Path, youtube: FakeYouTube, video: Path, uploaded: bool
) -> None:
    with database_session() as conn:
        jobs = MergeJobRepository(conn)
        job_id = jobs.create(video, [])
        if uploaded:
            jobs.update_youtube_id(job_id, "old")
    _stop(youtube, video)
    cmd_reset_upload(str(video))
    assert _records(tmp_path) == []
    assert cli_upload.upload_to_youtube(video) == "video-1"


def test_old_sessions_are_removed_by_any_upload(
    tmp_path: Path, youtube: FakeYouTube, video: Path
) -> None:
    """세션 수명(1주)이 지난 주소는 그 파일을 다시 올리지 않아도 지운다."""
    abandoned, unconfirmed = tmp_path / "abandoned.mp4", tmp_path / "unconfirmed.mp4"
    for path in (abandoned, unconfirmed):
        path.write_bytes(os.urandom(SIZE))
    _stop(youtube, abandoned)
    _stop(youtube, unconfirmed, SIZE)
    eight_days_ago = time.time() - 8 * 24 * 3600
    for record in _records(tmp_path):
        os.utime(record, (eight_days_ago, eight_days_ago))
    cli_upload.upload_to_youtube(video)
    # 결과를 확인하지 못한 업로드는 주소만 지우고, 다음 실행이 멈춰 알리도록 남긴다.
    assert len(_records(tmp_path)) == 1
    assert SECRET not in _records(tmp_path)[0].read_text()
    with pytest.raises(YouTubeUploadError, match="YouTube Studio"):
        cli_upload.upload_to_youtube(unconfirmed)


def test_unwritable_storage_uploads_without_resume(
    tmp_path: Path, youtube: FakeYouTube, video: Path
) -> None:
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "upload_sessions").write_text("폴더를 만들 수 없음")
    assert cli_upload.upload_to_youtube(video) == "video-0"
    assert youtube.videos == {"video-0": video.read_bytes()}


@pytest.mark.asyncio
async def test_tui_upload_resumes(tmp_path: Path, youtube: FakeYouTube, video: Path) -> None:
    class _App(App[None]):
        def compose(self) -> ComposeResult:
            yield YouTubePane()

    with (
        patch.object(YouTubePane, "_upload_start_path", staticmethod(lambda: tmp_path)),
        patch("textual.widgets._directory_tree.DirectoryTree.reload", new_callable=AsyncMock),
        patch.object(YouTubePane, "_load_auth_status"),
    ):
        app = _App()
        async with app.run_test(headless=True):
            pane = app.query_one(YouTubePane)
            youtube.stop_at, youtube.stop = SIZE // 2, PermissionError("전송 실패")
            pane._do_upload(video)
            await app.workers.wait_for_complete()
            assert len(_records(tmp_path)) == 1
            pane._do_upload(video)
            await app.workers.wait_for_complete()
    assert youtube.sent == SIZE
    assert youtube.videos == {"video-0": video.read_bytes()}
    assert _records(tmp_path) == []


def test_unreadable_thumbnail_does_not_block_the_upload(
    tmp_path: Path, youtube: FakeYouTube, video: Path
) -> None:
    thumbnail = tmp_path / "cover.jpg"
    thumbnail.write_bytes(b"cover")
    thumbnail.chmod(0)
    assert cli_upload.upload_to_youtube(video, thumbnail=thumbnail) == "video-0"


# --- 실제 프로세스 종료 ----------------------------------------------------------


class _SlowServer(ThreadingHTTPServer):
    """실제 소켓으로 천천히 받는 재개 업로드 서버."""

    daemon_threads = True

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), _SlowHandler)
        self.received = bytearray()
        self.sessions = 0
        self.wire = 0
        self.half = threading.Event()
        self.slow = True


class _SlowHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server: _SlowServer

    def log_message(self, *args: object) -> None:
        pass

    def _reply(self, status: int, name: str, value: str, body: bytes = b"") -> None:
        self.send_response(status)
        self.send_header(name, value)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self) -> None:
        self.rfile.read(int(self.headers["Content-Length"]))
        self.server.sessions += 1
        self.server.received.clear()
        port = self.server.server_port
        self._reply(200, "Location", f"http://127.0.0.1:{port}/session?upload_id={SECRET}")

    def do_PUT(self) -> None:
        server = self.server
        left = int(self.headers["Content-Length"])
        while left and (block := self.rfile.read(min(65536, left))):
            left -= len(block)
            server.wire += len(block)
            server.received += block
            if len(server.received) >= SIZE // 2:
                server.half.set()
            if server.slow:
                time.sleep(0.01)
        if len(server.received) == SIZE:
            self._reply(200, "Content-Type", "application/json", b'{"id": "video-id"}')
        elif not left:
            self._reply(308, "Range", f"bytes=0-{len(server.received) - 1}")


CHILD = """
    import json, logging, signal, sys
    from pathlib import Path
    from types import SimpleNamespace
    from unittest.mock import patch
    from google.oauth2.credentials import Credentials
    from google_auth_httplib2 import AuthorizedHttp
    from googleapiclient.http import HttpRequest, build_http
    from tubearchive.app.cli.upload import upload_to_youtube
    from tubearchive.infra.youtube.uploader import UploadValidation

    def insert(*, media_body, **_):
        http = AuthorizedHttp(Credentials("token", refresh_token="account-a"), http=build_http())
        return HttpRequest(http, lambda _, content: json.loads(content), sys.argv[2],
                           method="POST", body="{}", resumable=media_body)

    logging.basicConfig(level=logging.DEBUG)
    # 배경 작업으로 실행한 셸은 SIGINT를 무시하도록 물려준다.
    signal.signal(signal.SIGINT, signal.default_int_handler)
    service = SimpleNamespace(videos=lambda: SimpleNamespace(insert=insert))
    with (
        patch("tubearchive.infra.youtube.auth.check_auth_status"),
        patch("tubearchive.infra.youtube.auth.get_authenticated_service", return_value=service),
        patch("tubearchive.infra.youtube.uploader.validate_upload",
              return_value=UploadValidation(True, 1, 30, [], [])),
    ):
        upload_to_youtube(Path(sys.argv[1]))
"""


@pytest.mark.parametrize("signum", [signal.SIGKILL, signal.SIGINT, signal.SIGTERM])
def test_real_process_stop_is_resumed(tmp_path: Path, video: Path, signum: signal.Signals) -> None:
    env = os.environ | {"TUBEARCHIVE_YOUTUBE_TOKEN": str(tmp_path / "config" / "token.json")}
    with _SlowServer() as server:
        threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()
        command = [
            sys.executable,
            "-c",
            textwrap.dedent(CHILD),
            str(video),
            f"http://127.0.0.1:{server.server_port}/upload",
        ]
        with subprocess.Popen(command, env=env, stdout=-1, stderr=-1, text=True) as first:
            assert server.half.wait(30)
            first.send_signal(signum)
            shown = "".join(first.communicate(timeout=30))
        assert first.returncode != 0
        # 끊긴 연결에 남아 있던 데이터까지 서버가 다 읽을 때까지 기다린다.
        previous = -1
        while previous != server.wire:
            previous = server.wire
            time.sleep(0.1)
        server.slow = False
        second = subprocess.run(command, env=env, capture_output=True, text=True, timeout=30)
        server.shutdown()
    assert "https://youtu.be/video-id" in second.stdout, second.stderr
    assert SECRET not in shown + second.stdout + second.stderr
    assert server.sessions == 1
    assert server.wire == SIZE
    assert server.received == video.read_bytes()
    assert _records(tmp_path) == []
