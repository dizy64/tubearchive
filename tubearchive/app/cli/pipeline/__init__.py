"""파이프라인 관련 함수 및 데이터 클래스.

트랜스코딩·병합·DB 저장·후처리(BGM, 자막, 아카이브, 백업 등)
파이프라인 구성 요소를 담는다.

``main.py`` 에서 re-export 되므로 외부 임포트 경로는 변경 없이
``tubearchive.app.cli.main`` 을 그대로 사용할 수 있다.
"""

from __future__ import annotations

import fcntl
import logging
import os
import shutil
import tempfile
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path

from tubearchive.app.cli.context import PipelineContext, StageEvent
from tubearchive.app.cli.duplicates import AllVideosSkippedError, DuplicateScan, find_duplicates

# Re-export submodule symbols so ``tubearchive.app.cli.pipeline.<name>`` keeps
# exposing every public/private name it did before the package split.
from tubearchive.app.cli.pipeline.archive import (
    _archive_originals,
    _prompt_archive_delete_confirmation,
    _run_backup,
)
from tubearchive.app.cli.pipeline.io_utils import (
    _emit_progress,
    _get_media_duration,
    _has_audio_stream,
    _to_video_file,
    check_output_disk_space,
    get_output_filename,
    get_temp_dir,
)
from tubearchive.app.cli.pipeline.persistence import (
    _link_merge_job_to_project,
    _mark_transcoding_jobs_merged,
    save_merge_job_to_db,
)
from tubearchive.app.cli.pipeline.postprocess import (
    _apply_bgm_mixing,
    _apply_post_merge_loudnorm,
    _apply_post_merge_processing,
    _apply_subtitle_burn,
    _detect_silence_only,
    _generate_thumbnails,
    _generate_timelapse,
    _print_quality_report,
    subtitle_burn_path,
    timelapse_output_path,
)
from tubearchive.app.cli.pipeline.single_file import (
    handle_single_file_upload,
)
from tubearchive.app.cli.pipeline.transcode import (
    TranscodeOptions,
    TranscodeResult,
    _build_transcode_options,
    _can_skip_transcoding,
    _collect_clip_info,
    _make_watermark_text,
    _run_skip_transcoding,
    _transcode_parallel,
    _transcode_sequential,
    _transcode_single,
)
from tubearchive.app.cli.progress import pause_cli_progress
from tubearchive.app.cli.validators import PresetError, ValidatedArgs, direct_upload_if_single
from tubearchive.config import HooksConfig
from tubearchive.domain.media.audio_sync import ExternalAudioSegment
from tubearchive.domain.media.detector import (
    detect_metadata,
    probe_concurrently,
    probe_video_encoder,
)
from tubearchive.domain.media.grouper import (
    FileSequenceGroup,
    compute_fade_map,
    group_sequences,
    reorder_with_groups,
)
from tubearchive.domain.media.hooks import HookContext, run_hooks
from tubearchive.domain.media.merger import Merger, output_stat
from tubearchive.domain.media.ordering import (
    SortKey,
    filter_videos,
    interactive_reorder,
    print_video_list,
    sort_videos,
)
from tubearchive.domain.media.scanner import SPLIT_PARTS_MARKER, check_source_speeds, scan_videos
from tubearchive.domain.models.video import FadeConfig, VideoFile
from tubearchive.domain.services.external_audio import (
    analyze_long_external_audio,
    analyze_long_external_audio_from_dir,
    apply_clip_adjustments,
)
from tubearchive.infra.db.repository import SplitJobRepository
from tubearchive.infra.ffmpeg.profiles import get_fallback_profile
from tubearchive.shared.progress import format_size
from tubearchive.shared.validators import validate_output_path

logger = logging.getLogger(__name__)

# Names exported from the package namespace. Listing the re-exported submodule
# symbols here marks them as explicit exports for mypy's implicit-reexport check.
__all__ = [
    "TranscodeOptions",
    "TranscodeResult",
    "_apply_bgm_mixing",
    "_apply_ordering",
    "_apply_post_merge_loudnorm",
    "_apply_subtitle_burn",
    "_archive_originals",
    "_can_skip_transcoding",
    "_cleanup_temp",
    "_cmd_dry_run",
    "_collect_clip_info",
    "_detect_silence_only",
    "_emit_progress",
    "_generate_thumbnails",
    "_generate_timelapse",
    "_get_media_duration",
    "_has_audio_stream",
    "_is_file_in_use",
    "_link_merge_job_to_project",
    "_make_watermark_text",
    "_mark_transcoding_jobs_merged",
    "_print_quality_report",
    "_print_summary",
    "_prompt_archive_delete_confirmation",
    "_resolve_output_path",
    "_run_backup",
    "_run_error_hook",
    "_run_skip_transcoding",
    "_to_video_file",
    "_transcode_parallel",
    "_transcode_sequential",
    "_transcode_single",
    "check_output_disk_space",
    "get_output_filename",
    "get_temp_dir",
    "handle_single_file_upload",
    "run_pipeline",
    "save_merge_job_to_db",
]


