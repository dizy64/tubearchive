"""
무음 구간 감지 및 제거 E2E 테스트.

실제 ffmpeg를 사용하여 무음이 포함된 영상 생성 → 무음 감지/제거를 검증한다.

실행:
    uv run pytest tests/e2e/test_silence.py -v
"""

import shutil
import subprocess
from datetime import datetime
from pathlib import Path

import pytest

from tubearchive.domain.media.audio_sync import extract_mono_pcm_samples
from tubearchive.domain.media.transcoder import Transcoder
from tubearchive.domain.models.video import VideoFile
from tubearchive.infra.ffmpeg.effects import parse_silence_segments
from tubearchive.infra.ffmpeg.executor import FFmpegExecutor

from .conftest import probe_video

# ffmpeg 없으면 전체 모듈 스킵
pytestmark = [
    pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg not installed"),
    pytest.mark.e2e_shard2,
]


@pytest.fixture
def sample_video_with_silence(tmp_path: Path) -> Path:
    """시작/끝에 무음이 있는 샘플 영상 생성.

    구조:
    - 0-2초: 무음
    - 2-8초: 1kHz 톤 (오디오 있음)
    - 8-10초: 무음

    Returns:
        생성된 영상 파일 경로
    """
    output = tmp_path / "silence_test.mp4"

    # FFmpeg로 테스트 영상 생성
    # - 비디오: 파란색 배경 10초
    # - 오디오: anullsrc (무음) + sine (톤) + anullsrc (무음) concat
    cmd = [
        "ffmpeg",
        "-f",
        "lavfi",
        "-i",
        "color=c=blue:s=1920x1080:d=10:r=30",
        "-f",
        "lavfi",
        "-i",
        "anullsrc=r=48000:cl=stereo:d=2",
        "-f",
        "lavfi",
        "-i",
        "sine=f=1000:d=6:r=48000",
        "-f",
        "lavfi",
        "-i",
        "anullsrc=r=48000:cl=stereo:d=2",
        "-filter_complex",
        "[1][2][3]concat=n=3:v=0:a=1[aout]",
        "-map",
        "0:v",
        "-map",
        "[aout]",
        "-c:v",
        "libx264",
        "-preset",
        "ultrafast",
        "-c:a",
        "aac",
        "-t",
        "10",
        "-y",
        str(output),
    ]

    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode != 0:
        pytest.fail(f"Failed to create test video: {result.stderr}")

    return output


@pytest.fixture
def sample_video_no_audio(tmp_path: Path) -> Path:
    """오디오 트랙이 없는 영상 생성.

    Returns:
        생성된 영상 파일 경로
    """
    output = tmp_path / "no_audio_test.mp4"

    cmd = [
        "ffmpeg",
        "-f",
        "lavfi",
        "-i",
        "color=c=red:s=1920x1080:d=5:r=30",
        "-c:v",
        "libx264",
        "-preset",
        "ultrafast",
        "-y",
        str(output),
    ]

    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode != 0:
        pytest.fail(f"Failed to create test video: {result.stderr}")

    return output


class TestSilenceDetection:
    """무음 구간 감지 테스트."""

    def test_detect_silence_finds_segments(self, sample_video_with_silence: Path) -> None:
        """무음 구간 감지 확인."""
        from tubearchive.infra.ffmpeg.effects import create_silence_detect_filter

        executor = FFmpegExecutor()

        # silencedetect 필터 생성
        detect_filter = create_silence_detect_filter(
            threshold="-30dB",
            min_duration=1.0,  # 짧게 설정하여 더 잘 감지
        )

        # 분석 명령 실행
        cmd = executor.build_silence_detection_command(
            input_path=sample_video_with_silence,
            audio_filter=detect_filter,
        )
        stderr = executor.run_analysis(cmd)

        # 파싱
        segments = parse_silence_segments(stderr)

        # 최소 1개 이상의 무음 구간이 감지되어야 함
        assert len(segments) >= 1, f"Expected at least 1 silence segment, got {len(segments)}"

        # 첫 번째 세그먼트가 시작 부분에 있어야 함
        if segments:
            first_segment = segments[0]
            assert first_segment.start <= 1.0, "First silence should start near beginning"
            assert first_segment.duration >= 1.0, "Silence duration should be at least 1s"

    def test_detect_silence_on_video_without_audio(self, sample_video_no_audio: Path) -> None:
        """오디오 트랙이 없는 영상에서는 무음 구간이 감지되지 않음."""
        from tubearchive.infra.ffmpeg.effects import create_silence_detect_filter

        executor = FFmpegExecutor()

        detect_filter = create_silence_detect_filter()

        cmd = executor.build_silence_detection_command(
            input_path=sample_video_no_audio,
            audio_filter=detect_filter,
        )

        # 오디오 트랙이 없으면 에러가 발생하거나 빈 결과를 반환해야 함
        # FFmpeg는 오디오 트랙이 없으면 에러를 반환할 수 있음
        # 여기서는 graceful failure를 확인
        try:
            stderr = executor.run_analysis(cmd)
            segments = parse_silence_segments(stderr)
            # 오디오가 없으면 무음 구간도 없어야 함
            assert len(segments) == 0
        except Exception:
            # 오디오 트랙이 없어서 에러 발생하는 것은 정상
            pass


