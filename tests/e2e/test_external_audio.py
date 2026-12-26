"""
외부 마이크 오디오 E2E 테스트.

실제 ffmpeg를 사용하여 외부 오디오 replace/mix 파이프라인을 검증한다.

실행:
    uv run pytest tests/e2e/test_external_audio.py -v
"""

import os
import shutil
import subprocess
from array import array
from datetime import datetime, timedelta
from itertools import pairwise
from pathlib import Path

import pytest

from tubearchive.app.cli.main import run_pipeline

from .conftest import (
    create_test_video,
    get_audio_stream_count,
    get_video_duration,
    make_pipeline_args,
    probe_video,
)

pytestmark = [
    pytest.mark.skipif(
        shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None,
        reason="ffmpeg/ffprobe not installed",
    ),
]


def create_external_wav(path: Path, *, duration: float = 2.0, frequency: int = 880) -> Path:
    """전용 보이스레코더 WAV를 대체하는 테스트용 sine WAV 생성."""
    cmd = [
        "ffmpeg",
        "-y",
        "-f",
        "lavfi",
        "-i",
        f"sine=frequency={frequency}:duration={duration}:sample_rate=48000",
        "-c:a",
        "pcm_s16le",
        str(path),
    ]
    result = subprocess.run(cmd, capture_output=True, text=True, timeout=15)
    if result.returncode != 0:
        raise RuntimeError(f"ffmpeg failed: {result.stderr}")
    return path


def create_pulse_audio(
    path: Path, *, duration: float, pulses: tuple[float, ...], frequency: int = 1000
) -> Path:
    """긴 외부 녹음 매칭 테스트용 pulse WAV 생성."""
    terms = [
        f"if(between(t\\,{pulse}\\,{pulse + 0.05})\\,0.9*sin(2*PI*{frequency}*t)\\,0)"
        for pulse in pulses
    ]
    expr = "+".join(terms) if terms else "0"
    cmd = [
        "ffmpeg",
        "-y",
        "-f",
        "lavfi",
        "-i",
        f"aevalsrc={expr}:s=48000:d={duration}",
        "-c:a",
        "pcm_s16le",
        str(path),
    ]
    result = subprocess.run(cmd, capture_output=True, text=True, timeout=15)
    if result.returncode != 0:
        raise RuntimeError(f"ffmpeg failed: {result.stderr}")
    return path


def measure_audio(
    path: Path,
    *,
    sample_rate: int = 8000,
    start: float = 0.0,
    duration: float = 0.75,
) -> tuple[float, float]:
    """지정한 구간의 추정 주파수와 PCM 샘플의 RMS를 반환한다."""
    cmd = [
        "ffmpeg",
        "-v",
        "error",
        "-i",
        str(path),
        "-ss",
        str(start),
        "-vn",
        "-ac",
        "1",
        "-ar",
        str(sample_rate),
        "-t",
        str(duration),
        "-f",
        "s16le",
        "pipe:1",
    ]
    result = subprocess.run(cmd, capture_output=True, timeout=15)
    if result.returncode != 0:
        raise RuntimeError(f"ffmpeg failed: {result.stderr.decode(errors='replace')}")

    samples = array("h")
    samples.frombytes(result.stdout)
    if not samples:
        raise RuntimeError("no audio samples extracted")

    previous = 0
    crossings = 0
    for sample in samples:
        sign = 1 if sample > 0 else -1 if sample < 0 else previous
        if previous and sign != previous:
            crossings += 1
        previous = sign

    analyzed_duration = len(samples) / sample_rate
    rms = (sum(sample * sample for sample in samples) / len(samples)) ** 0.5
    return crossings / (2 * analyzed_duration), rms


def estimate_audio_frequency(path: Path) -> float:
    """외부 녹음이 교체되었는지 비교할 때 출력 주파수를 추정한다."""
    frequency, _ = measure_audio(path)
    return frequency


def assert_clip_timing(path: Path, expected_frames: int) -> None:
    """영상 프레임을 보존하고 두 스트림이 AAC 한 패킷 이내에 끝나는지 확인한다."""
    streams = {s["codec_type"]: s for s in probe_video(path)["streams"]}
    assert int(streams["video"]["nb_frames"]) == expected_frames
    ends = {kind: float(s["start_time"]) + float(s["duration"]) for kind, s in streams.items()}
    assert abs(ends["audio"] - ends["video"]) < 0.025


