"""데이터베이스 CRUD 리포지토리.

SQLite DB 위의 영상·트랜스코딩·병합·분할·프로젝트 작업 정보를 조회·생성·수정·삭제한다.

리포지토리 클래스:
    - :class:`VideoRepository`: 원본 영상 메타데이터
    - :class:`TranscodingJobRepository`: 트랜스코딩 작업 상태·진행률
    - :class:`MergeJobRepository`: 병합 작업 이력·YouTube 업로드 정보
    - :class:`SplitJobRepository`: 영상 분할 작업 이력
    - :class:`ArchiveHistoryRepository`: 원본 이동·삭제 이력
    - :class:`BackupHistoryRepository`: 백업 이력
    - :class:`ProjectRepository`: 프로젝트 관리 (다대다 merge_job 관계)
"""

import json
import logging
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Literal
from warnings import deprecated

from tubearchive.domain.models.job import (
    BackupHistory,
    JobStatus,
    MergeJob,
    Project,
    ProjectDetail,
    ProjectSummary,
    SplitJob,
    TranscodingJob,
)
from tubearchive.domain.models.records import (
    ActiveTranscodingJob,
    ArchiveHistory,
    ArchiveHistoryWithVideo,
    ProcessedFingerprint,
    VideoRecord,
    VideoReference,
)
from tubearchive.domain.models.video import VideoFile, VideoMetadata
from tubearchive.infra.db.base import BaseRepository, transactional

logger = logging.getLogger(__name__)

# 병합을 마친 뒤에도 --keep-temp로 남겨 둔 변환본의 파일 상태 뒤에 붙인다.
KEPT_RESULT_MARK = " kept"


