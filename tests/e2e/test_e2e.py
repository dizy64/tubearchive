"""
E2E 파이프라인 테스트.

실제 ffmpeg를 사용하여 영상 생성 → 트랜스코딩 → 병합 파이프라인을 검증한다.
테스트 영상은 ffmpeg의 testsrc/color 필터로 생성하므로 외부 파일 불필요.

실행:
    uv run pytest tests/test_e2e.py -v              # E2E 테스트만
    uv run pytest tests/test_e2e.py -v -k transcode  # 트랜스코딩만
"""

import math
import re
import shutil
import subprocess
from dataclasses import replace
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from tubearchive.app.cli.main import ValidatedArgs, run_pipeline
from tubearchive.domain.media.subtitle import SubtitleGenerationResult
from tubearchive.infra.ffmpeg.effects import create_combined_filter, create_wb_filter
from tubearchive.infra.ffmpeg.executor import FFmpegExecutor
from tubearchive.infra.ffmpeg.profiles import CODEC_PROFILES

from .conftest import create_test_video, make_pipeline_args, probe_video

# ffmpeg 없으면 전체 모듈 스킵
pytestmark = [
    pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg not installed"),
]

# ---------- Fixtures ----------


@pytest.fixture
def single_landscape_video(e2e_video_dir: Path) -> Path:
    """가로 영상 1개."""
    return create_test_video(e2e_video_dir / "landscape.mov")


@pytest.fixture
def two_landscape_videos(e2e_video_dir: Path) -> Path:
    """가로 영상 2개 (병합 테스트용). 디렉토리 경로 반환."""
    create_test_video(e2e_video_dir / "clip_001.mov", duration=2.0)
    create_test_video(e2e_video_dir / "clip_002.mov", duration=2.0)
    return e2e_video_dir


@pytest.fixture
def portrait_video(e2e_video_dir: Path) -> Path:
    """세로 영상 1개 (1080x1920)."""
    return create_test_video(
        e2e_video_dir / "portrait.mov",
        width=1080,
        height=1920,
        duration=2.0,
    )


@pytest.fixture
def mixed_videos(e2e_video_dir: Path) -> Path:
    """가로 + 세로 영상 혼합. 디렉토리 경로 반환."""
    create_test_video(e2e_video_dir / "landscape.mov", duration=2.0)
    create_test_video(
        e2e_video_dir / "portrait.mov",
        width=1080,
        height=1920,
        duration=2.0,
    )
    return e2e_video_dir


# ---------- 테스트 ----------