def create_pulse_video(
    path: Path,
    *,
    duration: float,
    pulses: tuple[float, ...],
    audio_delay: float = 0.0,
    multitrack: bool = False,
    creation_time_utc: datetime | None = None,
    frequency: int = 1000,
) -> Path:
    """기준음이 있는 카메라 테스트 영상을 생성한다."""
    audio_path = path.with_suffix(".wav")
    create_pulse_audio(audio_path, duration=duration, pulses=pulses, frequency=frequency)
    cmd = [
        "ffmpeg",
        "-y",
        "-f",
        "lavfi",
        "-i",
        f"testsrc=duration={duration}:size=320x240:rate=30",
        "-itsoffset",
        str(audio_delay),
        "-i",
        str(audio_path),
    ]
    if multitrack:
        # 기본 트랙이 무음이어도 시작 시각과 클랩은 모두 첫 트랙에서 얻어야 한다.
        cmd += ["-f", "lavfi", "-i", f"anullsrc=d={duration}"]
        cmd += ["-map", "0:v", "-map", "1:a", "-map", "2:a"]
        cmd += ["-disposition:a:0", "0", "-disposition:a:1", "default"]
    if creation_time_utc is not None:
        cmd += ["-metadata", f"creation_time={creation_time_utc.isoformat()}Z"]
    cmd += [
        "-c:v",
        "libx264",
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "aac",
        "-b:a",
        "128k",
        str(path),
    ]
    result = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
    if result.returncode != 0:
        raise RuntimeError(f"ffmpeg failed: {result.stderr}")
    return path


def create_bext_wav_part(
    path: Path,
    source: Path,
    *,
    source_start: float,
    duration: float,
    start_utc: datetime,
    sample_rate: int = 48000,
    local_tz_offset_seconds: int = 32400,
) -> Path:
    """실제 BWF BEXT date/time_reference를 가진 분할 WAV를 만든다."""
    local_start = start_utc + timedelta(seconds=local_tz_offset_seconds)
    local_midnight = datetime.combine(local_start.date(), datetime.min.time())
    time_reference = int((local_start - local_midnight).total_seconds() * sample_rate)
    cmd = [
        "ffmpeg",
        "-y",
        "-ss",
        str(source_start),
        "-i",
        str(source),
        "-t",
        str(duration),
        "-map",
        "0:a:0",
        "-c:a",
        "pcm_s16le",
        "-write_bext",
        "1",
        "-metadata",
        f"date={local_start:%Y-%m-%d}",
        "-metadata",
        f"time_reference={time_reference}",
        str(path),
    ]
    result = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
    if result.returncode != 0:
        raise RuntimeError(f"ffmpeg failed: {result.stderr}")
    return path


def create_video_from_audio_segment(
    path: Path,
    audio_source: Path,
    *,
    source_start: float,
    duration: float,
    creation_time_utc: datetime,
) -> Path:
    """보이스레코더 구간과 같은 오디오 및 촬영 시각 메타데이터를 가진 클립을 만든다."""
    cmd = [
        "ffmpeg",
        "-y",
        "-f",
        "lavfi",
        "-i",
        f"testsrc=duration={duration}:size=320x240:rate=30",
        "-ss",
        str(source_start),
        "-i",
        str(audio_source),
        "-t",
        str(duration),
        "-map",
        "0:v:0",
        "-map",
        "1:a:0",
        "-c:v",
        "libx264",
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "aac",
        "-b:a",
        "128k",
        "-metadata",
        f"creation_time={creation_time_utc.isoformat(timespec='milliseconds')}Z",
        str(path),
    ]
    result = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
    if result.returncode != 0:
        raise RuntimeError(f"ffmpeg failed: {result.stderr}")
    return path


