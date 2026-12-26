"""E2E 테스트 공통 fixture 및 헬퍼.

모든 E2E 테스트에서 공유하는 영상 생성, 분석 헬퍼와 fixture를 제공한다.
"""

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from tubearchive.app.cli.main import ValidatedArgs, run_pipeline
from tubearchive.infra.db.schema import init_database
from tubearchive.infra.ffmpeg.profiles import CODEC_PROFILES

from .fast_cli import fast_hevc_profiles

FAST_CLI = [sys.executable, str(Path(__file__).with_name("fast_cli.py"))]


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption("--e2e-shard", metavar="I/N", help="E2E를 N개로 나눈 묶음 중 I번째만 실행")


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    """수집 순서대로 번갈아 나눠, 새 테스트도 한 샤드에만 들어가고 무거운 파일이 흩어지게 한다."""
    # tests/ 전체를 실행하면 이 conftest를 늦게 읽어 옵션이 등록되지 않는다.
    shard = config.getoption("--e2e-shard", default=None)
    if shard is None:
        return
    index, _, total = shard.partition("/")
    if not (index.isdecimal() and total.isdecimal() and 1 <= int(index) <= int(total)):
        raise pytest.UsageError(f"--e2e-shard는 1/7 형식이어야 합니다: {shard}")
    selected = items[int(index) - 1 :: int(total)]
    config.hook.pytest_deselected(items=[item for item in items if item not in selected])
    items[:] = selected


# ---------- 영상/오디오 생성 헬퍼 ----------


def create_test_video(
    path: Path,
    *,
    duration: float = 3.0,
    width: int = 1920,
    height: int = 1080,
    fps: int = 30,
    codec: str = "libx264",
    audio: bool = True,
) -> Path:
    """ffmpeg로 테스트용 영상을 생성한다.

    Args:
        path: 출력 파일 경로
        duration: 길이(초)
        width: 가로 해상도
        height: 세로 해상도
        fps: 프레임 레이트
        codec: 비디오 코덱
        audio: 오디오 포함 여부
    """
    cmd = [
        "ffmpeg",
        "-y",
        "-f",
        "lavfi",
        "-i",
        f"testsrc=duration={duration}:size={width}x{height}:rate={fps}",
    ]
    if audio:
        cmd += ["-f", "lavfi", "-i", f"sine=frequency=440:duration={duration}"]
        cmd += ["-c:a", "aac", "-b:a", "128k"]

    cmd += ["-c:v", codec, "-preset", "ultrafast", "-pix_fmt", "yuv420p", str(path)]

    result = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
    if result.returncode != 0:
        raise RuntimeError(f"ffmpeg failed: {result.stderr}")
    return path


def create_test_video_with_sample_rate(
    path: Path,
    *,
    duration: float = 3.0,
    sample_rate: int = 48000,
    codec: str = "libx264",
) -> Path:
    """지정 오디오 샘플레이트로 테스트 영상을 생성한다.

    loudnorm 96kHz 업샘플링 재현 등 샘플레이트 불일치 시나리오 테스트용.

    Args:
        path: 출력 파일 경로
        duration: 길이(초)
        sample_rate: 오디오 샘플레이트(Hz)
        codec: 비디오 코덱
    """
    cmd = [
        "ffmpeg",
        "-y",
        "-f",
        "lavfi",
        "-i",
        f"testsrc=duration={duration}:size=320x240:rate=30",
        "-f",
        "lavfi",
        "-i",
        f"sine=frequency=440:duration={duration}:sample_rate={sample_rate}",
        "-c:v",
        codec,
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "aac",
        "-b:a",
        "128k",
        "-ar",
        str(sample_rate),
        str(path),
    ]
    result = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
    if result.returncode != 0:
        raise RuntimeError(f"ffmpeg failed: {result.stderr}")
    return path