def _apply_ordering(
    video_files: list[VideoFile],
    validated_args: ValidatedArgs,
    *,
    allow_interactive: bool = True,
    context: PipelineContext | None = None,
) -> list[VideoFile]:
    """필터링·정렬·인터랙티브 재정렬을 순차 적용한다.

    Args:
        video_files: 스캔된 영상 파일 리스트
        validated_args: 검증된 CLI 인자
        allow_interactive: ``--reorder`` 인터랙티브 모드 허용 여부
            (dry-run에서는 False)

    Returns:
        최종 순서의 영상 파일 리스트

    Raises:
        ValueError: 필터 적용 후 파일이 없거나 재정렬 후 파일이 없을 때
    """
    if validated_args.exclude_patterns or validated_args.include_only_patterns:
        video_files = filter_videos(
            video_files,
            exclude_patterns=validated_args.exclude_patterns,
            include_only_patterns=validated_args.include_only_patterns,
        )
        if not video_files:
            raise ValueError("All files excluded by filter patterns")

    if validated_args.sort_key != "time":
        video_files = sort_videos(video_files, SortKey(validated_args.sort_key))

    if allow_interactive and validated_args.reorder:
        with pause_cli_progress():
            video_files = interactive_reorder(
                video_files, input_fn=context.prompt if context else None
            )
        if not video_files:
            raise ValueError("No files remaining after reorder")

    return video_files


def _resolve_output_path(validated_args: ValidatedArgs) -> Path:
    """출력 파일 경로를 결정한다.

    우선순위: ``--output`` 직접 지정 > ``--output-dir`` + 자동 파일명.

    Args:
        validated_args: 검증된 CLI 인자

    Returns:
        최종 출력 파일 경로
    """
    if validated_args.output:
        return validated_args.output
    output_filename = get_output_filename(validated_args.targets)
    output_dir = validated_args.output_dir or Path.cwd()
    return output_dir / output_filename


def _derived_output_paths(output: Path, args: ValidatedArgs) -> list[Path]:
    paths = []
    if args.subtitle:
        paths.append(output.with_suffix(f".{args.subtitle_format}"))
        if args.subtitle_burn:
            paths.append(subtitle_burn_path(output))
    if args.timelapse_speed:
        paths.append(timelapse_output_path(output, args.timelapse_speed, args.output_dir))
    return paths


def _scan_for_deduplication(videos: list[VideoFile], args: ValidatedArgs) -> DuplicateScan:
    """실행과 dry-run이 같은 입력과 출력 충돌을 검사한다."""
    if not videos:
        raise ValueError("No video files found")
    scan = find_duplicates(videos, args.duplicate_threshold, skip=True)
    if not scan.retained:
        raise AllVideosSkippedError("모두 중복이어서 처리할 영상이 없습니다.")

    # 지문 이력의 근거인 이전 병합본과 제외한 원본을 새 결과로 덮어쓰지 않는다.
    output = _resolve_output_path(args)
    validate_output_path(output, allow_overwrite=False)
    for path in _derived_output_paths(output, args):
        validate_output_path(path, allow_overwrite=False)
    if not args.dry_run:
        _check_output_hardlinks(output, "--skip-duplicates")
    return scan


def _check_output_hardlinks(output: Path, operation: str) -> None:
    """덮어쓰기 없이 완성본을 공개할 수 있는지 변환 전에 출력 볼륨에서 확인한다."""
    with tempfile.TemporaryDirectory(dir=output.parent, prefix=".tubearchive-") as folder:
        probe = Path(folder) / "probe"
        probe.touch()
        try:
            (probe.parent / "link").hardlink_to(probe)
        except OSError as exc:
            raise OSError(f"{operation}: 하드 링크 생성 실패: {output.parent} ({exc})") from exc


def _is_file_in_use(path: Path) -> bool:
    """파일이 다른 프로세스에 의해 사용 중인지 확인한다 (비차단).

    배타적 락(LOCK_EX | LOCK_NB) 획득을 시도하여 다른 프로세스가
    파일을 열고 있는지 감지한다. 락 획득 실패 시 사용 중으로 판단.
    """
    try:
        with path.open("r+b") as f:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return False
    except OSError:
        return True


def _cleanup_temp(
    temp_dir: Path,
    results: list[TranscodeResult],
    final_path: Path,
) -> None:
    """임시 파일 및 폴더를 정리한다.

    트랜스코딩 스킵(stream-copy concat) 경로에서는
    ``TranscodeResult.output_path``가 *원본 입력 파일 경로*를 가리킨다.
    이를 무차별 unlink하면 사용자의 원본 클립이 삭제되므로,
    ``temp_dir`` 하위의 파일만 삭제하도록 제한한다.
    """
    logger.info("Cleaning up temporary files...")
    has_in_use_file = False
    for r in results:
        if (
            r.output_path.exists()
            and r.output_path != final_path
            and temp_dir in r.output_path.parents
        ):
            if _is_file_in_use(r.output_path):
                has_in_use_file = True
                logger.warning(f"  Skipping (in use by another process): {r.output_path}")
            else:
                r.output_path.unlink()
                logger.debug(f"  Removed: {r.output_path}")

    # 임시 폴더 삭제
    if temp_dir.exists():
        if has_in_use_file:
            logger.warning("Preserving temp directory because a file is still in use: %s", temp_dir)
            return
        try:
            shutil.rmtree(temp_dir)
            logger.info(f"Removed temp directory: {temp_dir}")
        except OSError as e:
            logger.warning(f"Failed to remove temp directory: {e}")