@pytest.mark.parametrize("use_directory", [False, True])
def test_resume_after_recorder_file_replaced(tmp_path: Path, use_directory: bool) -> None:
    """직접 지정한 녹음을 덮어쓰거나 폴더의 선택 후보를 바꾸면 새 소리가 출력된다."""
    from tubearchive.domain.media.scanner import scan_videos
    from tubearchive.domain.media.transcoder import Transcoder

    video = create_test_video(tmp_path / "input.mp4", width=320, height=180, duration=1.0)
    clip = scan_videos([video])[0]
    directory = tmp_path / "recordings"
    directory.mkdir()
    audio = directory / "recorder.wav"

    def render(name: str) -> Path:
        with Transcoder(tmp_path / "jobs.db", tmp_path / name) as worker:
            output, _, _ = worker.transcode_video(
                clip,
                target_width=320,
                target_height=180,
                fade_duration=0,
                external_audio_path=None if use_directory else audio,
                external_audio_dir=directory if use_directory else None,
            )
            return output

    create_external_wav(audio, duration=1.0, frequency=550)
    first = render("first")
    assert estimate_audio_frequency(first) == pytest.approx(550, abs=25)
    assert render("unchanged") == first

    if use_directory:
        audio.unlink()
        audio = directory / "new.wav"
    create_external_wav(audio, duration=1.0, frequency=880)
    assert estimate_audio_frequency(render("changed")) == pytest.approx(880, abs=35)
    assert estimate_audio_frequency(first) == pytest.approx(550, abs=25)


@pytest.mark.parametrize(
    ("mode", "has_audio", "offset", "segment_start", "first_pulse"),
    [
        ("replace", True, -0.5, None, 0.5),
        ("replace", True, 0.0, None, 0.1),
        ("replace", True, 0.5, None, 0.6),
        ("replace", True, -0.5, 1.0, 0.5),
        ("replace", False, -0.5, None, 0.5),
        ("mix", False, -0.5, None, 0.5),
    ],
)
def test_replace_offset_keeps_video_timeline(
    tmp_path: Path,
    mode: str,
    has_audio: bool,
    offset: float,
    segment_start: float | None,
    first_pulse: float,
) -> None:
    """영상을 밀지 않고 화면 시작 전의 기준음과 선택 구간 밖의 소리를 제외한다."""
    from tubearchive.domain.media.audio_sync import extract_mono_pcm_samples
    from tubearchive.domain.media.scanner import scan_videos
    from tubearchive.domain.media.transcoder import Transcoder

    video = create_test_video(
        tmp_path / "clip.mp4", width=320, height=240, duration=3.0, audio=has_audio
    )
    # 1초부터 4초까지 선택한 경우 4.1초의 소리가 앞당겨져 들어오면 안 된다.
    pulses = (0.1, 1.0) if segment_start is None else (1.1, 2.0, 4.1)
    external = create_pulse_audio(tmp_path / "mic.wav", duration=4.5, pulses=pulses)
    with Transcoder(tmp_path / "jobs.db", tmp_path / "output") as worker:
        output, _, _ = worker.transcode_video(
            scan_videos([video])[0],
            target_width=320,
            target_height=240,
            fade_duration=0,
            external_audio_path=external,
            external_audio_mode=mode,
            external_audio_offset=offset,
            external_audio_start=segment_start,
            external_audio_duration=3.0 if segment_start is not None else None,
        )

    assert_clip_timing(output, expected_frames=90)
    info = probe_video(output)
    starts = {s["codec_type"]: float(s["start_time"]) for s in info["streams"]}
    assert starts["video"] < 0.1
    assert float(info["format"]["duration"]) == pytest.approx(3.0, abs=0.1)
    rate = 8000
    pcm = extract_mono_pcm_samples(output, sample_rate=rate)
    first = next(i for i, sample in enumerate(pcm) if abs(sample) > 0.1)
    assert first / rate + starts["audio"] - starts["video"] == pytest.approx(first_pulse, abs=0.01)
    assert max(map(abs, pcm[2 * rate :])) < 0.01


