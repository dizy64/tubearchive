"""YouTube 업로드 전송 방식과 실제 Google 클라이언트의 재개 동작."""

import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from googleapiclient.discovery import build
from httplib2 import Response

from tubearchive.app.cli.parser import create_parser
from tubearchive.config import (
    ENV_UPLOAD_CHUNK_MB,
    apply_config_to_env,
    get_default_upload_chunk,
    load_config,
)
from tubearchive.infra.youtube.uploader import YouTubeUploader, YouTubeUploadError, get_chunk_size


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
    import json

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


def test_repeated_disconnect_is_bounded(tmp_path: Path) -> None:
    from tubearchive.infra.youtube.uploader import MAX_RETRIES

    video = tmp_path / "video.mp4"
    video.write_bytes(b"test")
    service = MagicMock()
    request = service.videos.return_value.insert.return_value
    request.resumable_uri = "https://example.invalid/session"
    request.next_chunk.side_effect = TimeoutError()
    with (
        patch("tubearchive.infra.youtube.uploader.sleep") as pause,
        pytest.raises(YouTubeUploadError, match="Max retries"),
    ):
        YouTubeUploader(service, chunk_mb="single").upload(video, "공연")
    assert request.next_chunk.call_count == MAX_RETRIES + 1
    assert pause.call_count == MAX_RETRIES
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