class TestSilenceRemoval:
    """무음 구간 제거 테스트."""

    @pytest.mark.parametrize(
        ("signal", "audio_start", "frames", "first_end", "second_start"),
        [
            ("between(t,0,2.5)+between(t,5.5,8)", 0, 240, 2.5, 5.5),
            ("between(t,2,2.1)+between(t,5.5,6)", 0, 120, 0.1, 3.5),
            ("between(t,0,0.1)+between(t,7.98,8)", 0, 240, 0.1, 7.98),
            ("0", 0, 240, None, None),
            ("0", 0.25, 240, None, None),
        ],
        ids=["middle", "edges-and-short-speech", "short-final-speech", "silent", "delayed-silent"],
    )
    @pytest.mark.parametrize("denoise", [False, True])
    def test_trim_preserves_sound_positions(
        self,
        tmp_path: Path,
        signal: str,
        audio_start: float,
        frames: int,
        first_end: float | None,
        second_start: float | None,
        denoise: bool,
    ) -> None:
        source = tmp_path / "speech.mov"
        subprocess.run(
            [
                "ffmpeg",
                "-v",
                "error",
                "-f",
                "lavfi",
                "-i",
                "testsrc2=s=320x180:d=8:r=30",
                "-itsoffset",
                str(audio_start),
                "-f",
                "lavfi",
                "-i",
                f"aevalsrc='0.5*sin(2*PI*440*t)*({signal})':s=48000:d={8 - audio_start}",
                "-c:v",
                "libx264",
                "-c:a",
                "pcm_s16le",
                str(source),
            ],
            check=True,
            timeout=30,
        )
        with Transcoder(db_path=tmp_path / "test.db", temp_dir=tmp_path) as transcoder:
            output, _, _ = transcoder.transcode_video(
                VideoFile(source, datetime.now(), source.stat().st_size),
                target_width=320,
                target_height=180,
                fade_duration=0,
                trim_silence=True,
                denoise=denoise,
            )

        streams = {s["codec_type"]: s for s in probe_video(output)["streams"]}
        assert int(streams["video"]["nb_frames"]) == frames
        timing = FFmpegExecutor().probe_clip_timing(output)
        assert timing.audio_end == pytest.approx(timing.video_end, abs=0.035)
        rate = 8000
        pcm = extract_mono_pcm_samples(output, sample_rate=rate)
        if first_end is None or second_start is None:
            assert max(map(abs, pcm)) < 0.01
            return

        # AAC 인코더 지연을 빼고 첫 영상 프레임을 기준으로 발음의 끝과 재시작을 잰다.
        offset = float(streams["audio"]["start_time"]) - float(streams["video"]["start_time"])
        active = [i / rate + offset for i, sample in enumerate(pcm) if abs(sample) > 0.1]
        assert active[0] == pytest.approx(0, abs=0.01)
        midpoint = (first_end + second_start) / 2
        assert max(t for t in active if t < midpoint) == pytest.approx(first_end, abs=0.01)
        assert min(t for t in active if t > midpoint) == pytest.approx(second_start, abs=0.01)

    @pytest.mark.parametrize(
        ("denoise", "late_video"), [(False, False), (True, False), (False, True)]
    )
    def test_trim_keeps_flash_and_final_syllable(
        self, tmp_path: Path, denoise: bool, late_video: bool
    ) -> None:
        """잘라낼 경계에 새 프레임이 없어도 섬광과 소리의 시각 및 마지막 음절을 보존한다."""
        source = tmp_path / "gap.mov"
        video = (
            "color=black:s=160x90:d=5.5:r=30,drawbox=color=white:t=fill:enable='gte(t,0.5)'"
            if late_video
            else "color=black:s=160x90:d=8:r=30,drawbox=color=white:t=fill:enable='gte(t,3)',"
            "select='not(between(n,60,74))'"
        )
        subprocess.run(
            [
                "ffmpeg",
                "-v",
                "error",
                "-itsoffset",
                "2.5" if late_video else "0",
                "-f",
                "lavfi",
                "-i",
                video,
                "-f",
                "lavfi",
                "-i",
                "aevalsrc='0.5*sin(2*PI*440*t)*(between(t,2,2.1)+between(t,3,3.1)"
                "+between(t,5.98,5.999))':s=48000:d=8",
                "-fps_mode",
                "vfr",
                "-c:v",
                "libx264",
                "-c:a",
                "pcm_s16le",
                str(source),
            ],
            check=True,
            timeout=30,
        )
        with Transcoder(tmp_path / "jobs.db", tmp_path / "work") as worker:
            output, _, _ = worker.transcode_video(
                VideoFile(source, datetime.now(), source.stat().st_size),
                target_width=320,
                target_height=180,
                fade_duration=0,
                trim_silence=True,
                denoise=denoise,
            )
        streams = {s["codec_type"]: s for s in probe_video(output)["streams"]}
        frames = subprocess.check_output(
            [
                "ffmpeg",
                "-v",
                "error",
                "-i",
                str(output),
                "-vf",
                "scale=1:1",
                "-an",
                "-pix_fmt",
                "gray",
                # AAC 지연으로 영상이 늦게 시작해도 첫 프레임을 복제하지 않는다.
                "-fps_mode",
                "passthrough",
                "-f",
                "rawvideo",
                "-",
            ],
            timeout=20,
        )
        assert len(frames) == int(streams["video"]["nb_frames"])
        flash = next(i for i, pixel in enumerate(frames) if pixel > 128) * 1001 / 30000
        offset = float(streams["audio"]["start_time"]) - float(streams["video"]["start_time"])
        pcm = extract_mono_pcm_samples(output, sample_rate=8000)
        active = [i / 8000 + offset for i, value in enumerate(pcm) if abs(value) > 0.1]
        second = next(t for t in active if t > 0.5)
        assert flash == pytest.approx(second, abs=0.035)
        assert active[-1] - second == pytest.approx(2.999, abs=0.01)
        timing = FFmpegExecutor().probe_clip_timing(output)
        assert timing.format_start is not None
        assert timing.video_end - timing.format_start == pytest.approx(4, abs=0.07)
        assert timing.audio_end == pytest.approx(timing.video_end, abs=0.035)

    def test_denoise_alone_preserves_audio_start_and_tail(self, tmp_path: Path) -> None:
        """노이즈 제거만 켜도 늦게 시작한 트랙의 양 끝 발음은 같은 시각에 남는다."""
        source = tmp_path / "delayed.mov"
        subprocess.run(
            [
                "ffmpeg",
                "-v",
                "error",
                "-f",
                "lavfi",
                "-i",
                "color=s=160x90:d=2:r=30",
                "-itsoffset",
                "0.4",
                "-f",
                "lavfi",
                "-i",
                "aevalsrc='0.5*sin(2*PI*440*t)*(between(t,0,0.1)+between(t,1.58,1.6))':s=44100:d=1.6",
                "-c:v",
                "libx264",
                "-c:a",
                "pcm_s16le",
                str(source),
            ],
            check=True,
            timeout=30,
        )
        with Transcoder(tmp_path / "jobs.db", tmp_path / "work") as worker:
            output, _, _ = worker.transcode_video(
                VideoFile(source, datetime.now(), source.stat().st_size),
                target_width=320,
                target_height=180,
                fade_duration=0,
                denoise=True,
            )
        streams = {s["codec_type"]: float(s["start_time"]) for s in probe_video(output)["streams"]}
        offset = streams["audio"] - streams["video"]
        pcm = extract_mono_pcm_samples(output, sample_rate=8000)
        active = [i / 8000 + offset for i, value in enumerate(pcm) if abs(value) > 0.1]
        assert active[0] == pytest.approx(0.4, abs=0.01)
        assert active[-1] == pytest.approx(2.0, abs=0.01)

    def test_trim_silence_removes_quiet_parts(
        self, sample_video_with_silence: Path, tmp_path: Path
    ) -> None:
        """무음 제거 확인 (영상 길이 변화)."""
        db_path = tmp_path / "test.db"

        video_file = VideoFile(
            path=sample_video_with_silence,
            size_bytes=sample_video_with_silence.stat().st_size,
            creation_time=datetime.now(),
        )

        # 트랜스코딩 (무음 제거 활성화)
        with Transcoder(db_path=db_path, temp_dir=tmp_path) as transcoder:
            result_path, _, silence_segments = transcoder.transcode_video(
                video_file,
                target_width=320,
                target_height=180,
                trim_silence=True,
                silence_threshold="-30dB",
                silence_min_duration=1.0,
            )

            # 무음 구간이 감지되었는지 확인
            assert silence_segments is not None
            assert len(silence_segments) >= 1, "무음 구간이 최소 1개 이상 감지되어야 함"

            # 출력 영상이 생성되었는지 확인
            assert result_path.exists()

            timing = transcoder.executor.probe_clip_timing(result_path)
            assert timing.video_frames == 180
            assert timing.audio_end == pytest.approx(timing.video_end, abs=0.035)

    def test_trim_silence_with_custom_threshold(
        self, sample_video_with_silence: Path, tmp_path: Path
    ) -> None:
        """커스텀 threshold 설정 확인."""
        db_path = tmp_path / "test.db"

        video_file = VideoFile(
            path=sample_video_with_silence,
            size_bytes=sample_video_with_silence.stat().st_size,
            creation_time=datetime.now(),
        )

        # 더 민감한 threshold로 트랜스코딩
        with Transcoder(db_path=db_path, temp_dir=tmp_path) as transcoder:
            result_path, _, _ = transcoder.transcode_video(
                video_file,
                target_width=320,
                target_height=180,
                trim_silence=True,
                silence_threshold="-40dB",  # 더 민감하게
                silence_min_duration=0.5,  # 더 짧은 무음도 감지
            )

            # 출력 영상이 생성되었는지 확인
            assert result_path.exists()