@pytest.mark.parametrize(
    ("offset", "segment_start", "clap", "expected_gap"),
    [
        (-0.3, None, False, 0.2),
        (0.0, None, False, 0.5),
        (0.3, None, False, 0.8),
        (-0.3, 1.0, False, 0.2),
        (0.15, None, True, 0.15),
    ],
)
def test_mix_offset_moves_only_external_pulse(
    tmp_path: Path,
    offset: float,
    segment_start: float | None,
    clap: bool,
    expected_gap: float,
) -> None:
    """내장음은 고정하고, 선택한 외부음에 자동·수동 보정 합계를 한 번만 적용한다."""
    from tubearchive.domain.media.audio_sync import extract_mono_pcm_samples
    from tubearchive.domain.media.scanner import scan_videos
    from tubearchive.domain.media.transcoder import Transcoder

    video = create_pulse_video(tmp_path / "clip.mp4", duration=2.0, pulses=(0.2,))
    # 긴 녹음에서는 1초부터 3초까지만 선택한다. 3.05초의 소리는 앞당겨도 들어오면 안 된다.
    pulses = (0.7,) if segment_start is None else (1.7, 3.05)
    external = create_pulse_audio(tmp_path / "mic.wav", duration=3.5, pulses=pulses)
    with Transcoder(tmp_path / "jobs.db", tmp_path / "output") as worker:
        output, _, _ = worker.transcode_video(
            scan_videos([video])[0],
            target_width=320,
            target_height=240,
            fade_duration=0,
            external_audio_path=external,
            external_audio_mode="mix",
            camera_audio_volume=0.4,
            external_audio_offset=offset,
            external_audio_start=segment_start,
            external_audio_duration=2.0 if segment_start is not None else None,
            sync_audio_clap=clap,
        )

    assert_clip_timing(output, expected_frames=60)
    rate = 8000
    pcm = extract_mono_pcm_samples(output, sample_rate=rate)
    # AAC 인코더 지연은 두 펄스에 공통이므로 상대 시각으로 비교한다.
    camera = next(i for i, sample in enumerate(pcm) if abs(sample) > 0.08)
    recorder = next(i for i, sample in enumerate(pcm) if abs(sample) > 0.3)
    assert camera / rate == pytest.approx(0.2, abs=0.03)
    assert (recorder - camera) / rate == pytest.approx(expected_gap, abs=0.005)
    assert max(map(abs, pcm[int(1.5 * rate) :])) < 0.01


@pytest.mark.parametrize(("duration", "offset"), [(1.0, 0.0), (2.0, -0.5)])
def test_mix_keeps_camera_level_after_external_audio_ends(
    tmp_path: Path, duration: float, offset: float
) -> None:
    """녹음이 짧거나 앞당겨져 먼저 끝나도 내장음의 크기가 바뀌지 않는다."""
    from tubearchive.domain.media.scanner import scan_videos
    from tubearchive.domain.media.transcoder import Transcoder

    camera = create_external_wav(tmp_path / "camera.wav", frequency=440)
    video = create_video_from_audio_segment(
        tmp_path / "clip.mp4",
        camera,
        source_start=0,
        duration=2.0,
        creation_time_utc=datetime(2026, 1, 1),
    )
    external = create_pulse_audio(tmp_path / "mic.wav", duration=duration, pulses=(0.85,))
    with Transcoder(tmp_path / "jobs.db", tmp_path / "output") as worker:
        output, _, _ = worker.transcode_video(
            scan_videos([video])[0],
            target_width=320,
            target_height=240,
            fade_duration=0,
            external_audio_path=external,
            external_audio_mode="mix",
            external_audio_offset=offset,
            camera_audio_volume=0.4,
        )

    assert_clip_timing(output, expected_frames=60)
    # 두 측정 구간에서 외부음은 각각 무음과 입력 종료 상태다.
    _, before = measure_audio(output, start=0.55, duration=0.2)
    frequency, after = measure_audio(output, start=1.7, duration=0.2)
    assert frequency == pytest.approx(440, abs=5)
    assert after == pytest.approx(before, rel=0.05)