def create_mismatched_av_video(
    path: Path,
    *,
    video_duration: float = 10.0,
    audio_duration: float = 3.0,
) -> Path:
    """영상과 오디오의 길이가 다른 파일을 생성한다.

    concat demuxer 오디오 누락 증상을 재현하기 위한 파일 생성용.
    오디오/비디오 스트림 길이 차이 검증(_check_merged_durations) 테스트용.

    Args:
        path: 출력 파일 경로
        video_duration: 비디오 길이(초)
        audio_duration: 오디오 길이(초)
    """
    # 1단계: 비디오-only 파일
    video_only = path.with_suffix(".video_only.mp4")
    audio_only = path.with_suffix(".audio_only.aac")
    cmd_video = [
        "ffmpeg",
        "-y",
        "-f",
        "lavfi",
        "-i",
        f"testsrc=duration={video_duration}:size=320x240:rate=30",
        "-c:v",
        "libx264",
        "-pix_fmt",
        "yuv420p",
        str(video_only),
    ]
    # 2단계: 오디오-only 파일
    cmd_audio = [
        "ffmpeg",
        "-y",
        "-f",
        "lavfi",
        "-i",
        f"sine=frequency=440:duration={audio_duration}:sample_rate=48000",
        "-c:a",
        "aac",
        str(audio_only),
    ]
    # 3단계: 두 스트림 합치기 (길이 불일치 그대로 유지)
    cmd_merge = [
        "ffmpeg",
        "-y",
        "-i",
        str(video_only),
        "-i",
        str(audio_only),
        "-map",
        "0:v",
        "-map",
        "1:a",
        "-c",
        "copy",
        str(path),
    ]
    for cmd in (cmd_video, cmd_audio, cmd_merge):
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
        if result.returncode != 0:
            raise RuntimeError(f"ffmpeg failed: {result.stderr}")
    video_only.unlink(missing_ok=True)
    audio_only.unlink(missing_ok=True)
    return path


def create_silent_video(
    path: Path,
    *,
    duration: float = 3.0,
    width: int = 1920,
    height: int = 1080,
) -> Path:
    """완전 무음 오디오가 포함된 테스트 영상 생성.

    오디오 트랙은 존재하지만 무음(anullsrc)인 영상.
    loudnorm -inf 처리 등 극단값 테스트용.
    """
    cmd = [
        "ffmpeg",
        "-y",
        "-f",
        "lavfi",
        "-i",
        f"color=c=blue:s={width}x{height}:d={duration}:r=30",
        "-f",
        "lavfi",
        "-i",
        f"anullsrc=r=48000:cl=stereo:d={duration}",
        "-map",
        "0:v",
        "-map",
        "1:a",
        "-c:v",
        "libx264",
        "-preset",
        "ultrafast",
        "-c:a",
        "aac",
        "-t",
        str(duration),
        str(path),
    ]
    result = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
    if result.returncode != 0:
        raise RuntimeError(f"ffmpeg failed: {result.stderr}")
    return path


def create_no_audio_video(
    path: Path,
    *,
    duration: float = 3.0,
    width: int = 1920,
    height: int = 1080,
) -> Path:
    """오디오 트랙이 없는 테스트 영상 생성."""
    cmd = [
        "ffmpeg",
        "-y",
        "-f",
        "lavfi",
        "-i",
        f"color=c=red:s={width}x{height}:d={duration}:r=30",
        "-c:v",
        "libx264",
        "-preset",
        "ultrafast",
        str(path),
    ]
    result = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
    if result.returncode != 0:
        raise RuntimeError(f"ffmpeg failed: {result.stderr}")
    return path


def create_bgm_audio(
    path: Path,
    *,
    duration: float = 5.0,
    frequency: int = 880,
) -> Path:
    """sine 톤 오디오 파일 생성 (BGM 테스트용).

    Args:
        path: 출력 MP3 파일 경로
        duration: 길이(초)
        frequency: 주파수(Hz)
    """
    cmd = [
        "ffmpeg",
        "-y",
        "-f",
        "lavfi",
        "-i",
        f"sine=frequency={frequency}:duration={duration}:sample_rate=48000",
        "-c:a",
        "libmp3lame",
        "-b:a",
        "128k",
        str(path),
    ]
    result = subprocess.run(cmd, capture_output=True, text=True, timeout=15)
    if result.returncode != 0:
        raise RuntimeError(f"ffmpeg failed: {result.stderr}")
    return path


def create_identity_lut(path: Path) -> Path:
    """Identity .cube LUT 파일 생성.

    모든 색상을 원래대로 매핑하는 identity LUT.
    LUT 파이프라인 동작 테스트용.
    """
    lines = [
        'TITLE "Identity LUT"',
        "LUT_3D_SIZE 2",
        "",
        "0.0 0.0 0.0",
        "1.0 0.0 0.0",
        "0.0 1.0 0.0",
        "1.0 1.0 0.0",
        "0.0 0.0 1.0",
        "1.0 0.0 1.0",
        "0.0 1.0 1.0",
        "1.0 1.0 1.0",
    ]
    path.write_text("\n".join(lines) + "\n")
    return path


# ---------- 분석 헬퍼 ----------


def probe_video(path: Path) -> dict[str, Any]:
    """ffprobe로 영상 메타데이터를 조회한다."""
    cmd = [
        "ffprobe",
        "-v",
        "quiet",
        "-print_format",
        "json",
        "-show_streams",
        "-show_format",
        str(path),
    ]
    result = subprocess.run(cmd, capture_output=True, text=True, timeout=15)
    if result.returncode != 0:
        raise RuntimeError(f"ffprobe failed: {result.stderr}")
    return json.loads(result.stdout)  # type: ignore[no-any-return]


