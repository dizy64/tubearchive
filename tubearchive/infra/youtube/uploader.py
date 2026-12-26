"""YouTube Resumable Upload API를 통한 영상 업로드.

단일 요청과 청크 단위 전송 모두 재개 가능한 업로드 세션을 사용하며,
업로드 전 파일 크기·길이 검증을 수행한다.
"""

import errno
import io
import logging
import os
import re
import subprocess
from collections.abc import Buffer, Callable, Mapping
from dataclasses import dataclass
from http.client import HTTPException
from pathlib import Path
from socket import gaierror
from ssl import SSLCertVerificationError, SSLError
from time import monotonic, sleep
from typing import TYPE_CHECKING, Any

from google.auth.exceptions import TransportError
from googleapiclient.errors import HttpError
from googleapiclient.http import MediaFileUpload, MediaIoBaseUpload
from httplib2 import ServerNotFoundError

from tubearchive.config import MIN_CHUNK_MB, UploadChunk, get_default_upload_chunk
from tubearchive.infra.ffmpeg.thumbnail import prepare_thumbnail_for_youtube
from tubearchive.infra.youtube.upload_session import UploadSession, open_upload_session

if TYPE_CHECKING:
    from googleapiclient._apis.youtube.v3 import YouTubeResource

logger = logging.getLogger(__name__)

# YouTube 업로드 제한
# - 인증 계정: 256GB / 12시간
# - 미인증 계정: 128GB / 15분
# 안전하게 인증 계정 기준 사용 (대부분 API 사용자는 인증됨)
YOUTUBE_MAX_FILE_SIZE_GB = 256
YOUTUBE_MAX_DURATION_HOURS = 12
YOUTUBE_MAX_FILE_SIZE_BYTES = YOUTUBE_MAX_FILE_SIZE_GB * 1024 * 1024 * 1024
YOUTUBE_MAX_DURATION_SECONDS = YOUTUBE_MAX_DURATION_HOURS * 60 * 60

# -1은 내부에서만 쓰는 단일 요청 표시다.
SINGLE_REQUEST = -1

# YouTube 카테고리 ID (https://developers.google.com/youtube/v3/docs/videoCategories)
YOUTUBE_CATEGORY_PEOPLE_BLOGS = "22"

# 업로드 제한 경고 임계치 (최대치의 90% 도달 시 경고)
UPLOAD_LIMIT_WARNING_RATIO = 0.9

# YouTube description 제한
YOUTUBE_MAX_DESCRIPTION_LENGTH = 5000
# YouTube description에서 허용되지 않는 문자 패턴
_INVALID_DESCRIPTION_CHARS = re.compile(r"[<>]")


def sanitize_description(description: str) -> str:
    """YouTube description을 API 제한에 맞게 정제한다.

    - ``<`` / ``>`` 등 허용되지 않는 문자를 제거한다.
    - 5000자 초과 시 마지막 완전한 줄까지만 유지하고 말줄임 표시를 추가한다.

    Args:
        description: 원본 설명 문자열.

    Returns:
        정제된 설명 문자열.
    """
    # 허용되지 않는 문자 제거
    cleaned = _INVALID_DESCRIPTION_CHARS.sub("", description)

    if len(cleaned) <= YOUTUBE_MAX_DESCRIPTION_LENGTH:
        return cleaned

    # 말줄임 표시를 위한 여유 확보
    truncation_marker = "\n\n..."
    budget = YOUTUBE_MAX_DESCRIPTION_LENGTH - len(truncation_marker)

    # 마지막 완전한 줄 경계에서 자르기
    truncated = cleaned[:budget]
    last_newline = truncated.rfind("\n")
    if last_newline > 0:
        truncated = truncated[:last_newline]

    logger.warning(
        "YouTube description truncated: %d -> %d chars",
        len(cleaned),
        len(truncated) + len(truncation_marker),
    )
    return truncated + truncation_marker


