"""검증된 PCM과 manifest만 소비하는 로컬 stream-copy master 파이프라인."""

from __future__ import annotations

import json
import logging
import math
import shutil
from dataclasses import asdict, dataclass
from decimal import ROUND_CEILING, Decimal
from fractions import Fraction
from pathlib import Path

from tubearchive.app.cli.pipeline.io_utils import get_output_filename
from tubearchive.app.cli.pipeline.master_publish import OutputPaths, Publication, output_paths
from tubearchive.app.cli.pipeline.master_staging import MasterStaging
from tubearchive.app.cli.pipeline.master_subtitle import (
    generate_master_subtitle,
    local_subtitle_model,
)
from tubearchive.app.cli.validators import ValidatedArgs
from tubearchive.domain.models.audio_master import (
    ManifestInput,
    check_manifest_file,
    load_audio_master_manifest,
)
from tubearchive.infra.ffmpeg.audio_master import (
    FileFingerprint,
    VerifiedAudioMaster,
    assert_file_unchanged,
    fingerprint_file,
    verify_audio_master,
)
from tubearchive.infra.ffmpeg.audio_validation import measure_decoded_audio
from tubearchive.infra.ffmpeg.master_process import media_timeout, run_command
from tubearchive.infra.ffmpeg.master_video import (
    AV_TOLERANCE,
    CopyVideoInfo,
    build_concat_command,
    build_copy_command,
    build_mux_command,
    probe_video,
    require_copy_compatible,
    verify_mux_output,
    video_stream_hash,
)
from tubearchive.shared.validators import VIDEO_EXTENSIONS

logger = logging.getLogger(__name__)
_CONTAINER_RESERVE_BYTES = 1024 * 1024
DECODED_TRUE_PEAK_LIMIT = Decimal("-1.5")
_CORRECTION_QUANTUM = Decimal("0.1")


@dataclass(frozen=True)
class PreparedVideo:
    input: ManifestInput
    path: Path
    fingerprint: FileFingerprint
    info: CopyVideoInfo
    stream_hash: str


@dataclass(frozen=True)
class MasterMuxPlan:
    outputs: OutputPaths
    master: VerifiedAudioMaster
    manifest_path: Path
    manifest_fingerprint: FileFingerprint
    videos: tuple[PreparedVideo, ...]
    video_duration: Fraction
    target_samples: int
    required_temp_bytes: int
    required_mux_bytes: int
    subtitle_checkpoint: Path | None
    subtitle_fingerprint: FileFingerprint | None


def _temp_payload_bytes(video_bytes: int, duration: Fraction) -> tuple[int, int]:
    video = math.ceil(Fraction(video_bytes * 105, 100)) + _CONTAINER_RESERVE_BYTES
    candidate = video + math.ceil(duration * 320000 / 8) + _CONTAINER_RESERVE_BYTES
    return video, candidate


def _space_with_headroom(payload: int) -> int:
    return math.ceil(Fraction(payload * 11, 10)) + _CONTAINER_RESERVE_BYTES


def estimate_temp_bytes(video_bytes: int, duration: Fraction, *, clip_count: int) -> int:
    """copy overlap, AAC payload와 faststart 여유까지 포함한 초기 peak 공간의 1.1배."""
    video, candidate = _temp_payload_bytes(video_bytes, duration)
    # Keep only one AAC candidate; faststart's conservative reserve is a full extra candidate.
    peak = max(2 * video, video + 2 * candidate) if clip_count > 1 else 2 * candidate
    return _space_with_headroom(peak)


def estimate_mux_temp_bytes(video_bytes: int, duration: Fraction) -> int:
    """이미 조립된 video-only를 제외한 AAC 후보와 faststart 추가 공간의 1.1배."""
    _, candidate = _temp_payload_bytes(video_bytes, duration)
    return _space_with_headroom(2 * candidate)


def _space(path: Path, required: int) -> None:
    if shutil.disk_usage(path).free < required:
        raise ValueError(f"audio-master: insufficient temporary disk space; need {required} bytes")


