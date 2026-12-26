"""트랜스코딩 Resume 상태 관리.

중단된 트랜스코딩 작업을 이어서 처리할 수 있도록
완료된 변환본과 중단된 작업 기록을 구분한다.
"""

import hashlib
import logging
import sqlite3
import stat
from pathlib import Path
from warnings import deprecated

from tubearchive import __version__
from tubearchive.domain.models.job import JobStatus, TranscodingJob
from tubearchive.infra.db.repository import KEPT_RESULT_MARK, TranscodingJobRepository

logger = logging.getLogger(__name__)


def program_mark(package: Path) -> str:
    """프로그램이 업데이트되면 달라지는 표시를 만든다.

    변환 설정이 같아도 필터 구현이 바뀌면 결과가 다르다. 버전은 릴리스할 때만 올라가므로
    소스 내용도 함께 구분한다.
    """
    source = hashlib.sha256()
    for path in sorted(package.rglob("*.py")):
        source.update(path.read_bytes())
    return f" v{__version__}+{source.hexdigest()[:12]}"


# 요청한 효과를 모두 적용한 변환본의 상태 뒤에 붙인다.
# 실행 도중 프로그램을 업데이트해도 실행 중인 코드를 가리키도록 시작할 때 계산한다.
FINISHED_RESULT_MARK = program_mark(Path(__file__).parents[2])


def completed_file_state(path: Path) -> str:
    """의도적으로 짧게 편집한 결과도 재사용할 수 있도록 완료본 자체의 상태를 비교한다."""
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_size == 0:
        raise OSError(f"정상적인 변환 파일이 아닙니다: {path}")
    return f"{info.st_ino}:{info.st_size}:{info.st_mtime_ns}:{info.st_ctime_ns}"


