"""중단된 업로드를 다음 실행에서 이어 보내기 위한 기록.

업로드 세션 주소는 그 주소를 아는 사람이 업로드를 이어 쓸 수 있는 비밀값이다. 로그·예외·repr에
넣지 않으며, OAuth 토큰 옆의 폴더에 소유자만 읽을 수 있는 파일로 저장한다. 작업 이력 DB는 내보내기와
백업 대상이고 지운 값이 빈 페이지에 남을 수 있어 쓰지 않는다.
"""

import fcntl
import hashlib
import json
import logging
import os
from collections.abc import Iterator
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from time import time

from tubearchive.infra.youtube.auth import get_token_path

logger = logging.getLogger(__name__)

# YouTube는 세션 수명을 밝히지 않는다. 같은 방식을 쓰는 Google Drive의 문서는 1주로 안내한다.
SESSION_LIFETIME_SECONDS = 7 * 24 * 60 * 60

# 항상 같은 크기로 덮어써 앞서 저장한 주소가 파일 뒤쪽에 남지 않게 한다.
_RECORD_BYTES = 4096

# 파일이 바뀌었는지 확인할 때 읽는 처음과 끝의 크기
_EDGE_BYTES = 1024 * 1024


@dataclass(frozen=True)
class _Record:
    """기록 파일의 내용."""

    content: str = ""
    inode: str = ""
    uri: str | None = field(default=None, repr=False)
    sent: bool = False
    video_id: str | None = None


class UploadSession:
    """업로드 하나의 기록. 열려 있는 동안 다른 실행이 같은 업로드를 시작하지 못하게 잠근다.

    경로가 없거나 저장에 실패하면 메모리에만 상태를 두고 업로드를 계속한다.
    """

    def __init__(self, path: Path | None) -> None:
        """기록 파일을 잠그고 읽는다.

        Raises:
            BlockingIOError: 다른 실행이 같은 기록을 사용 중일 때
        """
        self._path = path
        self._fd: int | None = None
        self._record = _Record()
        if path is not None:
            self._fd = _open_locked(path)
            self._record = _parse(os.pread(self._fd, 1024 * 1024, 0))

    @property
    def uri(self) -> str | None:
        """이어 보낼 세션 주소."""
        return self._record.uri

    @property
    def sent(self) -> bool:
        """파일을 끝까지 보내 영상이 이미 게시됐을 수 있는지 여부."""
        return self._record.sent

    @property
    def video_id(self) -> str | None:
        """앞선 실행에서 전송을 마친 영상 ID."""
        return self._record.video_id

    def match_file(self, current: _Record) -> None:
        """지금 보낼 파일이 기록할 때와 다르면 기록을 버린다."""
        saved = self._record
        if saved.content != current.content:
            self.clear()
        elif saved.inode == current.inode or saved.video_id is not None:
            return
        elif saved.sent:
            # 내용이 그대로인지 확신할 수 없어 이어 보내지 않되, 이미 게시됐을 수 있음은 남긴다.
            current = replace(current, sent=True)
        else:
            self.clear()
        self._record = current

    def sending(self, uri: str, *, sent: bool) -> None:
        """본문을 보내는 동안 세션 주소나 전송 완료 여부가 바뀌면 저장한다."""
        if (uri, sent) != (self._record.uri, self._record.sent):
            self._save(replace(self._record, uri=uri, sent=sent))

    def complete(self, video_id: str) -> None:
        """주소를 영상 ID로 바꾼다. 후처리 도중 끝나도 다음 실행이 다시 전송하지 않는다."""
        self._save(replace(self._record, uri=None, sent=True, video_id=video_id))

    def expire(self) -> None:
        """주소만 지운다. 게시 여부를 모르는 업로드라는 사실은 다음 실행에서 알리도록 남긴다."""
        self._save(replace(self._record, uri=None))

    def clear(self) -> None:
        """기록을 지운다. 닫을 때까지 잠금은 유지한다."""
        self._save(replace(self._record, uri=None, sent=False, video_id=None))

    def close(self) -> None:
        """남길 내용이 없으면 파일을 지우고 잠금을 푼다."""
        if self._fd is None or self._path is None:
            return
        fd, self._fd = self._fd, None
        try:
            if not self._record.sent and self._record.uri is None:
                self._path.unlink(missing_ok=True)
        except OSError as error:
            logger.warning("업로드 기록을 지우지 못했습니다: %s", error.strerror)
        finally:
            os.close(fd)

    def _save(self, record: _Record) -> None:
        self._record = record
        if self._fd is None:
            return
        data = b""
        if record.sent or record.uri is not None:
            body = json.dumps(asdict(record)).encode()
            data = b"\n".join([_sha256(body), body]).ljust(_RECORD_BYTES)
        try:
            os.pwrite(self._fd, data, 0)
            os.ftruncate(self._fd, len(data))
            os.fsync(self._fd)
        except OSError as error:
            logger.warning(
                "업로드 위치를 저장하지 못해 중단되면 처음부터 다시 보냅니다: %s", error.strerror
            )
            self._record = _Record()
            self.close()
            self._record = record


