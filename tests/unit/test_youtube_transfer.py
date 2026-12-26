"""YouTube 업로드 전송 방식과 실제 Google 클라이언트의 재개 동작."""

import errno
import json
import os
import re
import socket
import ssl
import threading
from collections.abc import Iterator
from http.client import IncompleteRead
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from google.auth.exceptions import RefreshError, TransportError
from googleapiclient.discovery import build
from googleapiclient.http import HttpRequest, build_http
from httplib2 import Response, ServerNotFoundError

from tubearchive.app.cli.parser import create_parser
from tubearchive.config import (
    ENV_UPLOAD_CHUNK_MB,
    apply_config_to_env,
    get_default_upload_chunk,
    load_config,
)
from tubearchive.infra.youtube.uploader import YouTubeUploader, YouTubeUploadError, get_chunk_size


def _failure_id(value: object) -> str | None:
    """일반 OSError는 종류를 구분할 수 있도록 errno 이름으로 표시한다."""
    if type(value) is OSError and value.errno is not None:
        return errno.errorcode[value.errno]
    return type(value).__name__ if isinstance(value, Exception) else None


def test_chunk_precedence(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(ENV_UPLOAD_CHUNK_MB, raising=False)
    assert get_chunk_size() == -1
    config = tmp_path / "config.toml"
    config.write_text("[youtube]\nupload_chunk_mb = 10240\n")
    with patch.dict("os.environ"):
        apply_config_to_env(load_config(config))
        assert get_chunk_size() == 10240 * 1024**2
        assert get_chunk_size(64) == 64 * 1024**2
        os.environ[ENV_UPLOAD_CHUNK_MB] = "1024"
        apply_config_to_env(load_config(config))
        assert get_chunk_size() == 1024 * 1024**2
        args = create_parser().parse_args(["--upload-chunk", "single"])
        assert get_chunk_size(args.upload_chunk) == -1


@pytest.mark.parametrize("value", ["single", 256, "256", "singel", True, 512, 513])
def test_upload_chunk_schema(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, value: object
) -> None:
    config = tmp_path / "config.toml"
    config.write_text(f"youtube.upload_chunk_mb = {json.dumps(value)}")
    expected = value if value in ("single", 256, 512, 513) else None
    assert load_config(config).youtube.upload_chunk_mb == expected
    monkeypatch.setenv(ENV_UPLOAD_CHUNK_MB, str(value))
    assert get_default_upload_chunk() == (256 if value == "256" else expected)


@pytest.mark.parametrize("value", ["", "bad", "0", "-5"])
def test_empty_or_invalid_env_uses_single(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    monkeypatch.setenv(ENV_UPLOAD_CHUNK_MB, value)
    assert get_chunk_size() == -1


@pytest.mark.parametrize("value", ["singel", "0", "-5"])
def test_chunk_cli_invalid(value: str) -> None:
    with pytest.raises(SystemExit):
        create_parser().parse_args(["--upload-chunk", value])


def test_nonpositive_chunk_rejected_by_uploader() -> None:
    with pytest.raises(ValueError, match="1 MiB"):
        YouTubeUploader(MagicMock(), chunk_mb=0)


@pytest.mark.parametrize("failure", [None, "503", "disconnect"])
def test_single_stream(
    tmp_path: Path, failure: str | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """실제 next_chunk()가 오류 뒤 서버가 받은 바이트 다음부터 전송한다."""
    video = tmp_path / "video.mp4"
    monkeypatch.delenv(ENV_UPLOAD_CHUNK_MB, raising=False)
    original = bytes(range(251)) * 5000
    video.write_bytes(original)
    received = bytearray()
    progress: list[int] = []
    ranges: list[str] = []
    session = "https://example.invalid/session"
    offset = 3 * 256 * 1024

    def respond(uri, method, body=None, headers=None, **kwargs):
        if method == "POST":
            return Response({"status": 200, "location": session}), b""
        assert uri == session and method == "PUT"
        ranges.append(headers["Content-Range"])
        if body is None:
            return Response({"status": 308, "range": f"bytes=0-{offset - 1}"}), b""
        assert int(headers["Content-Length"]) == len(original) - len(received)
        while block := body.read(8192):
            received.extend(block)
            if failure and len(ranges) == 1 and len(received) == offset + 8192:
                # 마지막 블록은 클라이언트가 읽었지만 서버가 저장하지 못했다.
                del received[offset:]
                if failure == "disconnect":
                    raise ConnectionResetError
                return Response({"status": 503}), b""
        assert any(0 < pct < 100 for pct in progress)
        assert 100 not in progress
        return Response({"status": 200}), b'{"id": "video-id"}'

    service = build("youtube", "v3", http=SimpleNamespace(request=respond), static_discovery=True)
    with patch("tubearchive.infra.youtube.uploader.sleep"):
        result = YouTubeUploader(service).upload(video, "공연", on_progress=progress.append)
    size = len(original)
    expected = [f"bytes 0-{size - 1}/{size}"]
    if failure:
        expected.extend([f"bytes */{size}", f"bytes {offset}-{size - 1}/{size}"])
    assert ranges == expected
    assert received == original
    assert progress[0] == 0 and progress[-2:] == [99, 100]
    assert progress == sorted(set(progress))
    assert result.video_id == "video-id"
    assert "단일 요청" in result.transfer_summary


def test_missing_id_does_not_report_success(tmp_path: Path) -> None:
    video = tmp_path / "video.mp4"
    video.write_bytes(b"test")
    progress: list[int] = []
    service = MagicMock()
    service.videos.return_value.insert.return_value.next_chunk.return_value = (None, {})
    with pytest.raises(YouTubeUploadError, match="ID"):
        YouTubeUploader(service).upload(video, "공연", on_progress=progress.append)
    assert 100 not in progress


def test_transfer_summary(tmp_path: Path) -> None:
    video = tmp_path / "video.mp4"
    video.write_bytes(b"x" * 1_000_000)
    service = MagicMock()
    service.videos.return_value.insert.return_value.next_chunk.return_value = (None, {"id": "ok"})
    with patch("tubearchive.infra.youtube.uploader.monotonic", side_effect=[10.0, 12.0]):
        result = YouTubeUploader(service, chunk_mb=64).upload(video, "공연")
    assert "4.0 Mbps" in result.transfer_summary
    assert "64 MiB" in result.transfer_summary
    assert "2.0초" in result.transfer_summary


@pytest.mark.parametrize("failure", [TimeoutError(), ServerNotFoundError()], ids=_failure_id)
def test_repeated_disconnect_is_bounded(tmp_path: Path, failure: Exception) -> None:
    from tubearchive.infra.youtube.uploader import MAX_RETRIES

    video = tmp_path / "video.mp4"
    video.write_bytes(b"test")
    service = MagicMock()
    request = service.videos.return_value.insert.return_value
    request.resumable_uri = "https://example.invalid/session"
    request.next_chunk.side_effect = failure
    with (
        patch("tubearchive.infra.youtube.uploader.sleep") as pause,
        pytest.raises(YouTubeUploadError, match="Max retries"),
    ):
        YouTubeUploader(service, chunk_mb="single").upload(video, "공연")
    assert request.next_chunk.call_count == MAX_RETRIES + 1
    assert pause.call_count == MAX_RETRIES
    assert sum(call.args[0] for call in pause.call_args_list) == 111
    service.videos.return_value.insert.assert_called_once()


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("single", 1_234_567),
        ("1", 1024**2),
        ("512", 512 * 1024**2),
        ("513", 513 * 1024**2),
    ],
)
def test_media_without_callback(tmp_path: Path, value: str, expected: int) -> None:
    video = tmp_path / "video.mp4"
    video.write_bytes(b"x" * 1_234_567)
    service = MagicMock()
    insert = service.videos.return_value.insert
    insert.return_value.next_chunk.return_value = (None, {"id": "ok"})
    args = create_parser().parse_args(["--upload-chunk", value])
    YouTubeUploader(service, chunk_mb=args.upload_chunk).upload(video, "공연")
    media = insert.call_args.kwargs["media_body"]
    assert media.resumable()
    assert media.chunksize() == expected
    assert media.stream().closed


@pytest.mark.parametrize("chunk_mb", [1024, 10240])
def test_large_chunk_request_ranges(tmp_path: Path, chunk_mb: int) -> None:
    """실제 Google 클라이언트가 파일 끝까지만 요청하는지 본문 전송 없이 확인한다."""
    video = tmp_path / "video.mp4"
    gib = 1024**3
    size = gib + 123
    with video.open("wb") as stream:
        stream.truncate(size)
    ranges = []

    def respond(uri, method, body=None, headers=None, **kwargs):
        if method == "POST":
            return Response({"status": 200, "location": "https://example.invalid/session"}), b""
        assert method == "PUT"
        ranges.append(headers["Content-Range"])
        if len(ranges) == 1 and chunk_mb == 1024:
            return Response({"status": 308, "range": f"bytes=0-{gib - 1}"}), b""
        return Response({"status": 200}), b'{"id": "video-id"}'

    service = build("youtube", "v3", http=SimpleNamespace(request=respond), static_discovery=True)
    args = create_parser().parse_args(["--upload-chunk", str(chunk_mb)])
    YouTubeUploader(service, chunk_mb=args.upload_chunk).upload(video, "공연")
    if chunk_mb == 1024:
        assert ranges == [f"bytes 0-{gib - 1}/{size}", f"bytes {gib}-{size - 1}/{size}"]
    else:
        assert ranges == [f"bytes 0-{size - 1}/{size}"]


def test_single_incomplete_response_cannot_loop_forever(tmp_path: Path) -> None:
    from tubearchive.infra.youtube.uploader import MAX_RETRIES

    video = tmp_path / "video.mp4"
    video.write_bytes(b"test")
    service = MagicMock()
    request = service.videos.return_value.insert.return_value
    request.next_chunk.side_effect = [(MagicMock(), None)] * (MAX_RETRIES + 1)
    with (
        patch("tubearchive.infra.youtube.uploader.sleep"),
        pytest.raises(YouTubeUploadError, match="308"),
    ):
        YouTubeUploader(service, chunk_mb="single").upload(video, "공연")


def test_cli_single_summary(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    from tubearchive.app.cli.upload import upload_to_youtube
    from tubearchive.infra.youtube.uploader import UploadValidation

    video = tmp_path / "video.mp4"
    video.write_bytes(b"x" * 1_000_000)
    service = MagicMock()
    service.videos.return_value.insert.return_value.next_chunk.return_value = (None, {"id": "ok"})
    with (
        patch("tubearchive.infra.youtube.auth.check_auth_status"),
        patch("tubearchive.infra.youtube.auth.get_authenticated_service", return_value=service),
        patch(
            "tubearchive.infra.youtube.uploader.validate_upload",
            return_value=UploadValidation(True, video.stat().st_size, 30, [], []),
        ),
        patch("tubearchive.infra.youtube.uploader.monotonic", side_effect=[10.0, 12.0]),
    ):
        assert upload_to_youtube(video, chunk_mb="single") == "ok"
    assert "단일 요청 · 2.0초 · 평균 4.0 Mbps" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("failure", "chunk"),
    [
        (ServerNotFoundError("이름 찾기 실패"), "single"),
        (ServerNotFoundError("이름 찾기 실패"), "1"),
        (socket.gaierror(socket.EAI_NONAME, "이름 찾기 실패"), "single"),
        (OSError(errno.ENETDOWN, "인터페이스 꺼짐"), "single"),
        (OSError(errno.ENETUNREACH, "경로 없음"), "single"),
        (OSError(errno.EHOSTUNREACH, "경로 없음"), "single"),
        (OSError(errno.EADDRNOTAVAIL, "주소 없음"), "single"),
        (ssl.SSLEOFError(ssl.SSL_ERROR_EOF, "TLS 종료"), "single"),
        (IncompleteRead(b"{"), "single"),
        (TransportError("토큰 갱신 중 이름 찾기 실패"), "single"),
    ],
    ids=_failure_id,
)
def test_disconnect_resumes_from_received_offset(
    tmp_path: Path, failure: Exception, chunk: str
) -> None:
    """끊긴 동안 어떤 연결 오류가 나도 회복한 뒤 서버가 받은 다음 바이트부터 보낸다."""
    video = tmp_path / "video.mp4"
    original = bytes(range(251)) * 10_000
    video.write_bytes(original)
    received = bytearray()
    progress: list[int] = []
    methods: list[str] = []
    offset = 5 * 256 * 1024
    outage = 3

    def respond(uri, method, body=None, headers=None, **kwargs):
        nonlocal outage
        methods.append(method)
        if method == "POST":
            return Response({"status": 200, "location": "https://example.invalid/session"}), b""
        if len(received) == offset and outage:
            outage -= 1
            raise failure
        if body is not None:
            start, end = map(int, re.findall(r"\d+", headers["Content-Range"])[:2])
            assert start == len(received)
            received.extend(body.read(end - start + 1))
            if start < offset < len(received):
                del received[offset:]
                raise ConnectionResetError
        if len(received) == len(original):
            return Response({"status": 200}), b'{"id": "video-id"}'
        return Response({"status": 308, "range": f"bytes=0-{len(received) - 1}"}), b""

    service = build("youtube", "v3", http=SimpleNamespace(request=respond), static_discovery=True)
    args = create_parser().parse_args(["--upload-chunk", chunk])
    with patch("tubearchive.infra.youtube.uploader.sleep"):
        result = YouTubeUploader(service, args.upload_chunk).upload(
            video, "공연", on_progress=progress.append
        )
    assert result.video_id == "video-id"
    assert received == original
    assert methods.count("POST") == 1
    assert progress == sorted(progress) and progress.count(100) == 1


@pytest.mark.parametrize(
    "failure",
    [
        OSError(errno.EIO, "디스크 읽기 오류"),
        OSError(errno.ENXIO, "디스크 분리"),
        FileNotFoundError(errno.ENOENT, "파일 없음"),
        ssl.SSLCertVerificationError(ssl.SSL_ERROR_SSL, "인증서 검증 실패"),
        RefreshError("인증 취소"),
    ],
    ids=_failure_id,
)
def test_non_disconnect_error_is_reported_immediately(tmp_path: Path, failure: Exception) -> None:
    video = tmp_path / "video.mp4"
    video.write_bytes(b"test")
    service = MagicMock()
    request = service.videos.return_value.insert.return_value
    request.next_chunk.side_effect = failure
    with (
        patch("tubearchive.infra.youtube.uploader.sleep") as pause,
        pytest.raises(type(failure)) as caught,
    ):
        YouTubeUploader(service, chunk_mb="single").upload(video, "공연")
    assert caught.value is failure
    request.next_chunk.assert_called_once()
    pause.assert_not_called()


@pytest.mark.parametrize(
    "failure",
    [ServerNotFoundError(), OSError(errno.ENETUNREACH, "경로 없음"), ConnectionRefusedError()],
    ids=_failure_id,
)
def test_disconnect_before_session_is_reported_immediately(
    tmp_path: Path, failure: Exception
) -> None:
    video = tmp_path / "video.mp4"
    video.write_bytes(b"test")
    methods: list[str] = []

    def respond(uri, method, body=None, headers=None, **kwargs):
        methods.append(method)
        raise failure

    service = build("youtube", "v3", http=SimpleNamespace(request=respond), static_discovery=True)
    with (
        patch("tubearchive.infra.youtube.uploader.sleep") as pause,
        pytest.raises(type(failure)) as caught,
    ):
        YouTubeUploader(service, chunk_mb="single").upload(video, "공연")
    assert caught.value is failure
    assert methods == ["POST"]
    pause.assert_not_called()


class _DroppingServer(ThreadingHTTPServer):
    """정해진 바이트까지 받으면 연결을 한 번 끊는 재개 업로드 서버."""

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), _DroppingHandler)
        self.drop_at = 0
        self.size = 0
        self.received = bytearray()
        self.sessions = 0
        self.dropped = threading.Event()