def _print_summary(summary_markdown: str | None) -> None:
    """병합 요약 마크다운을 구분선과 함께 콘솔에 출력한다.

    Args:
        summary_markdown: 출력할 마크다운 문자열. ``None`` 이면 무시.
    """
    if not summary_markdown:
        return
    print("\n" + "=" * 60)
    print("📋 SUMMARY (Copy & Paste)")
    print("=" * 60)
    print(summary_markdown)
    print("=" * 60 + "\n")


def _run_error_hook(
    hooks: HooksConfig,
    error: Exception,
    *,
    output_path: Path | None = None,
    validated_args: ValidatedArgs | None = None,
) -> None:
    """실패 시 on_error 훅을 실행."""
    # Lazy import: callers patch tubearchive.app.cli.main.run_hooks
    from tubearchive.app.cli.main import run_hooks as _run_hooks  # type: ignore[attr-defined]

    input_paths = tuple(validated_args.targets) if validated_args is not None else ()
    _run_hooks(
        hooks,
        "on_error",
        context=HookContext(
            output_path=output_path,
            input_paths=input_paths,
            error_message=str(error),
        ),
    )


@dataclass(frozen=True)
class _VideoAssembly:
    """트랜스코딩 직전 단계의 입력 구성 결과.

    템플릿 삽입·시퀀스 그룹핑·fade_map·외부 오디오 세그먼트를 한 번에 산출해
    ``run_pipeline`` 의 본체를 단순화한다.
    """

    video_files: list[VideoFile]  # 템플릿이 삽입된 최종 트랜스코딩 대상
    main_video_files: list[VideoFile]  # 템플릿 제외, 그룹핑/재정렬된 메인 클립
    groups: list[FileSequenceGroup]
    fade_map: dict[Path, FadeConfig]
    temp_dir: Path
    external_audio_segments: dict[Path, ExternalAudioSegment] | None
    template_intro_file: VideoFile | None
    template_outro_file: VideoFile | None


def _prepare_video_assembly(
    validated_args: ValidatedArgs,
    video_files: list[VideoFile],
) -> _VideoAssembly:
    """템플릿 삽입·그룹핑·fade_map·외부 오디오 세그먼트를 계산해 조립 결과를 반환한다.

    스캔·정렬이 끝난 ``video_files`` 를 받아 트랜스코딩 단계가 필요로 하는 모든
    입력 구성을 산출한다. 부수효과 없이(임시 디렉토리 생성 제외) 값만 만든다.
    """
    # 템플릿 삽입 (템플릿은 검증 및 파일 존재 확인을 validate_args에서 수행)
    main_video_files = list(video_files)
    template_intro_file: VideoFile | None = None
    template_outro_file: VideoFile | None = None
    main_paths = {vf.path for vf in main_video_files}

    if validated_args.template_intro and validated_args.template_intro not in main_paths:
        template_intro_file = _to_video_file(validated_args.template_intro)

    if (
        validated_args.template_outro
        and validated_args.template_outro not in main_paths
        and (
            template_intro_file is None or template_intro_file.path != validated_args.template_outro
        )
    ):
        template_outro_file = _to_video_file(validated_args.template_outro)

    # 그룹핑 및 재정렬
    if validated_args.group_sequences:
        groups = group_sequences(main_video_files)
        main_video_files = reorder_with_groups(main_video_files, groups)
        for group in groups:
            if len(group.files) > 1:
                logger.info(
                    "연속 시퀀스 감지: %s (%d개 파일)",
                    group.group_id,
                    len(group.files),
                )
    else:
        groups = [
            FileSequenceGroup(files=(video_file,), group_id=f"s_{i}")
            for i, video_file in enumerate(main_video_files)
        ]

    fade_map = compute_fade_map(
        groups=groups,
        default_fade=validated_args.fade_duration,
    )

    # 트랜스코딩용 임시 디렉토리 (이후 단계에서도 공유)
    temp_dir = get_temp_dir()
    logger.info(f"Using temp directory: {temp_dir}")

    external_audio_segments: dict[Path, ExternalAudioSegment] | None = None
    if validated_args.external_audio_scope == "long":
        if validated_args.external_audio_path:
            external_audio_segments = analyze_long_external_audio(
                main_video_files,
                validated_args.external_audio_path,
                wav_start_offset_seconds=validated_args.external_audio_wav_offset,
            )
        elif validated_args.external_audio_dir:
            external_audio_segments = analyze_long_external_audio_from_dir(
                main_video_files,
                validated_args.external_audio_dir,
                temp_dir,
                wav_start_offset_seconds=validated_args.external_audio_wav_offset,
                clip_adjustments=validated_args.external_audio_clip_adjustments,
            )

        if (
            external_audio_segments
            and validated_args.external_audio_clip_adjustments
            and validated_args.external_audio_path
        ):
            external_audio_segments = apply_clip_adjustments(
                external_audio_segments,
                validated_args.external_audio_clip_adjustments,
            )

    # 템플릿 클립을 트랜스코딩 대상 목록에 삽입하고 경계 fade를 조정한다.
    video_files = list(main_video_files)
    if template_intro_file is not None:
        video_files.insert(0, template_intro_file)
        fade_map[template_intro_file.path] = FadeConfig(
            fade_in=validated_args.fade_duration,
            fade_out=0.0,
        )
        first_main = main_video_files[0]
        first_fade = fade_map.get(first_main.path)
        if first_fade is not None:
            fade_map[first_main.path] = FadeConfig(
                fade_in=0.0,
                fade_out=first_fade.fade_out,
            )

    if template_outro_file is not None:
        video_files.append(template_outro_file)
        fade_map[template_outro_file.path] = FadeConfig(
            fade_in=0.0,
            fade_out=validated_args.fade_duration,
        )
        last_main = main_video_files[-1]
        last_fade = fade_map.get(last_main.path)
        if last_fade is not None:
            fade_map[last_main.path] = FadeConfig(
                fade_in=last_fade.fade_in,
                fade_out=0.0,
            )

    return _VideoAssembly(
        video_files=video_files,
        main_video_files=main_video_files,
        groups=groups,
        fade_map=fade_map,
        temp_dir=temp_dir,
        external_audio_segments=external_audio_segments,
        template_intro_file=template_intro_file,
        template_outro_file=template_outro_file,
    )