def _outputs(args: ValidatedArgs) -> OutputPaths:
    output = args.output or (args.output_dir or Path.cwd()) / get_output_filename(args.targets)
    return output_paths(output, subtitle_format=args.subtitle_format if args.subtitle else None)


def _candidates(targets: list[Path]) -> tuple[Path, ...]:
    result: list[Path] = []
    seen: set[Path] = set()
    for target in targets:
        if not target.exists():
            raise ValueError("audio-master video: target does not exist")
        if target.is_dir():
            paths = sorted(target.rglob("*"))
        elif target.is_file() and target.suffix.lower() in VIDEO_EXTENSIONS:
            paths = [target]
        else:
            raise ValueError("audio-master video: unsupported explicit input")
        for path in paths:
            if path.is_file() and path.suffix.lower() in VIDEO_EXTENSIONS:
                resolved = path.resolve(strict=True)
                if resolved in seen:
                    raise ValueError("audio-master video: duplicate input path")
                seen.add(resolved)
                result.append(resolved)
    return tuple(result)


def prepare_master_inputs(args: ValidatedArgs) -> MasterMuxPlan:
    """실제 hash/순서/길이/codec/공간을 확인하며 media output은 생성하지 않는다."""
    outputs = _outputs(args)
    if args.audio_master is None or args.audio_master_manifest is None:
        raise ValueError("audio-master: PCM and manifest are both required")
    marker = check_manifest_file(args.audio_master_manifest)
    marker_fingerprint = fingerprint_file(marker)
    manifest = load_audio_master_manifest(marker)
    assert_file_unchanged(marker, marker_fingerprint)
    master = verify_audio_master(args.audio_master, manifest)
    candidates: dict[tuple[str, int], tuple[Path, FileFingerprint]] = {}
    for path in _candidates(args.targets):
        fingerprint = fingerprint_file(path)
        key = fingerprint.sha256, fingerprint.size_bytes
        if key in candidates:
            raise ValueError("audio-master video: ambiguous duplicate SHA-256 and size")
        candidates[key] = path, fingerprint
    expected = manifest.video_inputs
    if len({(v.sha256, v.size_bytes) for v in expected}) != len(expected):
        raise ValueError("audio-master video: ambiguous duplicate manifest fingerprint")
    if len(candidates) != len(expected):
        raise ValueError("audio-master video: missing or extra video inputs")
    ordered: list[PreparedVideo] = []
    for item in expected:
        match = candidates.get((item.sha256, item.size_bytes))
        if match is None:
            raise ValueError("audio-master video: SHA-256/size mismatch with manifest")
        path, fingerprint = match
        info = probe_video(path)
        stream_hash = video_stream_hash(path, info.duration)
        assert_file_unchanged(path, fingerprint)
        ordered.append(PreparedVideo(item, path, fingerprint, info, stream_hash))
    videos = tuple(ordered)
    require_copy_compatible(tuple(video.info for video in videos))
    duration = sum((video.info.duration for video in videos), Fraction())
    if abs(duration - master.pcm_info.duration) > AV_TOLERANCE:
        raise ValueError("audio-master: PCM/video duration mismatch exceeds 100ms")
    start = Fraction()
    for video, timing in zip(videos, manifest.sources[0].timing, strict=True):
        if abs(start - Fraction(timing.video_start_samples, 48000)) > AV_TOLERANCE:
            raise ValueError("audio-master: clip start mismatch exceeds 100ms")
        start += video.info.duration
        if abs(video.info.duration - Fraction(timing.duration_samples, 48000)) > AV_TOLERANCE:
            raise ValueError("audio-master: clip timeline duration mismatch exceeds 100ms")
    video_bytes = sum(v.fingerprint.size_bytes for v in videos)
    required = estimate_temp_bytes(video_bytes, duration, clip_count=len(videos))
    _space(outputs.video.parent, required)
    checkpoint, model_fingerprint = (
        local_subtitle_model(args.subtitle_model) if args.subtitle else (None, None)
    )
    plan = MasterMuxPlan(
        outputs,
        master,
        marker,
        marker_fingerprint,
        videos,
        duration,
        round(duration * 48000),
        required,
        estimate_mux_temp_bytes(video_bytes, duration),
        checkpoint,
        model_fingerprint,
    )
    _guard_inputs(plan)
    return plan


