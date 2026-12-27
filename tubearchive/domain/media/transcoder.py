"""영상 트랜스코딩 엔진.

입력 영상을 HEVC 10-bit(p010le) BT.709 SDR 프로파일로 변환한다.
지원하는 코덱은 VideoToolbox를 우선 사용하고, 실패 시 같은 코덱의 소프트웨어 인코더를 사용한다.

주요 기능:
    - 세로 영상 → 가로 배경 합성 또는 세로 9:16 출력
    - HDR(HLG/PQ) → SDR 톤매핑
    - 오디오 노이즈 제거 (afftdn)
    - 클립 간 Dip-to-Black 페이드
    - Resume 지원 (중단 후 재시작)

라우드니스 정규화는 트랜스코딩 단계가 아닌 병합 직후 단계
(:func:`tubearchive.app.cli.pipeline._apply_post_merge_loudnorm`)에서
전체 영상에 1회만 적용한다. 클립별 평탄화를 피해 클립 간 상대 라우드니스를
보존하면서 전체 평균만 타깃(LOUDNORM_TARGET_I)에 맞춘다.
"""

import hashlib
import json
import logging
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import contextmanager, nullcontext
from fractions import Fraction
from functools import partial
from pathlib import Path

from tubearchive.domain.media.analyzers import SilenceAnalyzer, VidstabAnalyzer
from tubearchive.domain.media.analyzers.silence import silence_trim_bounds
from tubearchive.domain.media.audio_sync import (
    AudioSyncError,
    calculate_clap_sync_drift,
    calculate_clap_sync_offset,
    select_external_audio_candidate,
)
from tubearchive.domain.media.detector import detect_metadata, probe_video_codec
from tubearchive.domain.models.video import VideoFile, VideoMetadata
from tubearchive.infra.db.repository import VideoRepository
from tubearchive.infra.db.resume import (
    FINISHED_RESULT_MARK,
    ResumeManager,
    completed_file_state,
)
from tubearchive.infra.db.schema import init_database
from tubearchive.infra.ffmpeg.effects import (
    StabilizeCrop,
    StabilizeStrength,
    create_combined_filter,
)
from tubearchive.infra.ffmpeg.executor import FFmpegError, FFmpegExecutor
from tubearchive.infra.ffmpeg.parsers import (
    SilenceSegment,
    is_input_error,
    is_missing_drawtext_filter,
)
from tubearchive.infra.ffmpeg.profiles import EncodingProfile, get_fallback_profile, get_profiles
from tubearchive.shared.progress import ProgressInfo

logger = logging.getLogger(__name__)


def _resolve_auto_wb(device_model: str, device_wb: dict[str, str]) -> int | None:
    """기기 모델명 기반으로 WB 프리셋을 자동 매칭하여 Kelvin 값을 반환한다.

    부분 문자열 매칭(대소문자 무시)을 사용하며,
    다중 매칭 시 가장 긴 키워드(가장 구체적)를 우선한다.

    Args:
        device_model: FFprobe에서 감지된 기기 모델명
        device_wb: 기기 키워드 → WB 프리셋 이름 매핑

    Returns:
        매칭된 WB 프리셋의 Kelvin 값 또는 None
    """
    from tubearchive.infra.ffmpeg.constants import WB_PRESETS

    if not device_model or not device_wb:
        return None

    model_lower = device_model.lower()
    matches: list[tuple[int, str]] = []

    for keyword, preset in device_wb.items():
        if not keyword:
            continue
        if keyword.lower() in model_lower:
            matches.append((len(keyword), preset))

    if not matches:
        return None

    matches.sort(key=lambda x: x[0], reverse=True)
    best_preset = matches[0][1]
    return WB_PRESETS.get(best_preset)


