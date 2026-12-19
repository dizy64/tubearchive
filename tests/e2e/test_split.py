"""영상 분할 E2E 테스트.

파이프라인(트랜스코딩+병합) 이후 VideoSplitter를 실행하여
시간 기준 분할 및 코덱 보존을 검증한다.
"""

import shutil
import subprocess
from pathlib import Path

import pytest

from tubearchive.app.cli.main import run_pipeline
from tubearchive.domain.media.splitter import SplitOptions, VideoSplitter

from .conftest import (
    create_test_video,
    make_pipeline_args,
    probe_video,
)

pytestmark = [
    pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg not installed"),
    pytest.mark.e2e_shard3,
]


class TestVideoSplit:
    """영상 분할 E2E 테스트."""

    def test_split_by_duration(
        self,
        e2e_video_dir: Path,
        e2e_output_dir: Path,
        e2e_db: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """10초 영상 → 파이프라인 → 5초 단위 분할 → 2개 이상 파일 생성."""
        create_test_video(e2e_video_dir / "clip.mov", duration=10.0)

        output_file = e2e_output_dir / "merged.mp4"
        args = make_pipeline_args(
            [e2e_video_dir],
            output_file,
            db_path=e2e_db,
            monkeypatch=monkeypatch,
        )
        merged = run_pipeline(args)

        split_dir = e2e_output_dir / "splits"
        split_dir.mkdir()

        splitter = VideoSplitter()
        stale = split_dir / "merged_999.mp4"
        stale.write_bytes(b"old")
        options = SplitOptions(duration=5)
        output_files = splitter.split_video(merged, split_dir, options)

        assert stale not in output_files
        assert len(output_files) >= 2
        for f in output_files:
            assert f.exists()
            assert f.stat().st_size > 0

    def test_split_preserves_codec(
        self,
        e2e_video_dir: Path,
        e2e_output_dir: Path,
        e2e_db: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """5초 영상 → 파이프라인 → 분할 → 코덱 HEVC 유지."""
        create_test_video(e2e_video_dir / "clip.mov", duration=5.0)

        output_file = e2e_output_dir / "merged.mp4"
        args = make_pipeline_args(
            [e2e_video_dir],
            output_file,
            db_path=e2e_db,
            monkeypatch=monkeypatch,
        )
        merged = run_pipeline(args)

        # 원본 병합 파일 코덱 확인
        merged_info = probe_video(merged)
        merged_video = next(s for s in merged_info["streams"] if s["codec_type"] == "video")
        assert merged_video["codec_name"] == "hevc"

        split_dir = e2e_output_dir / "splits"
        split_dir.mkdir()

        splitter = VideoSplitter()
        # 짧은 분할 시간으로 최소 1개 파일 보장
        options = SplitOptions(duration=3)
        output_files = splitter.split_video(merged, split_dir, options)

        assert len(output_files) >= 1
        for f in output_files:
            info = probe_video(f)
            video_stream = next(s for s in info["streams"] if s["codec_type"] == "video")
            # segment muxer는 재인코딩 없이 copy → 코덱 동일
            assert video_stream["codec_name"] == "hevc"

    @pytest.mark.parametrize("audio", [False, True])
    def test_direct_split_keeps_first_audio_if_present(self, tmp_path: Path, audio: bool) -> None:
        """두 번째 무음 트랙이 기본이어도 첫 오디오를 사용하며 영상 단독 입력도 허용한다."""
        source = create_test_video(
            tmp_path / "source.mp4", duration=1.0, width=320, height=180, audio=audio
        )
        if audio:
            multi = tmp_path / "multi.mp4"
            subprocess.run(
                [
                    "ffmpeg",
                    "-v",
                    "error",
                    "-i",
                    str(source),
                    "-f",
                    "lavfi",
                    "-i",
                    "anullsrc=r=44100:cl=stereo:d=1",
                    "-map",
                    "0:v",
                    "-map",
                    "0:a",
                    "-map",
                    "1:a",
                    "-c:v",
                    "copy",
                    "-c:a",
                    "aac",
                    "-disposition:a:0",
                    "0",
                    "-disposition:a:1",
                    "default",
                    str(multi),
                ],
                check=True,
                timeout=15,
            )
            source = multi

        parts = VideoSplitter().split_video(source, tmp_path, SplitOptions(duration=5))
        assert len(parts) == 1
        streams = probe_video(parts[0])["streams"]
        assert any(s["codec_type"] == "video" for s in streams)
        channels = [s["channels"] for s in streams if s["codec_type"] == "audio"]
        assert channels == ([1] if audio else [])


def test_segment_template_preserves_literal_percent(tmp_path: Path) -> None:
    """분할 번호 자리 표시자와 경로 및 원본 이름에 들어 있는 %를 구분한다."""
    source = create_test_video(tmp_path / "100% 합주.mp4", duration=1.0, width=320, height=180)
    folder = tmp_path / "100% done"
    folder.mkdir()
    parts = VideoSplitter().split_video(source, folder, SplitOptions(duration=5))
    assert parts == [folder / "100% 합주_000.mp4"]
    assert parts[0].is_file()