def _guard_inputs(plan: MasterMuxPlan) -> None:
    assert_file_unchanged(plan.manifest_path, plan.manifest_fingerprint)
    assert_file_unchanged(plan.master.path, plan.master.fingerprint)
    for video in plan.videos:
        assert_file_unchanged(video.path, video.fingerprint)
    if plan.subtitle_checkpoint is not None and plan.subtitle_fingerprint is not None:
        assert_file_unchanged(plan.subtitle_checkpoint, plan.subtitle_fingerprint)


def _expect_hash(path: Path, duration: Fraction, expected: str) -> None:
    if video_stream_hash(path, duration) != expected:
        raise ValueError("audio-master video: copied packet hash mismatch")


def _assemble_video(plan: MasterMuxPlan, staging: MasterStaging) -> tuple[Path, str]:
    if len(plan.videos) == 1:
        return plan.videos[0].path, plan.videos[0].stream_hash
    clips: list[Path] = []
    entries = ["ffconcat version 1.0"]
    elapsed = Fraction()
    previous_us = 0
    for index, video in enumerate(plan.videos, start=1):
        # 전체 입력은 조립 전후에 검사한다. 매번 전체 목록을 순회하면 N²번 stat을 호출한다.
        assert_file_unchanged(video.path, video.fingerprint)
        with staging.output(f"clip-{index:06d}.mp4") as (clip, fd):
            run_command(
                build_copy_command(video.path, fd, video.info),
                output_fd=fd,
                timeout=media_timeout(video.info.duration),
            )
        assert_file_unchanged(video.path, video.fingerprint)
        normalized = probe_video(clip)
        require_copy_compatible((video.info, normalized))
        if normalized.video_stream_count != 1 or normalized.audio_streams:
            raise ValueError("audio-master video: normalized clip must contain only one video")
        if abs(normalized.duration - video.info.duration) > video.info.time_base:
            raise ValueError("audio-master video: normalized clip duration changed")
        _expect_hash(clip, video.info.duration, video.stream_hash)
        clips.append(clip)
        # ffconcat은 길이를 µs 단위로 읽는다. 29.97fps 등에서 절삭 오차가 누적되지
        # 않도록 각 경계를 한 번만 반올림하고 인접 경계의 차이를 기록한다.
        elapsed += video.info.duration
        boundary_us = round(elapsed * 1_000_000)
        seconds, micros = divmod(boundary_us - previous_us, 1_000_000)
        entries.extend((f"file {clip.name}", f"duration {seconds}.{micros:06d}"))
        previous_us = boundary_us
    concat = staging.write_text("video.ffconcat", "\n".join(entries) + "\n", encoding="ascii")
    expected = video_stream_hash(concat, plan.video_duration, concat=True)
    with staging.output("video-only.mp4") as (merged, fd):
        run_command(
            build_concat_command(concat, fd, plan.videos[0].info),
            output_fd=fd,
            timeout=media_timeout(plan.video_duration),
        )
    info = probe_video(merged)
    require_copy_compatible((plan.videos[0].info, info))
    if abs(info.duration - plan.video_duration) > sum(
        (v.info.time_base for v in plan.videos), Fraction()
    ):
        raise ValueError("audio-master video: concatenated duration changed")
    _expect_hash(merged, plan.video_duration, expected)
    for clip in clips:
        staging.remove(clip.name)
    return merged, expected