class ResumeManager:
    """트랜스코딩 Resume 기능 관리자.

    ``Transcoder`` 내부에서 사용되며, DB의 ``transcoding_jobs`` 테이블을
    통해 작업 진행률을 추적한다. 중단 후 재실행 시 ``PROCESSING`` 상태의
    작업은 같은 ID로 해당 클립 전체를 다시 인코딩한다.
    """

    def __init__(self, conn: sqlite3.Connection, *, enabled: bool = True) -> None:
        """초기화."""
        self.enabled = enabled
        self.conn = conn
        self.job_repo = TranscodingJobRepository(conn)

    def find_existing_result(self, video_id: int, path: Path) -> tuple[Path, int] | None:
        """최신 작업의 변환본을 다시 쓸 수 있을 때만 경로와 작업 ID를 반환한다.

        병합하지 못한 완료본은 파일이 그대로이면 재시도에 쓴다. 병합까지 마친 작업은
        ``--keep-temp``로 남겼고, 같은 프로그램으로 요청한 효과를 모두 적용한 결과만 다시 쓴다.
        """
        if not self.enabled:
            return None
        job = self.job_repo.get_latest_by_video_id(video_id)
        if job is None or job.id is None:
            return None
        recorded = job.temp_file_state or ""
        kept = job.status == JobStatus.MERGED and recorded.endswith(KEPT_RESULT_MARK)
        if job.status != JobStatus.COMPLETED and not kept:
            return None

        # stream-copy는 병합 전에 원본 경로를 완료 기록으로 남긴다.
        # 이번 실행에서 변환이 필요하다면 그 원본을 재사용할 수 없다.
        if job.temp_file_path is None or job.temp_file_path == path:
            return None

        try:
            state = completed_file_state(job.temp_file_path)
        except FileNotFoundError:
            if not kept:
                logger.info("Completed but temp file gone, marking as merged: %s", path)
                self.job_repo.mark_merged_results([(job.id, job.temp_file_path)])
            return None
        except OSError as exc:
            logger.warning("임시 파일을 확인할 수 없어 다시 변환합니다: %s", exc)
            return None

        if kept:
            unchanged = recorded == state + FINISHED_RESULT_MARK + KEPT_RESULT_MARK
        else:
            # 병합에 실패한 뒤의 재시도에는 효과가 빠졌거나 업데이트 전에 만든 결과도 쓴다.
            unchanged = recorded.partition(" ")[0] == state
        if not unchanged:
            logger.info("완료 당시의 임시 파일이나 프로그램과 달라 다시 변환합니다: %s", path)
            return None
        return job.temp_file_path, job.id

    def record_preparation_failure(self, video_id: int, error: Exception) -> None:
        """출력 경로를 정하기 전에 실패한 작업도 재개 정책에 따라 기록한다."""
        try:
            with self.job_repo.transaction():
                job_id = self.get_or_create_job(video_id)
                self.job_repo.mark_failed(job_id, str(error))
        except sqlite3.Error:
            logger.exception("Could not record preparation failure for video %s", video_id)

    def prepare_transcode(self, video_id: int, output_path: Path) -> int:
        """완료되지 않은 클립은 첫 프레임부터 다시 인코딩한다."""
        with self.job_repo.transaction():
            job_id = self.get_or_create_job(video_id)
            # FFmpeg는 매번 새 파일을 쓴다. 진행률로 seek하면 앞부분이 영구히 누락된다.
            self.job_repo.mark_processing(job_id, output_path)
            return job_id

    def save_progress(
        self, job_id: int, progress: int, *, expected_path: Path | None = None
    ) -> None:
        """
        진행률 저장.

        Args:
            job_id: 작업 ID
            progress: 진행률 (0-100)
            expected_path: 이번 실행에서 사용하는 변환 경로
        """
        self.job_repo.update_progress(job_id, progress, expected_path=expected_path)

    def set_temp_file(self, job_id: int, temp_path: Path) -> None:
        """
        임시 파일 경로 설정.

        Args:
            job_id: 작업 ID
            temp_path: 임시 파일 경로
        """
        self.job_repo.set_temp_file(job_id, temp_path)

    def get_resumable_jobs(self) -> list[TranscodingJob]:
        """
        Resume 가능한 작업 조회.

        Returns:
            PROCESSING 상태이고 temp_file_path가 있는 작업 목록
        """
        return self.job_repo.get_resumable()

    @deprecated("재개 시 prepare_transcode()로 클립 전체를 다시 변환하세요.", category=None)
    def calculate_resume_position(self, job: TranscodingJob, total_duration: float) -> float:
        """
        진행률에 해당하는 시각을 계산한다. 새 파일의 시작 위치로 사용하지 않는다.

        Args:
            job: 작업 객체
            total_duration: 영상 전체 길이 (초)

        Returns:
            진행률에 해당하는 시각 (초)
        """
        return (job.progress_percent / 100.0) * total_duration

    def reset_job_for_retry(self, job_id: int) -> None:
        """
        재시도를 위해 작업 초기화.

        Args:
            job_id: 작업 ID
        """
        self.job_repo.reset_job_for_retry(job_id)

    @deprecated("변환본을 재사용할 수 있는지는 find_existing_result()로 확인하세요.", category=None)
    def is_video_processed(self, video_id: int) -> bool:
        """이전 호출 호환용. 최신 작업의 상태만 확인하며 변환본의 존재를 보장하지 않는다."""
        job = self.job_repo.get_latest_by_video_id(video_id)
        return job is not None and job.status == JobStatus.COMPLETED

    def get_or_create_job(self, video_id: int) -> int:
        """최신 작업이 대기 또는 진행 중일 때만 같은 ID로 재시작한다."""
        if self.enabled:
            job = self.job_repo.get_latest_by_video_id(video_id)
            if (
                job is not None
                and job.id is not None
                and job.status in (JobStatus.PENDING, JobStatus.PROCESSING)
            ):
                return job.id
        return self.job_repo.create(video_id)
