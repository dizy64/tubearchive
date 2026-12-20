"""
오디오 검증 E2E 테스트.

2026-04-18 첫 합주 인시던트 재발 방지 검증:
  - loudnorm 96kHz 업샘플링 발생 시에도 출력 파일의 오디오 샘플레이트가 48000 Hz임을 보장
  - 병합 전 파일 간 샘플레이트 불일치 감지 및 경고 로깅 확인
  - 병합 후 오디오/비디오 길이 차이 감지 및 경고 로깅 확인
  - probe_audio_sample_rate / probe_stream_durations 실제 ffprobe 동작 확인

실행:
    uv run pytest tests/e2e/test_audio_validation.py -v
"""

import json
import logging
import shutil
import subprocess
from itertools import pairwise
from pathlib import Path

import pytest

from tubearchive.app.cli.main import run_pipeline
from tubearchive.app.cli.pipeline import _apply_post_merge_loudnorm
from tubearchive.domain.media.audio_sync import extract_mono_pcm_samples
from tubearchive.domain.media.merger import (
    Merger,
    probe_audio_sample_rate,
    probe_stream_durations,
)
from tubearchive.infra.ffmpeg.executor import FFmpegExecutor
from tubearchive.infra.ffmpeg.parsers import AAC_END_TOLERANCE

from .conftest import (
    create_mismatched_av_video,
    create_no_audio_video,
    create_test_video,
    create_test_video_with_sample_rate,
    make_pipeline_args,
    probe_video,
)

pytestmark = [
    pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg not installed"),
    pytest.mark.e2e_shard2,
]

# ---------- probe 함수 직접 검증 ----------


class TestProbeAudioSampleRate:
    """probe_audio_sample_rate: 실제 ffprobe 사용 통합 테스트."""

    def test_returns_48000_for_standard_audio(self, tmp_path: Path) -> None:
        """48kHz로 생성된 파일에서 48000 반환."""
        video = create_test_video_with_sample_rate(
            tmp_path / "video_48k.mp4",
            sample_rate=48000,
        )
        result = probe_audio_sample_rate(video)
        assert result == 48000

    def test_returns_96000_for_upsampled_audio(self, tmp_path: Path) -> None:
        """loudnorm 업샘플링 재현: 96kHz 파일에서 96000 반환."""
        video = create_test_video_with_sample_rate(
            tmp_path / "video_96k.mp4",
            sample_rate=96000,
        )
        result = probe_audio_sample_rate(video)
        assert result == 96000

    def test_returns_44100_for_44100hz_audio(self, tmp_path: Path) -> None:
        """44100Hz 파일에서 44100 반환."""
        video = create_test_video_with_sample_rate(
            tmp_path / "video_44k.mp4",
            sample_rate=44100,
        )
        result = probe_audio_sample_rate(video)
        assert result == 44100

    def test_returns_none_for_no_audio_video(self, tmp_path: Path) -> None:
        """오디오 스트림 없는 영상에서 None 반환."""
        video = create_no_audio_video(tmp_path / "no_audio.mp4", duration=2.0)
        result = probe_audio_sample_rate(video)
        assert result is None


class TestProbeStreamDurations:
    """probe_stream_durations: 실제 ffprobe 사용 통합 테스트."""

    def test_returns_both_durations_for_normal_video(self, tmp_path: Path) -> None:
        """정상 파일에서 video, audio 길이 모두 반환."""
        video = create_test_video(tmp_path / "normal.mp4", duration=3.0)
        result = probe_stream_durations(video)
        assert "video" in result
        assert "audio" in result
        # 허용 오차 0.5초
        assert abs(result["video"] - 3.0) < 0.5
        assert abs(result["audio"] - 3.0) < 0.5

    def test_returns_only_video_for_no_audio(self, tmp_path: Path) -> None:
        """오디오 스트림 없는 파일에서 video만 반환."""
        video = create_no_audio_video(tmp_path / "no_audio.mp4", duration=3.0)
        result = probe_stream_durations(video)
        assert "video" in result
        assert "audio" not in result

    def test_detects_duration_mismatch(self, tmp_path: Path) -> None:
        """오디오가 비디오보다 크게 짧은 파일: 실제 길이 차이 감지."""
        video = create_mismatched_av_video(
            tmp_path / "truncated.mp4",
            video_duration=10.0,
            audio_duration=3.0,
        )
        result = probe_stream_durations(video)
        assert "video" in result
        assert "audio" in result
        diff = abs(result["video"] - result["audio"])
        # 7초 차이 (10 - 3) → 임계값(5초)보다 훨씬 큼
        assert diff > 5.0