class TestTranscodePipeline:
    """트랜스코딩 파이프라인 E2E 테스트."""

    @pytest.mark.production_encoder
    def test_single_video_transcode_and_merge(
        self,
        e2e_video_dir: Path,
        e2e_output_dir: Path,
        e2e_db: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """단일 영상: 스캔 → 트랜스코딩 → 출력 파일 생성."""
        monkeypatch.setenv("TUBEARCHIVE_DB_PATH", str(e2e_db))

        # 배포 preset은 느리므로 코덱과 픽셀 포맷을 확인할 만큼만 짧게 만든다.
        source = create_test_video(e2e_video_dir / "landscape.mov", duration=1.0)
        output_file = e2e_output_dir / "output.mp4"
        args = ValidatedArgs(
            targets=[source],
            output=output_file,
            output_dir=None,
            no_resume=False,
            keep_temp=False,
            dry_run=False,
        )

        result_path = run_pipeline(args)

        # 출력 파일 존재
        assert result_path.exists()
        assert result_path.stat().st_size > 0

        # 출력 메타데이터 검증
        info = probe_video(result_path)
        video_stream = next(s for s in info["streams"] if s["codec_type"] == "video")

        # HEVC 코덱이어야 함
        assert video_stream["codec_name"] == "hevc"
        # 10-bit (p010le)
        assert "10" in video_stream.get("pix_fmt", "") or "p010" in video_stream.get("pix_fmt", "")

    def test_two_videos_merge(
        self,
        two_landscape_videos: Path,
        e2e_output_dir: Path,
        e2e_db: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """2개 영상: 스캔 → 트랜스코딩 → 병합 → 단일 출력 파일."""
        monkeypatch.setenv("TUBEARCHIVE_DB_PATH", str(e2e_db))

        output_file = e2e_output_dir / "merged.mp4"
        args = ValidatedArgs(
            targets=[two_landscape_videos],
            output=output_file,
            output_dir=None,
            no_resume=False,
            keep_temp=False,
            dry_run=False,
        )

        result_path = run_pipeline(args)

        assert result_path.exists()

        # 병합된 영상 길이 ≈ 2초 + 2초 (fade 때문에 약간 차이 가능)
        info = probe_video(result_path)
        duration = float(info["format"]["duration"])
        assert duration >= 3.0  # 최소 3초 이상 (fade overlap 고려)

    @pytest.mark.full_resolution
    def test_portrait_video_gets_letterboxed(
        self,
        portrait_video: Path,
        e2e_output_dir: Path,
        e2e_db: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """세로 영상: blur 배경 + 전경 오버레이로 3840x2160 출력."""
        monkeypatch.setenv("TUBEARCHIVE_DB_PATH", str(e2e_db))

        output_file = e2e_output_dir / "portrait_output.mp4"
        args = ValidatedArgs(
            targets=[portrait_video],
            output=output_file,
            output_dir=None,
            no_resume=False,
            keep_temp=False,
            dry_run=False,
        )

        result_path = run_pipeline(args)

        assert result_path.exists()

        info = probe_video(result_path)
        video_stream = next(s for s in info["streams"] if s["codec_type"] == "video")

        # 3840x2160으로 표준화
        assert int(video_stream["width"]) == 3840
        assert int(video_stream["height"]) == 2160

    @pytest.mark.parametrize("wb_kelvin", [None, 4500])
    def test_reduced_blur_keeps_portrait_foreground(
        self, wb_kelvin: int | None, tmp_path: Path
    ) -> None:
        """배경을 줄여서 흐리게 해도 원래 크기에서 흐리게 할 때와 전경은 같고 배경도 비슷하다."""
        source = create_test_video(
            tmp_path / "portrait.mov", width=1080, height=1920, duration=0.2, audio=False
        )
        # 화이트밸런스를 거친 RGB 화면도 색은 4:2:0 크기에서 흐리게 해야 이전 결과와 같다.
        white_balance = f"{create_wb_filter(wb_kelvin)}," if wb_kelvin else ""
        full_size = (
            f"[0:v]{white_balance}split=2[bg][fg];"
            "[bg]scale=3840:2160:force_original_aspect_ratio=increase:out_range=tv,"
            "crop=3840:2160,boxblur=20:1[bg_blur];"
            "[fg]scale=1215:2160:out_range=tv[fg_scaled];"
            "[bg_blur][fg_scaled]overlay=(W-w)/2:(H-h)/2[v_out]"
        )
        current, _ = create_combined_filter(
            1080, 1920, 0.2, True, fade_duration=0, wb_kelvin=wb_kelvin
        )

        def psnr(crop: str) -> list[float]:
            """두 결과에서 잘라낸 영역의 밝기와 두 색 성분의 PSNR. 화소가 모두 같으면 무한대다."""
            graph = ";".join(
                [
                    full_size.replace("[v_out]", f",{crop}[before]"),
                    re.sub(r"\[(\w+)\]", r"[new_\1]", current)
                    .replace("[new_v_out]", f",{crop}[after]")
                    .replace("[0:v]", "[1:v]"),
                    "[before][after]psnr",
                ]
            )
            result = subprocess.run(
                ["ffmpeg", "-i", source, "-i", source, "-filter_complex", graph, "-f", "null", "-"],
                capture_output=True,
                text=True,
                timeout=60,
                check=True,
            )
            match = re.search(r"PSNR y:(\S+) u:(\S+) v:(\S+)", result.stderr)
            assert match is not None
            return [float(value) for value in match.groups()]

        assert psnr("crop=1214:2160:1312:0") == [math.inf] * 3
        assert min(psnr("crop=1312:2160:0:0")) > 40

    @pytest.mark.parametrize("sar", ["1:1", "4:3"])
    def test_portrait_blur_keeps_pixel_aspect(self, sar: str, tmp_path: Path) -> None:
        """배경을 줄였다 키울 때 생기는 반올림 오차가 화소 비율에 남아 화면이 늘어나지 않는다."""
        source = f"testsrc=size=1080x1920,setsar={sar.replace(':', '/')}"
        layout, _ = create_combined_filter(1080, 1920, 0.2, True, fade_duration=0)
        output = tmp_path / "layout.mov"
        cmd = ["ffmpeg", "-f", "lavfi", "-i", source, "-filter_complex", layout, "-map", "[v_out]"]
        cmd += ["-frames:v", "1", "-c:v", "ffv1", str(output)]
        subprocess.run(cmd, capture_output=True, timeout=60, check=True)
        assert probe_video(output)["streams"][0]["sample_aspect_ratio"] == sar

    def test_quality_report_printed(
        self,
        single_landscape_video: Path,
        e2e_output_dir: Path,
        e2e_db: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """--quality-report 사용 시 화질 지표 리포트가 출력된다."""
        monkeypatch.setenv("TUBEARCHIVE_DB_PATH", str(e2e_db))

        output_file = e2e_output_dir / "quality_report.mp4"
        args = ValidatedArgs(
            targets=[single_landscape_video],
            output=output_file,
            output_dir=None,
            no_resume=False,
            keep_temp=False,
            dry_run=False,
            quality_report=True,
        )

        result_path = run_pipeline(args)

        assert result_path.exists()
        captured = capsys.readouterr()
        assert "화질 리포트" in captured.out
        assert "원본:" in captured.out
        assert "결과:" in captured.out
        assert (
            "SSIM" in captured.out
            or "PSNR" in captured.out
            or "VMAF" in captured.out
            or "미지원/실패 지표" in captured.out
        )


class TestResumeAndRerun:
    """Resume 및 재실행 시나리오 테스트."""

    @staticmethod
    def _decoded(path: Path) -> list[str]:
        """영상 프레임과 오디오 블록마다 시각과 내용 해시를 반환한다."""
        decoded = subprocess.run(
            ["ffmpeg", "-v", "error", "-i", path, "-f", "framemd5", "-"],
            capture_output=True,
            text=True,
            check=True,
            timeout=120,
        )
        assert not decoded.stderr
        return [line for line in decoded.stdout.splitlines() if not line.startswith("#")]

    @pytest.fixture
    def encoded(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> list[str]:
        """임시 파일을 테스트 폴더에 두고 변환한 순서대로 원본 이름을 모은다."""
        monkeypatch.setattr(
            "tubearchive.app.cli.pipeline.io_utils.TEMP_ROOT", tmp_path / "temp-root"
        )
        sources: list[str] = []
        build = FFmpegExecutor.build_transcode_command

        def record(self: FFmpegExecutor, *args: Any, **kwargs: Any) -> list[str]:
            sources.append(kwargs["input_path"].name)
            return build(self, *args, **kwargs)

        monkeypatch.setattr(FFmpegExecutor, "build_transcode_command", record)
        # VideoToolbox가 실패해 다시 시도한 횟수가 섞이지 않도록 소프트웨어 인코더만 쓴다.
        monkeypatch.setitem(CODEC_PROFILES, "hevc", CODEC_PROFILES["hevc"][-1:])
        return sources

    def test_kept_transcodes_are_reused_after_success(
        self,
        two_landscape_videos: Path,
        e2e_output_dir: Path,
        e2e_db: Path,
        monkeypatch: pytest.MonkeyPatch,
        encoded: list[str],
    ) -> None:
        """--keep-temp로 남긴 변환본만 다시 쓰고 처음부터 변환한 것과 같은 결과를 만든다."""

        def run(name: str, *, keep_temp: bool = True, **options: Any) -> Path:
            encoded.clear()
            return run_pipeline(
                make_pipeline_args(
                    [two_landscape_videos],
                    e2e_output_dir / name,
                    db_path=e2e_db,
                    monkeypatch=monkeypatch,
                    keep_temp=keep_temp,
                    **options,
                )
            )

        first = run("first.mp4")
        clips = sorted(path.name for path in two_landscape_videos.iterdir())
        assert sorted(encoded) == clips
        again = run("again.mp4", keep_temp=False)
        assert encoded == []
        assert self._decoded(again) == self._decoded(first)

        # 바꾼 클립만 변환하고 남은 변환본과 합친다.
        create_test_video(two_landscape_videos / clips[-1], duration=2.0)
        edited = run("edited.mp4")
        assert encoded == clips[-1:]
        fresh = run("fresh.mp4", no_resume=True)
        assert sorted(encoded) == clips
        # 다시 변환한 화소까지 같다고 보장할 수 없어 영상과 오디오의 시각만 비교한다.
        timing = [[line.rsplit(",", 1)[0] for line in self._decoded(p)] for p in (edited, fresh)]
        assert timing[0] == timing[1]

    def test_kept_transcodes_are_not_mixed_with_another_encoder(
        self,
        two_landscape_videos: Path,
        e2e_output_dir: Path,
        e2e_db: Path,
        monkeypatch: pytest.MonkeyPatch,
        encoded: list[str],
    ) -> None:
        """남은 변환본을 만든 인코더가 이번과 다르면 섞지 않고 다시 변환한다."""

        def run(name: str) -> Path:
            return run_pipeline(
                make_pipeline_args(
                    [two_landscape_videos],
                    e2e_output_dir / name,
                    db_path=e2e_db,
                    monkeypatch=monkeypatch,
                    keep_temp=True,
                    codec="h264",
                )
            )

        # 하드웨어 인코더가 없는 CI에서도 쓸 수 있는 같은 코덱의 인코더 두 개로 전환을 재현한다.
        software = CODEC_PROFILES["h264"][-1]
        small = replace(software, extra_args=(*software.extra_args, "-s", "640x360"))
        monkeypatch.setitem(CODEC_PROFILES, "h264", (small,))
        run("first.mp4")
        other = replace(small, video_codec="libx264rgb", pixel_format="bgr24")
        monkeypatch.setitem(CODEC_PROFILES, "h264", (other,))
        clips = sorted(path.name for path in two_landscape_videos.iterdir())
        create_test_video(two_landscape_videos / clips[-1], duration=2.0)
        encoded.clear()
        run("merged.mp4")
        # 이번에 변환한 클립은 한 번만 변환한다.
        assert sorted(encoded) == clips

    def test_rerun_retranscodes_after_cleanup(
        self,
        single_landscape_video: Path,
        e2e_output_dir: Path,
        e2e_db: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """임시 파일 삭제 후 재실행하면 재트랜스코딩."""
        monkeypatch.setenv("TUBEARCHIVE_DB_PATH", str(e2e_db))

        # 1차 실행 (임시 파일 삭제됨 - keep_temp=False)
        output1 = e2e_output_dir / "first.mp4"
        args1 = ValidatedArgs(
            targets=[single_landscape_video],
            output=output1,
            output_dir=None,
            no_resume=False,
            keep_temp=False,
            dry_run=False,
        )
        run_pipeline(args1)
        assert output1.exists()

        # 2차 실행 (임시 파일이 없으므로 재트랜스코딩)
        output2 = e2e_output_dir / "second.mp4"
        args2 = ValidatedArgs(
            targets=[single_landscape_video],
            output=output2,
            output_dir=None,
            no_resume=False,
            keep_temp=False,
            dry_run=False,
        )
        run_pipeline(args2)
        assert output2.exists()


class TestMixedInputs:
    """다양한 입력 조합 테스트."""

    @pytest.mark.full_resolution
    @pytest.mark.parametrize("mixed", [False, True])
    def test_auto_portrait_merge(
        self,
        mixed: bool,
        e2e_video_dir: Path,
        e2e_output_dir: Path,
        e2e_db: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setenv("TUBEARCHIVE_DB_PATH", str(e2e_db))
        create_test_video(e2e_video_dir / "first.mov", width=180, height=320, duration=0.6)
        width, height = (320, 180) if mixed else (180, 320)
        create_test_video(
            e2e_video_dir / "second.mov", width=width, height=height, duration=0.6, audio=False
        )
        result = run_pipeline(
            ValidatedArgs(
                targets=[e2e_video_dir],
                output=e2e_output_dir / "auto.mp4",
                output_dir=None,
                no_resume=False,
                keep_temp=False,
                dry_run=False,
                auto_portrait=True,
                portrait_background="white",
                parallel=1 if mixed else 2,
                fade_duration=0,
            )
        )
        stream = next(s for s in probe_video(result)["streams"] if s["codec_type"] == "video")
        assert (stream["width"], stream["height"]) == ((3840, 2160) if mixed else (2160, 3840))

    @pytest.mark.full_resolution
    @pytest.mark.parametrize("template", ["intro", "outro"])
    def test_auto_portrait_with_landscape_template(
        self,
        template: str,
        portrait_video: Path,
        e2e_video_dir: Path,
        e2e_output_dir: Path,
        e2e_db: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """가로 템플릿이 하나라도 있으면 세로 본편도 가로로 변환한다."""
        monkeypatch.setenv("TUBEARCHIVE_DB_PATH", str(e2e_db))
        clip = create_test_video(e2e_video_dir / "template.mov", duration=0.6)
        result = run_pipeline(
            ValidatedArgs(
                targets=[portrait_video],
                output=e2e_output_dir / "templated.mp4",
                output_dir=None,
                no_resume=False,
                keep_temp=False,
                dry_run=False,
                auto_portrait=True,
                template_intro=clip if template == "intro" else None,
                template_outro=clip if template == "outro" else None,
                fade_duration=0,
            )
        )
        stream = next(s for s in probe_video(result)["streams"] if s["codec_type"] == "video")
        assert (stream["width"], stream["height"]) == (3840, 2160)
        assert float(stream["duration"]) >= 2.5

    @pytest.mark.full_resolution
    def test_mixed_landscape_portrait_merge(
        self,
        mixed_videos: Path,
        e2e_output_dir: Path,
        e2e_db: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """가로 + 세로 영상을 병합하면 모두 3840x2160으로 표준화."""
        monkeypatch.setenv("TUBEARCHIVE_DB_PATH", str(e2e_db))

        output_file = e2e_output_dir / "mixed.mp4"
        args = ValidatedArgs(
            targets=[mixed_videos],
            output=output_file,
            output_dir=None,
            no_resume=False,
            keep_temp=False,
            dry_run=False,
        )

        result_path = run_pipeline(args)

        assert result_path.exists()

        info = probe_video(result_path)
        video_stream = next(s for s in info["streams"] if s["codec_type"] == "video")

        assert int(video_stream["width"]) == 3840
        assert int(video_stream["height"]) == 2160


class TestSubtitlePipeline:
    """자막 생성 파이프라인 통합 테스트."""

    @patch("tubearchive.domain.media.subtitle.generate_subtitles")
    def test_run_pipeline_generates_subtitles_without_burn(
        self,
        mock_generate: MagicMock,
        single_landscape_video: Path,
        e2e_output_dir: Path,
        e2e_db: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """--subtitle 사용 시 SRT 파일 생성 로직이 호출된다."""
        monkeypatch.setenv("TUBEARCHIVE_DB_PATH", str(e2e_db))

        output_file = e2e_output_dir / "output_with_subtitle.mp4"
        subtitle_file = output_file.with_suffix(".srt")
        subtitle_file.write_text("1\n00:00:00,000 --> 00:00:01,000\nHello\n")

        mock_generate.return_value = SubtitleGenerationResult(
            subtitle_path=subtitle_file,
            detected_language="en",
            output_format="srt",
        )

        args = ValidatedArgs(
            targets=[single_landscape_video],
            output=output_file,
            output_dir=None,
            no_resume=False,
            keep_temp=False,
            dry_run=False,
            subtitle=True,
            subtitle_model="tiny",
            subtitle_format="srt",
            subtitle_lang="en",
            subtitle_burn=False,
        )

        result_path = run_pipeline(args)

        assert result_path.exists()
        assert subtitle_file.exists()
        assert result_path == output_file
        mock_generate.assert_called_once()
        assert mock_generate.call_args.kwargs["output_format"] == "srt"
        assert mock_generate.call_args.kwargs["language"] == "en"
        assert mock_generate.call_args.kwargs["model"] == "tiny"

    @patch("tubearchive.app.cli.pipeline.postprocess._apply_subtitle_burn")
    @patch("tubearchive.domain.media.subtitle.generate_subtitles")
    def test_run_pipeline_burns_subtitles(
        self,
        mock_generate: MagicMock,
        mock_burn: MagicMock,
        single_landscape_video: Path,
        e2e_output_dir: Path,
        e2e_db: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """--subtitle-burn 사용 시 하드코딩 단계 호출이 검증된다."""
        monkeypatch.setenv("TUBEARCHIVE_DB_PATH", str(e2e_db))

        output_file = e2e_output_dir / "output_burned.mp4"
        subtitle_file = output_file.with_suffix(".srt")
        subtitle_file.write_text("1\n00:00:00,000 --> 00:00:01,000\nHello\n")
        burned_file = output_file.with_name("output_burned_subtitled.mp4")
        burned_file.write_text("ok")

        mock_generate.return_value = SubtitleGenerationResult(
            subtitle_path=subtitle_file,
            detected_language="en",
            output_format="srt",
        )
        mock_burn.return_value = burned_file

        args = ValidatedArgs(
            targets=[single_landscape_video],
            output=output_file,
            output_dir=None,
            no_resume=False,
            keep_temp=False,
            dry_run=False,
            subtitle=True,
            subtitle_model="tiny",
            subtitle_format="srt",
            subtitle_lang="en",
            subtitle_burn=True,
        )

        result_path = run_pipeline(args)

        # burn 후 원본 경로(output_file)로 rename되므로 result는 output_file
        assert result_path == output_file
        assert output_file.exists()
        assert not burned_file.exists()
        assert mock_burn.call_count == 1
        assert mock_burn.call_args.kwargs["subtitle_path"] == subtitle_file