@pytest.mark.parametrize(
    ("mode", "multitrack"), [("replace", False), ("mix", False), ("replace", True)]
)
def test_clap_sync_uses_camera_playback_time(tmp_path: Path, mode: str, multitrack: bool) -> None:
    """카메라 오디오가 늦게 시작해도 기준음은 영상 시작 후 1.4초에 재생된다."""
    from tubearchive.domain.media.audio_sync import extract_mono_pcm_samples
    from tubearchive.domain.media.scanner import scan_videos
    from tubearchive.domain.media.transcoder import Transcoder

    video = create_pulse_video(
        tmp_path / "camera.mp4", duration=3.0, pulses=(1.0,), audio_delay=0.4, multitrack=multitrack
    )
    recording = create_pulse_audio(tmp_path / "mic.wav", duration=3.0, pulses=(1.0,))
    with Transcoder(tmp_path / "jobs.db", tmp_path / "output") as worker:
        output, _, _ = worker.transcode_video(
            scan_videos([video])[0],
            target_width=320,
            target_height=240,
            fade_duration=0,
            external_audio_path=recording,
            external_audio_mode=mode,
            camera_audio_volume=0,
            sync_audio_clap=True,
        )

    assert_clip_timing(output, expected_frames=90)
    streams = {s["codec_type"]: float(s["start_time"]) for s in probe_video(output)["streams"]}
    pcm = extract_mono_pcm_samples(output, sample_rate=8000)
    start = next(i for i, sample in enumerate(pcm) if abs(sample) > 0.1)
    assert start / 8000 + streams["audio"] - streams["video"] == pytest.approx(1.4, abs=0.01)


@pytest.mark.parametrize("audio_delay", [0.0, 0.4])
@pytest.mark.parametrize(
    ("mode", "pulses"),
    [("mix", (4.0, 6.04)), ("replace", (2.5, 4.46))],
)
def test_drift_aligns_both_pulses_with_manual_offset(
    tmp_path: Path, mode: str, pulses: tuple[float, float], audio_delay: float
) -> None:
    """속도가 다른 녹음을 맞춘 뒤 두 기준음에 수동 보정이 한 번씩 적용된다."""
    from tubearchive.domain.media.audio_sync import extract_mono_pcm_samples
    from tubearchive.domain.media.scanner import scan_videos
    from tubearchive.domain.media.transcoder import Transcoder

    video = create_pulse_video(
        tmp_path / "camera.mp4", duration=7.0, pulses=(3.0, 5.0), audio_delay=audio_delay
    )
    recording = create_pulse_audio(tmp_path / "mic.wav", duration=7.0, pulses=pulses)
    with Transcoder(tmp_path / "jobs.db", tmp_path / "output") as worker:
        output, _, _ = worker.transcode_video(
            scan_videos([video])[0],
            target_width=320,
            target_height=240,
            fade_duration=0,
            external_audio_path=recording,
            external_audio_mode=mode,
            camera_audio_volume=0,
            sync_audio_clap=True,
            external_audio_drift_correction=True,
            external_audio_offset=0.1,
        )

    assert_clip_timing(output, expected_frames=210)
    streams = {s["codec_type"]: float(s["start_time"]) for s in probe_video(output)["streams"]}
    rate = 8000
    pcm = extract_mono_pcm_samples(output, sample_rate=rate)
    for second in (3, 5):
        start = next(
            i for i in range((second - 1) * rate, (second + 1) * rate) if abs(pcm[i]) > 0.1
        )
        video_time = start / rate + streams["audio"] - streams["video"]
        assert video_time == pytest.approx(second + audio_delay + 0.1, abs=0.01)