def _run_splitting(
    final_path: Path,
    validated_args: ValidatedArgs,
    merge_job_id: int | None,
    *,
    output_parent: Path | None = None,
) -> list[Path]:
    """``--split-duration`` / ``--split-size`` 지정 시 원본 또는 병합본을 분할하고 DB에 기록한다.

    분할/DB 저장 실패는 전체 파이프라인을 중단하지 않고 경고만 남긴다(비필수 단계).
    분할이 비활성이거나 결과가 없으면 빈 리스트를 반환한다.
    """
    if not (validated_args.split_duration or validated_args.split_size):
        return []

    from tubearchive.domain.media.splitter import SplitOptions, VideoSplitter

    splitter = VideoSplitter()
    split_opts = SplitOptions(
        duration=(
            splitter.parse_duration(validated_args.split_duration)
            if validated_args.split_duration
            else None
        ),
        size=(
            splitter.parse_size(validated_args.split_size) if validated_args.split_size else None
        ),
    )

    split_criterion = "duration" if split_opts.duration else "size"
    split_value = validated_args.split_duration or validated_args.split_size or ""
    logger.info("Splitting video...")
    split_files: list[Path] = []
    try:
        # 원본과 병합본 모두 기존 파일을 덮어쓰거나 다음 스캔에서 파트를 재수집하지 않게 분리한다.
        parent = (output_parent or final_path.parent).resolve(strict=True)
        part_dir = Path(tempfile.mkdtemp(prefix="parts-", dir=parent))
        print(f"분할 폴더: {part_dir}", flush=True)
        (part_dir / SPLIT_PARTS_MARKER).touch(exist_ok=False)
        split_files = splitter.split_video(final_path, part_dir, split_opts)
        if split_files:
            print(f"\n✂️  영상 {len(split_files)}개로 분할:")
            for sf in split_files:
                file_size = sf.stat().st_size if sf.exists() else 0
                size_str = format_size(file_size)
                print(f"  - {sf.name} ({size_str})")

            # DB에 split job 저장
            if merge_job_id is not None:
                try:
                    from tubearchive.app.cli.main import (
                        database_session,  # lazy: avoids circular import
                    )

                    with database_session() as conn:
                        split_repo = SplitJobRepository(conn)
                        split_repo.create(
                            merge_job_id=merge_job_id,
                            split_criterion=split_criterion,
                            split_value=split_value,
                            output_files=split_files,
                        )
                    logger.debug("Split job saved to database")
                except Exception as e:
                    logger.warning(f"Failed to save split job to DB: {e}")
    except Exception as e:
        logger.warning(f"Failed to split video: {e}")
        print(f"\n⚠️  영상 분할 실패: {e}")

    return split_files


def _scan_inputs(
    validated_args: ValidatedArgs, context: PipelineContext
) -> tuple[list[VideoFile], DuplicateScan | None]:
    """스캔과 정렬, 중복 제외를 끝낸 뒤 실제 처리할 입력을 검증한다."""
    logger.info("Scanning video files...")
    video_files = scan_videos(validated_args.targets)

    if not video_files:
        logger.error("No video files found")
        raise ValueError("No video files found")

    logger.info(f"Found {len(video_files)} video files")
    for video_file in video_files:
        logger.info(f"  - {video_file.path.name}")

    context.check_cancelled()
    video_files = _apply_ordering(video_files, validated_args, context=context)
    check_source_speeds(video_files)
    scan = None
    if validated_args.skip_duplicates:
        scan = _scan_for_deduplication(video_files, validated_args)
        video_files = scan.retained

    has_external_audio = validated_args.external_audio_path or validated_args.external_audio_dir
    if has_external_audio and validated_args.trim_silence and validated_args.upload:
        raise ValueError(
            "외부 오디오에 --trim-silence를 적용할 수 없어 업로드를 중단합니다. "
            "먼저 외부 오디오를 적용한 뒤 결과 영상에 --trim-silence를 사용하세요."
        )
    if (
        has_external_audio
        and validated_args.external_audio_scope != "long"
        and len(video_files) != 1
    ):
        raise ValueError("external audio currently supports exactly one input video")

    return video_files, scan


def _single_processed_upload(args: ValidatedArgs, count: int) -> bool:
    return count == 1 and args.upload and not direct_upload_if_single(args)


