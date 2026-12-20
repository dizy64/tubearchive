"""병합 후처리 (BGM, loudnorm, 무음 감지, 썸네일, 자막, 품질, 타임랩스)."""

from __future__ import annotations

import logging
import os
import shutil
import subprocess
from contextlib import suppress
from dataclasses import replace
from pathlib import Path
from typing import Final

from tubearchive.app.cli.context import PipelineContext
from tubearchive.app.cli.pipeline.io_utils import _get_media_duration, _has_audio_stream
from tubearchive.app.cli.pipeline.transcode import TranscodeResult
from tubearchive.app.cli.validators import ValidatedArgs
from tubearchive.domain.models.video import VideoFile
from tubearchive.infra.storage import restrict_replacement_mode

logger = logging.getLogger(__name__)
POST_MERGE_AAC_TARGET_TP: Final = -2.8


def _apply_post_merge_processing(
    final_path: Path,
    temp_dir: Path,
    validated_args: ValidatedArgs,
    main_video_files: list[VideoFile],
    main_results: list[TranscodeResult],
    generated_subtitle_paths: list[Path] | None,
    *,
    context: PipelineContext | None = None,
) -> None:
    """병합 결과물에 라우드니스 정규화·BGM·자막·화질 리포트를 순서대로 적용한다.

    ``final_path`` 의 내용을 in-place로 갱신한다(경로 자체는 불변). 자막 자동 감지 시
    ``validated_args.subtitle_lang`` 와 ``generated_subtitle_paths`` 도 갱신한다.

    순서가 중요하다: loudnorm은 BGM보다 먼저 수행해야 정규화된 원본 오디오에
    BGM 비율이 의도대로 적용된다.
    """
    context = context or PipelineContext()
    # 라우드니스 정규화 (옵션) — 병합 결과 전체에 1회 적용.
    # 클립별이 아닌 한 번에 측정/정규화하므로 클립 간 상대 라우드니스가 보존된다.
    if validated_args.normalize_audio:
        logger.info("Applying post-merge loudnorm...")
        temp_loud_output = temp_dir / f"loudnorm_{final_path.name}"
        normalized_path = _apply_post_merge_loudnorm(
            video_path=final_path,
            output_path=temp_loud_output,
        )
        # 정규화가 스킵된 경우(오디오 없음·분석 실패) 원본 경로 그대로 반환되므로
        # ``shutil.move`` 호출 시 ``SameFileError``가 발생한다. 경로가 동일하면 무동작.
        if normalized_path != final_path:
            restrict_replacement_mode(final_path.stat(), normalized_path)
            shutil.move(str(normalized_path), str(final_path))
            logger.info(f"Loudnorm applied: {final_path}")
        elif (
            validated_args.upload
            and len(main_video_files) == 1
            and validated_args.normalize_audio_requested
        ):
            raise ValueError("--normalize-audio를 적용하지 못해 업로드를 중단합니다.")
        else:
            logger.info("Loudnorm skipped (no audio or analysis failed); keeping merged output")

    # BGM 믹싱 (옵션)
    if validated_args.bgm_path:
        context.check_cancelled()
        logger.info("Applying BGM mixing...")
        temp_bgm_output = temp_dir / f"bgm_mixed_{final_path.name}"
        bgm_mixed_path = _apply_bgm_mixing(
            video_path=final_path,
            bgm_path=validated_args.bgm_path,
            bgm_volume=validated_args.bgm_volume,
            bgm_loop=validated_args.bgm_loop,
            output_path=temp_bgm_output,
        )
        # 원본을 BGM 믹싱된 파일로 대체
        restrict_replacement_mode(final_path.stat(), bgm_mixed_path)
        shutil.move(str(bgm_mixed_path), str(final_path))
        logger.info(f"BGM mixing applied: {final_path}")

    # 자막 생성/하드코딩 (선택)
    if validated_args.subtitle:
        context.check_cancelled()
        from tubearchive.domain.media.subtitle import generate_subtitles

        logger.info("Generating subtitles for merged output...")
        generated = final_path.with_suffix(f".{validated_args.subtitle_format}")
        subtitle_result = generate_subtitles(
            final_path,
            model=validated_args.subtitle_model,
            language=validated_args.subtitle_lang,
            output_format=validated_args.subtitle_format,
            output_path=generated,
            overwrite=not (validated_args.upload and len(main_video_files) == 1),
        )
        subtitle_path = subtitle_result.subtitle_path
        if subtitle_result.detected_language and validated_args.subtitle_lang is None:
            validated_args.subtitle_lang = subtitle_result.detected_language
        if generated_subtitle_paths is not None:
            generated_subtitle_paths.append(subtitle_path)

        if validated_args.subtitle_burn:
            context.check_cancelled()
            logger.info("Applying hardcoded subtitles...")
            burned_path = _apply_subtitle_burn(
                input_path=final_path,
                subtitle_path=subtitle_path,
                codec=validated_args.codec,
            )
            # 원본을 burned 파일로 교체하여 --output 경로를 유지
            restrict_replacement_mode(final_path.stat(), burned_path)
            burned_path.replace(final_path)

    # 화질 리포트 출력 (선택)
    if validated_args.quality_report:
        context.check_cancelled()
        _print_quality_report(main_video_files, main_results)