class TestExternalAudio:
    """외부 오디오 replace/mix 파이프라인 E2E 테스트."""

    @pytest.mark.parametrize(("source", "parallel"), [("file", 1), ("directory", 2), ("long", 2)])
    def test_external_audio_preserves_template_sounds(
        self,
        e2e_video_dir: Path,
        e2e_output_dir: Path,
        e2e_db: Path,
        monkeypatch: pytest.MonkeyPatch,
        source: str,
        parallel: int,
    ) -> None:
        """최종 영상에서 본편만 외부 녹음으로 교체되고 양쪽 템플릿의 원음은 남는다."""

        def clip(name: str, frequency: int) -> Path:
            audio = create_external_wav(e2e_video_dir / f"{name}.wav", frequency=frequency)
            return create_video_from_audio_segment(
                e2e_video_dir / f"{name}.mp4",
                audio,
                source_start=0.0,
                duration=1.0,
                creation_time_utc=datetime(2026, 1, 1),
            )

        recording = create_external_wav(e2e_output_dir / "recorder.wav", frequency=880)
        args = make_pipeline_args(
            [clip("body", 660)],
            e2e_output_dir / "output.mp4",
            db_path=e2e_db,
            monkeypatch=monkeypatch,
            template_intro=clip("intro", 440),
            template_outro=clip("outro", 550),
            external_audio_path=None if source == "directory" else recording,
            external_audio_dir=e2e_output_dir if source == "directory" else None,
            external_audio_scope="long" if source == "long" else "single",
            parallel=parallel,
        )

        output = run_pipeline(args)

        frequencies = [measure_audio(output, start=i + 0.35, duration=0.3)[0] for i in range(3)]
        assert frequencies == pytest.approx([440, 880, 550], abs=5)

    def test_external_audio_replace_pipeline(
        self,
        e2e_video_dir: Path,
        e2e_output_dir: Path,
        e2e_db: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """replace 모드는 외부 오디오를 출력 오디오 트랙으로 사용한다."""
        video = create_test_video(e2e_video_dir / "clip.mov", duration=2.0)
        external_audio = create_external_wav(
            e2e_output_dir / "external_replace.wav",
            duration=2.0,
            frequency=880,
        )

        output = e2e_output_dir / "external_replace_output.mp4"
        args = make_pipeline_args(
            [video],
            output,
            db_path=e2e_db,
            monkeypatch=monkeypatch,
            external_audio_path=external_audio,
            external_audio_mode="replace",
        )

        result_path = run_pipeline(args)

        assert result_path.exists()
        assert result_path.stat().st_size > 0
        assert get_audio_stream_count(result_path) >= 1
        assert abs(get_video_duration(result_path) - 2.0) < 1.0

    def test_external_audio_dir_selects_candidate_pipeline(
        self,
        e2e_video_dir: Path,
        e2e_output_dir: Path,
        e2e_db: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """외부 오디오 디렉토리에서 영상과 가까운 후보를 자동 선택한다."""
        video = create_test_video(e2e_video_dir / "clip.mov", duration=2.0)
        audio_dir = e2e_output_dir / "external_audio_candidates"
        audio_dir.mkdir()
        poor = create_external_wav(audio_dir / "old_take.wav", duration=0.5, frequency=440)
        create_external_wav(audio_dir / "best_take.wav", duration=2.0, frequency=880)

        old_time = poor.stat().st_mtime - 3600
        os.utime(poor, (old_time, old_time))

        output = e2e_output_dir / "external_dir_output.mp4"
        args = make_pipeline_args(
            [video],
            output,
            db_path=e2e_db,
            monkeypatch=monkeypatch,
            external_audio_dir=audio_dir,
            external_audio_mode="replace",
        )

        result_path = run_pipeline(args)

        assert result_path.exists()
        assert result_path.stat().st_size > 0
        assert get_audio_stream_count(result_path) >= 1
        assert abs(get_video_duration(result_path) - 2.0) < 1.0
        assert estimate_audio_frequency(result_path) > 700.0

    def test_external_audio_shorter_than_video_preserves_video_duration(
        self,
        e2e_video_dir: Path,
        e2e_output_dir: Path,
        e2e_db: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """외부 오디오가 짧아도 apad + -shortest로 영상 길이를 보존한다."""
        video = create_test_video(e2e_video_dir / "clip.mov", duration=2.0)
        external_audio = create_external_wav(
            e2e_output_dir / "external_short.wav",
            duration=0.5,
            frequency=880,
        )

        output = e2e_output_dir / "external_short_output.mp4"
        args = make_pipeline_args(
            [video],
            output,
            db_path=e2e_db,
            monkeypatch=monkeypatch,
            external_audio_path=external_audio,
            external_audio_mode="replace",
        )

        result_path = run_pipeline(args)

        assert result_path.exists()
        assert result_path.stat().st_size > 0
        assert get_audio_stream_count(result_path) >= 1
        assert abs(get_video_duration(result_path) - 2.0) < 1.0

    def test_external_audio_mix_pipeline(
        self,
        e2e_video_dir: Path,
        e2e_output_dir: Path,
        e2e_db: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """mix 모드는 외부 오디오와 카메라 오디오를 합성한다."""
        video = create_test_video(e2e_video_dir / "clip.mov", duration=2.0)
        external_audio = create_external_wav(
            e2e_output_dir / "external_mix.wav",
            duration=2.0,
            frequency=880,
        )

        output = e2e_output_dir / "external_mix_output.mp4"
        args = make_pipeline_args(
            [video],
            output,
            db_path=e2e_db,
            monkeypatch=monkeypatch,
            external_audio_path=external_audio,
            external_audio_mode="mix",
            camera_audio_volume=0.1,
        )

        result_path = run_pipeline(args)

        assert result_path.exists()
        assert result_path.stat().st_size > 0
        assert get_audio_stream_count(result_path) >= 1
        assert abs(get_video_duration(result_path) - 2.0) < 1.0
        assert_clip_timing(result_path, expected_frames=60)

    @pytest.mark.parametrize("external_duration", [3.0, 0.7])
    def test_mix_preserves_video_after_camera_audio_ends(
        self,
        e2e_video_dir: Path,
        e2e_output_dir: Path,
        e2e_db: Path,
        monkeypatch: pytest.MonkeyPatch,
        external_duration: float,
    ) -> None:
        """내장음이 먼저 끝나면 남은 외부음을 재생하고 두 입력이 끝나면 무음으로 채운다."""
        camera = create_external_wav(e2e_output_dir / "camera.wav", duration=0.4, frequency=440)
        video = create_video_from_audio_segment(
            e2e_video_dir / "clip.mp4",
            camera,
            source_start=0,
            duration=2.0,
            creation_time_utc=datetime(2026, 1, 1),
        )
        external = create_external_wav(e2e_output_dir / "mic.wav", duration=external_duration)
        result = run_pipeline(
            make_pipeline_args(
                [video],
                e2e_output_dir / "mixed.mp4",
                db_path=e2e_db,
                monkeypatch=monkeypatch,
                external_audio_path=external,
                external_audio_mode="mix",
                fade_duration=0,
            )
        )

        assert_clip_timing(result, expected_frames=60)
        frequency, tail_rms = measure_audio(result, start=1.2)
        if external_duration > 2:
            _, mixed_rms = measure_audio(result, start=0.1, duration=0.2)
            assert frequency == pytest.approx(880, abs=5)
            assert tail_rms == pytest.approx(mixed_rms, rel=0.05)
        else:
            assert tail_rms < 1

    def test_long_recording_keeps_camera_audio_delay(
        self,
        e2e_video_dir: Path,
        e2e_output_dir: Path,
        e2e_db: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """파형으로 보정한 긴 녹음도 카메라 트랙의 시작 지연을 반영한다."""
        from tubearchive.domain.media.audio_sync import extract_mono_pcm_samples

        recording_start = datetime(2026, 7, 16, 1, 0, 0)
        clip = create_pulse_video(
            e2e_video_dir / "DJI_20260716100001_0001_D.MP4",
            duration=3,
            pulses=(1.0, 2.0),
            audio_delay=0.4,
            creation_time_utc=recording_start + timedelta(seconds=1),
            frequency=20,
        )
        # 파형 보정은 100Hz로 낮춘 소리를 앞뒤 12초까지 비교한다.
        recording = create_pulse_audio(
            e2e_output_dir / "long.wav", duration=17, pulses=(2.2, 3.2), frequency=20
        )
        wav_dir = e2e_output_dir / "recorder"
        wav_dir.mkdir()
        create_bext_wav_part(
            wav_dir / "long.wav",
            recording,
            source_start=0.0,
            duration=17.0,
            start_utc=recording_start,
        )
        args = make_pipeline_args(
            [clip],
            e2e_output_dir / "matched.mp4",
            db_path=e2e_db,
            monkeypatch=monkeypatch,
            external_audio_dir=wav_dir,
            external_audio_scope="long",
            external_audio_mode="replace",
            fade_duration=0,
        )
        output = run_pipeline(args)
        streams = {s["codec_type"]: float(s["start_time"]) for s in probe_video(output)["streams"]}
        pcm = extract_mono_pcm_samples(output, sample_rate=8000)
        start = next(i for i, sample in enumerate(pcm) if abs(sample) > 0.1)
        assert start / 8000 + streams["audio"] - streams["video"] == pytest.approx(1.4, abs=0.03)

    def test_external_audio_long_scope_matches_segments_pipeline(
        self,
        e2e_video_dir: Path,
        e2e_output_dir: Path,
        e2e_db: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """촬영 시각이 3초 떨어진 두 클립에 긴 녹음의 해당 구간이 각각 들어간다."""
        from tubearchive.domain.media.audio_sync import extract_mono_pcm_samples

        camera = create_external_wav(e2e_output_dir / "camera.wav", frequency=440)
        clips = [
            create_video_from_audio_segment(
                e2e_video_dir / f"clip_00{second}.mp4",
                camera,
                source_start=0.0,
                duration=2.0,
                creation_time_utc=datetime(2026, 1, 1, 0, 0, second),
            )
            for second in (0, 3)
        ]
        output = run_pipeline(
            make_pipeline_args(
                clips,
                e2e_output_dir / "output.mp4",
                db_path=e2e_db,
                monkeypatch=monkeypatch,
                external_audio_path=create_pulse_audio(
                    e2e_output_dir / "long.wav", duration=5.5, pulses=(0.3, 1.2, 2.5, 3.4, 4.4)
                ),
                external_audio_scope="long",
                fade_duration=0,
            )
        )

        assert_clip_timing(output, expected_frames=120)
        pcm = extract_mono_pcm_samples(output, sample_rate=8000)
        loud = [i / 8000 for i, sample in enumerate(pcm) if abs(sample) > 0.1]
        starts = [now for before, now in pairwise([-1.0, *loud]) if now - before > 0.2]
        assert starts == pytest.approx([0.3, 1.2, 2.4, 3.4], abs=0.03)

    def test_external_audio_dir_long_scope_spans_split_bext_wavs(
        self,
        e2e_video_dir: Path,
        e2e_output_dir: Path,
        e2e_db: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """BEXT 분할 WAV 폴더를 실제 long 파이프라인에서 경계 걸침까지 처리한다."""
        recording_start = datetime(2026, 7, 16, 1, 0, 0)
        clip_start = recording_start + timedelta(seconds=1.5)
        full_recording = create_pulse_audio(
            e2e_output_dir / "full_recorder.wav",
            duration=4.5,
            pulses=(0.4, 1.6, 2.8, 3.9),
        )
        wav_dir = e2e_output_dir / "split_recorder"
        wav_dir.mkdir()
        create_bext_wav_part(
            wav_dir / "rec_001.wav",
            full_recording,
            source_start=0.0,
            duration=2.0,
            start_utc=recording_start,
        )
        create_bext_wav_part(
            wav_dir / "rec_002.wav",
            full_recording,
            source_start=2.0,
            duration=2.5,
            start_utc=recording_start + timedelta(seconds=2.0),
        )
        clip = create_video_from_audio_segment(
            e2e_video_dir / "DJI_20260716100001_0001_D.MOV",
            full_recording,
            source_start=1.5,
            duration=2.0,
            creation_time_utc=clip_start,
        )

        output = e2e_output_dir / "external_split_long_output.mp4"
        args = make_pipeline_args(
            [clip],
            output,
            db_path=e2e_db,
            monkeypatch=monkeypatch,
            external_audio_dir=wav_dir,
            external_audio_scope="long",
            external_audio_mode="replace",
        )

        result_path = run_pipeline(args)

        assert result_path.exists()
        assert result_path.stat().st_size > 0
        assert get_audio_stream_count(result_path) >= 1
        assert abs(get_video_duration(result_path) - 2.0) < 1.0


@pytest.mark.parametrize(("mode", "has_audio"), [("replace", True), ("mix", True), ("mix", False)])
def test_external_audio_ends_with_short_video(
    e2e_video_dir: Path,
    e2e_output_dir: Path,
    e2e_db: Path,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
    has_audio: bool,
) -> None:
    """영상 뒤에 외부 녹음이 계속 재생되면 안 된다."""
    video = create_test_video(
        e2e_video_dir / "short.mp4", duration=0.4, width=320, height=180, audio=has_audio
    )
    external = create_external_wav(e2e_output_dir / "long.wav", duration=1.5)
    result = run_pipeline(
        make_pipeline_args(
            [video],
            e2e_output_dir / "output.mp4",
            db_path=e2e_db,
            monkeypatch=monkeypatch,
            external_audio_path=external,
            external_audio_mode=mode,
            fade_duration=0,
        )
    )

    assert_clip_timing(result, expected_frames=12)