def _run_transcoding(
    assembly: _VideoAssembly,
    validated_args: ValidatedArgs,
    context: PipelineContext,
) -> list[TranscodeResult]:
    """입력 조립 결과로 옵션을 만들고 복사·순차·병렬 실행 중 하나를 선택한다."""
    templates = (assembly.template_intro_file, assembly.template_outro_file)
    transcode_opts = _build_transcode_options(
        validated_args,
        assembly.fade_map,
        assembly.external_audio_segments,
        template_paths=frozenset(clip.path for clip in templates if clip is not None),
    )

    if _single_processed_upload(validated_args, len(assembly.main_video_files)):
        # 같은 경로의 이전 완료본이나 요청한 편집이 빠진 결과가 전송되지 않도록 한다.
        transcode_opts = replace(transcode_opts, no_resume=True, require_edits=True)

    if validated_args.stabilize:
        logger.info(
            "영상 안정화 활성화 (vidstab 2-pass, strength=%s, crop=%s) "
            "— 트랜스코딩 시간이 증가합니다",
            validated_args.stabilize_strength,
            validated_args.stabilize_crop,
        )

    can_skip, skip_reason, metadata_cache = _can_skip_transcoding(
        assembly.main_video_files,
        transcode_opts,
        validated_args,
        assembly.template_intro_file,
        assembly.template_outro_file,
    )
    parallel = validated_args.parallel
    if can_skip:
        logger.info(f"트랜스코딩 스킵 (stream-copy 모드): {skip_reason}")
        # 템플릿이 있으면 복사 병합 판정에서 이미 제외된다.
        return _run_skip_transcoding(
            assembly.main_video_files,
            assembly.temp_dir,
            metadata_cache,
            context=context,
            no_resume=transcode_opts.no_resume,
        )
    logger.debug("Skip not eligible: %s", skip_reason)
    if validated_args.auto_portrait:
        # 템플릿도 같은 해상도로 병합해야 한다. 스킵 판정에서 읽은 정보는 재사용한다.
        for clip in assembly.video_files:
            if clip.path not in metadata_cache:
                metadata_cache[clip.path] = detect_metadata(clip.path)
            if not metadata_cache[clip.path].is_portrait:
                break
        else:
            transcode_opts = replace(transcode_opts, vertical_output=True)
            logger.info("모든 입력이 세로 영상이므로 2160x3840으로 출력합니다.")

    def transcode(videos: list[VideoFile], opts: TranscodeOptions) -> list[TranscodeResult]:
        if parallel > 1:
            logger.info(f"Starting parallel transcoding (workers: {parallel})...")
            return _transcode_parallel(
                videos,
                assembly.temp_dir,
                parallel,
                opts,
                context=context,
                metadata_cache=metadata_cache,
            )
        logger.info("Starting transcoding...")
        return _transcode_sequential(
            videos,
            assembly.temp_dir,
            opts,
            context=context,
            metadata_cache=metadata_cache,
        )

    results = transcode(assembly.video_files, transcode_opts)

    def transcode_again(
        indices: list[int], *, software_only: bool = False, keep_software_result: bool = False
    ) -> None:
        opts = replace(
            transcode_opts,
            no_resume=True,
            software_only=software_only,
            keep_software_result=keep_software_result,
        )
        encoded = transcode([assembly.video_files[i] for i in indices], opts)
        for i, result in zip(indices, encoded, strict=True):
            results[i] = result

    if incompatible := _find_incompatible_reuse(results, assembly.temp_dir):
        logger.warning(
            "인코더가 달라 그대로 합칠 수 없으므로 이전 변환본 %d개를 다시 변환합니다.",
            len(incompatible),
        )
        transcode_again(incompatible)
    _unify_encoders(results, transcode_opts.codec, transcode_again)
    return results


def _unify_encoders(
    results: list[TranscodeResult], codec: str, transcode_again: Callable[..., None]
) -> None:
    """이번에 변환한 클립 중 일부만 소프트웨어 인코더로 바뀌었으면 하나로 맞춘다.

    일시적인 실패라면 그 클립만 하드웨어로 다시 변환하는 편이 훨씬 빠르다. 또 실패하면 그 클립은
    이미 만든 소프트웨어 변환본을 쓰고, 하드웨어로 변환한 클립을 소프트웨어로 다시 변환한다.
    FFmpeg는 H.264를 이어 붙일 때만 클립마다 디코딩 설정을 넣어 주므로 H.264는 섞여도 된다.
    """
    software = get_fallback_profile(codec).video_codec
    for software_only in (False, True):
        # 재사용한 변환본은 _find_incompatible_reuse()가 이미 이번 결과와 맞췄다.
        if codec == "h264" or len({r.encoder for r in results if r.encoder}) < 2:
            return
        indices = [i for i, r in enumerate(results) if (r.encoder == software) != software_only]
        if software_only:
            message = "하드웨어 인코더가 다시 실패해 나머지 클립 %d개도 소프트웨어로 변환합니다."
        else:
            message = "인코더가 달라 그대로 합칠 수 없으므로 클립 %d개를 다시 변환합니다."
        logger.warning(message, len(indices))
        transcode_again(
            indices, software_only=software_only, keep_software_result=not software_only
        )


