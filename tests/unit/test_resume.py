"""Resume 기능 테스트."""

import sqlite3
from datetime import datetime
from pathlib import Path

import pytest

from tubearchive.domain.models.job import JobStatus
from tubearchive.domain.models.video import VideoFile, VideoMetadata
from tubearchive.infra.db.repository import TranscodingJobRepository, VideoRepository
from tubearchive.infra.db.resume import ResumeManager, completed_file_state
from tubearchive.infra.db.schema import init_database


class TestResumeManager:
    """ResumeManager 테스트."""

    @pytest.fixture
    def db_conn(self, tmp_path: Path) -> sqlite3.Connection:
        """테스트용 DB 연결."""
        db_path = tmp_path / "test.db"
        conn = init_database(db_path)
        yield conn
        conn.close()

    @pytest.fixture
    def resume_mgr(self, db_conn: sqlite3.Connection) -> ResumeManager:
        """ResumeManager 인스턴스."""
        return ResumeManager(db_conn)

    @pytest.fixture
    def video_repo(self, db_conn: sqlite3.Connection) -> VideoRepository:
        """VideoRepository 인스턴스."""
        return VideoRepository(db_conn)

    @pytest.fixture
    def job_repo(self, db_conn: sqlite3.Connection) -> TranscodingJobRepository:
        """TranscodingJobRepository 인스턴스."""
        return TranscodingJobRepository(db_conn)

    @pytest.fixture
    def sample_video_id(self, video_repo: VideoRepository, tmp_path: Path) -> int:
        """샘플 video_id."""
        video_path = tmp_path / "sample.mp4"
        video_path.write_text("")
        video_file = VideoFile(
            path=video_path,
            creation_time=datetime.now(),
            size_bytes=1024,
        )
        metadata = VideoMetadata(
            width=3840,
            height=2160,
            duration_seconds=120.0,
            fps=60.0,
            codec="hevc",
            pixel_format="yuv420p10le",
            is_portrait=False,
            is_vfr=False,
            device_model="NIKON Z 8",
            color_space="bt2020nc",
            color_transfer="smpte2084",
            color_primaries="bt2020",
        )
        return video_repo.insert(video_file, metadata)

    def test_save_progress(
        self,
        resume_mgr: ResumeManager,
        job_repo: TranscodingJobRepository,
        sample_video_id: int,
    ) -> None:
        """진행률 저장."""
        job_id = job_repo.create(sample_video_id)
        job_repo.update_status(job_id, JobStatus.PROCESSING)

        resume_mgr.save_progress(job_id, 50)

        job = job_repo.get_by_id(job_id)
        assert job is not None
        assert job.progress_percent == 50

    def test_get_resumable_jobs(
        self,
        resume_mgr: ResumeManager,
        job_repo: TranscodingJobRepository,
        sample_video_id: int,
        tmp_path: Path,
    ) -> None:
        """Resume 가능한 작업 조회."""
        # PROCESSING 상태 작업 생성
        job_id = job_repo.create(sample_video_id)
        job_repo.update_status(job_id, JobStatus.PROCESSING)
        job_repo.update_progress(job_id, 30)

        # temp_file_path 설정
        temp_file = tmp_path / "temp.mp4"
        temp_file.write_text("")
        resume_mgr.set_temp_file(job_id, temp_file)

        # Resume 가능한 작업 조회
        resumable = resume_mgr.get_resumable_jobs()

        assert len(resumable) == 1
        assert resumable[0].id == job_id
        assert resumable[0].progress_percent == 30

    def test_get_resumable_jobs_excludes_completed(
        self,
        resume_mgr: ResumeManager,
        job_repo: TranscodingJobRepository,
        sample_video_id: int,
        tmp_path: Path,
    ) -> None:
        """완료된 작업은 Resume 대상에서 제외."""
        job_id = job_repo.create(sample_video_id)
        job_repo.mark_completed(job_id, tmp_path / "output.mp4")

        resumable = resume_mgr.get_resumable_jobs()

        assert len(resumable) == 0

    def test_get_resumable_jobs_excludes_failed(
        self,
        resume_mgr: ResumeManager,
        job_repo: TranscodingJobRepository,
        sample_video_id: int,
    ) -> None:
        """실패한 작업은 Resume 대상에서 제외."""
        job_id = job_repo.create(sample_video_id)
        job_repo.mark_failed(job_id, "FFmpeg error")

        resumable = resume_mgr.get_resumable_jobs()

        assert len(resumable) == 0

    def test_calculate_resume_position(
        self,
        resume_mgr: ResumeManager,
        job_repo: TranscodingJobRepository,
        sample_video_id: int,
    ) -> None:
        """Resume 위치 계산 (progress → 시간)."""
        job_id = job_repo.create(sample_video_id)
        job_repo.update_status(job_id, JobStatus.PROCESSING)
        job_repo.update_progress(job_id, 50)

        job = job_repo.get_by_id(job_id)
        assert job is not None

        # 120초 영상의 50% = 60초
        resume_pos = resume_mgr.calculate_resume_position(job, 120.0)
        assert resume_pos == 60.0

    def test_calculate_resume_position_zero_progress(
        self,
        resume_mgr: ResumeManager,
        job_repo: TranscodingJobRepository,
        sample_video_id: int,
    ) -> None:
        """0% 진행률이면 0초부터."""
        job_id = job_repo.create(sample_video_id)

        job = job_repo.get_by_id(job_id)
        assert job is not None

        resume_pos = resume_mgr.calculate_resume_position(job, 120.0)
        assert resume_pos == 0.0

    def test_reset_job_for_retry(
        self,
        resume_mgr: ResumeManager,
        job_repo: TranscodingJobRepository,
        sample_video_id: int,
    ) -> None:
        """재시도를 위한 작업 초기화."""
        job_id = job_repo.create(sample_video_id)
        job_repo.update_status(job_id, JobStatus.PROCESSING)
        job_repo.update_progress(job_id, 50)
        job_repo.mark_failed(job_id, "Error")

        resume_mgr.reset_job_for_retry(job_id)

        job = job_repo.get_by_id(job_id)
        assert job is not None
        assert job.status == JobStatus.PENDING
        assert job.progress_percent == 0
        assert job.error_message is None

    def test_is_video_processed(
        self,
        resume_mgr: ResumeManager,
        job_repo: TranscodingJobRepository,
        sample_video_id: int,
        tmp_path: Path,
    ) -> None:
        """영상 처리 완료 여부 확인."""
        # 처리 전
        assert resume_mgr.is_video_processed(sample_video_id) is False

        # 처리 완료
        job_id = job_repo.create(sample_video_id)
        job_repo.mark_completed(job_id, tmp_path / "output.mp4")

        assert resume_mgr.is_video_processed(sample_video_id) is True

    def test_get_or_create_job_returns_existing(
        self,
        resume_mgr: ResumeManager,
        job_repo: TranscodingJobRepository,
        sample_video_id: int,
    ) -> None:
        """기존 PENDING/PROCESSING 작업이 있으면 반환."""
        existing_job_id = job_repo.create(sample_video_id)

        job_id = resume_mgr.get_or_create_job(sample_video_id)

        assert job_id == existing_job_id

    def test_get_or_create_job_creates_new(
        self,
        resume_mgr: ResumeManager,
        sample_video_id: int,
    ) -> None:
        """작업이 없으면 새로 생성."""
        job_id = resume_mgr.get_or_create_job(sample_video_id)

        assert job_id > 0

    def test_is_video_processed_false_for_merged(
        self,
        resume_mgr: ResumeManager,
        job_repo: TranscodingJobRepository,
        sample_video_id: int,
        tmp_path: Path,
    ) -> None:
        """merged 상태는 처리 완료로 간주하지 않음."""
        job_id = job_repo.create(sample_video_id)
        job_repo.mark_completed(job_id, tmp_path / "output.mp4")
        assert resume_mgr.is_video_processed(sample_video_id) is True

        job_repo.mark_merged(job_id)
        assert resume_mgr.is_video_processed(sample_video_id) is False

    def test_get_or_create_job_creates_new_when_merged(
        self,
        resume_mgr: ResumeManager,
        job_repo: TranscodingJobRepository,
        sample_video_id: int,
        tmp_path: Path,
    ) -> None:
        """merged 작업만 있으면 새 작업 생성."""
        job_id = job_repo.create(sample_video_id)
        job_repo.mark_completed(job_id, tmp_path / "output.mp4")
        job_repo.mark_merged(job_id)

        new_job_id = resume_mgr.get_or_create_job(sample_video_id)

        assert new_job_id != job_id
        assert new_job_id > 0

    @pytest.mark.parametrize("result", ["transcoded", "stream_copy", "missing"])
    def test_reuse_only_available_transcoded_result(
        self,
        resume_mgr: ResumeManager,
        job_repo: TranscodingJobRepository,
        sample_video_id: int,
        tmp_path: Path,
        result: str,
    ) -> None:
        source = tmp_path / "sample.mp4"
        candidate = source if result == "stream_copy" else tmp_path / "built.mp4"
        if result == "transcoded":
            candidate.write_bytes(b"transcoded")
        job_id = job_repo.create(sample_video_id)
        if result == "transcoded":
            job_repo.mark_processing(job_id, candidate)
            job_repo.mark_completed(
                job_id,
                candidate,
                require_current=True,
                temp_file_state=completed_file_state(candidate),
            )
        else:
            job_repo.mark_completed(job_id, candidate)
        reusable = resume_mgr.find_existing_result(sample_video_id, source)
        assert reusable == ((candidate, job_id) if result == "transcoded" else None)
        job = job_repo.get_by_id(job_id)
        assert job is not None
        assert job.status == (JobStatus.MERGED if result == "missing" else JobStatus.COMPLETED)
        assert source.exists()

    def test_unreachable_temp_path_does_not_prevent_restart(
        self,
        resume_mgr: ResumeManager,
        job_repo: TranscodingJobRepository,
        sample_video_id: int,
        tmp_path: Path,
    ) -> None:
        directory = tmp_path / "previous"
        directory.write_bytes(b"not a directory")
        job_id = job_repo.create(sample_video_id)
        job_repo.mark_completed(job_id, directory / "temp.mp4")
        assert resume_mgr.find_existing_result(sample_video_id, tmp_path / "sample.mp4") is None
        assert job_repo.get_by_id(job_id).status == JobStatus.COMPLETED

    def test_legacy_completed_job_has_no_verifiable_state(
        self,
        db_conn: sqlite3.Connection,
        job_repo: TranscodingJobRepository,
        sample_video_id: int,
        tmp_path: Path,
    ) -> None:
        """열 추가로 기존 이력은 보존하되 현재의 임시 파일을 완료 당시 상태로 간주하지 않는다."""
        candidate = tmp_path / "previous.mp4"
        candidate.write_bytes(b"modified")
        job_id = job_repo.create(sample_video_id)
        job_repo.mark_completed(job_id, candidate)
        db_conn.execute("ALTER TABLE transcoding_jobs DROP COLUMN temp_file_state")
        db_conn.close()
        upgraded = init_database(tmp_path / "test.db")
        try:
            manager = ResumeManager(upgraded)
            assert manager.find_existing_result(sample_video_id, tmp_path / "sample.mp4") is None
            job = manager.job_repo.get_by_id(job_id)
            assert job is not None and job.status == JobStatus.COMPLETED
            assert job.temp_file_path == candidate and job.temp_file_state is None
            assert candidate.read_bytes() == b"modified"
            new_id = manager.prepare_transcode(sample_video_id, candidate)
            manager.job_repo.mark_completed(
                new_id,
                candidate,
                require_current=True,
                temp_file_state=completed_file_state(candidate),
            )
            assert manager.find_existing_result(sample_video_id, tmp_path / "sample.mp4") == (
                candidate,
                new_id,
            )
        finally:
            upgraded.close()

    @pytest.mark.parametrize("percent", [0, 25, 100])
    def test_prepare_transcode_restarts_incomplete_clip_with_same_job(
        self,
        resume_mgr: ResumeManager,
        job_repo: TranscodingJobRepository,
        sample_video_id: int,
        tmp_path: Path,
        percent: int,
    ) -> None:
        existing = job_repo.create(sample_video_id)
        if percent:
            job_repo.update_status(existing, JobStatus.PROCESSING)
            resume_mgr.save_progress(existing, percent)
        output = tmp_path / "result.mp4"
        job_id = resume_mgr.prepare_transcode(sample_video_id, output)
        assert job_id == existing
        job = job_repo.get_by_id(job_id)
        assert job is not None and job.status == JobStatus.PROCESSING
        assert job.temp_file_path == output
        assert job.progress_percent == 0
        assert job.started_at is not None

    def test_no_resume_preserves_both_completed_and_interrupted_records(
        self,
        db_conn: sqlite3.Connection,
        job_repo: TranscodingJobRepository,
        sample_video_id: int,
        tmp_path: Path,
    ) -> None:
        complete = job_repo.create(sample_video_id)
        output = tmp_path / "completed.mp4"
        output.write_bytes(b"ready")
        job_repo.mark_completed(complete, output)
        pending = job_repo.create(sample_video_id)
        job_repo.update_status(pending, JobStatus.PROCESSING)
        job_repo.update_progress(pending, 70)
        manager = ResumeManager(db_conn, enabled=False)
        assert manager.find_existing_result(sample_video_id, tmp_path / "sample.mp4") is None
        new = manager.prepare_transcode(sample_video_id, tmp_path / "new.mp4")
        assert new not in {pending, complete}
        assert job_repo.get_by_id(pending).progress_percent == 70
        assert job_repo.get_by_id(complete).status == JobStatus.COMPLETED
        assert output.read_bytes() == b"ready"

    def test_processing_does_not_restart_a_concurrently_completed_job(
        self, job_repo: TranscodingJobRepository, sample_video_id: int, tmp_path: Path
    ) -> None:
        job_id = job_repo.create(sample_video_id)
        completed = tmp_path / "done.mp4"
        job_repo.mark_completed(job_id, completed)
        with pytest.raises(RuntimeError, match="start"):
            job_repo.mark_processing(job_id, tmp_path / "replacement.mp4")
        job = job_repo.get_by_id(job_id)
        assert job is not None and job.status == JobStatus.COMPLETED
        assert job.temp_file_path == completed

    @pytest.mark.parametrize("later", [JobStatus.PROCESSING, JobStatus.MERGED, JobStatus.FAILED])
    def test_latest_job_supersedes_earlier_completed_clip(
        self,
        resume_mgr: ResumeManager,
        job_repo: TranscodingJobRepository,
        tmp_path: Path,
        sample_video_id: int,
        later: JobStatus,
    ) -> None:
        old = job_repo.create(sample_video_id)
        old_output = tmp_path / "stale.mp4"
        old_output.write_bytes(b"old")
        job_repo.mark_completed(old, old_output)
        new = job_repo.create(sample_video_id)
        job_repo.update_status(new, later)
        assert not resume_mgr.is_video_processed(sample_video_id)
        assert resume_mgr.find_existing_result(sample_video_id, tmp_path / "sample.mp4") is None
        next_id = resume_mgr.get_or_create_job(sample_video_id)
        if later == JobStatus.PROCESSING:
            assert next_id == new
        else:
            assert next_id > new
        assert old_output.read_bytes() == b"old"

    def test_latest_pending_job_wins_even_with_same_timestamp(
        self,
        db_conn: sqlite3.Connection,
        resume_mgr: ResumeManager,
        job_repo: TranscodingJobRepository,
        sample_video_id: int,
    ) -> None:
        first = job_repo.create(sample_video_id)
        second = job_repo.create(sample_video_id)
        with db_conn:
            db_conn.execute(
                "UPDATE transcoding_jobs SET created_at = ? WHERE id IN (?, ?)",
                ("2026-01-02 00:00:00", first, second),
            )
        assert resume_mgr.get_or_create_job(sample_video_id) == second

    def test_only_selected_transcode_jobs_change_after_merge(
        self, job_repo: TranscodingJobRepository, tmp_path: Path, sample_video_id: int
    ) -> None:
        before, used, other_run, pending = [job_repo.create(sample_video_id) for _ in range(4)]
        for job_id in (before, used, other_run):
            job_repo.mark_completed(job_id, tmp_path / "same.mp4")
        assert (
            job_repo.mark_merged_results(
                [(used, tmp_path / "same.mp4"), (pending, tmp_path / "same.mp4")]
            )
            == 1
        )
        assert job_repo.get_by_id(used).status == JobStatus.MERGED
        assert job_repo.get_by_id(before).status == JobStatus.COMPLETED
        assert job_repo.get_by_id(other_run).status == JobStatus.COMPLETED
        assert job_repo.get_by_id(pending).status == JobStatus.PENDING
        assert job_repo.mark_merged_results([]) == 0

    def test_merge_does_not_claim_output_replaced_by_another_run(
        self, job_repo: TranscodingJobRepository, tmp_path: Path, sample_video_id: int
    ) -> None:
        job_id = job_repo.create(sample_video_id)
        used, latest = tmp_path / "A.mp4", tmp_path / "B.mp4"
        job_repo.mark_completed(job_id, used)
        job_repo.mark_completed(job_id, latest)

        assert job_repo.mark_merged_results([(job_id, used)]) == 0
        job = job_repo.get_by_id(job_id)
        assert job is not None and job.status == JobStatus.COMPLETED
        assert job.temp_file_path == latest

    @pytest.mark.parametrize("finished", [False, True])
    def test_late_failure_cannot_overwrite_another_run(
        self,
        job_repo: TranscodingJobRepository,
        sample_video_id: int,
        tmp_path: Path,
        finished: bool,
    ) -> None:
        """다른 경로로 재개했거나 이미 완료한 작업은 이전 호출의 오류로 덮지 않는다."""
        old = tmp_path / "first.mp4"
        key = job_repo.create(sample_video_id)
        job_repo.mark_processing(key, old)
        if finished:
            job_repo.mark_completed(key, old)
        else:
            job_repo.mark_processing(key, tmp_path / "second.mp4")
        before = job_repo.get_by_id(key)
        job_repo.mark_failed(key, "earlier attempt failed", expected_path=old)
        assert job_repo.get_by_id(key) == before