# ---------- Merger 샘플레이트 검증 ----------


class TestMergerSampleRateWarning:
    """Merger._check_sample_rates: 샘플레이트 불일치 시 경고 로깅."""

    def test_warns_when_sample_rates_differ(
        self,
        tmp_path: Path,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """인시던트 재현: 48kHz + 96kHz 혼재 시 logger.warning 출력."""
        file_48k = create_test_video_with_sample_rate(
            tmp_path / "file_48k.mp4",
            sample_rate=48000,
            duration=2.0,
        )
        file_96k = create_test_video_with_sample_rate(
            tmp_path / "file_96k.mp4",
            sample_rate=96000,
            duration=2.0,
        )
        merger = Merger(temp_dir=tmp_path / "tmp")

        with caplog.at_level(logging.WARNING, logger="tubearchive.domain.media.merger"):
            merger._check_sample_rates([file_48k, file_96k])

        assert any(
            "mismatch" in r.message.lower() for r in caplog.records if r.levelno >= logging.WARNING
        )

    def test_no_warning_when_rates_consistent(
        self,
        tmp_path: Path,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """같은 샘플레이트 파일들에서 경고 없음."""
        files = [
            create_test_video_with_sample_rate(
                tmp_path / f"file_{i}.mp4",
                sample_rate=48000,
                duration=2.0,
            )
            for i in range(3)
        ]
        merger = Merger(temp_dir=tmp_path / "tmp")

        with caplog.at_level(logging.WARNING, logger="tubearchive.domain.media.merger"):
            merger._check_sample_rates(files)

        assert not any(r.levelno >= logging.WARNING for r in caplog.records)

    def test_no_warning_for_no_audio_files(
        self,
        tmp_path: Path,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """오디오 스트림 없는 파일만 있으면 경고 없음."""
        files = [
            create_no_audio_video(tmp_path / f"no_audio_{i}.mp4", duration=2.0) for i in range(2)
        ]
        merger = Merger(temp_dir=tmp_path / "tmp")

        with caplog.at_level(logging.WARNING, logger="tubearchive.domain.media.merger"):
            merger._check_sample_rates(files)

        assert not any(r.levelno >= logging.WARNING for r in caplog.records)


# ---------- Merger 병합 후 길이 검증 ----------


class TestMergerDurationValidation:
    """Merger._check_merged_durations: 오디오/비디오 길이 차이 감지."""

    def test_warns_when_audio_significantly_shorter(
        self,
        tmp_path: Path,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """오디오가 비디오보다 7초 짧은 경우 경고 (임계값 5초 초과)."""
        truncated = create_mismatched_av_video(
            tmp_path / "truncated.mp4",
            video_duration=10.0,
            audio_duration=3.0,
        )
        merger = Merger(temp_dir=tmp_path / "tmp")

        with caplog.at_level(logging.WARNING, logger="tubearchive.domain.media.merger"):
            merger._check_merged_durations(truncated)

        assert any(r.levelno >= logging.WARNING for r in caplog.records), (
            "오디오 누락 경고가 출력되어야 함"
        )

    def test_no_warning_for_normal_merged_video(
        self,
        tmp_path: Path,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """정상적으로 생성된 영상에서는 경고 없음."""
        normal = create_test_video(tmp_path / "normal.mp4", duration=5.0)
        merger = Merger(temp_dir=tmp_path / "tmp")

        with caplog.at_level(logging.WARNING, logger="tubearchive.domain.media.merger"):
            merger._check_merged_durations(normal)

        assert not any(r.levelno >= logging.WARNING for r in caplog.records)


# ---------- Merger.merge() 통합 시나리오 ----------


class TestMergerMergeWithValidation:
    """Merger.merge()가 probe + 병합 + 검증을 올바른 순서로 수행하는지 확인."""

    def test_merge_two_same_rate_videos_succeeds(
        self,
        tmp_path: Path,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """동일 샘플레이트 2개 파일 병합: 성공 + 경고 없음."""
        files = [
            create_test_video_with_sample_rate(
                tmp_path / f"clip_{i:03d}.mp4",
                sample_rate=48000,
                duration=2.0,
            )
            for i in range(2)
        ]
        merger = Merger(temp_dir=tmp_path / "merge_tmp")
        output = tmp_path / "merged.mp4"

        with caplog.at_level(logging.WARNING, logger="tubearchive.domain.media.merger"):
            result = merger.merge(files, output)

        assert result.exists()
        assert result.stat().st_size > 0
        assert not any(r.levelno >= logging.WARNING for r in caplog.records)

    def test_merge_rate_mismatch_warns_but_produces_output(
        self,
        tmp_path: Path,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """샘플레이트 불일치 병합: 경고를 로깅하되 출력 파일은 생성됨."""
        file_48k = create_test_video_with_sample_rate(
            tmp_path / "clip_48k.mp4",
            sample_rate=48000,
            duration=2.0,
        )
        file_96k = create_test_video_with_sample_rate(
            tmp_path / "clip_96k.mp4",
            sample_rate=96000,
            duration=2.0,
        )
        merger = Merger(temp_dir=tmp_path / "merge_tmp")
        output = tmp_path / "merged_mismatch.mp4"

        with caplog.at_level(logging.WARNING, logger="tubearchive.domain.media.merger"):
            result = merger.merge([file_48k, file_96k], output)

        # 출력 파일은 생성됨 (경고만, 오류 아님)
        assert result.exists()
        assert result.stat().st_size > 0
        # 샘플레이트 불일치 경고가 발생해야 함
        assert any(
            "mismatch" in r.message.lower() for r in caplog.records if r.levelno >= logging.WARNING
        )

    def test_merge_output_audio_stream_present(
        self,
        tmp_path: Path,
    ) -> None:
        """병합 결과 파일에 오디오 스트림이 존재함."""
        files = [
            create_test_video_with_sample_rate(
                tmp_path / f"clip_{i:03d}.mp4",
                sample_rate=48000,
                duration=2.0,
            )
            for i in range(2)
        ]
        merger = Merger(temp_dir=tmp_path / "merge_tmp")
        output = tmp_path / "merged.mp4"

        merger.merge(files, output)

        info = probe_video(output)
        audio_streams = [s for s in info["streams"] if s["codec_type"] == "audio"]
        assert len(audio_streams) >= 1


@pytest.mark.parametrize("gap", [False, True])
def test_loudnorm_preserves_audio_timeline(tmp_path: Path, gap: bool) -> None:
    """늦게 시작하는 오디오의 기준음과 종료 시각을 정규화 후에도 보존한다."""
    source = tmp_path / "merged.mp4"
    # 짧고 큰 기준음으로 동적 loudnorm을 유도한다. 클립 경계에 해당하는
    # 약 43ms의 빈 구간은 실제 입력 시각의 일부이므로 뒤의 소리가 당겨지면 안 된다.
    pulses = r"if(between(t\,3\,3.05)+between(t\,5\,5.05)\,0.8*sin(2*PI*1000*t)\,0)"
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "color=s=160x90:r=30:d=7",
            "-itsoffset",
            "0.4",
            "-f",
            "lavfi",
            "-i",
            f"aevalsrc={pulses}:s=48000:d=6.6",
            "-af",
            "aselect='not(between(t,1,1.04))'" if gap else "anull",
            "-c:v",
            "libx264",
            "-c:a",
            "aac",
            "-b:a",
            "128k",
            str(source),
        ],
        check=True,
        timeout=30,
    )

    output = tmp_path / "normalized.mp4"
    assert _apply_post_merge_loudnorm(source, output) == output
    timing = FFmpegExecutor().probe_clip_timing(output)
    assert timing.video_frames == 210
    assert abs(timing.audio_end - timing.video_end) <= AAC_END_TOLERANCE
    # 구간별로 탐색해 디코딩된 샘플 개수만으로는 드러나지 않는 패킷 시각 오류를 잡는다.
    for expected in (3.4, 5.4):
        samples = extract_mono_pcm_samples(
            output, sample_rate=8000, start_seconds=expected - 0.2, duration_seconds=0.4
        )
        onset = next(i for i, sample in enumerate(samples) if abs(sample) > 0.1)
        assert onset / 8000 == pytest.approx(0.2, abs=0.005)


@pytest.mark.parametrize("start", [0.0, 0.4])
def test_loudnorm_bounds_aac_padding_after_concat(tmp_path: Path, start: float) -> None:
    """B 프레임 없이 병합한 영상의 시작 지연에 AAC 패딩이 더해지지 않아야 한다."""
    clip = tmp_path / "clip.mp4"
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "color=s=160x90:r=30:d=3.5",
            "-f",
            "lavfi",
            "-i",
            "sine=f=440:r=48000:d=3.5",
            "-c:v",
            "libx264",
            "-bf",
            "0",
            "-c:a",
            "aac",
            str(clip),
        ],
        check=True,
        timeout=30,
    )
    merged = tmp_path / "merged.mp4"
    Merger(temp_dir=tmp_path / "merge_tmp").merge([clip, clip], merged)
    if start:
        shifted = tmp_path / "shifted.mp4"
        subprocess.run(
            [
                "ffmpeg",
                "-v",
                "error",
                "-i",
                str(merged),
                "-c",
                "copy",
                "-output_ts_offset",
                str(start),
                str(shifted),
            ],
            check=True,
            timeout=30,
        )
        merged = shifted
    assert float(probe_video(merged)["format"]["start_time"]) == pytest.approx(start, abs=0.001)
    executor = FFmpegExecutor()
    before = executor.probe_clip_timing(merged)
    output = tmp_path / "normalized.mp4"
    assert _apply_post_merge_loudnorm(merged, output) == output
    timing = executor.probe_clip_timing(output)
    assert timing.video_frames == 210
    assert abs(timing.audio_end - timing.video_end) <= AAC_END_TOLERANCE
    assert timing.audio_end <= before.video_end - start + 0.001


# ---------- Loudnorm 샘플레이트 회귀 테스트 (핵심) ----------


class TestLoudnormSampleRateRegression:
    """loudnorm 2-pass 사용 시 출력 오디오 샘플레이트가 반드시 48000 Hz임을 보장.

    인시던트 원인: loudnorm 필터가 내부적으로 96000 Hz로 업샘플링한 뒤 그대로 출력.
    수정 내용: EncodingProfile에 -ar 48000을 명시적으로 지정.
    이 테스트는 수정이 유지되는 한 반드시 통과해야 한다.
    """

    def test_loudnorm_output_sample_rate_is_48000(
        self,
        e2e_video_dir: Path,
        e2e_output_dir: Path,
        e2e_db: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """--normalize-audio 활성화 시 출력 파일의 오디오 샘플레이트가 48000 Hz."""
        create_test_video(e2e_video_dir / "clip_001.mov", duration=3.0)

        output_file = e2e_output_dir / "loudnorm_sr_check.mp4"
        args = make_pipeline_args(
            [e2e_video_dir],
            output_file,
            db_path=e2e_db,
            monkeypatch=monkeypatch,
            normalize_audio=True,
        )

        result_path = run_pipeline(args)

        assert result_path.exists()
        info = probe_video(result_path)
        audio_stream = next((s for s in info["streams"] if s["codec_type"] == "audio"), None)
        assert audio_stream is not None, "출력 파일에 오디오 스트림이 없음"
        actual_rate = int(audio_stream["sample_rate"])
        assert actual_rate == 48000, (
            f"loudnorm 후 샘플레이트가 {actual_rate}Hz — "
            "96kHz 업샘플링이 출력에 반영됨. -ar 48000 수정이 누락되었을 수 있음."
        )

    def test_loudnorm_two_clips_both_48000(
        self,
        e2e_video_dir: Path,
        e2e_output_dir: Path,
        e2e_db: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """2개 클립에 loudnorm 적용 후 병합 → 결과 파일의 샘플레이트가 48000 Hz."""
        create_test_video(e2e_video_dir / "clip_001.mov", duration=2.0)
        create_test_video(e2e_video_dir / "clip_002.mov", duration=2.0)

        output_file = e2e_output_dir / "loudnorm_merge_sr_check.mp4"
        args = make_pipeline_args(
            [e2e_video_dir],
            output_file,
            db_path=e2e_db,
            monkeypatch=monkeypatch,
            normalize_audio=True,
        )

        result_path = run_pipeline(args)

        assert result_path.exists()
        info = probe_video(result_path)
        audio_stream = next((s for s in info["streams"] if s["codec_type"] == "audio"), None)
        assert audio_stream is not None, "병합 출력 파일에 오디오 스트림이 없음"
        actual_rate = int(audio_stream["sample_rate"])
        assert actual_rate == 48000, (
            f"병합 후 샘플레이트가 {actual_rate}Hz — "
            "두 클립 중 하나라도 96kHz로 트랜스코딩되었을 가능성이 있음."
        )

    def test_without_loudnorm_output_sample_rate_is_48000(
        self,
        e2e_video_dir: Path,
        e2e_output_dir: Path,
        e2e_db: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """--normalize-audio 없이도 출력 오디오 샘플레이트가 48000 Hz (프로파일 기본값)."""
        create_test_video(e2e_video_dir / "clip_001.mov", duration=3.0)

        output_file = e2e_output_dir / "no_loudnorm_sr_check.mp4"
        args = make_pipeline_args(
            [e2e_video_dir],
            output_file,
            db_path=e2e_db,
            monkeypatch=monkeypatch,
            normalize_audio=False,
        )

        result_path = run_pipeline(args)

        assert result_path.exists()
        info = probe_video(result_path)
        audio_stream = next((s for s in info["streams"] if s["codec_type"] == "audio"), None)
        assert audio_stream is not None
        actual_rate = int(audio_stream["sample_rate"])
        assert actual_rate == 48000


def test_short_no_audio_clip_does_not_freeze_before_next_clip(
    e2e_video_dir: Path,
    e2e_output_dir: Path,
    e2e_db: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """중간 클립의 무음이 길어지면 전체 A/V 길이가 같아도 다음 장면이 늦게 시작한다."""
    for i in range(3):
        create_test_video(
            e2e_video_dir / f"{i}.mp4", width=320, height=180, duration=0.4, audio=i != 1
        )

    result = run_pipeline(
        make_pipeline_args(
            [e2e_video_dir],
            e2e_output_dir / "merged.mp4",
            db_path=e2e_db,
            monkeypatch=monkeypatch,
            sort_key="name",
            fade_duration=0,
        )
    )
    frames = subprocess.check_output(
        [
            "ffprobe",
            "-v",
            "error",
            "-select_streams",
            "v:0",
            "-show_entries",
            "frame=best_effort_timestamp_time",
            "-of",
            "json",
            str(result),
        ],
        timeout=30,
    )
    pts = [float(frame["best_effort_timestamp_time"]) for frame in json.loads(frames)["frames"]]
    assert len(pts) == 36
    # 29.97fps 프레임 간격에 AAC 지연과 MP4 시각 반올림만 허용한다.
    assert max(b - a for a, b in pairwise(pts)) < 0.1


def test_trim_excess_audio_preserves_video_packets(tmp_path: Path) -> None:
    """-shortest가 정확히 끝나는 FFmpeg 버전에서도 초과 오디오 보정을 검증한다."""
    clip = create_mismatched_av_video(tmp_path / "clip.mp4", video_duration=0.4, audio_duration=1.5)

    def video_hash() -> bytes:
        return subprocess.check_output(
            [
                "ffmpeg",
                "-v",
                "error",
                "-i",
                str(clip),
                "-map",
                "0:v:0",
                "-c",
                "copy",
                "-f",
                "streamhash",
                "-hash",
                "sha256",
                "-",
            ],
            timeout=30,
        )

    before = video_hash()
    FFmpegExecutor().trim_padded_audio(clip)

    assert video_hash() == before
    durations = probe_stream_durations(clip)
    assert durations["audio"] == pytest.approx(0.4, abs=0.022)