def _find_incompatible_reuse(results: list[TranscodeResult], temp_dir: Path) -> list[int]:
    """클립마다 인코더가 다르면 이전 실행에서 가져온 변환본의 순번을 모두 반환한다.

    HEVC를 복사 병합하면 첫 클립의 디코딩 설정(SPS·PPS)만 남는다. 하드웨어 인코더를 쓸 수
    없어 소프트웨어로 전환한 클립이 섞이면 이 설정이 맞지 않아 뒤쪽 클립의 화면이 깨진다.
    설정값은 세로 클립의 화소 비율만 달라도 바뀌므로 인코더 이름과 버전을 비교한다.
    """
    reused = [i for i, result in enumerate(results) if temp_dir not in result.output_path.parents]
    if len(results) < 2 or not reused:
        return []
    encoders = set(probe_concurrently(probe_video_encoder, [r.output_path for r in results]))
    return reused if len(encoders) > 1 or None in encoders else []


def _merge_videos(
    assembly: _VideoAssembly,
    results: list[TranscodeResult],
    validated_args: ValidatedArgs,
    context: PipelineContext,
    *,
    output_path: Path,
    previous_output: os.stat_result | None,
    overwrite: bool,
) -> Path:
    """템플릿까지 병합하고 완료 훅에는 전체 입력, 알림에는 본편 수를 전달한다."""
    logger.info("Merging videos...")
    final_path = Merger(temp_dir=assembly.temp_dir).merge(
        [r.output_path for r in results],
        output_path,
        overwrite=overwrite,
        source_sizes={v.path: v.size_bytes for v in assembly.video_files},
        previous_output=previous_output,
    )
    logger.info(f"Final output: {final_path}")
    context.check_cancelled()

    run_hooks(
        validated_args.hooks,
        "on_merge",
        context=HookContext(
            output_path=final_path,
            input_paths=tuple(vf.path for vf in assembly.video_files),
        ),
    )

    # 알림: 병합 완료
    if context.notifier:
        from tubearchive.infra.notification import merge_complete_event

        context.notifier.notify(
            merge_complete_event(
                output_path=str(final_path),
                file_count=len(assembly.main_video_files),
                total_size_bytes=final_path.stat().st_size if final_path.exists() else 0,
            )
        )

    return final_path


def _generate_additional_outputs(
    final_path: Path,
    validated_args: ValidatedArgs,
    merge_job_id: int | None,
    generated_thumbnail_paths: list[Path] | None,
    context: PipelineContext,
    *,
    overwrite: bool,
) -> tuple[list[Path], Path | None]:
    """썸네일을 호출자에게 전달하고 백업 대상인 분할본과 타임랩스를 반환한다."""
    if generated_thumbnail_paths is not None:
        generated_thumbnail_paths.clear()

    context.check_cancelled()
    if validated_args.thumbnail:
        thumbnail_paths = _generate_thumbnails(final_path, validated_args, overwrite=overwrite)
        if generated_thumbnail_paths is not None:
            generated_thumbnail_paths.extend(thumbnail_paths)
        if thumbnail_paths:
            print(f"\n🖼️  썸네일 {len(thumbnail_paths)}장 생성:")
            for tp in thumbnail_paths:
                print(f"  - {tp}")

    context.check_cancelled()
    split_files = _run_splitting(final_path, validated_args, merge_job_id)

    timelapse_path: Path | None = None
    if validated_args.timelapse_speed:
        context.check_cancelled()
        timelapse_path = _generate_timelapse(final_path, validated_args, overwrite=overwrite)
        if timelapse_path:
            print(f"\n⏩ 타임랩스 ({validated_args.timelapse_speed}x) 생성:")
            print(f"  - {timelapse_path}")

    return split_files, timelapse_path


def _record_merged_jobs(
    results: list[TranscodeResult],
    main_clips: list[tuple[TranscodeResult, VideoFile]],
    scan: DuplicateScan | None,
    *,
    kept: bool = False,
) -> None:
    """전체 작업을 병합 처리하고 본편 원본에만 검증한 지문을 기록한다.

    임시 파일을 남기는 실행(``kept``)만 변환본을 다음 실행에서 다시 쓸 수 있게 한다.
    """
    merged_outputs = []
    for result in results:
        if result.job_id is None:
            logger.warning(
                "Skipping merged status for video_id=%s: missing job_id", result.video_id
            )
            continue
        merged_outputs.append((result.job_id, result.output_path))
    if scan is not None:
        try:
            scan.check_sources()
        except OSError, ValueError:
            # 원본이 바뀌었거나 확인할 수 없으면 지문 없이 병합만 기록해 변환본 재사용을 막는다.
            _mark_transcoding_jobs_merged(merged_outputs, fingerprints={}, kept=False)
            raise
        fingerprints = {
            r.job_id: scan.fingerprints[vf.path]
            for r, vf in main_clips
            if r.job_id is not None and vf.path in scan.fingerprints
        }
        _mark_transcoding_jobs_merged(merged_outputs, fingerprints=fingerprints, kept=kept)
    else:
        _mark_transcoding_jobs_merged(merged_outputs, kept=kept)