def _apply_bgm_mixing(
    video_path: Path,
    bgm_path: Path,
    bgm_volume: float,
    bgm_loop: bool,
    output_path: Path,
) -> Path:
    """병합된 영상에 BGM을 믹싱한다.

    ffprobe로 영상/BGM 길이와 오디오 스트림 존재 여부를 확인한 뒤
    :func:`~tubearchive.infra.ffmpeg.effects.create_bgm_filter` 로 필터를 생성하고
    ffmpeg로 오디오만 재인코딩한다 (영상은 ``-c:v copy``).

    Args:
        video_path: 병합된 영상 파일 경로
        bgm_path: BGM 파일 경로
        bgm_volume: BGM 상대 볼륨 (0.0~1.0)
        bgm_loop: BGM 루프 재생 여부
        output_path: 출력 파일 경로

    Returns:
        BGM이 믹싱된 최종 파일 경로

    Raises:
        RuntimeError: FFmpeg 실행 실패
    """
    from tubearchive.infra.ffmpeg.effects import create_bgm_filter

    logger.info(f"Applying BGM mixing: {bgm_path.name}")

    video_duration = _get_media_duration(video_path)
    bgm_duration = _get_media_duration(bgm_path)
    has_audio = _has_audio_stream(video_path)

    logger.info(
        f"Video duration: {video_duration:.2f}s, BGM duration: {bgm_duration:.2f}s, "
        f"has_audio: {has_audio}"
    )

    bgm_filter = create_bgm_filter(
        bgm_duration=bgm_duration,
        video_duration=video_duration,
        bgm_volume=bgm_volume,
        bgm_loop=bgm_loop,
        has_audio=has_audio,
    )

    cmd = [
        "ffmpeg",
        "-y",
        "-i",
        str(video_path),
        "-i",
        str(bgm_path),
        "-filter_complex",
        bgm_filter,
        "-map",
        "0:v",
        "-map",
        "[a_out]",
        "-c:v",
        "copy",
        "-c:a",
        "aac",
        "-b:a",
        "320k",
        str(output_path),
    ]

    logger.info(f"Running BGM mixing: {' '.join(cmd)}")

    result = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
    )

    if result.returncode != 0:
        logger.error(f"BGM mixing failed: {result.stderr}")
        raise RuntimeError(f"BGM mixing failed: {result.stderr}")

    logger.info(f"BGM mixing completed: {output_path}")
    return output_path