class VideoRepository(BaseRepository[VideoRecord]):
    """``videos`` 테이블 CRUD 저장소.

    원본 영상 파일의 경로·생성 시간·메타데이터를 저장하고 조회한다.
    """

    _table = "videos"
    _order_by = "creation_time"

    @transactional
    def create(self, video: VideoFile, metadata: VideoMetadata) -> int:
        """
        영상 정보 삽입.

        Args:
            video: VideoFile 객체
            metadata: VideoMetadata 객체

        Returns:
            삽입된 video_id
        """
        metadata_json = json.dumps(
            {
                "width": metadata.width,
                "height": metadata.height,
                "fps": metadata.fps,
                "codec": metadata.codec,
                "pixel_format": metadata.pixel_format,
                "is_vfr": metadata.is_vfr,
                "color_space": metadata.color_space,
                "color_transfer": metadata.color_transfer,
                "color_primaries": metadata.color_primaries,
                "color_range": metadata.color_range,
            }
        )

        cursor = self.conn.execute(
            """
            INSERT INTO videos (
                original_path, creation_time, duration_seconds,
                device_model, is_portrait, metadata_json
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                str(video.path),
                video.creation_time.isoformat(),
                metadata.duration_seconds,
                metadata.device_model,
                1 if metadata.is_portrait else 0,
                metadata_json,
            ),
        )
        return self._created_id(cursor)

    insert = create

    def get_by_id(self, video_id: int) -> VideoRecord | None:
        return super().get_by_id(video_id)

    def get_by_path(self, path: Path) -> VideoRecord | None:
        """경로로 영상 조회."""
        cursor = self.conn.execute(
            "SELECT * FROM videos WHERE original_path = ?",
            (str(path),),
        )
        row = cursor.fetchone()
        return self._row_to_entity(row) if row is not None else None

    def _row_to_entity(self, row: sqlite3.Row) -> VideoRecord:
        return VideoRecord(
            id=row["id"],
            original_path=Path(row["original_path"]),
            creation_time=row["creation_time"],
            duration_seconds=row["duration_seconds"],
            device_model=row["device_model"],
            is_portrait=bool(row["is_portrait"]) if row["is_portrait"] is not None else None,
            metadata_json=row["metadata_json"],
            created_at=row["created_at"],
            phash=row["phash"] if "phash" in row.keys() else None,  # noqa: SIM118 - SQLite Row는 값을 비교한다
        )

    def processed_fingerprints(self) -> list[ProcessedFingerprint]:
        """읽기 전용 조회는 이전 버전 DB도 변경 없이 열 수 있다."""
        if "phash" not in {row[1] for row in self.conn.execute("PRAGMA table_info(videos)")}:
            return []
        rows = self.conn.execute(
            """
            SELECT v.original_path, v.phash, MAX(t.completed_at) AS processed_at
            FROM videos v JOIN transcoding_jobs t ON t.video_id = v.id
            WHERE v.phash IS NOT NULL AND t.status = 'merged' AND t.completed_at IS NOT NULL
            GROUP BY v.id ORDER BY processed_at DESC, v.id DESC
            """
        )
        return [ProcessedFingerprint(Path(row[0]), row[1], row[2]) for row in rows]

    def get_stats(self, period: str | None = None) -> dict[str, object]:
        """영상 통계를 집계한다.

        Args:
            period: 기간 필터 (LIKE 패턴, 예: ``'2026-01'``). None이면 전체.

        Returns:
            ``total``, ``total_duration``, ``devices`` 키를 가진 딕셔너리.
        """
        where = ""
        params: list[str] = []
        if period:
            where = "WHERE creation_time LIKE ?"
            params.append(f"{period}%")

        row = self.conn.execute(
            "SELECT COUNT(*) as cnt, COALESCE(SUM(duration_seconds), 0) as dur"
            f" FROM videos {where}",
            params,
        ).fetchone()

        device_rows = self.conn.execute(
            f"""SELECT COALESCE(device_model, '미상') as device, COUNT(*) as cnt
                FROM videos {where}
                GROUP BY COALESCE(device_model, '미상')
                ORDER BY cnt DESC""",
            params,
        ).fetchall()

        return {
            "total": int(row["cnt"]),
            "total_duration": float(row["dur"]),
            "devices": [(r["device"], int(r["cnt"])) for r in device_rows],
        }

    def get_missing_device_model(self, include_heuristic: bool = False) -> list[VideoReference]:
        """device_model이 비어 있거나 재감지가 필요한 영상 목록을 반환한다.

        Args:
            include_heuristic: True이면 파일명 휴리스틱으로 채운 값(``"Nikon"``)과
                정규화 전 Apple 접두사 값(``"Apple iPhone..."``)도 포함한다.
        """
        if include_heuristic:
            cursor = self.conn.execute(
                "SELECT id, original_path FROM videos"
                " WHERE device_model IS NULL OR device_model = ''"
                "    OR device_model = 'Nikon'"
                "    OR device_model LIKE 'Apple iPhone%'"
                " ORDER BY id"
            )
        else:
            cursor = self.conn.execute(
                "SELECT id, original_path FROM videos"
                " WHERE device_model IS NULL OR device_model = ''"
                " ORDER BY id"
            )
        return [VideoReference(row["id"], Path(row["original_path"])) for row in cursor]

    @transactional
    def update_device_model(self, video_id: int, device_model: str) -> None:
        """영상의 device_model을 갱신한다."""
        self.conn.execute(
            "UPDATE videos SET device_model = ? WHERE id = ?",
            (device_model, video_id),
        )

    def delete_by_ids(self, video_ids: list[int]) -> int:
        """여러 영상을 ID 목록으로 일괄 삭제한다.

        Args:
            video_ids: 삭제할 영상 ID 목록

        Returns:
            삭제된 행 수
        """
        return self._delete_matching("id", video_ids)


class TranscodingJobRepository(BaseRepository[TranscodingJob]):
    """``transcoding_jobs`` 테이블 CRUD 저장소.

    작업 생성·상태 변경·진행률 갱신·Resume 가능 작업 조회를 제공한다.
    """

    _table = "transcoding_jobs"
    _order_by = "created_at DESC, id DESC"

    @transactional
    def create(self, video_id: int) -> int:
        """
        작업 생성.

        Args:
            video_id: 영상 ID

        Returns:
            생성된 job_id
        """
        cursor = self.conn.execute(
            "INSERT INTO transcoding_jobs (video_id) VALUES (?)",
            (video_id,),
        )
        return self._created_id(cursor)

    def get_by_id(self, job_id: int) -> TranscodingJob | None:
        return super().get_by_id(job_id)

    def get_by_video_id(self, video_id: int) -> list[TranscodingJob]:
        """영상의 작업을 최신순으로 조회한다. 같은 초에 생성된 작업은 큰 ID가 먼저다."""
        cursor = self.conn.execute(
            "SELECT * FROM transcoding_jobs WHERE video_id = ? ORDER BY created_at DESC, id DESC",
            (video_id,),
        )
        return [self._row_to_entity(row) for row in cursor]

    def get_latest_by_video_id(self, video_id: int) -> TranscodingJob | None:
        """상태를 거르기 전에 최신 작업을 정해 이전 실행으로 되돌아가지 않는다."""
        row = self.conn.execute(
            "SELECT * FROM transcoding_jobs WHERE video_id = ? "
            "ORDER BY created_at DESC, id DESC LIMIT 1",
            (video_id,),
        ).fetchone()
        return self._row_to_entity(row) if row is not None else None

    def get_incomplete_jobs(self) -> list[TranscodingJob]:
        """미완료(processing) 작업 조회."""
        cursor = self.conn.execute(
            "SELECT * FROM transcoding_jobs WHERE status = ? ORDER BY started_at",
            (JobStatus.PROCESSING.value,),
        )
        return [self._row_to_entity(row) for row in cursor]

    def get_resumable(self) -> list[TranscodingJob]:
        """Resume 가능한 작업 조회 (processing 상태이고 temp_file_path 존재)."""
        cursor = self.conn.execute(
            """
            SELECT * FROM transcoding_jobs
            WHERE status = ? AND temp_file_path IS NOT NULL
            ORDER BY started_at
            """,
            (JobStatus.PROCESSING.value,),
        )
        return [self._row_to_entity(row) for row in cursor]

    @transactional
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

    @transactional
    def mark_processing(self, job_id: int, output_path: Path) -> None:
        """재개 시 이전 경로를 참조하지 않도록 작업 시작과 임시 경로를 함께 저장한다."""
        cursor = self.conn.execute(
            """
            UPDATE transcoding_jobs
            SET status = ?, started_at = ?, temp_file_path = ?, progress_percent = 0
            WHERE id = ? AND status IN (?, ?)
            """,
            (
                JobStatus.PROCESSING.value,
                datetime.now().isoformat(),
                str(output_path),
                job_id,
                JobStatus.PENDING.value,
                JobStatus.PROCESSING.value,
            ),
        )
        if cursor.rowcount != 1:
            raise RuntimeError(f"Cannot start missing or finished transcoding job {job_id}")

    @transactional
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

    @transactional
    def update_status(self, job_id: int, status: JobStatus) -> None:
        """상태 업데이트."""
        now = datetime.now().isoformat()

        if status == JobStatus.PROCESSING:
            self.conn.execute(
                "UPDATE transcoding_jobs SET status = ?, started_at = ? WHERE id = ?",
                (status.value, now, job_id),
            )
        elif status == JobStatus.COMPLETED:
            self.conn.execute(
                "UPDATE transcoding_jobs SET status = ?, completed_at = ? WHERE id = ?",
                (status.value, now, job_id),
            )
        else:
            self.conn.execute(
                "UPDATE transcoding_jobs SET status = ? WHERE id = ?",
                (status.value, job_id),
            )

    @transactional
    def update_progress(
        self, job_id: int, progress: int, *, expected_path: Path | None = None
    ) -> None:
        """현재 실행의 경로가 바뀌었다면 늦게 도착한 진행률을 무시한다."""
        path = str(expected_path) if expected_path is not None else None
        self.conn.execute(
            """
            UPDATE transcoding_jobs SET progress_percent = ?
            WHERE id = ? AND (? IS NULL OR (status = ? AND temp_file_path = ?))
            """,
            (progress, job_id, path, JobStatus.PROCESSING.value, path),
        )

    @transactional
    def mark_completed(
        self,
        job_id: int,
        output_path: Path,
        *,
        require_current: bool = False,
        temp_file_state: str | None = None,
    ) -> None:
        """인코딩 결과는 해당 경로에서 처리 중일 때만 확정한다. 원본 복사는 바로 완료한다."""
        path = str(output_path)
        cursor = self.conn.execute(
            """
            UPDATE transcoding_jobs
            SET status = ?, progress_percent = 100,
                temp_file_path = ?, temp_file_state = ?, completed_at = ?
            WHERE id = ? AND (? = 0 OR (status = ? AND temp_file_path = ?))
            """,
            (
                JobStatus.COMPLETED.value,
                path,
                temp_file_state,
                datetime.now().isoformat(),
                job_id,
                require_current,
                JobStatus.PROCESSING.value,
                path,
            ),
        )
        if cursor.rowcount != 1:
            raise RuntimeError(f"Transcoding job {job_id} was superseded or removed")

    @transactional
    def mark_failed(
        self, job_id: int, error_message: str, *, expected_path: Path | None = None
    ) -> None:
        """출력 경로를 지정하면 해당 경로에서 처리 중인 작업만 실패로 기록한다."""
        path = str(expected_path) if expected_path is not None else None
        # 파일 시스템에서 복원한 비 UTF-8 바이트도 SQLite TEXT로 기록할 수 있게 한다.
        error_message = error_message.encode("utf-8", errors="backslashreplace").decode("utf-8")
        self.conn.execute(
            """
            UPDATE transcoding_jobs
            SET status = ?, error_message = ?, completed_at = ?
            WHERE id = ? AND (? IS NULL OR (status = ? AND temp_file_path = ?))
            """,
            (
                JobStatus.FAILED.value,
                error_message,
                datetime.now().isoformat(),
                job_id,
                path,
                JobStatus.PROCESSING.value,
                path,
            ),
        )

    @transactional
    def mark_merged(self, job_id: int) -> None:
        """병합 완료 후 상태 업데이트 (임시 파일 정리됨)."""
        self.conn.execute(
            "UPDATE transcoding_jobs SET status = ? WHERE id = ?",
            (JobStatus.MERGED.value, job_id),
        )

    def delete_by_video_ids(self, video_ids: list[int]) -> int:
        """여러 영상의 트랜스코딩 작업을 video_id 목록으로 일괄 삭제한다.

        Args:
            video_ids: 삭제 대상 영상 ID 목록

        Returns:
            삭제된 행 수
        """
        return self._delete_matching("video_id", video_ids)

    def get_active_with_paths(self, limit: int = 10) -> list[ActiveTranscodingJob]:
        """진행 중(pending/processing) 트랜스코딩 작업과 원본 영상 경로를 함께 조회한다.

        ``cmd_status`` 등 현황 표시에 사용된다. ``videos`` 테이블과 JOIN하여
        원본 파일 경로(``original_path``)를 포함한다.

        Args:
            limit: 최대 조회 건수 (기본 10)

        Returns:
            작업 ID, 상태, 진행률과 원본 경로를 담은 목록
        """
        cursor = self.conn.execute(
            """
            SELECT tj.id, tj.status, tj.progress_percent, v.original_path
            FROM transcoding_jobs tj
            JOIN videos v ON tj.video_id = v.id
            WHERE tj.status IN ('pending', 'processing')
            ORDER BY tj.created_at DESC
            LIMIT ?
            """,
            (limit,),
        )
        return [
            ActiveTranscodingJob(
                id=row["id"],
                status=JobStatus(row["status"]),
                progress_percent=row["progress_percent"],
                original_path=Path(row["original_path"]),
            )
            for row in cursor
        ]

    def mark_merged_results(
        self,
        results: list[tuple[int, Path]],
        *,
        fingerprints: dict[int, str] | None = None,
        kept: bool = False,
    ) -> int:
        """작업과 출력 경로가 모두 일치할 때만 상태와 해당 원본의 지문을 함께 확정한다.

        ``kept``는 이번에 병합 완료로 바뀌는 변환본에 남겨 두었다는 표시를 붙인다.
        남겨 둔 변환본을 다시 병합한 작업은 이미 병합 완료이므로 지문만 갱신한다.
        """
        if not results:
            return 0
        count = 0
        with self.transaction():
            for job_id, path in results:
                cursor = self.conn.execute(
                    """
                    UPDATE transcoding_jobs
                    SET status = ?, temp_file_state =
                        CASE status WHEN ? THEN temp_file_state || ? ELSE temp_file_state END
                    WHERE id = ? AND temp_file_path = ? AND status IN (?, ?)
                    """,
                    (
                        JobStatus.MERGED.value,
                        JobStatus.COMPLETED.value,
                        KEPT_RESULT_MARK if kept else "",
                        job_id,
                        str(path),
                        JobStatus.COMPLETED.value,
                        # 지문을 확정할 때는 이번 실행이 끝낸 작업인지 확인해야 한다.
                        (JobStatus.MERGED if fingerprints is None else JobStatus.COMPLETED).value,
                    ),
                )
                if not cursor.rowcount:
                    continue
                count += 1
                # 경로가 재사용될 수 있어 지문 없이 다시 처리하면 예전 지문을 무효화한다.
                phash = fingerprints.get(job_id) if fingerprints else None
                self.conn.execute(
                    "UPDATE videos SET phash = ? "
                    "WHERE id = (SELECT video_id FROM transcoding_jobs WHERE id = ?) "
                    "AND phash IS NOT ?",
                    (phash, job_id, phash),
                )
        return count

    @deprecated("병합한 작업 ID와 경로를 mark_merged_results()에 전달하세요.", category=None)
    def mark_merged_by_video_ids(self, video_ids: list[int]) -> int:
        """
        이전 호출 호환용. 같은 영상의 모든 완료 기록을 바꾸므로 병합에 사용하지 않는다.

        Args:
            video_ids: 영상 ID 목록

        Returns:
            업데이트된 행 수
        """
        if not video_ids:
            return 0
        placeholders = ",".join("?" * len(video_ids))
        with self.transaction():
            cursor = self.conn.execute(
                f"UPDATE transcoding_jobs SET status = ? "
                f"WHERE video_id IN ({placeholders}) AND status = ?",
                [JobStatus.MERGED.value, *video_ids, JobStatus.COMPLETED.value],
            )
        return cursor.rowcount

    def get_stats(self, period: str | None = None) -> dict[str, object]:
        """트랜스코딩 작업 통계를 집계한다.

        Args:
            period: 기간 필터 (LIKE 패턴). None이면 전체.

        Returns:
            ``status_counts``, ``avg_encoding_speed`` 키를 가진 딕셔너리.
        """
        where = ""
        params: list[str] = []
        if period:
            where = "WHERE tj.created_at LIKE ?"
            params.append(f"{period}%")

        status_rows = self.conn.execute(
            f"""SELECT tj.status, COUNT(*) as cnt
                FROM transcoding_jobs tj {where}
                GROUP BY tj.status""",
            params,
        ).fetchall()
        status_counts = {r["status"]: int(r["cnt"]) for r in status_rows}

        # 성공한 작업만 대상으로 인코딩 속도를 집계한다.
        # failed 작업도 completed_at이 설정되므로 제외하지 않으면
        # 평균 속도가 왜곡될 수 있다.
        speed_where = (
            "WHERE tj.started_at IS NOT NULL"
            " AND tj.completed_at IS NOT NULL"
            " AND tj.status IN ('completed', 'merged')"
            " AND v.duration_seconds > 0"
            " AND julianday(tj.completed_at)"
            " > julianday(tj.started_at)"
        )
        speed_params: list[str] = []
        if period:
            speed_where += " AND tj.created_at LIKE ?"
            speed_params.append(f"{period}%")

        # 인코딩 속도 = 영상 길이(초) / 실제 처리 시간(초)
        # julianday 차이(일) * 86400 = 초 변환
        # MAX(…, 0.001) → 거의 즉시 완료된 경우 0 나누기 방지
        # 결과: 2.5 = 재생 시간 대비 2.5배속으로 인코딩됨
        speed_row = self.conn.execute(
            f"""SELECT AVG(
                    v.duration_seconds /
                    MAX((julianday(tj.completed_at) - julianday(tj.started_at)) * 86400, 0.001)
                ) as avg_speed
                FROM transcoding_jobs tj
                JOIN videos v ON tj.video_id = v.id
                {speed_where}""",
            speed_params,
        ).fetchone()
        avg_speed = float(speed_row["avg_speed"]) if speed_row["avg_speed"] else None

        return {
            "status_counts": status_counts,
            "avg_encoding_speed": avg_speed,
        }

    def _row_to_entity(self, row: sqlite3.Row) -> TranscodingJob:
        """Row를 TranscodingJob으로 변환."""
        return TranscodingJob(
            id=row["id"],
            video_id=row["video_id"],
            temp_file_path=Path(row["temp_file_path"]) if row["temp_file_path"] else None,
            temp_file_state=row["temp_file_state"] if "temp_file_state" in row.keys() else None,  # noqa: SIM118 - SQLite Row는 값을 비교한다
            status=JobStatus(row["status"]),
            progress_percent=row["progress_percent"],
            started_at=(datetime.fromisoformat(row["started_at"]) if row["started_at"] else None),
            completed_at=(
                datetime.fromisoformat(row["completed_at"]) if row["completed_at"] else None
            ),
            error_message=row["error_message"],
        )


def _refresh_project_dates(conn: sqlite3.Connection, project_ids: list[int]) -> None:
    """연결을 바꾼 트랜잭션 안에서 영향을 받는 프로젝트만 한 번에 갱신한다."""
    if not project_ids:
        return
    placeholders = ",".join("?" * len(project_ids))
    cursor = conn.execute(
        f"""UPDATE projects
            SET (date_range_start, date_range_end) = (
                SELECT NULLIF(MIN(m.date), ''),
                       CASE WHEN MIN(m.date) <> '' THEN MAX(m.date) END
                FROM project_merge_jobs pmj
                JOIN merge_jobs m ON m.id = pmj.merge_job_id
                WHERE pmj.project_id = projects.id
            ), updated_at = ?
            WHERE id IN ({placeholders})""",
        (datetime.now().isoformat(), *project_ids),
    )
    if cursor.rowcount != len(project_ids):
        raise RuntimeError("프로젝트 날짜 범위를 갱신하지 못했습니다")


class MergeJobRepository(BaseRepository[MergeJob]):
    """``merge_jobs`` 테이블 CRUD 저장소.

    병합 이력·YouTube 업로드 상태·요약 마크다운을 저장하고 조회한다.
    """

    _table = "merge_jobs"
    _order_by = "created_at DESC"

    @transactional
    def create(
        self,
        output_path: Path,
        video_ids: list[int],
        title: str | None = None,
        date: str | None = None,
        total_duration_seconds: float | None = None,
        total_size_bytes: int | None = None,
        clips_info_json: str | None = None,
        summary_markdown: str | None = None,
    ) -> int:
        """
        병합 작업 생성.

        Args:
            output_path: 출력 파일 경로
            video_ids: 포함된 영상 ID 목록
            title: 제목 (디렉토리명에서 추출)
            date: 날짜 (YYYY-MM-DD)
            total_duration_seconds: 총 재생 시간 (초)
            total_size_bytes: 총 파일 크기 (바이트)
            clips_info_json: 클립 정보 JSON
            summary_markdown: 마크다운 형식 요약 콘텐츠

        Returns:
            생성된 job_id
        """
        cursor = self.conn.execute(
            """
            INSERT INTO merge_jobs (
                output_path, video_ids, title, date,
                total_duration_seconds, total_size_bytes,
                clips_info_json, summary_markdown
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                str(output_path),
                json.dumps(video_ids),
                title,
                date,
                total_duration_seconds,
                total_size_bytes,
                clips_info_json,
                summary_markdown,
            ),
        )
        return self._created_id(cursor)

    def get_by_id(self, job_id: int) -> MergeJob | None:
        return super().get_by_id(job_id)

    def get_latest(self) -> MergeJob | None:
        """최신 작업 조회."""
        cursor = self.conn.execute("SELECT * FROM merge_jobs ORDER BY created_at DESC LIMIT 1")
        row = cursor.fetchone()
        if row is None:
            return None
        return self._row_to_entity(row)

    @transactional
    def update_status(self, job_id: int, status: JobStatus) -> None:
        """상태 업데이트."""
        self.conn.execute(
            "UPDATE merge_jobs SET status = ? WHERE id = ?",
            (status.value, job_id),
        )

    @transactional
    def update_youtube_id(self, job_id: int, youtube_id: str) -> None:
        """YouTube ID 업데이트 및 상태를 completed로 변경."""
        self.conn.execute(
            "UPDATE merge_jobs SET youtube_id = ?, status = ? WHERE id = ?",
            (youtube_id, JobStatus.COMPLETED.value, job_id),
        )

    @transactional
    def clear_youtube_id(self, job_id: int) -> None:
        """YouTube ID 초기화 (다시 업로드 가능하도록)."""
        self.conn.execute(
            "UPDATE merge_jobs SET youtube_id = NULL WHERE id = ?",
            (job_id,),
        )

    def get_uploaded(self) -> list[MergeJob]:
        """업로드 완료된 작업만 조회."""
        cursor = self.conn.execute(
            "SELECT * FROM merge_jobs WHERE youtube_id IS NOT NULL ORDER BY created_at DESC"
        )
        return [self._row_to_entity(row) for row in cursor]

    def get_by_output_path(self, output_path: Path) -> MergeJob | None:
        """출력 파일 경로로 병합 작업을 조회한다.

        같은 경로에 여러 레코드가 있으면 가장 최근 것을 반환한다.

        Args:
            output_path: 출력 파일 경로

        Returns:
            ``MergeJob`` 또는 해당 경로의 레코드가 없으면 ``None``
        """
        cursor = self.conn.execute(
            "SELECT * FROM merge_jobs WHERE output_path = ? "
            "ORDER BY created_at DESC, id DESC LIMIT 1",
            (str(output_path),),
        )
        row = cursor.fetchone()
        if row is None:
            return None
        return self._row_to_entity(row)

    def get_recent(self, limit: int = 10) -> list[MergeJob]:
        """최근 병합 작업을 지정 개수만큼 조회한다.

        Args:
            limit: 최대 조회 건수 (기본 10)

        Returns:
            최신순 ``MergeJob`` 목록
        """
        cursor = self.conn.execute(
            "SELECT * FROM merge_jobs ORDER BY created_at DESC LIMIT ?",
            (limit,),
        )
        return [self._row_to_entity(row) for row in cursor]

    def count_uploaded(self) -> int:
        """YouTube 업로드 완료된 병합 작업 수를 반환한다."""
        cursor = self.conn.execute(
            "SELECT COUNT(*) as cnt FROM merge_jobs WHERE youtube_id IS NOT NULL"
        )
        return int(cursor.fetchone()["cnt"])

    def get_stats(self, period: str | None = None) -> dict[str, object]:
        """병합 작업 통계를 집계한다.

        Args:
            period: 기간 필터 (LIKE 패턴). None이면 전체.

        Returns:
            ``total``, ``completed``, ``failed``, ``uploaded``,
            ``total_size_bytes``, ``total_duration`` 키를 가진 딕셔너리.
        """
        where = ""
        params: list[str] = []
        if period:
            where = "WHERE created_at LIKE ?"
            params.append(f"{period}%")

        row = self.conn.execute(
            f"""SELECT
                    COUNT(*) as total,
                    COALESCE(SUM(
                        CASE WHEN status = 'completed' THEN 1 ELSE 0 END
                    ), 0) as completed,
                    COALESCE(SUM(
                        CASE WHEN status = 'failed' THEN 1 ELSE 0 END
                    ), 0) as failed,
                    COALESCE(SUM(
                        CASE WHEN youtube_id IS NOT NULL THEN 1 ELSE 0 END
                    ), 0) as uploaded,
                    COALESCE(SUM(total_size_bytes), 0) as total_size,
                    COALESCE(SUM(total_duration_seconds), 0) as total_dur
                FROM merge_jobs {where}""",
            params,
        ).fetchone()

        return {
            "total": int(row["total"]),
            "completed": int(row["completed"]),
            "failed": int(row["failed"]),
            "uploaded": int(row["uploaded"]),
            "total_size_bytes": int(row["total_size"]),
            "total_duration": float(row["total_dur"]),
        }

    def data_version(self) -> int:
        """같은 연결에서 두 시점 사이에 다른 연결의 커밋이 있었는지 비교할 값."""
        return int(self.conn.execute("PRAGMA data_version").fetchone()[0])

    def delete(self, job_id: int) -> int:
        return self._delete_jobs("id", job_id)

    def delete_by_output_path(self, output_path: Path) -> int:
        """출력 경로로 병합 작업 삭제. 삭제된 행 수 반환."""
        return self._delete_jobs("output_path", str(output_path))

    @transactional
    def _delete_jobs(self, column: Literal["id", "output_path"], value: int | str) -> int:
        # 연결이 CASCADE로 사라지기 전에 날짜를 다시 계산할 프로젝트를 찾는다.
        rows = self.conn.execute(
            f"""SELECT DISTINCT pmj.project_id
                FROM project_merge_jobs pmj
                JOIN projects p ON p.id = pmj.project_id
                JOIN merge_jobs m ON pmj.merge_job_id = m.id
                WHERE m.{column} = ?""",
            (value,),
        )
        project_ids = [row["project_id"] for row in rows]
        deleted = self._delete_matching(column, [value])
        _refresh_project_dates(self.conn, project_ids)
        return deleted

    @staticmethod
    def _row_to_entity(row: sqlite3.Row) -> MergeJob:
        """Row를 MergeJob으로 변환."""
        return MergeJob(
            id=row["id"],
            output_path=Path(row["output_path"]),
            video_ids=json.loads(row["video_ids"]),
            status=JobStatus(row["status"]),
            youtube_id=row["youtube_id"],
            created_at=datetime.fromisoformat(row["created_at"]),
            title=row["title"],
            date=row["date"],
            total_duration_seconds=row["total_duration_seconds"],
            total_size_bytes=row["total_size_bytes"],
            clips_info_json=row["clips_info_json"],
            summary_markdown=row["summary_markdown"],
        )