def _empty_report() -> dict[str, object]:
    """preflight 실패도 값의 부재를 명시하는 고정 결과 계약을 유지한다."""
    return {
        "schema_version": 1,
        "status": "failed",
        "video_copied": False,
        "encode_attempts": 0,
        "audio_compliance_validated": False,
        "correction_gain_db": 0,
        "attenuation_db": 0,
        "true_peak_limit_dbtp": float(DECODED_TRUE_PEAK_LIMIT),
        "first_metrics": None,
        "final_metrics": None,
        "attempts": [],
    }


def _base_report(plan: MasterMuxPlan) -> dict[str, object]:
    return {
        **_empty_report(),
        "status": "validating",
        "manifest_sha256": plan.manifest_fingerprint.sha256,
        "pcm_sha256": plan.master.fingerprint.sha256,
        "ordered_video_ids": [v.input.id for v in plan.videos],
        "videos": [
            {
                "id": v.input.id,
                "sha256": v.fingerprint.sha256,
                "size_bytes": v.fingerprint.size_bytes,
                "manifest_mtime_ns": v.input.mtime_ns,
                "current_mtime_ns": v.fingerprint.mtime_ns,
            }
            for v in plan.videos
        ],
        "video_duration": str(plan.video_duration),
        "target_samples": plan.target_samples,
        "output": plan.outputs.video.name,
        "requested_bitrate_bps": 320000,
    }


def correction_attenuation_db(measured_true_peak: float) -> Decimal:
    """측정 초과량에 0.1dB 여유를 더하고 0.1dB 단위로 올린 양의 감쇠량."""
    if isinstance(measured_true_peak, bool) or not math.isfinite(measured_true_peak):
        raise ValueError("audio-master: true-peak measurement must be finite")
    peak = Decimal(str(measured_true_peak))
    if peak <= DECODED_TRUE_PEAK_LIMIT:
        return Decimal(0)
    return (peak - DECODED_TRUE_PEAK_LIMIT + _CORRECTION_QUANTUM).quantize(
        _CORRECTION_QUANTUM, rounding=ROUND_CEILING
    )


def _encode_validated_audio(
    plan: MasterMuxPlan,
    video: Path,
    staging: MasterStaging,
    expected_hash: str,
    report: dict[str, object],
) -> Path:
    """매 시도 원본 PCM을 읽고 실제 AAC를 측정하며 두 시도 뒤에는 반드시 끝낸다."""
    attenuation = Decimal(0)
    attempts: list[dict[str, object]] = []
    report["attempts"] = attempts
    for attempt_number in (1, 2):
        _guard_inputs(plan)
        if attempt_number == 2:
            # Private first candidate is never a source for the second AAC encode.
            staging.remove("candidate.mp4")
            _space(plan.outputs.video.parent, plan.required_mux_bytes)
        report.update(
            encode_attempts=attempt_number,
            correction_gain_db=-float(attenuation) if attenuation else 0,
            attenuation_db=float(attenuation),
            final_metrics=None,
        )
        attempt: dict[str, object] = {
            "attempt": attempt_number,
            "attenuation_db": float(attenuation),
            "correction_gain_db": -float(attenuation) if attenuation else 0,
            "metrics": None,
            "status": "encoding",
        }
        attempts.append(attempt)
        try:
            with staging.output("candidate.mp4") as (candidate, fd):
                run_command(
                    build_mux_command(
                        video,
                        plan.master.path,
                        fd,
                        plan.target_samples,
                        video_info=plan.videos[0].info,
                        attenuation_db=attenuation,
                    ),
                    output_fd=fd,
                    timeout=media_timeout(plan.video_duration),
                )
            _guard_inputs(plan)
            with staging.guard_read(candidate):
                candidate_info = probe_video(candidate)
                require_copy_compatible((plan.videos[0].info, candidate_info))
                audio = verify_mux_output(candidate_info, plan.video_duration)
                _expect_hash(candidate, plan.video_duration, expected_hash)
                report.update(
                    video_copied=True,
                    video_stream_sha256=expected_hash,
                    actual_bitrate_bps=audio.bitrate_bps,
                    audio_duration=str(audio.duration),
                )
                attempt["status"] = "measuring"
                measured = measure_decoded_audio(candidate, duration=audio.duration)
            _guard_inputs(plan)
            metrics: dict[str, object] = {
                **asdict(measured),
                "codec": audio.codec,
                "sample_rate": audio.sample_rate,
                "channels": audio.channels,
                "channel_layout": audio.channel_layout,
                "duration": str(audio.duration),
                "bitrate_bps": audio.bitrate_bps,
            }
            attempt["metrics"] = metrics
            report["final_metrics"] = metrics
            if attempt_number == 1:
                report["first_metrics"] = metrics
            correction = correction_attenuation_db(measured.true_peak_dbtp)
            if not correction:
                attempt["status"] = "passed"
                report["audio_compliance_validated"] = True
                return candidate
            attempt["status"] = "true_peak_exceeded"
            if attempt_number == 2:
                raise ValueError(
                    "audio-master: decoded true-peak exceeds -1.5 dBTP after correction"
                )
            attenuation = correction
        except BaseException as exc:
            attempt.update(status="failed", error=type(exc).__name__)
            raise
    raise AssertionError("audio-master: bounded encode loop must return or fail")