def run_pipeline(  # noqa: C901
    validated_args: ValidatedArgs,
    context: PipelineContext | None = None,
    generated_thumbnail_paths: list[Path] | None = None,
    generated_subtitle_paths: list[Path] | None = None,
) -> Path:
    """
    전체 파이프라인 실행.

    스캔 → 변환 → 병합 → 후처리 → 이력 저장 → 추가 출력·백업 → 정리·보관

    Args:
        validated_args: 검증된 인자
        context: 파이프라인 실행 컨텍스트 (notifier + on_progress 콜백, None이면 비활성화)
        generated_thumbnail_paths: 썸네일 생성 결과 저장용 출력 버퍼 (기본값 None)
        generated_subtitle_paths: 자막 생성 결과 저장용 출력 버퍼 (기본값 None)

    Returns:
        최종 출력 파일 경로
    """
    context = context or PipelineContext()
    context.merge_job_id = None
    if validated_args.audio_master is not None:
        from tubearchive.app.cli.pipeline.audio_master import run_audio_master_pipeline

        return run_audio_master_pipeline(validated_args, generated_subtitle_paths)
    direct_source = None
    with context.stage("scan"):
        if validated_args.dry_run:
            _cmd_dry_run(validated_args)
        else:
            video_files, scan = _scan_inputs(validated_args, context)
            context.check_cancelled()
            if validated_args.detect_silence:
                _detect_silence_only(video_files, validated_args)
            elif len(video_files) == 1 and direct_upload_if_single(validated_args):
                if validated_args.has_preset:
                    raise PresetError(
                        "단일 원본 직접 업로드에는 프리셋이 적용되지 않습니다. "
                        "--upload 없이 먼저 처리한 뒤 결과 파일을 --upload-only로 전송하세요."
                    )
                direct_source = handle_single_file_upload(video_files[0], validated_args, context)
                if validated_args.split_duration or validated_args.split_size:
                    context.check_cancelled()
                    _run_splitting(
                        direct_source,
                        validated_args,
                        context.merge_job_id,
                        output_parent=_resolve_output_path(validated_args).parent,
                    )

    if validated_args.dry_run or validated_args.detect_silence or direct_source is not None:
        context.emit(StageEvent("transcode", "skipped"))
        context.emit(StageEvent("merge", "skipped"))
        if direct_source is not None:
            return direct_source
        context.emit(StageEvent("upload", "skipped"))
        return Path()

    # 원격 폴더가 분리된 뒤에도 자동 파일명과 기존 출력의 기준이 바뀌지 않아야 한다.
    output_path = _resolve_output_path(validated_args)
    previous_output = output_stat(output_path) if scan is None else None
    with context.stage("transcode"):
        assembly = _prepare_video_assembly(validated_args, video_files)
        # 마운트 해제 후에도 다른 경로로 접근 가능한 원본을 기존 출력으로 오인하지 않는다.
        outputs = {output_path: previous_output}
        for derived in _derived_output_paths(output_path, validated_args):
            outputs[derived] = output_stat(derived)
        inputs = [video.path for video in assembly.video_files]
        for path in (
            validated_args.bgm_path,
            validated_args.set_thumbnail,
            validated_args.lut_path,
            validated_args.external_audio_path,
        ):
            if path is not None:
                inputs.append(path)
        single_upload = _single_processed_upload(validated_args, len(assembly.main_video_files))
        for destination, info in outputs.items():
            if info is None:
                continue
            if any(os.path.samestat(info, path.stat()) for path in inputs):
                raise ValueError("출력 경로가 입력 파일과 같습니다.")
            if single_upload and destination != validated_args.output:
                raise FileExistsError(
                    f"자동 출력 파일이 이미 있습니다. 다른 -o 경로를 지정하세요: {destination}"
                )
        automatic_upload_output = single_upload and validated_args.output is None
        if automatic_upload_output and scan is None:
            _check_output_hardlinks(
                output_path, "단일 편집 업로드 자동 출력 (대안: -o로 새 파일 지정)"
            )
        results = _run_transcoding(assembly, validated_args, context)
        context.check_cancelled()

        # 템플릿은 병합과 변환 작업 관리에만 포함한다. 이력·백업·보관은 본편 기준이다.
        start = 1 if assembly.template_intro_file is not None else 0
        main_results = results[start : start + len(assembly.main_video_files)]
        main_clips = list(zip(main_results, assembly.main_video_files, strict=True))

        run_hooks(
            validated_args.hooks,
            "on_transcode",
            context=HookContext(
                input_paths=tuple(vf.path for vf in assembly.video_files),
                output_path=results[0].output_path if results else None,
            ),
        )

        if context.notifier:
            from tubearchive.infra.notification import transcode_complete_event

            context.notifier.notify(
                transcode_complete_event(
                    file_count=len(main_results),
                    total_duration=sum(r.clip_info.duration for r in main_results),
                )
            )

    with context.stage("merge"):
        final_path = _merge_videos(
            assembly,
            results,
            validated_args,
            context,
            output_path=output_path,
            previous_output=previous_output,
            overwrite=scan is None and not automatic_upload_output,
        )
        context.check_cancelled()
        _apply_post_merge_processing(
            final_path,
            assembly.temp_dir,
            validated_args,
            assembly.main_video_files,
            main_results,
            generated_subtitle_paths,
            context=context,
        )
        context.check_cancelled()

        summary, merge_job_id = save_merge_job_to_db(
            final_path,
            [r.clip_info for r in main_results],
            validated_args.targets,
            [r.video_id for r in main_results],
            groups=assembly.groups,
        )
        context.merge_job_id = merge_job_id
        if validated_args.project and merge_job_id is not None:
            _link_merge_job_to_project(validated_args.project, merge_job_id)

        split_files, timelapse_path = _generate_additional_outputs(
            final_path,
            validated_args,
            merge_job_id,
            generated_thumbnail_paths,
            context,
            overwrite=not single_upload,
        )
        video_paths_for_archive = [(r.video_id, vf.path) for r, vf in main_clips]
        if validated_args.backup_remote:
            context.check_cancelled()
            original_for_backup = (
                [path for _, path in video_paths_for_archive] if validated_args.backup_all else []
            )
            _run_backup(
                final_path=final_path,
                split_files=split_files,
                timelapse_path=timelapse_path,
                original_paths_for_backup=original_for_backup,
                validated_args=validated_args,
                merge_job_id=merge_job_id,
                scan=scan,
                context=context,
            )

        _record_merged_jobs(results, main_clips, scan, kept=validated_args.keep_temp)
        if not validated_args.keep_temp:
            _cleanup_temp(assembly.temp_dir, results, final_path)
        context.check_cancelled()
        _archive_originals(video_paths_for_archive, validated_args, context=context)
    _print_summary(summary)
    return final_path