def open_upload_session(file_path: Path, fd: int, account: str, settings: object) -> UploadSession:
    """같은 파일을 같은 계정과 설정으로 올리던 기록을 연다. 없으면 새로 만든다.

    Args:
        file_path: 업로드할 영상 파일 경로
        fd: 업로드할 영상 파일의 열린 디스크립터
        account: 계정마다 다른 비밀값. 해시로만 사용한다
        settings: 달라지면 새로 올려야 하는 업로드 설정. 경로는 파일 내용으로 비교한다

    Raises:
        BlockingIOError: 다른 실행이 같은 업로드를 진행 중일 때
    """
    current = _identify(fd)
    try:
        identity = json.dumps([account, settings], sort_keys=True, default=_file_digest)
        directory = _sessions_dir()
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        directory.chmod(0o700)
        _expire_old_sessions(directory)
        name = f"{_path_key(file_path)}-{_sha256(identity.encode()).decode()[:32]}.json"
        session = UploadSession(directory / name)
    except BlockingIOError:
        raise
    except OSError as error:
        logger.warning(
            "업로드 위치를 저장할 수 없어 중단되면 처음부터 다시 보냅니다: %s", error.strerror
        )
        session = UploadSession(None)
    session.match_file(current)
    return session


def discard_upload_sessions(file_path: Path) -> None:
    """사용자가 업로드 기록을 초기화한 파일의 기록을 모두 지운다."""
    for session in _file_sessions(file_path):
        session.clear()


def cancel_upload_sessions(file_path: Path) -> None:
    """사용자가 업로드를 취소한 파일의 세션 주소를 지운다. 이미 게시됐을 수 있다는 기록은 남긴다."""
    for session in _file_sessions(file_path):
        session.expire()


def _file_sessions(file_path: Path) -> Iterator[UploadSession]:
    for path in _sessions_dir().glob(f"{_path_key(file_path)}-*.json"):
        try:
            session = UploadSession(path)
        except OSError:
            continue  # 다른 실행이 전송 중인 기록은 그 실행이 정리한다.
        yield session
        session.close()


def _expire_old_sessions(directory: Path) -> None:
    """다시 올리지 않은 파일의 기록에도 만료된 주소를 남겨 두지 않는다."""
    for path in directory.glob("*.json"):
        try:
            if time() - path.stat().st_mtime < SESSION_LIFETIME_SECONDS:
                continue
            session = UploadSession(path)
        except OSError:
            continue
        session.expire()
        session.close()


def _open_locked(path: Path) -> int:
    """기록 파일을 소유자 전용으로 열고 잠근다."""
    while True:
        fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            os.fchmod(fd, 0o600)
            if os.fstat(fd).st_nlink:
                return fd
        except BaseException:
            os.close(fd)
            raise
        # 여는 사이에 앞선 실행이 지운 파일이므로 새로 만든다.
        os.close(fd)


def _parse(raw: bytes) -> _Record:
    """손상됐거나 알 수 없는 형식이면 빈 기록으로 다룬다."""
    digest, _, body = raw.rstrip(b" ").partition(b"\n")
    if digest == _sha256(body):
        try:
            return _Record(**json.loads(body))
        except TypeError, ValueError:
            pass
    if raw:
        logger.warning("저장된 업로드 위치를 읽을 수 없어 처음부터 보냅니다.")
    return _Record()


def _identify(fd: int) -> _Record:
    """파일이 바뀌면 달라지는 값을 읽는다.

    수정 시각은 되돌릴 수 있으므로 상태 변경 시각도 비교한다. exFAT에는 상태 변경 시각이 따로 없어,
    편집하거나 다시 인코딩하면 달라지는 처음과 끝의 내용까지 비교한다. 전체 해시는 큰 파일의 정상
    업로드를 늦추므로 계산하지 않는다.
    """
    info = os.fstat(fd)
    edges = os.pread(fd, _EDGE_BYTES, 0)
    edges += os.pread(fd, _EDGE_BYTES, max(0, info.st_size - _EDGE_BYTES))
    return _Record(
        content=f"{info.st_size}:{info.st_mtime_ns}:{_sha256(edges).decode()}",
        inode=f"{info.st_ino}:{info.st_ctime_ns}",
    )


def _file_digest(value: object) -> str:
    """썸네일과 자막은 경로가 같아도 내용이 바뀔 수 있어 내용을 비교한다."""
    if not isinstance(value, Path):
        raise TypeError(f"업로드 설정으로 비교할 수 없는 값: {type(value).__name__}")
    return _sha256(value.read_bytes()).decode() if value.is_file() else str(value)


def _path_key(file_path: Path) -> str:
    return _sha256(str(file_path.resolve()).encode()).decode()[:16]


def _sessions_dir() -> Path:
    return get_token_path().parent / "upload_sessions"


def _sha256(data: bytes) -> bytes:
    return hashlib.sha256(data).hexdigest().encode()