def _write_report(staging: MasterStaging, name: str, report: dict[str, object]) -> Path:
    payload = json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True, allow_nan=False)
    return staging.write_text(name, payload + "\n", encoding="utf-8")


def run_audio_master_pipeline(
    args: ValidatedArgs, generated_subtitle_paths: list[Path] | None = None
) -> Path:
    """Legacy 후처리 없이 최대 두 AAC 후보를 재디코드 검증하고 성공한 후보만 공개한다."""
    outputs = _outputs(args)  # Existing report/output is preserved even before failure handling.
    report = _empty_report()
    with MasterStaging(outputs.video.parent) as staging:
        try:
            plan = prepare_master_inputs(args)
            report = _base_report(plan)
            staging.assert_location()
            video, expected_hash = _assemble_video(plan, staging)
            _space(outputs.video.parent, plan.required_mux_bytes)
            _guard_inputs(plan)
            staging.assert_location()
            candidate = _encode_validated_audio(plan, video, staging, expected_hash, report)
            subtitle = None
            if outputs.subtitle is not None and plan.subtitle_checkpoint is not None:
                staging.assert_location()
                _guard_inputs(plan)
                with staging.guard_read(candidate):
                    content, detected = generate_master_subtitle(
                        candidate,
                        checkpoint=plan.subtitle_checkpoint,
                        language=args.subtitle_lang,
                        output_format=args.subtitle_format,
                    )
                subtitle = staging.write_text(
                    f"subtitle.{args.subtitle_format}", content, encoding="utf-8"
                )
                report["subtitle"] = outputs.subtitle.name
                report["subtitle_language"] = detected
            _guard_inputs(plan)
            staging.assert_location()
            report["status"] = "success"
            staged_report = _write_report(staging, "success.json", report)
            with Publication(staging) as publication:
                publication.publish(candidate, outputs.video)
                if subtitle is not None and outputs.subtitle is not None:
                    publication.publish(subtitle, outputs.subtitle)
                publication.publish(staged_report, outputs.report)
                staging.cleanup()
                _guard_inputs(plan)
                publication.commit()
            if outputs.subtitle is not None and generated_subtitle_paths is not None:
                generated_subtitle_paths.append(outputs.subtitle)
            return outputs.video
        except BaseException as exc:
            report.update(
                status="failed", error=type(exc).__name__, audio_compliance_validated=False
            )
            with Publication(staging) as publication:
                try:
                    staging.assert_location()
                    failed_report = _write_report(staging, "failure.json", report)
                    publication.publish(failed_report, outputs.report)
                except (OSError, ValueError) as report_error:
                    logger.error(
                        "audio-master: failure report could not be published safely: %s; "
                        "outputs preserved",
                        report_error,
                    )
                else:
                    # Cleanup failure must propagate and rollback the failure marker too.
                    staging.cleanup()
                    publication.commit()
            raise