def get_chunk_size(chunk_mb: UploadChunk | None = None) -> int:
    """
    청크 크기 결정 (바이트 단위).

    우선순위: 인자 > 환경변수(설정 파일 포함) > 단일 요청

    Args:
        chunk_mb: 청크 크기(MiB) 또는 single (None이면 환경변수/기본값 사용)

    Returns:
        바이트 단위 청크 크기 또는 단일 요청을 의미하는 -1
    """
    if chunk_mb is None:
        chunk_mb = get_default_upload_chunk()
    if chunk_mb is None or chunk_mb == "single":
        return SINGLE_REQUEST
    if chunk_mb < MIN_CHUNK_MB:
        raise ValueError(f"청크 크기는 {MIN_CHUNK_MB} MiB 이상이어야 합니다.")
    return chunk_mb * 1024 * 1024


@dataclass
class UploadValidation:
    """업로드 전 검증 결과 (파일 크기, 길이, 제한 초과 여부)."""

    is_valid: bool
    file_size_bytes: int
    duration_seconds: float
    errors: list[str]
    warnings: list[str]

    @property
    def file_size_gb(self) -> float:
        """파일 크기 (GB)."""
        return self.file_size_bytes / (1024 * 1024 * 1024)

    @property
    def duration_hours(self) -> float:
        """영상 길이 (시간)."""
        return self.duration_seconds / 3600

    def get_summary(self) -> str:
        """검증 결과 요약 메시지."""
        lines = []

        # 파일 정보
        if self.file_size_gb >= 1:
            size_str = f"{self.file_size_gb:.1f}GB"
        else:
            size_str = f"{self.file_size_bytes / (1024 * 1024):.0f}MB"

        hours = int(self.duration_seconds // 3600)
        minutes = int((self.duration_seconds % 3600) // 60)
        seconds = int(self.duration_seconds % 60)
        if hours > 0:
            duration_str = f"{hours}시간 {minutes}분 {seconds}초"
        elif minutes > 0:
            duration_str = f"{minutes}분 {seconds}초"
        else:
            duration_str = f"{seconds}초"

        lines.append(f"📊 파일 크기: {size_str} (제한: {YOUTUBE_MAX_FILE_SIZE_GB}GB)")
        lines.append(f"⏱️  영상 길이: {duration_str} (제한: {YOUTUBE_MAX_DURATION_HOURS}시간)")

        if self.errors:
            lines.append("")
            lines.append("❌ 업로드 불가:")
            for err in self.errors:
                lines.append(f"   - {err}")

        if self.warnings:
            lines.append("")
            lines.append("⚠️  경고:")
            for warn in self.warnings:
                lines.append(f"   - {warn}")

        return "\n".join(lines)


def get_video_duration(file_path: Path) -> float:
    """
    FFprobe로 영상 길이 조회.

    Args:
        file_path: 영상 파일 경로

    Returns:
        초 단위 영상 길이 (실패 시 0.0)
    """
    try:
        result = subprocess.run(
            [
                "ffprobe",
                "-v",
                "quiet",
                "-print_format",
                "json",
                "-show_format",
                str(file_path),
            ],
            capture_output=True,
            text=True,
            check=True,
        )
        import json

        data = json.loads(result.stdout)
        return float(data.get("format", {}).get("duration", 0))
    except (subprocess.CalledProcessError, json.JSONDecodeError, ValueError) as e:
        logger.warning(f"Failed to get video duration: {e}")
        return 0.0


def validate_upload(file_path: Path) -> UploadValidation:
    """
    YouTube 업로드 가능 여부 검증.

    Args:
        file_path: 업로드할 영상 파일 경로

    Returns:
        검증 결과
    """
    errors: list[str] = []
    warnings: list[str] = []

    # 파일 크기 확인
    file_size = file_path.stat().st_size

    # 영상 길이 확인
    duration = get_video_duration(file_path)

    # 파일 크기 검증
    if file_size > YOUTUBE_MAX_FILE_SIZE_BYTES:
        excess_gb = (file_size - YOUTUBE_MAX_FILE_SIZE_BYTES) / (1024 * 1024 * 1024)
        errors.append(f"파일 크기 초과 ({excess_gb:.1f}GB 초과)")
    elif file_size > YOUTUBE_MAX_FILE_SIZE_BYTES * UPLOAD_LIMIT_WARNING_RATIO:
        warnings.append("파일 크기가 제한에 근접함")

    # 영상 길이 검증
    if duration > YOUTUBE_MAX_DURATION_SECONDS:
        excess_hours = (duration - YOUTUBE_MAX_DURATION_SECONDS) / 3600
        errors.append(f"영상 길이 초과 ({excess_hours:.1f}시간 초과)")
    elif duration > YOUTUBE_MAX_DURATION_SECONDS * UPLOAD_LIMIT_WARNING_RATIO:
        warnings.append("영상 길이가 제한에 근접함")

    # 길이를 못 가져온 경우 경고
    if duration == 0.0:
        warnings.append("영상 길이를 확인할 수 없음 (ffprobe 필요)")

    return UploadValidation(
        is_valid=len(errors) == 0,
        file_size_bytes=file_size,
        duration_seconds=duration,
        errors=errors,
        warnings=warnings,
    )


# 재시도 가능한 HTTP 상태 코드
RETRIABLE_STATUS_CODES = [500, 502, 503, 504]

# 세션이 만료됐다는 응답. 공식 문서에는 404만 있으나 410도 같은 뜻으로 다룬다.
_EXPIRED_STATUS_CODES = frozenset({404, 410})

# 세션이 아니라 인증이나 요청 빈도 문제이므로 다음 실행에서 이어 보낼 수 있는 응답
_KEEP_SESSION_CODES = frozenset({401, 408, 429})

# 최대 재시도 횟수
MAX_RETRIES = 10

# 새로 올리면 같은 영상이 두 번 게시될 수 있으므로, 자동으로 다시 올리지 않고 확인을 요청한다.
_UNCONFIRMED_MESSAGE = (
    "이전 업로드가 끝까지 전송됐지만 완료됐는지 확인할 수 없습니다. "
    "YouTube Studio에서 영상이 올라갔는지 확인하고, 없으면 다시 실행해 처음부터 올리세요."
)

# 연결이 끊겼을 때 httplib2와 토큰 갱신이 올리는 예외
_DISCONNECT_ERRORS = (
    ConnectionError,
    TimeoutError,
    gaierror,
    SSLError,
    HTTPException,
    ServerNotFoundError,
    TransportError,
)

# 끊긴 동안의 소켓 오류 중 ConnectionError가 아닌 것. 영상 파일을 읽지 못한 오류(EIO·ENXIO 등)도
# 같은 OSError로 올라오므로, 재시도로 숨기지 않도록 네트워크에서만 나는 errno를 하나씩 적는다.
_DISCONNECT_ERRNOS = frozenset(
    {
        errno.ENETDOWN,
        errno.ENETUNREACH,
        errno.ENETRESET,
        errno.EHOSTDOWN,
        errno.EHOSTUNREACH,
        errno.EADDRNOTAVAIL,
    }
)


def _disconnect_reason(exc: Exception) -> str | None:
    """연결이 끊겨 생긴 오류면 표시할 이름을, 아니면 None을 반환한다."""
    if isinstance(exc, SSLCertVerificationError):
        # 끊김이 아니라 신뢰할 수 없는 서버에 연결된 것이므로 바로 알린다.
        return None
    if isinstance(exc, _DISCONNECT_ERRORS):
        return type(exc).__name__
    if isinstance(exc, OSError) and exc.errno in _DISCONNECT_ERRNOS:
        return errno.errorcode[exc.errno]
    return None


class YouTubeUploadError(Exception):
    """YouTube 업로드 실패 시 발생하는 예외."""

    pass


class _SessionRejectedError(YouTubeUploadError):
    """서버가 업로드 세션을 더 받아 주지 않을 때 발생하는 예외."""

    def __init__(self, message: str, *, expired: bool) -> None:
        super().__init__(message)
        self.expired = expired


@dataclass
class UploadResult:
    """업로드 완료 결과 (YouTube 영상 ID, URL, 제목, 예약 공개 시간)."""

    video_id: str
    url: str
    title: str
    scheduled_publish_at: str | None = None
    transfer_summary: str = ""

    @classmethod
    def from_video_id(
        cls, video_id: str, title: str, scheduled_publish_at: str | None = None
    ) -> UploadResult:
        """
        video_id로 UploadResult 생성.

        Args:
            video_id: YouTube 영상 ID
            title: 영상 제목
            scheduled_publish_at: 예약 공개 시간 (ISO 8601 형식, optional)

        Returns:
            UploadResult 인스턴스
        """
        return cls(
            video_id=video_id,
            url=f"https://youtu.be/{video_id}",
            title=title,
            scheduled_publish_at=scheduled_publish_at,
        )


class _UploadFile(io.FileIO):
    """본문을 보내는 동안 읽은 위치를 알린다.

    단일 PUT 도중에는 서버의 중간 응답이 없으므로 읽은 위치로 진행률을 추정한다.
    """

    def __init__(self, path: Path, on_progress: Callable[[int], None] | None) -> None:
        super().__init__(path, "rb")
        self._size = os.fstat(self.fileno()).st_size
        self._on_progress = on_progress
        self.on_read: Callable[[int], None] | None = None
        self._last_percent = 0

    def readinto(self, buffer: Buffer, /) -> int | None:
        count = super().readinto(buffer)
        if count and self._size:
            position = self.tell()
            if self.on_read:
                self.on_read(position)
            # 재개 시 이미 표시한 구간을 다시 읽을 수 있다. 완료는 영상 ID 확인 후 알린다.
            percent = min(99, position * 100 // self._size)
            if self._on_progress and percent > self._last_percent:
                self._last_percent = percent
                self._on_progress(percent)
        return count


def _open_session(
    file_path: Path, fd: int, request: Any, body: object, follow_up: Mapping[str, object]
) -> UploadSession:
    """앞선 실행이 같은 업로드를 남겼으면 그 기록을, 아니면 새 기록을 연다."""
    credentials = getattr(request.http, "credentials", None)
    account = getattr(credentials, "refresh_token", None)
    if not isinstance(account, str) or not account:
        # 계정을 구분하지 못하면 다른 채널의 업로드를 이어 보낼 수 있으므로 저장하지 않는다.
        return UploadSession(None)
    settings = [body, {name: value for name, value in follow_up.items() if value}]
    try:
        return open_upload_session(file_path, fd, account, settings)
    except BlockingIOError:
        raise YouTubeUploadError(
            "같은 파일을 같은 설정으로 업로드하는 작업이 이미 실행 중입니다."
        ) from None


class YouTubeUploader:
    """YouTube Resumable Upload 클라이언트.

    인증된 YouTube API 서비스를 받아 영상을 스트리밍한다.
    """

    def __init__(self, service: YouTubeResource, chunk_mb: UploadChunk | None = None) -> None:
        """
        초기화.

        Args:
            service: 인증된 YouTube API 서비스
            chunk_mb: 청크 크기(MiB) 또는 single (None이면 환경변수/기본값)
        """
        self.service = service
        self.chunk_size = get_chunk_size(chunk_mb)
        self._session = UploadSession(None)

    def upload(
        self,
        file_path: Path,
        title: str,
        description: str = "",
        privacy: str = "unlisted",
        publish_at: str | None = None,
        on_progress: Callable[[int], None] | None = None,
        follow_up: Mapping[str, object] | None = None,
    ) -> UploadResult:
        """
        영상 업로드.

        Resumable upload를 사용하여 대용량 파일도 안정적으로 업로드합니다.
        ``follow_up``을 전달하면 프로그램이 끝나 중단된 업로드를 다음 실행에서 이어 보냅니다.
        이때는 후처리까지 마친 뒤 ``finish()``를, 도중에 실패하면 ``close()``를 호출해야 합니다.

        Args:
            file_path: 업로드할 영상 파일 경로
            title: 영상 제목
            description: 영상 설명
            privacy: 공개 설정 (public, unlisted, private)
            publish_at: 예약 공개 시간 (ISO 8601 형식, 설정 시 privacy는 private로 자동 변경)
            on_progress: 진행률 콜백 (0-100)
            follow_up: 업로드 후에 적용할 설정(재생목록·썸네일·자막). 달라지면 새로 업로드

        Returns:
            업로드 결과

        Raises:
            FileNotFoundError: 파일이 존재하지 않을 때
            YouTubeUploadError: 업로드 실패 시
        """
        if not file_path.exists():
            raise FileNotFoundError(f"Video file not found: {file_path}")

        logger.info(f"Uploading {file_path} to YouTube...")
        logger.info(f"  Title: {title}")

        # 예약 공개 설정 시 privacy를 private로 자동 변경
        if publish_at:
            privacy = "private"
            logger.info(f"  Scheduled publish: {publish_at}")
            logger.info(f"  Privacy: {privacy} (auto-set for scheduled upload)")
        else:
            logger.info(f"  Privacy: {privacy}")

        # description 정제 (길이 제한 + 금지 문자 제거)
        description = sanitize_description(description)

        # 메타데이터 설정
        snippet: dict[str, Any] = {
            "title": title,
            "description": description,
            "categoryId": YOUTUBE_CATEGORY_PEOPLE_BLOGS,
        }

        # status 설정
        status: dict[str, Any] = {
            "privacyStatus": privacy,
            "selfDeclaredMadeForKids": False,
        }

        # 예약 공개 시간 추가 (YouTube API: status에 위치)
        if publish_at:
            status["publishAt"] = publish_at

        body = {
            "snippet": snippet,
            "status": status,
        }

        single = self.chunk_size == SINGLE_REQUEST
        mode = "단일 요청" if single else f"{self.chunk_size // (1024 * 1024)} MiB 청크"
        logger.info("YouTube 전송 방식: %s", mode)
        self.close()
        # 소켓 쓰기마다 위치를 조회하지 않고 읽기 버퍼를 채울 때만 확인한다.
        source = _UploadFile(file_path, on_progress if single else None)
        with io.BufferedReader(source, buffer_size=256 * 1024) as stream:
            file_size = first_byte = os.fstat(stream.fileno()).st_size
            # google-api-python-client 2.204.1의 chunksize=-1 경로는 재개 위치를
            # Content-Length에서 두 번 뺀다. 재개 테스트 통과 전에는 -1을 직접 넘기지 않는다.
            media = MediaIoBaseUpload(
                stream,
                mimetype="video/*",
                chunksize=max(1, file_size) if single else self.chunk_size,
                resumable=True,
            )
            request: Any = self.service.videos().insert(
                part="snippet,status",
                body=body,
                media_body=media,
            )
            if follow_up is not None:
                self._session = _open_session(file_path, stream.fileno(), request, body, follow_up)

            def on_read(position: int) -> None:
                # next_chunk()가 세션을 만들고 바로 본문을 보내므로 이때가 주소를 저장할 첫 기회다.
                nonlocal first_byte
                first_byte = min(first_byte, request.resumable_progress)
                self._session.sending(request.resumable_uri, sent=position >= file_size)

            source.on_read = on_read
            continued = bool(self._session.uri or self._session.video_id)
            started = monotonic()
            try:
                video_id = self._session.video_id or self._transfer(request, on_progress)
            except BaseException:
                self.close()
                raise
            elapsed = monotonic() - started

        if on_progress:
            on_progress(100)
        result = UploadResult.from_video_id(video_id, title, publish_at)
        # 이어 보냈다면 이번 실행에서 보낸 만큼만 속도에 넣는다.
        sent_bytes = file_size - first_byte if continued else file_size
        if continued and not sent_bytes:
            result.transfer_summary = "이전 실행에서 전송을 마친 영상입니다."
        elif elapsed > 0:
            mbps = sent_bytes * 8 / elapsed / 1_000_000
            result.transfer_summary = f"{mode} · {elapsed:.1f}초 · 평균 {mbps:.1f} Mbps"
            if sent_bytes < file_size:
                percent = first_byte * 100 // file_size
                result.transfer_summary += f" · {percent}% 지점부터 이어 보냄"
            logger.info("%s", result.transfer_summary)

        logger.info(f"Upload complete: {result.url}")
        if publish_at:
            logger.info(f"Scheduled to publish at: {publish_at}")
        return result

    def finish(self) -> None:
        """후처리까지 끝난 업로드의 기록을 지운다."""
        self._session.clear()
        self.close()

    def close(self) -> None:
        """업로드 잠금을 푼다. 끝나지 않은 업로드의 기록은 다음 실행을 위해 남긴다."""
        self._session.close()

    def set_thumbnail(self, video_id: str, thumbnail_path: Path) -> None:
        """영상 썸네일을 업로드한다.

        Args:
            video_id: 대상 YouTube 영상 ID
            thumbnail_path: 썸네일 이미지 경로
        """
        if not video_id:
            raise ValueError("video_id is required")

        prepared_thumbnail = prepare_thumbnail_for_youtube(thumbnail_path)

        mimetype = "image/png" if prepared_thumbnail.suffix.lower() == ".png" else "image/jpeg"
        media = MediaFileUpload(
            str(prepared_thumbnail),
            mimetype=mimetype,
            resumable=False,
        )

        try:
            request = self.service.thumbnails().set(
                videoId=video_id,
                media_body=media,
            )
            request.execute()
        except HttpError as e:
            raise YouTubeUploadError(
                f"Failed to set thumbnail for video {video_id}: {e.resp.status} {e.resp.reason}"
            ) from e
        finally:
            if prepared_thumbnail != thumbnail_path and prepared_thumbnail.exists():
                prepared_thumbnail.unlink(missing_ok=True)

    def set_captions(
        self,
        video_id: str,
        caption_path: Path,
        language: str | None = None,
        name: str | None = None,
    ) -> None:
        """영상에 자막(캡션)을 업로드한다.

        Args:
            video_id: 대상 YouTube 영상 ID
            caption_path: 자막 파일 경로 (`.srt`/`.vtt` 지원)
            language: 언어 코드(미지정 시 `en`).
        name: 캡션 트랙 이름(미지정 시 파일명 사용)
        """
        if not video_id:
            raise YouTubeUploadError("video_id is required")

        caption_file = Path(caption_path)
        if not caption_file.exists():
            raise YouTubeUploadError(f"Caption file not found: {caption_path}")

        extension = caption_file.suffix.lower()
        if extension not in {".srt", ".vtt"}:
            raise YouTubeUploadError(
                f"Unsupported caption format: {extension} (supported: .srt, .vtt)"
            )

        caption_name = name or caption_file.stem
        caption_language = language.lower() if language else "en"

        mimetype = "application/octet-stream"
        media = MediaFileUpload(
            str(caption_file),
            mimetype=mimetype,
            resumable=False,
        )

        body: dict[str, Any] = {
            "snippet": {
                "videoId": video_id,
                "language": caption_language,
                "name": caption_name,
            }
        }
        try:
            request = self.service.captions().insert(
                part="snippet",
                body=body,
                media_body=media,
            )
            request.execute()
        except HttpError as e:
            raise YouTubeUploadError(
                f"Failed to set captions for video {video_id}: {e.resp.status} {e.resp.reason}"
            ) from e

    def _transfer(self, request: Any, on_progress: Callable[[int], None] | None) -> str:
        """저장된 세션이 있으면 서버가 받은 위치부터, 없거나 만료됐으면 처음부터 보낸다."""
        session = self._session
        if session.sent and session.uri is None:
            session.clear()
            raise YouTubeUploadError(_UNCONFIRMED_MESSAGE)
        resumed = session.uri is not None
        if resumed:
            logger.info("중단된 업로드를 이어 보냅니다.")
            request.resumable_uri = session.uri
            # 다음 next_chunk()가 본문을 보내기 전에 서버가 받은 위치를 묻게 한다.
            request._in_error_state = True
        while True:
            try:
                response = self._execute_upload(request, on_progress)
            except _SessionRejectedError as exc:
                unconfirmed = session.sent and (resumed or exc.expired)
                session.clear()
                if unconfirmed:
                    raise YouTubeUploadError(f"{_UNCONFIRMED_MESSAGE} ({exc})") from exc
                if not (resumed and exc.expired):
                    raise
                logger.info("중단된 업로드의 세션이 만료돼 처음부터 보냅니다.")
                resumed = False
                request.resumable_uri = None
                request.resumable_progress = 0
            else:
                break
        video_id = response.get("id")
        if not isinstance(video_id, str) or not video_id.strip():
            raise YouTubeUploadError("YouTube 응답에서 영상 ID를 확인할 수 없습니다.")
        session.complete(video_id)
        return video_id

    def _execute_upload(
        self,
        request: Any,
        on_progress: Callable[[int], None] | None = None,
    ) -> dict[str, Any]:
        """
        Resumable upload 실행.

        Args:
            request: 업로드 요청 객체
            on_progress: 진행률 콜백

        Returns:
            API 응답

        Raises:
            YouTubeUploadError: 업로드 실패 시
        """
        retries = 0
        if on_progress:
            on_progress(0)

        while True:
            cause: Exception | None = None
            try:
                status, response = request.next_chunk()
            except HttpError as exc:
                reason = f"{exc.resp.status} {exc.resp.reason}"
                if exc.resp.status not in RETRIABLE_STATUS_CODES:
                    message = f"Upload failed: {reason}"
                    if request.resumable_uri and exc.resp.status not in _KEEP_SESSION_CODES:
                        expired = exc.resp.status in _EXPIRED_STATUS_CODES
                        raise _SessionRejectedError(message, expired=expired) from exc
                    raise YouTubeUploadError(message) from exc
                cause = exc
            except Exception as exc:
                disconnected = _disconnect_reason(exc)
                # 기존 세션에서만 클라이언트가 서버의 수신 위치를 확인할 수 있다.
                if disconnected is None or not request.resumable_uri:
                    raise
                reason = disconnected
                cause = exc
            else:
                if response is not None:
                    if not isinstance(response, dict):
                        raise YouTubeUploadError("YouTube 응답에서 영상 ID를 확인할 수 없습니다.")
                    return response
                if self.chunk_size != SINGLE_REQUEST:
                    if status is not None and on_progress:
                        on_progress(min(99, int(status.progress() * 100)))
                    continue
                # 단일 요청은 남은 본문 전체를 보냈으므로 308도 재시도에 포함한다.
                reason = "308 Resume Incomplete"

            retries += 1
            if retries > MAX_RETRIES:
                raise YouTubeUploadError(f"Max retries exceeded: {reason}") from cause
            logger.warning("Retriable error %s, retry %d/%d", reason, retries, MAX_RETRIES)
            sleep(min(2 ** (retries - 1), 16))