def _resolve_auto_lut(
    device_model: str, device_luts: dict[str, str], *, require_file: bool = False
) -> str | None:
    """기기 모델명 기반으로 LUT 파일 경로를 자동 매칭한다.

    부분 문자열 매칭(대소문자 무시)을 사용하며,
    다중 매칭 시 가장 긴 키워드(가장 구체적)를 우선한다.

    Note:
        짧은 키워드(예: "z")는 의도치 않은 매칭을 유발할 수 있으므로
        config.toml에 충분히 구체적인 키워드를 사용하는 것을 권장한다.
        ``~`` 경로도 지원한다 (expanduser 자동 적용).

    Args:
        device_model: FFprobe에서 감지된 기기 모델명
        device_luts: 기기 키워드 → LUT 파일 경로 매핑
        require_file: 매칭된 파일이 없으면 효과를 생략하지 않고 중단

    Returns:
        매칭된 LUT 파일의 확장(절대) 경로 또는 None
    """
    if not device_model or not device_luts:
        return None

    model_lower = device_model.lower()
    matches: list[tuple[int, str]] = []

    for keyword, lut_path in device_luts.items():
        if not keyword:  # 빈 키워드는 모든 기기에 매칭되므로 건너뜀
            continue
        if keyword.lower() in model_lower:
            matches.append((len(keyword), lut_path))

    if not matches:
        return None

    # 가장 긴 키워드(가장 구체적) 우선
    matches.sort(key=lambda x: x[0], reverse=True)
    best_path = matches[0][1]

    # config.toml에서 ~/LUTs/nikon.cube 같은 경로가 올 수 있으므로 확장
    resolved = Path(best_path).expanduser()
    if not resolved.is_file():
        if require_file:
            raise FileNotFoundError(f"Auto-LUT file not found: {best_path}")
        logger.warning("Auto-LUT file not found: %s", best_path)
        return None

    return str(resolved)


def _input_state(path: Path) -> tuple[str, float | None, int, int, int, int] | None:
    """긴 영상과 녹음을 매번 읽지 않고 교체·수정 여부를 확인한다."""
    try:
        info = path.stat()
    except FileNotFoundError:
        # 누락된 LUT 등의 입력 오류는 변환 작업 안에서 실패로 기록한다.
        return None
    return (
        str(path.absolute()),
        # 장치 번호는 같은 볼륨을 다시 연결해도 달라질 수 있다.
        getattr(info, "st_birthtime", None),
        info.st_ino,
        info.st_size,
        info.st_mtime_ns,
        info.st_ctime_ns,
    )


@contextmanager
def _set_aside(software_result: Path | None) -> Iterator[Path | None]:
    """하드웨어로 다시 변환하는 동안 소프트웨어 변환본을 옮겨 두고, 되돌리지 않았으면 지운다.

    인코더가 달라도 임시 파일명이 같으므로 옮겨 두지 않으면 덮어쓴다. 옮긴 파일은 작업 기록에
    없어 중단되거나 실패했을 때도 여기서 지워야 한다.
    """
    if software_result is None or not software_result.exists():
        yield None
        return
    aside = software_result.replace(software_result.with_suffix(".software.mp4"))
    try:
        yield aside
    finally:
        aside.unlink(missing_ok=True)