class SplitJobRepository(BaseRepository[SplitJob]):
    """영상 분할 작업 리포지토리.

    ``split_jobs`` 테이블을 관리한다.
    """

    _table = "split_jobs"

    @transactional
    def create(
        self,
        merge_job_id: int,
        split_criterion: str,
        split_value: str,
        output_files: list[Path],
        status: JobStatus = JobStatus.COMPLETED,
    ) -> int:
        """분할 작업 생성.

        Args:
            merge_job_id: 원본 merge_job의 ID
            split_criterion: 분할 기준 (``duration`` 또는 ``size``)
            split_value: 분할 값 문자열 (예: ``1h``, ``10G``)
            output_files: 분할된 출력 파일 경로 목록
            status: 초기 상태 (기본: COMPLETED)

        Returns:
            생성된 split_job ID
        """
        output_json = json.dumps([str(p) for p in output_files])
        cursor = self.conn.execute(
            """INSERT INTO split_jobs
               (merge_job_id, split_criterion, split_value, output_files, status)
               VALUES (?, ?, ?, ?, ?)""",
            (merge_job_id, split_criterion, split_value, output_json, status.value),
        )
        return self._created_id(cursor)

    def get_by_id(self, job_id: int) -> SplitJob | None:
        return super().get_by_id(job_id)

    def get_by_merge_job_id(self, merge_job_id: int) -> list[SplitJob]:
        """merge_job_id로 분할 작업 목록 조회."""
        cursor = self.conn.execute(
            "SELECT * FROM split_jobs WHERE merge_job_id = ? ORDER BY id",
            (merge_job_id,),
        )
        return [self._row_to_entity(row) for row in cursor]

    @transactional
    def update_status(self, job_id: int, status: JobStatus) -> None:
        """분할 작업 상태 업데이트."""
        self.conn.execute(
            "UPDATE split_jobs SET status = ? WHERE id = ?",
            (status.value, job_id),
        )

    @transactional
    def append_youtube_id(self, job_id: int, youtube_id: str) -> None:
        """분할 작업에 YouTube 영상 ID를 추가한다.

        파트별 업로드 완료 시 호출하여 youtube_ids JSON 배열에 누적.

        Args:
            job_id: split_job ID
            youtube_id: 업로드된 YouTube 영상 ID
        """
        row = self.conn.execute(
            "SELECT youtube_ids FROM split_jobs WHERE id = ?", (job_id,)
        ).fetchone()
        if row is None:
            return
        try:
            ids = json.loads(row["youtube_ids"]) if row["youtube_ids"] else []
        except json.JSONDecodeError, TypeError:
            ids = []
        ids.append(youtube_id)
        self.conn.execute(
            "UPDATE split_jobs SET youtube_ids = ? WHERE id = ?",
            (json.dumps(ids), job_id),
        )

    def delete(self, job_id: int) -> int:
        return super().delete(job_id)

    def _row_to_entity(self, row: sqlite3.Row) -> SplitJob:
        """Row를 SplitJob으로 변환."""
        try:
            output_files = [Path(p) for p in json.loads(row["output_files"])]
        except json.JSONDecodeError, TypeError:
            logger.warning(f"Failed to parse output_files for split_job {row['id']}")
            output_files = []
        try:
            youtube_ids = json.loads(row["youtube_ids"]) if row["youtube_ids"] else []
        except json.JSONDecodeError, TypeError:
            youtube_ids = []
        return SplitJob(
            id=row["id"],
            merge_job_id=row["merge_job_id"],
            split_criterion=row["split_criterion"],
            split_value=row["split_value"],
            output_files=output_files,
            status=JobStatus(row["status"]),
            created_at=datetime.fromisoformat(row["created_at"]),
            youtube_ids=youtube_ids,
            error_message=row["error_message"],
        )


