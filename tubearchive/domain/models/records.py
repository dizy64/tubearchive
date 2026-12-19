"""기록 조회용 불변 모델. 원본 이동 후에도 파일 시스템에 접근하지 않는다."""

from dataclasses import dataclass
from pathlib import Path

from tubearchive.domain.models.job import JobStatus


@dataclass(frozen=True, slots=True)
class _Record:
    """기존 열 이름 조회를 지원한다. 새 코드는 타입이 있는 속성을 사용한다."""

    def keys(self) -> list[str]:
        """dict(record)에서 모델 필드를 열 이름으로 사용한다."""
        return list(self.__dataclass_fields__)

    def __len__(self) -> int:
        return len(self.__dataclass_fields__)

    def __getitem__(self, column: str | int | slice) -> object:
        if isinstance(column, slice):
            return tuple(self[name] for name in self.keys()[column])
        if isinstance(column, int):
            column = self.keys()[column]
        elif column.isascii():
            column = column.lower()
        if column not in self.__dataclass_fields__:
            raise IndexError("No item with that key")
        value: object = getattr(self, column)
        if isinstance(value, Path):
            return str(value)
        if isinstance(value, JobStatus):
            return value.value
        if isinstance(value, bool):
            return int(value)
        return value


@dataclass(frozen=True, slots=True)
class VideoRecord(_Record):
    """영상 등록 정보. 이전 DB와 가져온 자료의 시각 및 메타데이터 원문을 보존한다."""

    id: int
    original_path: Path
    creation_time: str
    duration_seconds: float | None
    device_model: str | None
    is_portrait: bool | None
    metadata_json: str | None
    created_at: str | None
    phash: str | None = None


@dataclass(frozen=True, slots=True)
class ProcessedFingerprint:
    """과거에 병합한 원본의 영상 지문."""

    original_path: Path
    phash: str
    processed_at: str


@dataclass(frozen=True, slots=True)
class VideoReference(_Record):
    """촬영 기기를 재감지할 때 필요한 영상 식별 정보."""

    id: int
    original_path: Path


@dataclass(frozen=True, slots=True)
class ActiveTranscodingJob(_Record):
    """진행 중인 작업과 원본 경로."""

    id: int
    status: JobStatus
    progress_percent: int | None
    original_path: Path


@dataclass(frozen=True, slots=True)
class ArchiveHistory(_Record):
    """개별 원본의 아카이브 이력."""

    id: int
    video_id: int
    operation: str
    original_path: Path
    destination_path: Path | None
    archived_at: str | None


@dataclass(frozen=True, slots=True)
class ArchiveHistoryWithVideo(ArchiveHistory):
    """전체 이력의 LEFT JOIN에서만 영상 등록 경로가 일곱 번째 열로 추가된다."""

    video_original_path: Path | None