def _apply_post_merge_loudnorm(
    video_path: Path,
    output_path: Path,
) -> Path:
    """병합된 영상 전체에 EBU R128 loudnorm 2-pass를 적용한다.

    클립별이 아닌 병합 결과 한 번에 측정·정규화하므로, 클립 간 상대 라우드니스가
    보존되고 전체 영상의 평균 라우드니스만 :data:`LOUDNORM_TARGET_I` 목표값에 맞춰진다.
    비디오는 ``-c:v copy``로 복사하고 오디오만 재인코딩한다.

    Args:
        video_path: 라우드니스 정규화 대상 영상 (병합 결과)
        output_path: 정규화된 출력 파일 경로

    Returns:
        정규화된 출력 파일 경로. 오디오 스트림이 없거나 분석이 실패하면
        원본 경로를 그대로 반환한다.
    """
    from tubearchive.domain.media.analyzers import LoudnormAnalyzer
    from tubearchive.infra.ffmpeg.effects import create_loudnorm_filter
    from tubearchive.infra.ffmpeg.executor import FFmpegError, FFmpegExecutor

    # 스킵 경로(오디오 없음, 분석 실패)에서는 수 GB 파일을 굳이 복사하지 않고
    # 원본 경로를 그대로 반환한다. 호출부에서 반환값과 원본 경로 동일 여부를
    # 확인하여 ``shutil.move`` 의 ``SameFileError`` 를 회피해야 한다.
    if not _has_audio_stream(video_path):
        logger.info("No audio stream in merged output, skipping loudnorm")
        return video_path

    logger.info("Running post-merge loudnorm analysis pass")
    executor = FFmpegExecutor()
    try:
        analysis = LoudnormAnalyzer(executor).analyze(
            video_path, target_tp=POST_MERGE_AAC_TARGET_TP
        )
    except (FFmpegError, ValueError) as e:
        logger.warning(f"Post-merge loudnorm analysis failed, skipping normalization: {e}")
        return video_path

    logger.info(
        f"Loudnorm (post-merge): I={analysis.input_i:.1f}dB "
        f"TP={analysis.input_tp:.1f}dB LRA={analysis.input_lra:.1f}"
    )

    # AAC 인코딩 전 피크 여유를 소진하는 증폭만 막고 분석에서 요구한 감쇠는 유지한다.
    peak_safe_analysis = replace(analysis, target_offset=min(0.0, analysis.target_offset))
    loudnorm_filter = create_loudnorm_filter(
        peak_safe_analysis,
        target_tp=POST_MERGE_AAC_TARGET_TP,
    )
    # FFmpeg 6.1은 영상 복사 시 마지막 프레임을 짧게 표시할 수 있다.
    # AAC 패딩까지 겹치지 않도록 병합본의 영상 끝을 기준으로 오디오만 제한한다.
    try:
        timing = executor.probe_clip_timing(video_path)
    except ValueError as exc:
        logger.warning("정규화 시 AAC 패딩 제한 생략: %s", exc)
    else:
        # 원래부터 영상보다 한 패킷 넘게 긴 오디오는 패딩으로 단정할 수 없다.
        if timing.format_start is not None and not timing.has_excess_audio:
            # -copyts 없이 실행하는 필터의 시각은 파일 시작점 기준이다.
            loudnorm_filter += f",atrim=end={timing.video_end - timing.format_start:.6f}"

    cmd = [
        "ffmpeg",
        "-y",
        "-i",
        str(video_path),
        "-map",
        "0:v",
        "-map",
        "0:a",
        "-c:v",
        "copy",
        "-af",
        loudnorm_filter,
        "-c:a",
        "aac",
        "-b:a",
        "320k",
        "-ar",
        "48000",
        str(output_path),
    ]

    logger.info(f"Applying post-merge loudnorm: {' '.join(cmd)}")
    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode != 0:
        logger.error(f"Post-merge loudnorm failed: {result.stderr}")
        raise RuntimeError(f"Post-merge loudnorm failed: {result.stderr}")

    logger.info(f"Post-merge loudnorm completed: {output_path}")
    return output_path


def _detect_silence_only(
    video_files: list[VideoFile],
    validated_args: ValidatedArgs,
) -> None:
    """
    무음 구간 감지 전용 모드.

    각 영상의 무음 구간을 감지하고 콘솔에 출력한다.
    """
    from tubearchive.domain.media.analyzers import SilenceAnalyzer
    from tubearchive.infra.ffmpeg.executor import FFmpegExecutor

    analyzer = SilenceAnalyzer(FFmpegExecutor())
    for video_file in video_files:
        print(f"\n🔍 분석 중: {video_file.path.name}")
        segments = analyzer.analyze(
            video_file.path,
            threshold=validated_args.silence_threshold,
            min_duration=validated_args.silence_min_duration,
        )

        if not segments:
            print("  무음 구간 없음")
        else:
            print(f"  무음 구간 {len(segments)}개 발견:")
            for i, seg in enumerate(segments, 1):
                print(f"    {i}. {seg.start:.2f}s - {seg.end:.2f}s (길이: {seg.duration:.2f}s)")


def _generate_thumbnails(
    video_path: Path,
    validated_args: ValidatedArgs,
    *,
    overwrite: bool = True,
) -> list[Path]:
    """병합 영상에서 썸네일 생성.

    실패 시 경고만 남기고 빈 리스트 반환 (파이프라인 중단 없음).
    """
    from tubearchive.infra.ffmpeg.thumbnail import extract_thumbnails, parse_timestamp

    timestamps: list[float] | None = None
    if validated_args.thumbnail_timestamps:
        parsed: list[float] = []
        for ts in validated_args.thumbnail_timestamps:
            try:
                parsed.append(parse_timestamp(ts))
            except ValueError as e:
                logger.warning("Invalid thumbnail timestamp '%s': %s", ts, e)
        timestamps = parsed if parsed else None

    try:
        return extract_thumbnails(
            video_path,
            timestamps=timestamps,
            output_dir=validated_args.output_dir,
            quality=validated_args.thumbnail_quality,
            overwrite=overwrite and validated_args.set_thumbnail is None,
        )
    except Exception:
        logger.warning("Failed to generate thumbnails", exc_info=True)
        return []


def subtitle_burn_path(video: Path) -> Path:
    return video.with_name(f"{video.stem}_subtitled{video.suffix}")


def timelapse_output_path(video: Path, speed: int, directory: Path | None) -> Path:
    return (directory or video.parent) / f"{video.stem}_timelapse_{speed}x{video.suffix}"