class ArchiveHistoryRepository(BaseRepository[ArchiveHistory]):
    """``archive_history`` 테이블 CRUD 저장소.

    원본 파일의 이동/삭제 이력을 조회·기록한다.
    """

    _table = "archive_history"
    _order_by = "archived_at DESC"

    @transactional
    def create(
        self,
        video_id: int,
        operation: str,
        original_path: Path,
        destination_path: Path | None = None,
    ) -> int:
        """아카이브 이력 삽입.

        Args:
            video_id: 영상 ID
            operation: 작업 타입 (move/delete)
            original_path: 원본 경로
            destination_path: 이동 경로 (delete 시 None)

        Returns:
            삽입된 archive_history ID
        """
        cursor = self.conn.execute(
            """
            INSERT INTO archive_history (video_id, operation, original_path, destination_path)
            VALUES (?, ?, ?, ?)
            """,
            (
                video_id,
                operation,
                str(original_path),
                str(destination_path) if destination_path else None,
            ),
        )
        return self._created_id(cursor)

    insert_history = create

    def get_by_video_id(self, video_id: int) -> list[ArchiveHistory]:
        """특정 영상의 아카이브 이력 조회.

        Args:
            video_id: 영상 ID

        Returns:
            아카이브 이력 목록
        """
        cursor = self.conn.execute(
            """
            SELECT * FROM archive_history
            WHERE video_id = ?
            ORDER BY archived_at DESC
            """,
            (video_id,),
        )
        return [self._row_to_entity(row) for row in cursor]

    get_history_by_video = get_by_video_id

    def get_all_history(self, limit: int = 100) -> list[ArchiveHistoryWithVideo]:
        """전체 아카이브 이력 조회.

        Args:
            limit: 최대 조회 건수 (기본 100)

        Returns:
            아카이브 이력 목록
        """
        cursor = self.conn.execute(
            """
            SELECT ah.*, v.original_path as video_original_path
            FROM archive_history ah
            LEFT JOIN videos v ON ah.video_id = v.id
            ORDER BY ah.archived_at DESC
            LIMIT ?
            """,
            (limit,),
        )
        return [
            ArchiveHistoryWithVideo(
                *self._history_fields(row),
                video_original_path=Path(path) if (path := row["video_original_path"]) else None,
            )
            for row in cursor
        ]

    @staticmethod
    def _history_fields(row: sqlite3.Row) -> tuple[int, int, str, Path, Path | None, str | None]:
        return (
            row["id"],
            row["video_id"],
            row["operation"],
            Path(row["original_path"]),
            Path(row["destination_path"]) if row["destination_path"] else None,
            row["archived_at"],
        )

    def _row_to_entity(self, row: sqlite3.Row) -> ArchiveHistory:
        return ArchiveHistory(*self._history_fields(row))

    def count_by_operation(self, operation: str) -> int:
        """특정 작업 타입의 이력 개수 조회.

        Args:
            operation: 작업 타입 (move/delete)

        Returns:
            이력 개수
        """
        cursor = self.conn.execute(
            "SELECT COUNT(*) as cnt FROM archive_history WHERE operation = ?",
            (operation,),
        )
        return int(cursor.fetchone()["cnt"])

    def get_stats(self, period: str | None = None) -> dict[str, int]:
        """아카이브 작업 통계를 집계한다.

        Args:
            period: 기간 필터 (LIKE 패턴). None이면 전체.

        Returns:
            ``moved``, ``deleted`` 키를 가진 딕셔너리.
        """
        where = ""
        params: list[str] = []
        if period:
            where = "WHERE archived_at LIKE ?"
            params.append(f"{period}%")

        row = self.conn.execute(
            f"""SELECT
                    COALESCE(SUM(
                        CASE WHEN operation = 'move' THEN 1 ELSE 0 END
                    ), 0) as moved,
                    COALESCE(SUM(
                        CASE WHEN operation = 'delete' THEN 1 ELSE 0 END
                    ), 0) as deleted
                FROM archive_history {where}""",
            params,
        ).fetchone()

        return {
            "moved": int(row["moved"]),
            "deleted": int(row["deleted"]),
        }