class Transcoder:
    """영상 파일을 HEVC 10-bit SDR로 트랜스코딩하는 엔진.

    컨텍스트 매니저로 사용하며, DB 연결·Resume 매니저·임시 디렉토리를 관리한다.

    Usage::

        with Transcoder(temp_dir=Path("/tmp/ta")) as t:
            output, vid, silence = t.transcode_video(video_file)
    """

    def __init__(
        self,
        db_path: Path | None = None,
        temp_dir: Path | None = None,
        *,
        no_resume: bool = False,
    ) -> None:
        """
        초기화.

        Args:
            db_path: 데이터베이스 경로 (None이면 기본값)
            temp_dir: 임시 파일 디렉토리 (필수, None이면 에러)
            no_resume: 기존 완료본과 중단된 작업 ID를 재사용하지 않는다.

        Raises:
            ValueError: temp_dir이 None인 경우
        """
        if temp_dir is None:
            raise ValueError("temp_dir is required")

        self.conn = init_database(db_path)
        self.video_repo = VideoRepository(self.conn)
        self.resume_mgr = ResumeManager(self.conn, enabled=not no_resume)
        self.job_repo = self.resume_mgr.job_repo
        self.executor = FFmpegExecutor()
        self._completed_job_id: int | None = None
        # 직전 호출에서 실제로 쓴 영상 인코더. 이전 변환본을 재사용하면 None이다.
        self.completed_encoder: str | None = None
        self._effect_skipped = False
        self.temp_dir = temp_dir
        self.temp_dir.mkdir(exist_ok=True)

    @property
    def completed_job_id(self) -> int:
        """이 인스턴스의 직전 변환 또는 재사용 결과에 대응하는 작업 ID."""
        if self._completed_job_id is None:
            raise RuntimeError("No completed transcode for this call")
        return self._completed_job_id

    # ---------- 내부 헬퍼 ----------

    def register_video(self, video_file: VideoFile, metadata: VideoMetadata) -> int:
        """영상을 DB에 등록하고 video_id를 반환한다 (이미 존재하면 기존 ID).

        트랜스코딩 단계뿐 아니라 스킵 경로(``_run_skip_transcoding``)에서도
        호출되므로 public API로 노출한다.
        """
        existing = self.video_repo.get_by_path(video_file.path)
        if existing:
            return existing.id
        # 잠금을 얻기 전에 다른 실행이 먼저 등록했을 수 있다.
        with self.video_repo.transaction():
            existing = self.video_repo.get_by_path(video_file.path)
            if existing:
                return existing.id
            return self.video_repo.create(video_file, metadata)

    @contextmanager
    def _transcode_job(self, video_id: int, output_path: Path) -> Iterator[int]:
        """필터 준비부터 마지막 시도까지 처리한다. 사용자 중단은 재개할 수 있게 둔다."""
        job_id = self.resume_mgr.prepare_transcode(video_id, output_path)
        try:
            yield job_id
            state = completed_file_state(output_path)
            if not self._effect_skipped:
                state += FINISHED_RESULT_MARK
            self.job_repo.mark_completed(
                job_id, output_path, require_current=True, temp_file_state=state
            )
        except Exception as exc:
            try:
                self.job_repo.mark_failed(job_id, str(exc), expected_path=output_path)
            except sqlite3.Error:
                logger.error("Could not record failure for transcoding job %s", job_id)
            raise

    def _build_transcode_cmd(
        self,
        video_file: VideoFile,
        metadata: VideoMetadata,
        output_path: Path,
        profile: EncodingProfile,
        video_filter: str,
        audio_filter: str,
        external_audio_path: Path | None,
        external_audio_offset: float,
        external_audio_mode: str,
        camera_audio_volume: float,
        external_audio_tempo: float,
        external_audio_start: float | None,
        external_audio_duration: float | None,
    ) -> list[str]:
        """세로/가로 영상에 맞는 FFmpeg 커맨드를 생성한다.

        세로 영상(portrait)은 ``filter_complex`` 인자로 전달하여
        배경 합성 또는 단색 여백을 적용하고,
        가로 영상은 ``video_filter`` (-vf) 인자를 사용한다.

        Args:
            video_file: 입력 영상 파일.
            metadata: ffprobe에서 추출한 영상 메타데이터.
            output_path: 트랜스코딩 결과 저장 경로.
            profile: 인코딩 프로파일 (코덱, 비트레이트, 색 공간).
            video_filter: FFmpeg 비디오 필터 문자열.
            audio_filter: FFmpeg 오디오 필터 문자열.

        Returns:
            FFmpeg 명령어 인자 리스트.
        """
        # 세로: filter_complex, 가로: -vf
        if metadata.is_portrait:
            return self.executor.build_transcode_command(
                input_path=video_file.path,
                output_path=output_path,
                profile=profile,
                filter_complex=video_filter,
                video_duration=metadata.duration_seconds,
                audio_filter=audio_filter,
                has_audio=metadata.has_audio,
                external_audio_path=external_audio_path,
                external_audio_offset=external_audio_offset,
                external_audio_mode=external_audio_mode,
                camera_audio_volume=camera_audio_volume,
                external_audio_tempo=external_audio_tempo,
                external_audio_start=external_audio_start,
                external_audio_duration=external_audio_duration,
            )
        return self.executor.build_transcode_command(
            input_path=video_file.path,
            output_path=output_path,
            profile=profile,
            video_filter=video_filter,
            video_duration=metadata.duration_seconds,
            audio_filter=audio_filter,
            has_audio=metadata.has_audio,
            external_audio_path=external_audio_path,
            external_audio_offset=external_audio_offset,
            external_audio_mode=external_audio_mode,
            camera_audio_volume=camera_audio_volume,
            external_audio_tempo=external_audio_tempo,
            external_audio_start=external_audio_start,
            external_audio_duration=external_audio_duration,
        )

    def _run_transcode(
        self,
        cmd: list[str],
        duration: float,
        job_id: int,
        output_path: Path,
        progress_info_callback: Callable[[ProgressInfo], None] | None,
    ) -> None:
        """FFmpeg를 실행하고 진행률을 DB와 UI에 동시 보고한다.

        ``progress_info_callback`` 이 지정되면 DB 저장과 UI 콜백을
        모두 호출하는 래퍼를 구성하고, 없으면 DB 저장만 수행한다.

        Args:
            cmd: FFmpeg 명령어 인자 리스트.
            duration: 영상 총 길이 (초). 진행률 퍼센트 계산에 사용.
            job_id: ``transcoding_jobs`` 테이블의 작업 ID (진행률 저장용).
            output_path: 현재 실행의 변환 경로.
            progress_info_callback: UI 진행률 업데이트 콜백 (선택).
        """
        if progress_info_callback:

            def on_progress_info(info: ProgressInfo) -> None:
                self.resume_mgr.save_progress(job_id, info.percent, expected_path=output_path)
                progress_info_callback(info)

            self.executor.run(cmd, duration, progress_info_callback=on_progress_info)
        else:
            self.executor.run(
                cmd,
                duration,
                lambda percent: self.resume_mgr.save_progress(
                    job_id, percent, expected_path=output_path
                ),
            )

    # ---------- 공개 API ----------

    def transcode_video(  # noqa: C901
        self,
        video_file: VideoFile,
        target_width: int = 3840,
        target_height: int = 2160,
        fade_duration: float = 0.5,
        fade_in_duration: float | None = None,
        fade_out_duration: float | None = None,
        denoise: bool = False,
        denoise_level: str = "medium",
        trim_silence: bool = False,
        silence_threshold: str = "-30dB",
        silence_min_duration: float = 2.0,
        stabilize: bool = False,
        stabilize_strength: str = "medium",
        stabilize_crop: str = "crop",
        lut_path: str | None = None,
        auto_lut: bool = False,
        lut_before_hdr: bool = False,
        device_luts: dict[str, str] | None = None,
        video_denoise: bool = False,
        video_denoise_strength: str = "medium",
        wb_kelvin: int | None = None,
        auto_white_balance: bool = False,
        device_wb: dict[str, str] | None = None,
        external_audio_path: Path | None = None,
        external_audio_dir: Path | None = None,
        sync_audio_clap: bool = False,
        external_audio_drift_correction: bool = False,
        external_audio_offset: float = 0.0,
        external_audio_mode: str = "replace",
        camera_audio_volume: float = 0.1,
        external_audio_min_confidence: float = 0.6,
        external_audio_match_window: float = 300.0,
        external_audio_start: float | None = None,
        external_audio_duration: float | None = None,
        metadata: VideoMetadata | None = None,
        watermark_text: str | None = None,
        watermark_position: str = "bottom-right",
        watermark_size: int = 48,
        watermark_color: str = "white",
        watermark_alpha: float = 1.0,
        progress_info_callback: Callable[[ProgressInfo], None] | None = None,
        codec: str = "hevc",
        *,
        portrait_background: str = "blur",
        external_audio_method: str | None = None,
        require_edits: bool = False,
        software_only: bool = False,
        keep_software_result: bool = False,
    ) -> tuple[Path, int, list[SilenceSegment] | None]:
        """
        단일 영상 트랜스코딩.

        Args:
            video_file: 입력 영상 파일
            codec: 출력 영상 코덱
            require_edits: 편집을 적용할 수 없을 때 해당 효과를 생략하지 않고 중단
            software_only: 하드웨어 인코더를 시도하지 않고 소프트웨어 인코더만 사용
            keep_software_result: 같은 설정으로 만든 소프트웨어 변환본이 있을 때 하드웨어로 다시
                변환하고, 실패하면 그 변환본을 그대로 사용
            target_width: 타겟 너비
            target_height: 타겟 높이
            fade_duration: 페이드 기본 지속 시간
            fade_in_duration: Fade In 지속 시간 (None이면 fade_duration 사용)
            fade_out_duration: Fade Out 지속 시간 (None이면 fade_duration 사용)
            denoise: 오디오 노이즈 제거 활성화 여부
            denoise_level: 노이즈 제거 강도 (light/medium/heavy)
            trim_silence: 무음 구간 제거 활성화 여부
            silence_threshold: 무음 기준 데시벨 (예: "-30dB")
            silence_min_duration: 최소 무음 길이 (초)
            stabilize: 영상 안정화(vidstab) 활성화 여부
            stabilize_strength: 안정화 강도 (light/medium/heavy)
            stabilize_crop: 안정화 후 크롭 모드 (crop/expand)
            lut_path: LUT 파일 경로 (직접 지정, auto_lut보다 우선)
            auto_lut: 기기 모델 기반 자동 LUT 매칭 활성화
            lut_before_hdr: LUT 필터를 HDR→SDR 변환 전에 적용
            device_luts: 기기 키워드 → LUT 파일 경로 매핑
            video_denoise: 영상 노이즈 제거(hqdn3d) 활성화 여부
            video_denoise_strength: 영상 노이즈 제거 강도 (light/medium/heavy)
            wb_kelvin: 화이트밸런스 색온도 직접 지정 (K). auto_white_balance보다 우선.
            auto_white_balance: 기기 모델 기반 자동 WB 매칭 활성화
            device_wb: 기기 키워드 → WB 프리셋 이름 매핑 (없으면 WB_DEVICE_DEFAULTS 사용)
            external_audio_path: 영상 내장 오디오 대신 사용할 외부 오디오 파일
            external_audio_dir: 영상과 매칭할 외부 오디오 후보 디렉토리
            sync_audio_clap: 내장 오디오와 외부 오디오의 박수/피크로 자동 싱크
            external_audio_drift_correction: 두 개 이상 clap으로 장시간 drift 보정
            external_audio_offset: 외부 오디오에 적용할 수동 offset(초)
            external_audio_mode: 외부 오디오 적용 방식 (replace/mix)
            camera_audio_volume: mix 모드에서 카메라 내장 오디오 볼륨
            external_audio_min_confidence: 자동 싱크 최소 신뢰도
            external_audio_match_window: 디렉토리 후보 선택 시 촬영 시각 매칭 창(초)
            external_audio_start: 긴 외부 녹음에서 사용할 시작 시점(초)
            external_audio_duration: 긴 외부 녹음에서 사용할 길이(초)
            external_audio_method: 긴 녹음의 구간 매칭 방식
            metadata: 외부에서 전달된 메타데이터(없으면 감지 실행)
            watermark_text: 워터마크 텍스트
            watermark_position: 워터마크 위치
            watermark_size: 워터마크 글자 크기
            watermark_color: 워터마크 글자 색
            watermark_alpha: 워터마크 투명도
            progress_info_callback: 상세 진행률 콜백 (UI 업데이트용)

        Returns:
            (트랜스코딩된 파일 경로, video_id, 무음 구간 리스트) 튜플

        Raises:
            FFmpegError: 트랜스코딩 실패
        """
        self._completed_job_id = None
        self.completed_encoder = None
        # 요청한 효과를 빼고 만든 결과는 효과를 적용할 수 있게 된 뒤에 다시 쓰면 안 된다.
        self._effect_skipped = False
        # 1. 메타데이터 감지 및 DB 등록
        metadata = detect_metadata(video_file.path) if metadata is None else metadata
        logger.info(f"Detected: {metadata.device_model}, {metadata.width}x{metadata.height}")
        video_id = self.register_video(video_file, metadata)

        padded_audio = (
            not metadata.has_audio
            or external_audio_path is not None
            or external_audio_dir is not None
        )

        resolved_external_audio_path = external_audio_path
        resolved_lut = lut_path
        try:
            if resolved_external_audio_path is None and external_audio_dir is not None:
                selected_audio = select_external_audio_candidate(
                    external_audio_dir,
                    video_creation_time=video_file.creation_time,
                    video_duration_seconds=metadata.duration_seconds,
                    ffprobe_path=self.executor.ffprobe_path,
                    match_window_seconds=external_audio_match_window,
                )
                resolved_external_audio_path = selected_audio.path
                logger.info(
                    "Selected external audio: %s (score=%.2f duration_delta=%.2fs "
                    "mtime_delta=%.2fs)",
                    selected_audio.path,
                    selected_audio.score,
                    selected_audio.duration_delta_seconds,
                    selected_audio.mtime_delta_seconds,
                )
            if (
                require_edits
                and (denoise or trim_silence)
                and not metadata.has_audio
                and resolved_external_audio_path is None
            ):
                if denoise:
                    raise ValueError("오디오가 없어 --denoise를 적용할 수 없습니다.")
                raise ValueError("오디오가 없어 무음 구간을 제거할 수 없습니다.")
            if resolved_lut is None and auto_lut and device_luts and metadata.device_model:
                resolved_lut = _resolve_auto_lut(
                    metadata.device_model, device_luts, require_file=require_edits
                )
                if resolved_lut:
                    logger.info(f"Auto-LUT matched: {resolved_lut} for {metadata.device_model}")
        except (ValueError, OSError) as exc:
            # 음원과 LUT가 정해져야 변환 경로를 만들고 작업을 시작할 수 있다.
            self.resume_mgr.record_preparation_failure(video_id, exc)
            raise

        resolved_wb_kelvin: int | None = wb_kelvin
        if resolved_wb_kelvin is None and auto_white_balance and metadata.device_model:
            from tubearchive.infra.ffmpeg.constants import WB_DEVICE_DEFAULTS

            effective_device_wb = device_wb if device_wb else dict(WB_DEVICE_DEFAULTS)
            resolved_wb_kelvin = _resolve_auto_wb(metadata.device_model, effective_device_wb)
            if resolved_wb_kelvin is not None:
                logger.info(
                    "Auto-WB matched: %dK for %s", resolved_wb_kelvin, metadata.device_model
                )

        # 실제 필터 인자를 재개 판단에도 사용한다. 분석 중 생기는 임시 모션 파일명은 제외한다.
        width, height = metadata.width, metadata.height
        if metadata.is_portrait and width > height:
            # FFmpeg는 표시 행렬에 따라 필터 적용 전에 영상을 회전한다.
            width, height = height, width
        build_filters = partial(
            create_combined_filter,
            source_width=width,
            source_height=height,
            total_duration=metadata.duration_seconds,
            is_portrait=metadata.is_portrait,
            target_width=target_width,
            target_height=target_height,
            fade_duration=fade_duration,
            fade_in_duration=fade_in_duration,
            fade_out_duration=fade_out_duration,
            color_transfer=metadata.color_transfer,
            denoise=denoise,
            denoise_level=denoise_level,
            video_denoise=video_denoise,
            video_denoise_strength=video_denoise_strength,
            wb_kelvin=resolved_wb_kelvin,
            lut_path=resolved_lut,
            lut_before_hdr=lut_before_hdr,
            watermark_text=watermark_text,
            watermark_position=watermark_position,
            watermark_size=watermark_size,
            watermark_color=watermark_color,
            watermark_alpha=watermark_alpha,
        )
        # 기존 완료본 키는 실제 레이아웃이 달라질 때만 변경한다.
        if metadata.is_portrait and target_width >= target_height and portrait_background != "blur":
            build_filters.keywords["portrait_background"] = portrait_background
        inputs = [video_file.path]
        if resolved_external_audio_path is not None:
            inputs.append(resolved_external_audio_path)
        if resolved_lut:
            inputs.append(Path(resolved_lut))
        states = [_input_state(path) for path in inputs]
        settings: dict[str, object] = {
            "inputs": states,
            "codec": codec,
            "filters": build_filters.keywords,
            "silence": (trim_silence, silence_threshold, silence_min_duration),
            "stabilize": (stabilize, stabilize_strength, stabilize_crop),
            "audio": (
                bool(metadata.has_audio),
                external_audio_mode,
                external_audio_offset,
                camera_audio_volume,
                external_audio_start,
                external_audio_duration,
                sync_audio_clap,
                external_audio_drift_correction,
                external_audio_min_confidence,
            ),
        }
        if resolved_external_audio_path is not None:
            # 파일명만으로 녹음이 먼저 끝나는지 알 수 없어 고정 가중치로 믹싱한 결과만 재사용한다.
            if metadata.has_audio and external_audio_mode == "mix":
                settings["mix_gain"] = "fixed"
            elif external_audio_offset < 0 or sync_audio_clap:
                # 재개 판단 시점에는 자동 싱크를 합산한 오프셋이 음수인지 알 수 없다.
                settings["replace_offset"] = "trim"
        if (
            resolved_external_audio_path is not None
            and sync_audio_clap
            and external_audio_drift_correction
        ):
            settings["drift_alignment"] = "after_atempo"
        # 파형 매칭은 첫 샘플 기준이다. 촬영 시각만 쓴 구간과 amix는 이미 영상 시간축을 따른다.
        matched_samples = sync_audio_clap or external_audio_method == "bext+correlation"
        camera_start_offset = 0.0
        if resolved_external_audio_path is not None and matched_samples:
            if metadata.audio_stream_count > 1:
                settings["matched_track"] = "0:a:0"
            if external_audio_mode == "replace":
                if metadata.audio_start_offset is None:
                    logger.warning("Camera audio start time unavailable, using sample times")
                elif metadata.audio_start_offset:
                    camera_start_offset = metadata.audio_start_offset
                    settings["camera_start_offset"] = camera_start_offset
        # 임시 파일명은 작업과 함께 DB에 저장된다. 조건을 알 수 없는 이전 이름은 불일치한다.
        if denoise:
            settings["denoise_delay"] = "compensated"
        if trim_silence:
            # 무음 제거는 두 스트림의 양쪽 경계를 함께 자른 결과만 재사용한다.
            settings["silence_trim"] = "av_edges"
        key = hashlib.sha256(json.dumps(settings).encode()).hexdigest()
        output_path = self.temp_dir / f"transcoded_{video_id}_{key}.mp4"
        existing = self.resume_mgr.find_existing_result(video_id, video_file.path)
        if existing and existing[0].name == output_path.name and None not in states:
            existing_path, existing_job_id = existing
            existing_codec = probe_video_codec(
                existing_path, ffprobe_path=self.executor.ffprobe_path
            )
            if existing_codec == codec and (
                not padded_audio
                or not self.executor.probe_clip_timing(existing_path).has_excess_audio
            ):
                logger.info("Reusing completed transcode: %s", existing_path)
                self._completed_job_id = existing_job_id
                return existing_path, video_id, None
            logger.info("Re-encoding previous result for %s: %s", codec, video_file.path)

        software_job = (
            self.job_repo.get_latest_by_video_id(video_id) if keep_software_result else None
        )
        with self._transcode_job(video_id, output_path) as job_id:
            resolved_external_audio_offset = external_audio_offset + camera_start_offset
            resolved_external_audio_tempo = 1.0
            if resolved_external_audio_path is not None:
                logger.info("Using external audio: %s", resolved_external_audio_path)
                if sync_audio_clap:
                    if external_audio_drift_correction:
                        try:
                            drift_result = calculate_clap_sync_drift(
                                video_file.path,
                                resolved_external_audio_path,
                                ffmpeg_path=self.executor.ffmpeg_path,
                            )
                            if drift_result.confidence < external_audio_min_confidence:
                                raise AudioSyncError(
                                    "Clap sync confidence too low: "
                                    f"{drift_result.confidence:.2f} "
                                    f"(min={external_audio_min_confidence:.2f})"
                                )
                            resolved_external_audio_offset += drift_result.offset_seconds
                            resolved_external_audio_tempo = drift_result.tempo_ratio
                            logger.info(
                                "Clap sync drift: offset=%.3fs tempo=%.6f "
                                "confidence=%.2f (video=%.3fs/%.3fs external=%.3fs/%.3fs)",
                                drift_result.offset_seconds,
                                drift_result.tempo_ratio,
                                drift_result.confidence,
                                drift_result.reference_start_time_seconds,
                                drift_result.reference_end_time_seconds,
                                drift_result.external_start_time_seconds,
                                drift_result.external_end_time_seconds,
                            )
                        except AudioSyncError as drift_error:
                            self._effect_skipped = True
                            logger.warning(
                                "Drift correction failed, falling back to single clap sync: %s",
                                drift_error,
                            )
                            sync_result = calculate_clap_sync_offset(
                                video_file.path,
                                resolved_external_audio_path,
                                ffmpeg_path=self.executor.ffmpeg_path,
                            )
                            if sync_result.confidence < external_audio_min_confidence:
                                raise AudioSyncError(
                                    "Clap sync confidence too low: "
                                    f"{sync_result.confidence:.2f} "
                                    f"(min={external_audio_min_confidence:.2f})"
                                ) from drift_error
                            resolved_external_audio_offset += sync_result.offset_seconds
                            logger.info(
                                "Clap sync: offset=%.3fs confidence=%.2f "
                                "(video=%.3fs external=%.3fs)",
                                sync_result.offset_seconds,
                                sync_result.confidence,
                                sync_result.reference_time_seconds,
                                sync_result.external_time_seconds,
                            )
                    else:
                        sync_result = calculate_clap_sync_offset(
                            video_file.path,
                            resolved_external_audio_path,
                            ffmpeg_path=self.executor.ffmpeg_path,
                        )
                        if sync_result.confidence < external_audio_min_confidence:
                            raise AudioSyncError(
                                "Clap sync confidence too low: "
                                f"{sync_result.confidence:.2f} "
                                f"(min={external_audio_min_confidence:.2f})"
                            )
                        resolved_external_audio_offset += sync_result.offset_seconds
                        logger.info(
                            "Clap sync: offset=%.3fs confidence=%.2f (video=%.3fs external=%.3fs)",
                            sync_result.offset_seconds,
                            sync_result.confidence,
                            sync_result.reference_time_seconds,
                            sync_result.external_time_seconds,
                        )
                logger.info(
                    "External audio report: source=%s mode=%s offset=%.3fs tempo=%.6f",
                    resolved_external_audio_path,
                    external_audio_mode,
                    resolved_external_audio_offset,
                    resolved_external_audio_tempo,
                )

            profile = (
                get_fallback_profile(codec)
                if software_only
                else get_profiles(codec, ffmpeg_path=self.executor.ffmpeg_path)[0]
            )
            silence_segments: list[SilenceSegment] | None = None
            duration = metadata.duration_seconds
            if trim_silence and resolved_external_audio_path is not None:
                # 구간 선택·동기화·믹싱 전 녹음의 무음 위치는 영상의 무음 위치와 다를 수 있다.
                logger.warning(
                    "외부 오디오 사용 시 영상 길이와 싱크 보존을 위해 --trim-silence를 건너뜁니다."
                )
            elif trim_silence and not metadata.has_audio:
                logger.info("No audio stream, skipping silence analysis")
            elif trim_silence:
                try:
                    silence_segments = SilenceAnalyzer(self.executor).analyze(
                        video_file.path,
                        threshold=silence_threshold,
                        min_duration=silence_min_duration,
                        for_trim=True,
                    )
                    trim_rate = profile.frame_rate if metadata.is_vfr else None
                    fps = float(Fraction(trim_rate)) if trim_rate else metadata.fps
                    video_end = duration + metadata.video_start_offset
                    bounds = silence_trim_bounds(
                        silence_segments,
                        video_end,
                        fps,
                        metadata.audio_sample_rate,
                        # VFR만 fps 필터가 파일 시작 시각부터 새 프레임을 만든다.
                        frame_origin=0.0 if trim_rate else metadata.video_start_offset,
                    )
                    duration = video_end
                    if bounds:
                        start, end = bounds
                        duration = (video_end if end is None else end) - start
                        logger.info("Keeping video and audio from %.6fs for %.6fs", start, duration)
                    build_filters = partial(
                        build_filters,
                        total_duration=duration,
                        trim_bounds=bounds,
                        trim_frame_rate=trim_rate,
                    )
                except (FFmpegError, ValueError) as e:
                    if require_edits:
                        raise
                    self._effect_skipped = True
                    logger.warning(f"Silence analysis failed, skipping trim: {e}")

            stabilization = (
                VidstabAnalyzer(self.executor).transform_filter(
                    video_file.path,
                    self.temp_dir,
                    StabilizeStrength(stabilize_strength),
                    StabilizeCrop(stabilize_crop),
                )
                if stabilize
                else nullcontext("")
            )
            # 분석 결과와 모션 파일은 모든 인코더 재시도가 끝날 때까지 유지한다.
            with (
                _set_aside(output_path if software_job else None) as software_result,
                stabilization as transform,
            ):
                if require_edits and stabilize and not transform:
                    raise ValueError("영상 안정화 분석에 실패했습니다.")
                if transform:
                    logger.info("Vidstab: strength=%s, crop=%s", stabilize_strength, stabilize_crop)
                elif stabilize:
                    self._effect_skipped = True
                watermark_enabled = bool(watermark_text)
                filters = build_filters(stabilize_filter=transform)
                # 워터마크 제거와 인코더 전환을 합쳐 최대 두 번 재시도한다.
                retries_left = 2
                while True:
                    try:
                        cmd = self._build_transcode_cmd(
                            video_file,
                            metadata,
                            output_path,
                            profile,
                            *filters,
                            resolved_external_audio_path,
                            resolved_external_audio_offset,
                            external_audio_mode,
                            camera_audio_volume,
                            resolved_external_audio_tempo,
                            external_audio_start,
                            external_audio_duration,
                        )
                        self._run_transcode(
                            cmd,
                            duration,
                            job_id,
                            output_path,
                            progress_info_callback,
                        )
                    except FFmpegError as exc:
                        if is_input_error(exc.stderr):
                            raise
                        if retries_left:
                            retries_left -= 1
                            if watermark_enabled and is_missing_drawtext_filter(
                                str(exc), exc.stderr
                            ):
                                if require_edits:
                                    raise
                                logger.warning("drawtext unavailable, retrying without watermark")
                                watermark_enabled = False
                                self._effect_skipped = True
                                filters = build_filters(
                                    stabilize_filter=transform,
                                    watermark_text=None,
                                )
                                continue
                            if "videotoolbox" in profile.video_codec.lower():
                                profile = get_fallback_profile(codec)
                                if software_job and software_result:
                                    software_result.replace(output_path)
                                    # 효과를 뺐는지는 이 변환본을 만든 작업의 기록을 따른다.
                                    recorded = software_job.temp_file_state or ""
                                    self._effect_skipped = FINISHED_RESULT_MARK not in recorded
                                    break
                                logger.warning(
                                    "VideoToolbox failed, retrying with %s", profile.video_codec
                                )
                                continue
                        raise
                    break

            # 조각 단위 MP4는 중간에서 끊겨도 정상 EOF처럼 디코딩될 수 있다.
            if video_file.path.stat().st_size != video_file.size_bytes:
                raise OSError(f"변환 중 원본 영상 크기가 변경됐습니다: {video_file.path}")

            if padded_audio:
                self.executor.trim_padded_audio(output_path)

        self._completed_job_id = job_id
        self.completed_encoder = profile.video_codec
        logger.info("Transcoding completed with %s: %s", profile.name, output_path)
        return output_path, video_id, silence_segments

    def close(self) -> None:
        """리소스 정리."""
        self.conn.close()

    def __enter__(self) -> Transcoder:
        """Context manager 진입."""
        return self

    def __exit__(self, *args: object) -> None:
        """Context manager 종료."""
        self.close()