def _apply_subtitle_burn(
    input_path: Path,
    subtitle_path: Path,
    codec: str | None = None,
) -> Path:
    """자막을 비디오에 하드코딩한다."""
    from tubearchive.domain.media.subtitle import build_subtitle_filter
    from tubearchive.infra.ffmpeg.profiles import get_profiles

    output_path = subtitle_burn_path(input_path)
    subtitle_filter = build_subtitle_filter(subtitle_path)

    logger.info("Applying hardcoded subtitle: %s", output_path.name)
    last_stderr = ""
    for profile in get_profiles(codec or "hevc"):
        # 코덱 미지정 시 자막 인코더의 기본 품질 설정을 사용한다.
        video_args = profile.video_args() if codec else ["-c:v", profile.video_codec]
        cmd = [
            "ffmpeg",
            "-y",
            "-i",
            str(input_path),
            "-vf",
            subtitle_filter,
            "-c:a",
            "copy",
            *video_args,
            str(output_path),
        ]
        # 인코딩 중 같은 경로로 교체된 파일을 삭제하거나 결과로 채택하지 않는다.
        with output_path.open("xb") as reserved:
            owned = os.fstat(reserved.fileno())
            result = None
            try:
                result = subprocess.run(cmd, capture_output=True, text=True)
            finally:
                if result is None or result.returncode != 0:
                    with suppress(FileNotFoundError):
                        if os.path.samestat(output_path.lstat(), owned):
                            output_path.unlink()
            if result.returncode == 0:
                if not os.path.samestat(output_path.lstat(), owned):
                    raise OSError(f"자막 인코딩 중 출력 파일이 변경됐습니다: {output_path}")
                return output_path
            last_stderr = result.stderr
        if "videotoolbox" in profile.video_codec:
            logger.warning(
                "Subtitle burn failed with %s, retrying in software", profile.video_codec
            )

    from tubearchive.infra.ffmpeg.executor import FFmpegError

    logger.error("Subtitle burn failed: %s", last_stderr)
    context = (
        f"input_path={input_path!s}, "
        f"subtitle_path={subtitle_path!s}, "
        f"output_path={output_path!s}, "
        f"stderr={last_stderr}"
    )
    raise FFmpegError(
        f"Failed to burn subtitles ({context})",
        last_stderr,
    )


def _print_quality_report(
    video_files: list[VideoFile],
    results: list[TranscodeResult],
) -> None:
    """트랜스코딩 전/후 SSIM/PSNR/VMAF 지표를 출력한다."""
    from tubearchive.domain.media.quality import generate_quality_reports

    pairs = [
        (source.path, result.output_path)
        for source, result in zip(video_files, results, strict=True)
    ]
    reports = generate_quality_reports(pairs)
    if not reports:
        print("\n🔬 화질 리포트: 계산 대상 없음")
        return

    print("\n🔬 화질 리포트:")
    for report in reports:
        print(f"\n  - 원본: {report.source_path.name}")
        print(f"    결과: {report.output_path.name}")
        if report.ssim is not None:
            print(f"    SSIM: {report.ssim:.4f}")
        if report.psnr is not None:
            print(f"    PSNR: {report.psnr:.4f} dB")
        if report.vmaf is not None:
            print(f"    VMAF: {report.vmaf:.4f}")

        if report.unavailable:
            missing = ", ".join(sorted(report.unavailable))
            print(f"    미지원/실패 지표: {missing}")
        if report.errors:
            for err in report.errors:
                print(f"    경고: {err}")


def _generate_timelapse(
    video_path: Path,
    validated_args: ValidatedArgs,
    *,
    overwrite: bool = True,
) -> Path | None:
    """병합 영상에서 타임랩스 생성.

    실패 시 경고만 남기고 None 반환 (파이프라인 중단 없음).

    Args:
        video_path: 입력 병합 영상 경로
        validated_args: 검증된 CLI 인자

    Returns:
        타임랩스 파일 경로 (실패 시 None)
    """
    from tubearchive.domain.media.timelapse import TimelapseGenerator

    if validated_args.timelapse_speed is None:
        return None

    output_path = timelapse_output_path(
        video_path, validated_args.timelapse_speed, validated_args.output_dir
    )

    try:
        logger.info(f"Generating {validated_args.timelapse_speed}x timelapse: {output_path.name}")
        generator = TimelapseGenerator()
        return generator.generate(
            input_path=video_path,
            output_path=output_path,
            speed=validated_args.timelapse_speed,
            keep_audio=validated_args.timelapse_audio,
            resolution=validated_args.timelapse_resolution,
            overwrite=overwrite,
        )
    except Exception:
        logger.warning("Failed to generate timelapse", exc_info=True)
        return None