def get_video_duration(path: Path) -> float:
    """ffprobe로 영상/오디오 길이(초) 조회."""
    cmd = [
        "ffprobe",
        "-v",
        "error",
        "-show_entries",
        "format=duration",
        "-of",
        "json",
        str(path),
    ]
    result = subprocess.run(cmd, capture_output=True, text=True, timeout=15)
    if result.returncode != 0:
        raise RuntimeError(f"ffprobe failed: {result.stderr}")
    data = json.loads(result.stdout)
    return float(data["format"]["duration"])


def get_audio_stream_count(path: Path) -> int:
    """ffprobe로 오디오 스트림 개수 조회."""
    info = probe_video(path)
    return sum(1 for s in info["streams"] if s["codec_type"] == "audio")


def has_vidstab_filter() -> bool:
    """ffmpeg에 vidstab 필터가 설치되어 있는지 확인."""
    try:
        result = subprocess.run(
            ["ffmpeg", "-filters"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        return "vidstab" in result.stdout
    except FileNotFoundError, subprocess.TimeoutExpired:
        return False


# ---------- Fixtures ----------


@pytest.fixture(autouse=True)
def fast_hevc_fallback(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    """VideoToolbox가 없는 CI에서 libx265 인코딩 비용만 줄인다.

    배포 preset은 ``production_encoder``, 출력 크기는 ``full_resolution`` 마커가 붙은 테스트에서
    검증한다. 하위 프로세스에는 이 패치와 마커가 닿지 않으므로 인코딩하는 CLI 테스트는
    ``FAST_CLI``로 실행하고, 본편 출력 크기를 확인할 때만 ``python -m tubearchive``로 실행한다.
    """
    if request.node.get_closest_marker("production_encoder"):
        return
    full_resolution = request.node.get_closest_marker("full_resolution") is not None
    profiles = fast_hevc_profiles(full_resolution=full_resolution)
    monkeypatch.setitem(CODEC_PROFILES, "hevc", profiles)


@pytest.fixture(scope="session")
def pipeline_output(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """후처리 테스트가 함께 읽는 9초짜리 실제 파이프라인 결과.

    4K 인코딩을 테스트마다 반복하지 않도록 한 번만 만든다. 읽기 전용으로 쓰고,
    결과물은 ``output_dir``나 별도 경로에 둔다. 무손실 분할은 키프레임에서만 나뉘므로
    libx265 기본 키프레임 간격(250프레임)보다 길게 만든다.
    """
    root = tmp_path_factory.mktemp("pipeline-output")
    source = create_test_video(root / "clip.mov", duration=9.0)
    database = root / "pipeline.db"
    init_database(database).close()
    with pytest.MonkeyPatch.context() as patch:
        patch.setitem(CODEC_PROFILES, "hevc", fast_hevc_profiles())
        return run_pipeline(
            make_pipeline_args([source], root / "merged.mp4", db_path=database, monkeypatch=patch)
        )


@pytest.fixture
def e2e_video_dir(tmp_path: Path) -> Path:
    """E2E 테스트용 영상이 담긴 디렉토리."""
    video_dir = tmp_path / "2025-01-31_E2E-Test"
    video_dir.mkdir()
    return video_dir


@pytest.fixture
def e2e_output_dir(tmp_path: Path) -> Path:
    """E2E 출력 디렉토리."""
    out = tmp_path / "output"
    out.mkdir()
    return out


@pytest.fixture
def e2e_db(tmp_path: Path) -> Path:
    """E2E 전용 DB (테스트 간 격리)."""
    db_path = tmp_path / "e2e_test.db"
    conn = init_database(db_path)
    conn.close()
    return db_path


def make_pipeline_args(
    targets: list[Path],
    output: Path,
    *,
    db_path: Path | None = None,
    monkeypatch: pytest.MonkeyPatch | None = None,
    **overrides: Any,
) -> ValidatedArgs:
    """ValidatedArgs 팩토리.

    기본값으로 최소 파이프라인 인자를 생성하고, overrides로 필드를 덮어쓴다.
    db_path와 monkeypatch가 주어지면 환경변수도 설정한다.
    """
    if (db_path is None) != (monkeypatch is None):
        msg = "db_path and monkeypatch must both be provided or both be None"
        raise ValueError(msg)
    if db_path is not None and monkeypatch is not None:
        monkeypatch.setenv("TUBEARCHIVE_DB_PATH", str(db_path))

    defaults: dict[str, Any] = {
        "targets": targets,
        "output": output,
        "output_dir": None,
        "no_resume": False,
        "keep_temp": False,
        "dry_run": False,
    }
    defaults.update(overrides)
    return ValidatedArgs(**defaults)