class BackupHistoryRepository(BaseRepository[BackupHistory]):
    """``backup_history`` 테이블 CRUD 저장소."""

    _table = "backup_history"
    _order_by = "backed_up_at DESC"

    @transactional
    def create(
        self,
        merge_job_id: int,
        source_path: Path,
        remote: str,
        source_type: str,
        success: bool,
        error_message: str | None = None,
    ) -> int:
        """백업 이력 삽입.

        Args:
            merge_job_id: 병합 작업 ID
            source_path: 소스 파일 경로
            remote: 대상 remote 경로
            source_type: 백업 대상 타입 (output/split/timelapse/original)
            success: 백업 성공 여부
            error_message: 실패 메시지

        Returns:
            삽입된 backup_history ID
        """
        cursor = self.conn.execute(
            """
            INSERT INTO backup_history (
                merge_job_id, source_path, remote, source_type, success, error_message
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                merge_job_id,
                str(source_path),
                remote,
                source_type,
                1 if success else 0,
                error_message,
            ),
        )
        return self._created_id(cursor)

    insert_history = create

    def get_by_merge_job_id(self, merge_job_id: int) -> list[BackupHistory]:
        """병합 작업 기준 백업 이력 조회."""
        cursor = self.conn.execute(
            "SELECT * FROM backup_history WHERE merge_job_id = ? ORDER BY backed_up_at DESC",
            (merge_job_id,),
        )
        return [self._row_to_entity(row) for row in cursor]

    get_by_merge_job = get_by_merge_job_id

    def get_stats(self, period: str | None = None) -> dict[str, int]:
        """백업 통계를 반환."""
        where = ""
        params: list[str] = []
        if period:
            where = "WHERE backed_up_at LIKE ?"
            params.append(f"{period}%")

        row = self.conn.execute(
            f"""SELECT
                    COALESCE(SUM(CASE WHEN success = 1 THEN 1 ELSE 0 END), 0) as success,
                    COALESCE(SUM(CASE WHEN success = 0 THEN 1 ELSE 0 END), 0) as failed
                FROM backup_history {where}""",
            params,
        ).fetchone()

        return {
            "success": int(row["success"]),
            "failed": int(row["failed"]),
        }

    def _row_to_entity(self, row: sqlite3.Row) -> BackupHistory:
        """Row를 BackupHistory로 변환."""
        return BackupHistory(
            id=row["id"],
            merge_job_id=row["merge_job_id"],
            source_path=Path(row["source_path"]),
            remote=row["remote"],
            source_type=row["source_type"],
            success=bool(row["success"]),
            created_at=datetime.fromisoformat(row["backed_up_at"]),
            error_message=row["error_message"],
        )


class ProjectRepository(BaseRepository[Project]):
    """``projects`` 및 ``project_merge_jobs`` 테이블 CRUD 저장소.

    프로젝트 생성·조회·수정·삭제와 프로젝트-merge_job 다대다 관계를 관리한다.
    """

    _table = "projects"
    _order_by = "updated_at DESC"

    @transactional
    def create(
        self,
        name: str,
        description: str | None = None,
    ) -> int:
        """프로젝트 생성.

        Args:
            name: 프로젝트 이름 (UNIQUE)
            description: 프로젝트 설명

        Returns:
            생성된 project_id
        """
        now = datetime.now().isoformat()
        cursor = self.conn.execute(
            """INSERT INTO projects (name, description, created_at, updated_at)
               VALUES (?, ?, ?, ?)""",
            (name, description, now, now),
        )
        return self._created_id(cursor)

    def get_by_id(self, project_id: int) -> Project | None:
        return super().get_by_id(project_id)

    def get_by_name(self, name: str) -> Project | None:
        """이름으로 프로젝트 조회."""
        cursor = self.conn.execute("SELECT * FROM projects WHERE name = ?", (name,))
        row = cursor.fetchone()
        if row is None:
            return None
        return self._row_to_entity(row)

    def get_all_with_stats(self) -> list[tuple[Project, ProjectSummary]]:
        """모든 프로젝트를 집계 통계와 함께 조회한다 (단일 쿼리).

        N+1 쿼리를 방지하기 위해 LEFT JOIN + GROUP BY로
        프로젝트 목록과 통계를 한번에 가져온다.

        Returns:
            (Project, ProjectSummary) 튜플 리스트 (최신순)
        """
        cursor = self.conn.execute(
            """SELECT p.*,
                      COUNT(pmj.merge_job_id) AS total_count,
                      COALESCE(SUM(m.total_duration_seconds), 0.0)
                          AS total_duration_seconds,
                      COALESCE(SUM(m.total_size_bytes), 0)
                          AS total_size_bytes,
                      COUNT(CASE WHEN m.youtube_id IS NOT NULL THEN 1 END)
                          AS uploaded_count
               FROM projects p
               LEFT JOIN project_merge_jobs pmj ON p.id = pmj.project_id
               LEFT JOIN merge_jobs m ON pmj.merge_job_id = m.id
               GROUP BY p.id
               ORDER BY p.updated_at DESC"""
        )
        results: list[tuple[Project, ProjectSummary]] = []
        for row in cursor.fetchall():
            project = self._row_to_entity(row)
            summary = ProjectSummary(
                total_count=int(row["total_count"]),
                total_duration_seconds=float(row["total_duration_seconds"]),
                total_size_bytes=int(row["total_size_bytes"]),
                uploaded_count=int(row["uploaded_count"]),
            )
            results.append((project, summary))
        return results

    @transactional
    def update_description(self, project_id: int, description: str) -> None:
        """프로젝트 설명 업데이트."""
        now = datetime.now().isoformat()
        self.conn.execute(
            "UPDATE projects SET description = ?, updated_at = ? WHERE id = ?",
            (description, now, project_id),
        )

    @transactional
    def update_playlist_id(self, project_id: int, playlist_id: str) -> None:
        """프로젝트에 YouTube 플레이리스트 ID 저장."""
        now = datetime.now().isoformat()
        self.conn.execute(
            "UPDATE projects SET playlist_id = ?, updated_at = ? WHERE id = ?",
            (playlist_id, now, project_id),
        )

    def delete(self, project_id: int) -> int:
        return super().delete(project_id)

    @transactional
    def add_merge_job(self, project_id: int, merge_job_id: int) -> None:
        """프로젝트에 merge_job 연결.

        이미 연결된 경우 무시한다 (INSERT OR IGNORE).
        연결 후 날짜 범위를 자동 갱신한다.

        Args:
            project_id: 프로젝트 ID
            merge_job_id: merge_job ID
        """
        inserted = self.conn.execute(
            "INSERT OR IGNORE INTO project_merge_jobs (project_id, merge_job_id) VALUES (?, ?)",
            (project_id, merge_job_id),
        )
        if not inserted.rowcount and not self._has_merge_job(project_id, merge_job_id):
            raise RuntimeError("프로젝트에 병합 기록을 연결하지 못했습니다")
        _refresh_project_dates(self.conn, [project_id])

    @transactional
    def remove_merge_job(self, project_id: int, merge_job_id: int) -> None:
        """프로젝트에서 merge_job 연결 해제.

        해제 후 날짜 범위를 자동 갱신한다.
        """
        deleted = self.conn.execute(
            "DELETE FROM project_merge_jobs WHERE project_id = ? AND merge_job_id = ?",
            (project_id, merge_job_id),
        )
        if not deleted.rowcount:
            if self._has_merge_job(project_id, merge_job_id):
                raise RuntimeError("프로젝트의 병합 기록 연결을 해제하지 못했습니다")
            return
        # 가져오기 중 이름 충돌로 프로젝트 없이 연결만 남았을 수 있다.
        if self.conn.execute("SELECT 1 FROM projects WHERE id = ?", (project_id,)).fetchone():
            _refresh_project_dates(self.conn, [project_id])

    def _has_merge_job(self, project_id: int, merge_job_id: int) -> bool:
        row = self.conn.execute(
            "SELECT 1 FROM project_merge_jobs WHERE project_id = ? AND merge_job_id = ?",
            (project_id, merge_job_id),
        ).fetchone()
        return row is not None

    def get_merge_job_ids(self, project_id: int) -> list[int]:
        """프로젝트에 연결된 merge_job ID 목록 조회."""
        cursor = self.conn.execute(
            "SELECT merge_job_id FROM project_merge_jobs"
            " WHERE project_id = ? ORDER BY merge_job_id",
            (project_id,),
        )
        return [row["merge_job_id"] for row in cursor]

    def get_merge_jobs(self, project_id: int) -> list[MergeJob]:
        """프로젝트에 연결된 merge_job 목록 조회 (날짜순)."""
        cursor = self.conn.execute(
            """SELECT m.* FROM merge_jobs m
               JOIN project_merge_jobs pmj ON m.id = pmj.merge_job_id
               WHERE pmj.project_id = ?
               ORDER BY m.date, m.created_at""",
            (project_id,),
        )
        return [MergeJobRepository._row_to_entity(row) for row in cursor]

    def get_project_ids_for_merge_job(self, merge_job_id: int) -> list[int]:
        """특정 merge_job이 속한 프로젝트 ID 목록 조회."""
        cursor = self.conn.execute(
            "SELECT project_id FROM project_merge_jobs WHERE merge_job_id = ?",
            (merge_job_id,),
        )
        return [row["project_id"] for row in cursor]

    def get_detail(self, project_id: int) -> ProjectDetail | None:
        """프로젝트 상세 정보 조회.

        포함된 영상 목록, 총 시간, 업로드 상태 등을 집계하여 반환한다.

        Args:
            project_id: 프로젝트 ID

        Returns:
            ProjectDetail 또는 프로젝트 미존재 시 None
        """
        project = self.get_by_id(project_id)
        if project is None:
            return None

        merge_jobs = self.get_merge_jobs(project_id)

        total_duration = sum(
            j.total_duration_seconds for j in merge_jobs if j.total_duration_seconds
        )
        total_size = sum(j.total_size_bytes for j in merge_jobs if j.total_size_bytes)
        uploaded_count = sum(1 for j in merge_jobs if j.youtube_id)

        # 날짜별 그룹핑 ("날짜 미상" 키는 date=None인 merge_job용)
        date_groups: dict[str, list[MergeJob]] = {}
        for job in merge_jobs:
            date_key = job.date or "날짜 미상"
            date_groups.setdefault(date_key, []).append(job)

        return ProjectDetail(
            project=project,
            merge_jobs=merge_jobs,
            total_duration_seconds=total_duration,
            total_size_bytes=total_size,
            uploaded_count=uploaded_count,
            total_count=len(merge_jobs),
            date_groups=date_groups,
        )

    def get_or_create(self, name: str, description: str | None = None) -> Project:
        """이름으로 프로젝트를 조회하거나 없으면 생성한다.

        동시 생성을 피하기 위해 쓰기 트랜잭션 안에서 이름을 다시 확인한다.

        Args:
            name: 프로젝트 이름
            description: 프로젝트 설명 (신규 생성 시에만 적용)

        Returns:
            기존 또는 새로 생성된 Project
        """
        existing = self.get_by_name(name)
        if existing is not None:
            return existing
        with self.transaction():
            # 처음 조회한 직후 다른 연결에서 같은 이름을 생성했을 수 있다.
            existing = self.get_by_name(name)
            if existing is not None:
                return existing
            project_id = self.create(name, description)
            project = self.get_by_id(project_id)
            if project is None:
                raise RuntimeError(f"Failed to retrieve newly created project (id={project_id})")
            return project

    def _row_to_entity(self, row: sqlite3.Row) -> Project:
        """Row를 Project로 변환."""
        return Project(
            id=row["id"],
            name=row["name"],
            description=row["description"],
            date_range_start=row["date_range_start"],
            date_range_end=row["date_range_end"],
            playlist_id=row["playlist_id"],
            created_at=datetime.fromisoformat(row["created_at"]),
            updated_at=datetime.fromisoformat(row["updated_at"]),
        )