def _cmd_dry_run(validated_args: ValidatedArgs) -> None:
    """실행 계획만 출력하고 실제 트랜스코딩은 수행하지 않는다.

    ``--dry-run`` 플래그 처리용.
    """
    logger.info("Dry run mode - showing execution plan only")
    if validated_args.audio_master is not None:
        logger.info("PCM master: %s", validated_args.audio_master)
        logger.info("Master manifest: %s", validated_args.audio_master_manifest)
        logger.info("Video: stream-copy; audio: AAC 320k / 48000 Hz; legacy effects disabled")
        logger.info("Output: %s", _resolve_output_path(validated_args))
        logger.info(
            "Dry-run validates options only; media and manifest checks run during processing"
        )
        return

    video_files = scan_videos(validated_args.targets)
    original_count = len(video_files)
    video_files = _apply_ordering(video_files, validated_args, allow_interactive=False)
    check_source_speeds(video_files)
    if validated_args.skip_duplicates:
        video_files = _scan_for_deduplication(video_files, validated_args).retained
    output_str = str(_resolve_output_path(validated_args))

    print("\n=== Dry Run Execution Plan ===")
    print(f"Input targets: {[str(t) for t in validated_args.targets]}")

    if original_count != len(video_files):
        print(f"Video files found: {original_count} (filtered to {len(video_files)})")
        if validated_args.exclude_patterns:
            print(f"  Exclude patterns: {validated_args.exclude_patterns}")
        if validated_args.include_only_patterns:
            print(f"  Include-only patterns: {validated_args.include_only_patterns}")
    else:
        print(f"Video files found: {len(video_files)}")

    if validated_args.sort_key != "time":
        print(f"Sort key: {validated_args.sort_key}")

    print_video_list(video_files, header="최종 클립 순서")

    print(f"Output: {output_str}")
    if validated_args.codec:
        print(f"Video codec: {validated_args.codec}")
    print("Temp dir: /tmp/tubearchive/<uuid>")
    no_resume = validated_args.no_resume or _single_processed_upload(
        validated_args, len(video_files)
    )
    print(f"Resume enabled: {not no_resume}")
    print(f"Keep temp files: {validated_args.keep_temp}")
    print(f"Parallel workers: {validated_args.parallel}")
    print(f"Denoise enabled: {validated_args.denoise}")
    print(f"Denoise level: {validated_args.denoise_level}")
    print(f"Normalize audio: {validated_args.normalize_audio}")
    if validated_args.external_audio_path or validated_args.external_audio_dir:
        print(f"External audio: {validated_args.external_audio_path}")
        print(f"  candidate dir: {validated_args.external_audio_dir}")
        print(f"  scope: {validated_args.external_audio_scope}")
        print(f"  mode: {validated_args.external_audio_mode}")
        print(f"  camera volume: {validated_args.camera_audio_volume}")
        print(f"  clap sync: {validated_args.sync_audio_clap}")
        print(f"  drift correction: {validated_args.external_audio_drift_correction}")
        print(f"  offset: {validated_args.external_audio_offset}s")
        print(f"  min confidence: {validated_args.external_audio_min_confidence}")
        print(f"  match window: {validated_args.external_audio_match_window}s")
    print(f"Group sequences: {validated_args.group_sequences}")
    fade_display = (
        "disabled" if validated_args.fade_duration == 0.0 else f"{validated_args.fade_duration}s"
    )
    print(f"Fade duration: {fade_display}")
    if validated_args.stabilize:
        strength = validated_args.stabilize_strength
        crop = validated_args.stabilize_crop
        print(f"Stabilize: enabled (strength={strength}, crop={crop})")
    else:
        print("Stabilize: disabled")
    if validated_args.watermark:
        print("Watermark: enabled")
        print(
            f"  position={validated_args.watermark_pos}, "
            f"size={validated_args.watermark_size}, "
            f"color={validated_args.watermark_color}, "
            f"alpha={validated_args.watermark_alpha}"
        )
    else:
        print("Watermark: disabled")
    if validated_args.thumbnail:
        print(f"Thumbnail: enabled (quality={validated_args.thumbnail_quality})")
        if validated_args.thumbnail_timestamps:
            print(f"  timestamps: {validated_args.thumbnail_timestamps}")
        else:
            print("  timestamps: auto (10%, 33%, 50%)")
    if validated_args.bgm_path:
        print(f"BGM: {validated_args.bgm_path}")
        print(f"  volume: {validated_args.bgm_volume}")
        print(f"  loop: {validated_args.bgm_loop}")
    print("=" * 30)
