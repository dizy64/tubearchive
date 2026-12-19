"""트랜스코딩 Resume 상태 관리.

중단된 트랜스코딩 작업을 이어서 처리할 수 있도록
진행률·임시 파일 경로를 DB에 저장하고, 재시작 시
이전 진행 위치를 계산하여 반환한다.
"""

import logging
import sqlite3
from pathlib import Path

from tubearchive.domain.models.job import JobStatus, TranscodingJob
from tubearchive.infra.db.repository import TranscodingJobRepository

logger = logging.getLogger(__name__)


class ResumeManager:
    """트랜스코딩 Resume 기능 관리자.

    ``Transcoder`` 내부에서 사용되며, DB의 ``transcoding_jobs`` 테이블을
    통해 작업 진행률을 추적한다. 중단 후 재실행 시 ``PROCESSING`` 상태의
    작업을 감지하여 이전 위치부터 이어서 처리한다.
    """

    def __init__(self, conn: sqlite3.Connection) -> None:
        """초기화."""
        self.conn = conn
        self.job_repo = TranscodingJobRepository(conn)

    def find_existing_result(self, video_id: int, path: Path) -> Path | None:
        """이미 처리 완료된 결과 파일을 찾는다. 없으면 None."""
        if not self.is_video_processed(video_id):
            return None

        jobs = self.job_repo.get_by_video_id(video_id)
        completed_job = next(
            (j for j in jobs if j.status == JobStatus.COMPLETED and j.temp_file_path),
            None,
        )

        # stream-copy는 병합 전에 원본 경로를 완료 기록으로 남긴다.
        # 이번 실행에서 변환이 필요하다면 그 원본을 재사용할 수 없다.
        if completed_job and completed_job.temp_file_path == path:
            return None

        # 파일이 실제 존재하면 스킵
        if completed_job and completed_job.temp_file_path and completed_job.temp_file_path.exists():
            logger.info(f"Video already processed: {path}")
            return completed_job.temp_file_path

        # DB에만 완료 기록이 남아있고 파일이 없으면 → merged로 전이
        if completed_job and completed_job.id is not None:
            logger.info(f"Completed but temp file gone, marking as merged: {path}")
            self.job_repo.update_status(completed_job.id, JobStatus.MERGED)

        return None

    def prepare_transcode(
        self, video_id: int, output_path: Path, duration: float
    ) -> tuple[int, float | None]:
        """기존 작업 상태에서 재개 지점을 읽고 이번 출력 경로와 시작 상태를 기록한다."""
        job_id = self.get_or_create_job(video_id)
        job = self.job_repo.get_by_id(job_id)
        if job is None:
            raise RuntimeError(f"Failed to create job for video {video_id}")

        seek_start = None
        if job.status == JobStatus.PROCESSING and job.progress_percent > 0:
            seek_start = self.calculate_resume_position(job, duration)
            logger.info("Resuming from %.2fs (%d%%)", seek_start, job.progress_percent)
        self.job_repo.mark_processing(job_id, output_path)
        return job_id, seek_start

    def save_progress(self, job_id: int, progress: int) -> None:
        """
        진행률 저장.

        Args:
            job_id: 작업 ID
            progress: 진행률 (0-100)
        """
        self.job_repo.update_progress(job_id, progress)

    def set_temp_file(self, job_id: int, temp_path: Path) -> None:
        """
        임시 파일 경로 설정.

        Args:
            job_id: 작업 ID
            temp_path: 임시 파일 경로
        """
        self.conn.execute(
            "UPDATE transcoding_jobs SET temp_file_path = ? WHERE id = ?",
            (str(temp_path), job_id),
        )
        self.conn.commit()

    def get_resumable_jobs(self) -> list[TranscodingJob]:
        """
        Resume 가능한 작업 조회.

        Returns:
            PROCESSING 상태이고 temp_file_path가 있는 작업 목록
        """
        return self.job_repo.get_resumable()

    def calculate_resume_position(self, job: TranscodingJob, total_duration: float) -> float:
        """
        Resume 시작 위치 계산.

        Args:
            job: 작업 객체
            total_duration: 영상 전체 길이 (초)

        Returns:
            시작 위치 (초)
        """
        return (job.progress_percent / 100.0) * total_duration

    def reset_job_for_retry(self, job_id: int) -> None:
        """
        재시도를 위해 작업 초기화.

        Args:
            job_id: 작업 ID
        """
        self.conn.execute(
            """
            UPDATE transcoding_jobs
            SET status = ?, progress_percent = 0,
                error_message = NULL, started_at = NULL, completed_at = NULL
            WHERE id = ?
            """,
            (JobStatus.PENDING.value, job_id),
        )
        self.conn.commit()

    def is_video_processed(self, video_id: int) -> bool:
        """
        영상 처리 완료 여부 확인.

        Args:
            video_id: 영상 ID

        Returns:
            completed 상태 작업이 있으면 True (merged는 제외)
        """
        cursor = self.conn.execute(
            "SELECT COUNT(*) FROM transcoding_jobs WHERE video_id = ? AND status = ?",
            (video_id, JobStatus.COMPLETED.value),
        )
        count: int = cursor.fetchone()[0]
        return count > 0

    def get_or_create_job(self, video_id: int) -> int:
        """
        기존 작업 반환 또는 새 작업 생성.

        PENDING/PROCESSING 상태 작업이 있으면 반환,
        없으면 새로 생성.

        Args:
            video_id: 영상 ID

        Returns:
            작업 ID
        """
        cursor = self.conn.execute(
            """
            SELECT id FROM transcoding_jobs
            WHERE video_id = ? AND status IN (?, ?)
            ORDER BY created_at DESC
            LIMIT 1
            """,
            (video_id, JobStatus.PENDING.value, JobStatus.PROCESSING.value),
        )
        row = cursor.fetchone()

        if row is not None:
            job_id: int = row[0]
            return job_id

        return self.job_repo.create(video_id)