class _DroppingHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server: _DroppingServer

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
        self.server.size = int(self.headers["X-Upload-Content-Length"])
        self.server.sessions += 1
        self._reply(200, "Location", f"http://localhost:{self.server.server_port}/session")

    def do_PUT(self) -> None:
        server = self.server
        remaining = int(self.headers["Content-Length"])
        while remaining and (block := self.rfile.read(min(65536, remaining))):
            remaining -= len(block)
            server.received += block
            if not server.dropped.is_set() and len(server.received) >= server.drop_at:
                server.dropped.set()
                self.close_connection = True
                return
        if len(server.received) == server.size:
            self._reply(200, "Content-Type", "application/json", b'{"id": "video-id"}')
        else:
            self._reply(308, "Range", f"bytes=0-{len(server.received) - 1}")


@pytest.fixture
def dropping_server() -> Iterator[_DroppingServer]:
    with _DroppingServer() as server:
        thread = threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True)
        thread.start()
        yield server
        server.shutdown()
        thread.join()


@pytest.mark.parametrize("drop_ratio", [0.5, 1.0], ids=["mid-body", "before-response"])
def test_real_client_survives_dns_outage(
    tmp_path: Path, dropping_server: _DroppingServer, drop_ratio: float
) -> None:
    """실제 HTTP 클라이언트가 끊긴 뒤 이름을 찾지 못해도 영상 하나만 온전히 올린다."""
    video = tmp_path / "video.mp4"
    original = os.urandom(8 * 1024**2)
    video.write_bytes(original)
    server = dropping_server
    server.drop_at = int(len(original) * drop_ratio)
    lookup = socket.getaddrinfo
    failed_lookups = 0

    def unreliable_lookup(*args, **kwargs):
        nonlocal failed_lookups
        if server.dropped.is_set() and failed_lookups < 3:
            failed_lookups += 1
            raise socket.gaierror(socket.EAI_NONAME, "nodename nor servname provided")
        return lookup(*args, **kwargs)

    # build()는 업로드 주소를 HTTPS로 고정하므로 실제 전송 객체를 로컬 서버 주소로 직접 만든다.
    service = MagicMock()
    service.videos.return_value.insert.side_effect = lambda *, media_body, **_: HttpRequest(
        build_http(),
        lambda _, content: json.loads(content),
        f"http://localhost:{server.server_port}/upload",
        method="POST",
        body="{}",
        resumable=media_body,
    )
    with (
        patch("socket.getaddrinfo", unreliable_lookup),
        patch("tubearchive.infra.youtube.uploader.sleep"),
    ):
        result = YouTubeUploader(service, chunk_mb="single").upload(video, "공연")
    assert failed_lookups == 3
    assert result.video_id == "video-id"
    assert server.received == original
    assert server.sessions == 1
