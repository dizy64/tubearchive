"""FFmpeg 실행기 테스트."""

from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from tubearchive.infra.ffmpeg.executor import (
    FFmpegError,
    FFmpegExecutor,
    parse_progress_line,
)
from tubearchive.infra.ffmpeg.profiles import PROFILE_SDR


class TestParseProgressLine:
    """진행률 파싱 테스트."""

    def test_parse_time_from_progress_line(self) -> None:
        """time= 파싱."""
        line = "frame= 1234 fps= 60 q=28.0 size=  123456kB time=00:01:30.50 bitrate=50000.0kbits/s"
        result = parse_progress_line(line)

        assert result is not None
        assert result["time_seconds"] == pytest.approx(90.5, rel=0.01)

    def test_parse_frame_from_progress_line(self) -> None:
        """frame= 파싱."""
        line = "frame= 1234 fps= 60 q=28.0 size=  123456kB time=00:01:30.50"
        result = parse_progress_line(line)

        assert result is not None
        assert result["frame"] == 1234

    def test_parse_fps_from_progress_line(self) -> None:
        """fps= 파싱."""
        line = "frame= 1234 fps= 60.5 q=28.0 size=  123456kB time=00:01:30.50"
        result = parse_progress_line(line)

        assert result is not None
        assert result["fps"] == pytest.approx(60.5, rel=0.01)

    def test_parse_bitrate_from_progress_line(self) -> None:
        """bitrate= 파싱."""
        line = "frame= 1234 fps= 60 q=28.0 size=  123456kB time=00:01:30.50 bitrate=50000.0kbits/s"
        result = parse_progress_line(line)

        assert result is not None
        assert result["bitrate"] == pytest.approx(50000.0, rel=0.01)

    def test_returns_none_for_non_progress_line(self) -> None:
        """진행률 라인이 아니면 None."""
        line = "Input #0, mov,mp4,m4a,3gp,3g2,mj2, from 'input.mp4':"
        result = parse_progress_line(line)

        assert result is None

    def test_handles_na_time(self) -> None:
        """time=N/A 처리."""
        line = "frame=    0 fps=0.0 q=0.0 size=       0kB time=N/A"
        result = parse_progress_line(line)

        assert result is None or result.get("time_seconds") is None


class TestFFmpegExecutor:
    """FFmpegExecutor 테스트."""

    @pytest.fixture
    def executor(self) -> FFmpegExecutor:
        """FFmpegExecutor 인스턴스."""
        return FFmpegExecutor()

    def test_ffprobe_path_replaces_only_binary_name(self) -> None:
        """ffprobe 경로 추론은 상위 디렉토리의 ffmpeg 문자열을 건드리지 않는다."""
        executor = FFmpegExecutor(ffmpeg_path="/opt/ffmpeg-tools/bin/ffmpeg")

        assert executor.ffprobe_path == "/opt/ffmpeg-tools/bin/ffprobe"

    def test_ffprobe_path_falls_back_when_binary_name_is_custom(self) -> None:
        """커스텀 ffmpeg 래퍼명은 PATH의 ffprobe를 사용한다."""
        executor = FFmpegExecutor(ffmpeg_path="/opt/bin/video-encoder")

        assert executor.ffprobe_path == "ffprobe"

    def test_build_transcode_command(self, executor: FFmpegExecutor) -> None:
        """트랜스코딩 명령어 빌드."""
        from pathlib import Path

        from tubearchive.infra.ffmpeg.profiles import PROFILE_SDR

        cmd = executor.build_transcode_command(
            input_path=Path("/input/video.mp4"),
            output_path=Path("/output/video.mp4"),
            profile=PROFILE_SDR,
            video_filter="scale=3840:2160",
            audio_filter="afade=t=in:st=0:d=0.5",
        )

        assert "ffmpeg" in cmd[0]
        assert "-i" in cmd
        assert "/input/video.mp4" in cmd
        assert "/output/video.mp4" in cmd
        assert "-c:v" in cmd
        assert "hevc_videotoolbox" in cmd
        assert "-vf" in cmd
        assert "scale=3840:2160" in cmd
        assert "-af" in cmd

    def test_build_command_with_filter_complex(self, executor: FFmpegExecutor) -> None:
        """filter_complex 사용 시."""
        from pathlib import Path

        from tubearchive.infra.ffmpeg.profiles import PROFILE_SDR

        cmd = executor.build_transcode_command(
            input_path=Path("/input/video.mp4"),
            output_path=Path("/output/video.mp4"),
            profile=PROFILE_SDR,
            filter_complex="[0:v]split=2[bg][fg];...[v_out]",
            audio_filter="afade=t=in:st=0:d=0.5",
        )

        assert "-filter_complex" in cmd
        assert "-map" in cmd

    @pytest.mark.parametrize(("offset", "seconds"), [(0.42, "0.42"), (1e-6, "0.000001")])
    def test_build_command_with_external_audio_maps_second_input(
        self, executor: FFmpegExecutor, offset: float, seconds: str
    ) -> None:
        """외부 오디오 지정 시 두 번째 입력의 오디오를 매핑한다."""
        cmd = executor.build_transcode_command(
            input_path=Path("/input/video.mp4"),
            output_path=Path("/output/video.mp4"),
            profile=PROFILE_SDR,
            video_filter="scale=3840:2160",
            audio_filter="afade=t=in:st=0:d=0.5",
            external_audio_path=Path("/input/mic.wav"),
            external_audio_offset=offset,
        )

        assert cmd.count("-i") == 2
        assert "/input/video.mp4" in cmd
        assert "/input/mic.wav" in cmd
        assert "-itsoffset" in cmd
        assert cmd[cmd.index("-itsoffset") + 1] == seconds
        assert "1:a:0" in cmd
        assert "-af" in cmd
        assert "-shortest" in cmd

    @pytest.mark.parametrize("has_camera_audio", [True, False])
    def test_mix_with_only_one_audio_source_keeps_the_filter(
        self, executor: FFmpegExecutor, has_camera_audio: bool
    ) -> None:
        """템플릿이나 영상 전용 클립에서 실제 믹싱 없이도 오디오 필터를 유지한다."""
        fade = "afade=t=in:st=0:d=0.5"
        cmd = executor.build_transcode_command(
            input_path=Path("/input/video.mp4"),
            output_path=Path("/output/video.mp4"),
            profile=PROFILE_SDR,
            video_filter="scale=3840:2160",
            audio_filter=fade,
            has_audio=has_camera_audio,
            external_audio_path=None if has_camera_audio else Path("/input/mic.wav"),
            external_audio_mode="mix",
        )

        assert "-filter_complex" not in cmd
        assert cmd[cmd.index("-af") + 1] == (fade if has_camera_audio else f"{fade},apad")
        assert ("0:a:0" if has_camera_audio else "1:a:0") in cmd

    @pytest.mark.parametrize("mode", ["mix", "replace"])
    def test_external_audio_padding_ends_with_video_without_video_filter(
        self, executor: FFmpegExecutor, mode: str
    ) -> None:
        cmd = executor.build_transcode_command(
            input_path=Path("/input/silent.mp4"),
            output_path=Path("/output/video.mp4"),
            profile=PROFILE_SDR,
            has_audio=False,
            external_audio_path=Path("/input/mic.wav"),
            external_audio_mode=mode,
            external_audio_offset=-0.42,
        )

        assert "-itsoffset" not in cmd
        assert cmd[cmd.index("-af") + 1] == "atrim=start=0.420000,asetpts=PTS-STARTPTS,apad"
        assert "-shortest" in cmd
        assert "0:v:0" in cmd
        assert "1:a:0" in cmd
        assert "-vf" not in cmd

    def test_replace_trims_negative_offset_after_tempo_before_fade(
        self, executor: FFmpegExecutor
    ) -> None:
        """보정한 속도로 계산한 오프셋을 먼저 적용하고 남은 구간에 페이드를 건다."""
        cmd = executor.build_transcode_command(
            input_path=Path("video.mp4"),
            output_path=Path("output.mp4"),
            profile=PROFILE_SDR,
            external_audio_path=Path("mic.wav"),
            external_audio_offset=-0.012345,
            external_audio_tempo=1.002,
            audio_filter="afade=t=in:st=0:d=0.5",
        )

        assert "-itsoffset" not in cmd
        assert cmd[cmd.index("-af") + 1] == (
            "atempo=1.002,atrim=start=0.012345,asetpts=PTS-STARTPTS,afade=t=in:st=0:d=0.5,apad"
        )

    @pytest.mark.parametrize(
        ("video_filter", "tempo", "offset", "external_filter"),
        [
            ("scale=3840:2160", 1.0, 0.0, "anull"),
            (None, 1.0000025, 0.0, "atempo=1.0000025"),
            (None, 1.002, 0.012345, "atempo=1.002,adelay=12.345:all=1"),
            (
                "scale=3840:2160",
                1.002,
                -0.012345,
                "atempo=1.002,atrim=start=0.012345,asetpts=PTS-STARTPTS",
            ),
        ],
    )
    def test_build_command_with_external_audio_mix_uses_amix(
        self,
        executor: FFmpegExecutor,
        video_filter: str | None,
        tempo: float,
        offset: float,
        external_filter: str,
    ) -> None:
        """mix 모드는 외부 오디오와 카메라 오디오를 amix로 합성한다."""
        cmd = executor.build_transcode_command(
            input_path=Path("/input/video.mp4"),
            output_path=Path("/output/video.mp4"),
            profile=PROFILE_SDR,
            video_filter=video_filter,
            external_audio_path=Path("/input/mic.wav"),
            external_audio_mode="mix",
            external_audio_offset=offset,
            external_audio_tempo=tempo,
            camera_audio_volume=0.12,
            audio_filter="afade=t=in:st=0:d=0.5",
        )

        assert "-filter_complex" in cmd
        filter_complex = cmd[cmd.index("-filter_complex") + 1]
        assert "[0:a:0]volume=0.12" in filter_complex
        assert "-itsoffset" not in cmd
        assert f"[1:a:0]{external_filter}[external_a]" in filter_complex
        assert "0:v:0" in cmd
        if video_filter:
            assert cmd[cmd.index("-vf") + 1] == video_filter
        assert "amix=inputs=2:duration=longest" in filter_complex
        assert "afade=t=in:st=0:d=0.5,apad[a_out]" in filter_complex
        assert "-af" not in cmd
        assert "-shortest" in cmd
        assert "[a_out]" in cmd

    @pytest.mark.parametrize("offset", [float("nan"), float("inf"), float("-inf")])
    def test_mix_rejects_nonfinite_offset(self, executor: FFmpegExecutor, offset: float) -> None:
        """NaN의 부호 비교가 모두 거짓이어도 오프셋을 조용히 무시하지 않는다."""
        with pytest.raises(ValueError, match="external_audio_offset"):
            executor.build_transcode_command(
                input_path=Path("video.mp4"),
                output_path=Path("output.mp4"),
                profile=PROFILE_SDR,
                external_audio_path=Path("mic.wav"),
                external_audio_mode="mix",
                external_audio_offset=offset,
            )

    def test_mix_keeps_portrait_graph_separate(self, executor: FFmpegExecutor) -> None:
        """영상과 무한 패딩을 같은 그래프에 넣으면 FFmpeg 6.1에서 종료 시 실패한다."""
        portrait = "[0:v]split[bg][fg];[bg]boxblur=2[blur];[blur][fg]overlay[v_out]"
        cmd = executor.build_transcode_command(
            input_path=Path("/input/video.mp4"),
            output_path=Path("/output/video.mp4"),
            profile=PROFILE_SDR,
            filter_complex=portrait,
            external_audio_path=Path("/input/mic.wav"),
            external_audio_mode="mix",
            video_duration=2.0,
        )
        graphs = [cmd[i + 1] for i, arg in enumerate(cmd) if arg == "-filter_complex"]
        assert portrait in graphs
        assert any("amix=" in graph and "apad[a_out]" in graph for graph in graphs)
        assert [cmd[i + 1] for i, arg in enumerate(cmd) if arg == "-map"] == ["[v_out]", "[a_out]"]

    def test_build_command_with_external_audio_tempo_uses_atempo_and_apad(
        self, executor: FFmpegExecutor
    ) -> None:
        """드리프트 보정 시 외부 오디오에 atempo를 적용하고 짧은 오디오는 패딩한다."""
        cmd = executor.build_transcode_command(
            input_path=Path("/input/video.mp4"),
            output_path=Path("/output/video.mp4"),
            profile=PROFILE_SDR,
            video_filter="scale=3840:2160",
            external_audio_path=Path("/input/mic.wav"),
            external_audio_tempo=1.002,
        )

        assert "-af" in cmd
        audio_filter = cmd[cmd.index("-af") + 1]
        assert "atempo=1.002" in audio_filter
        assert "apad" in audio_filter
        assert "-shortest" in cmd

    def test_build_command_with_external_audio_segment_trims_second_input(
        self, executor: FFmpegExecutor
    ) -> None:
        """긴 외부 녹음 구간 사용 시 두 번째 입력에 -ss/-t를 적용한다."""
        cmd = executor.build_transcode_command(
            input_path=Path("/input/video.mp4"),
            output_path=Path("/output/video.mp4"),
            profile=PROFILE_SDR,
            video_filter="scale=3840:2160",
            external_audio_path=Path("/input/recorder.wav"),
            external_audio_start=12.5,
            external_audio_duration=3.0,
        )

        external_input_index = cmd.index("/input/recorder.wav")
        assert cmd[external_input_index - 5 : external_input_index + 1] == [
            "-ss",
            "12.5",
            "-t",
            "3",
            "-i",
            "/input/recorder.wav",
        ]

    def test_build_command_external_audio_seek_start_adjusts_ss_and_t(
        self, executor: FFmpegExecutor
    ) -> None:
        """시작 지점을 지정하면 external_audio_start와 duration을 seek_start만큼 보정한다."""
        cmd = executor.build_transcode_command(
            input_path=Path("/input/video.mp4"),
            output_path=Path("/output/video.mp4"),
            profile=PROFILE_SDR,
            video_filter="scale=3840:2160",
            external_audio_path=Path("/input/recorder.wav"),
            external_audio_start=405.554,
            external_audio_duration=2423.72,
            seek_start=24.237,
        )

        external_input_index = cmd.index("/input/recorder.wav")
        # 순서: -ss <val> -t <val> -i <path>
        ss_val = float(cmd[external_input_index - 4])
        t_val = float(cmd[external_input_index - 2])
        assert ss_val == pytest.approx(405.554 + 24.237, abs=0.01)
        assert t_val == pytest.approx(2423.72 - 24.237, abs=0.01)

    def test_build_command_preserves_large_external_audio_time_precision(
        self, executor: FFmpegExecutor
    ) -> None:
        """긴 녹음의 큰 시각 인자도 밀리초 이하 정밀도를 보존한다."""
        cmd = executor.build_transcode_command(
            input_path=Path("/input/video.mp4"),
            output_path=Path("/output/video.mp4"),
            profile=PROFILE_SDR,
            video_filter="scale=3840:2160",
            external_audio_path=Path("/input/recorder.wav"),
            external_audio_start=12345.678901,
            external_audio_duration=12346.789012,
            external_audio_offset=4973.123456,
        )

        external_input_index = cmd.index("/input/recorder.wav")
        assert cmd[external_input_index - 7 : external_input_index + 1] == [
            "-ss",
            "12345.678901",
            "-t",
            "12346.789012",
            "-itsoffset",
            "4973.123456",
            "-i",
            "/input/recorder.wav",
        ]

    def test_build_command_external_audio_duration_only_seek_correction(
        self, executor: FFmpegExecutor
    ) -> None:
        """external_audio_start 없는 1:1 매칭에서도 WAV에 seek_start 보정 적용."""
        cmd = executor.build_transcode_command(
            input_path=Path("/input/video.mp4"),
            output_path=Path("/output/video.mp4"),
            profile=PROFILE_SDR,
            video_filter="scale=3840:2160",
            external_audio_path=Path("/input/recorder.wav"),
            external_audio_start=None,
            external_audio_duration=100.0,
            seek_start=24.0,
        )
        external_input_index = cmd.index("/input/recorder.wav")
        video_input_index = cmd.index("/input/video.mp4")
        # WAV도 -ss seek_start, -t duration-seek_start로 보정
        wav_prefix = cmd[video_input_index + 1 : external_input_index - 1]
        assert wav_prefix == ["-ss", "24", "-t", "76"]

    def test_build_command_overwrite(self, executor: FFmpegExecutor) -> None:
        """덮어쓰기 옵션."""
        from pathlib import Path

        from tubearchive.infra.ffmpeg.profiles import PROFILE_SDR

        cmd = executor.build_transcode_command(
            input_path=Path("/input/video.mp4"),
            output_path=Path("/output/video.mp4"),
            profile=PROFILE_SDR,
            overwrite=True,
        )

        assert "-y" in cmd

    def test_calculate_progress_percent(self, executor: FFmpegExecutor) -> None:
        """진행률 계산."""
        percent = executor.calculate_progress_percent(
            current_time=60.0,
            total_duration=120.0,
        )

        assert percent == 50

    def test_calculate_progress_percent_clamps_to_100(self, executor: FFmpegExecutor) -> None:
        """100% 초과 방지."""
        percent = executor.calculate_progress_percent(
            current_time=130.0,
            total_duration=120.0,
        )

        assert percent == 100

    def test_calculate_progress_percent_zero_duration(self, executor: FFmpegExecutor) -> None:
        """0초 duration 처리."""
        percent = executor.calculate_progress_percent(
            current_time=10.0,
            total_duration=0.0,
        )

        assert percent == 0


class TestBuildLoudnessAnalysisCommand:
    """build_loudness_analysis_command 테스트."""

    def test_command_structure(self) -> None:
        """명령어 기본 구조: -i, -af, -vn, -f null os.devnull."""
        import os
        from pathlib import Path

        executor = FFmpegExecutor()
        cmd = executor.build_loudness_analysis_command(
            input_path=Path("/test/input.mp4"),
            audio_filter="loudnorm=I=-14:TP=-1.5:LRA=11:print_format=json",
        )
        assert cmd[0] == "ffmpeg"
        assert "-i" in cmd
        assert "/test/input.mp4" in cmd
        assert "-af" in cmd
        assert "-vn" in cmd
        assert "-f" in cmd
        assert "null" in cmd
        assert os.devnull in cmd

    def test_audio_filter_placement(self) -> None:
        """-af 뒤에 필터 문자열 위치."""
        from pathlib import Path

        executor = FFmpegExecutor()
        audio_filter = "loudnorm=I=-14:TP=-1.5:LRA=11:print_format=json"
        cmd = executor.build_loudness_analysis_command(
            input_path=Path("/test/input.mp4"),
            audio_filter=audio_filter,
        )
        af_index = cmd.index("-af")
        assert cmd[af_index + 1] == audio_filter

    def test_no_video_output(self) -> None:
        """-vn으로 비디오 출력 없음."""
        import os
        from pathlib import Path

        executor = FFmpegExecutor()
        cmd = executor.build_loudness_analysis_command(
            input_path=Path("/test/input.mp4"),
            audio_filter="loudnorm=I=-14:TP=-1.5:LRA=11:print_format=json",
        )
        assert "-vn" in cmd
        null_index = cmd.index("-f")
        assert cmd[null_index + 1] == "null"
        assert cmd[null_index + 2] == os.devnull

    def test_custom_ffmpeg_path(self) -> None:
        """커스텀 ffmpeg 경로."""
        from pathlib import Path

        executor = FFmpegExecutor(ffmpeg_path="/usr/local/bin/ffmpeg")
        cmd = executor.build_loudness_analysis_command(
            input_path=Path("/test/input.mp4"),
            audio_filter="loudnorm=I=-14:print_format=json",
        )
        assert cmd[0] == "/usr/local/bin/ffmpeg"


class TestRunAnalysis:
    """run_analysis 테스트."""

    def test_returns_stderr_on_success(self) -> None:
        """성공 시 stderr 전체 반환."""
        executor = FFmpegExecutor()
        expected_stderr = '{"input_i": "-20.0"}'

        with patch("tubearchive.infra.ffmpeg.executor.subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(
                returncode=0,
                stderr=expected_stderr,
                stdout="",
            )
            result = executor.run_analysis(["ffmpeg", "-i", "test.mp4"])
            assert result == expected_stderr

    def test_raises_on_failure(self) -> None:
        """실패 시 FFmpegError 발생."""
        executor = FFmpegExecutor()

        with patch("tubearchive.infra.ffmpeg.executor.subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(
                returncode=1,
                stderr="Error: no audio stream",
                stdout="",
            )
            with pytest.raises(FFmpegError, match="exit code 1"):
                executor.run_analysis(["ffmpeg", "-i", "test.mp4"])


class TestBuildVidstabDetectCommand:
    """vidstab detect 명령 빌드 테스트."""

    def test_command_structure(self) -> None:
        """기본 명령 구조 검증 (-vf, -an, -f null)."""
        executor = FFmpegExecutor()
        cmd = executor.build_vidstab_detect_command(
            input_path=Path("/tmp/input.mp4"),
            video_filter="vidstabdetect=shakiness=5:accuracy=9:result=/tmp/test.trf",
        )

        assert cmd[0] == "ffmpeg"
        assert "-i" in cmd
        assert "/tmp/input.mp4" in cmd
        assert "-vf" in cmd
        assert "-an" in cmd
        assert "-f" in cmd
        assert "null" in cmd

    def test_video_filter_value(self) -> None:
        """비디오 필터 값이 올바르게 전달된다."""
        executor = FFmpegExecutor()
        vf = "vidstabdetect=shakiness=8:accuracy=15:result=/tmp/vid.trf"
        cmd = executor.build_vidstab_detect_command(
            input_path=Path("/tmp/test.mp4"),
            video_filter=vf,
        )

        vf_idx = cmd.index("-vf")
        assert cmd[vf_idx + 1] == vf

    def test_custom_ffmpeg_path(self) -> None:
        """커스텀 ffmpeg 경로 사용."""
        executor = FFmpegExecutor(ffmpeg_path="/usr/local/bin/ffmpeg")
        cmd = executor.build_vidstab_detect_command(
            input_path=Path("/tmp/input.mp4"),
            video_filter="vidstabdetect",
        )

        assert cmd[0] == "/usr/local/bin/ffmpeg"

    def test_no_audio_flag_present(self) -> None:
        """-an 플래그 존재 (오디오 무시)."""
        executor = FFmpegExecutor()
        cmd = executor.build_vidstab_detect_command(
            input_path=Path("/tmp/input.mp4"),
            video_filter="vidstabdetect",
        )

        assert "-an" in cmd
        assert "-vn" not in cmd  # 비디오 분석이므로 -vn은 없어야 함

    def test_trf_path_in_filter(self) -> None:
        """trf 경로가 필터 문자열에 포함된다."""
        executor = FFmpegExecutor()
        trf_path = "/tmp/vidstab_test.trf"
        vf = f"vidstabdetect=result={trf_path}"
        cmd = executor.build_vidstab_detect_command(
            input_path=Path("/tmp/input.mp4"),
            video_filter=vf,
        )

        vf_idx = cmd.index("-vf")
        assert trf_path in cmd[vf_idx + 1]


class TestBuildTranscodeNoAudio:
    """오디오 스트림이 없는 영상의 트랜스코딩 명령 빌드 테스트."""

    def test_no_audio_with_video_filter_generates_silent_audio(self) -> None:
        """has_audio=False + video_filter 시 anullsrc로 무음 생성."""
        from tubearchive.infra.ffmpeg.profiles import PROFILE_SDR

        executor = FFmpegExecutor()
        cmd = executor.build_transcode_command(
            input_path=Path("/input/video.mp4"),
            output_path=Path("/output/video.mp4"),
            profile=PROFILE_SDR,
            video_filter="scale=3840:2160",
            has_audio=False,
        )

        # anullsrc 입력이 추가되어야 한다
        assert "anullsrc" in " ".join(cmd)
        # 0:a:0 매핑이 없어야 한다
        assert "0:a:0" not in cmd
        # 무음 입력에서 오디오를 매핑해야 한다
        assert "1:a:0" in cmd
        # -shortest 플래그로 비디오 길이에 맞춰야 한다
        assert "-shortest" in cmd

    def test_no_audio_with_filter_complex_generates_silent_audio(self) -> None:
        """has_audio=False + filter_complex 시 anullsrc로 무음 생성."""
        from tubearchive.infra.ffmpeg.profiles import PROFILE_SDR

        executor = FFmpegExecutor()
        cmd = executor.build_transcode_command(
            input_path=Path("/input/video.mp4"),
            output_path=Path("/output/video.mp4"),
            profile=PROFILE_SDR,
            filter_complex="[0:v]split=2[bg][fg];...[v_out]",
            has_audio=False,
        )

        # anullsrc 입력이 추가되어야 한다
        assert "anullsrc" in " ".join(cmd)
        # 0:a:0 매핑이 없어야 한다
        assert "0:a:0" not in cmd
        # 무음 입력에서 오디오를 매핑해야 한다
        assert "1:a:0" in cmd
        # -shortest 플래그
        assert "-shortest" in cmd

    def test_has_audio_true_maps_input_audio(self) -> None:
        """has_audio=True (기본값) 시 기존 방식대로 0:a:0 매핑."""
        from tubearchive.infra.ffmpeg.profiles import PROFILE_SDR

        executor = FFmpegExecutor()
        cmd = executor.build_transcode_command(
            input_path=Path("/input/video.mp4"),
            output_path=Path("/output/video.mp4"),
            profile=PROFILE_SDR,
            video_filter="scale=3840:2160",
            has_audio=True,
        )

        assert "0:a:0" in cmd
        assert "anullsrc" not in " ".join(cmd)
        assert "-shortest" not in cmd

    def test_default_has_audio_is_true(self) -> None:
        """has_audio 미지정 시 기본값 True (기존 동작 호환)."""
        from tubearchive.infra.ffmpeg.profiles import PROFILE_SDR

        executor = FFmpegExecutor()
        cmd = executor.build_transcode_command(
            input_path=Path("/input/video.mp4"),
            output_path=Path("/output/video.mp4"),
            profile=PROFILE_SDR,
            video_filter="scale=3840:2160",
        )

        # 기존 동작: 0:a:0 매핑
        assert "0:a:0" in cmd

    def test_no_audio_no_audio_filter_applied(self) -> None:
        """has_audio=False 시 -af 오디오 필터가 적용되지 않아야 한다."""
        from tubearchive.infra.ffmpeg.profiles import PROFILE_SDR

        executor = FFmpegExecutor()
        cmd = executor.build_transcode_command(
            input_path=Path("/input/video.mp4"),
            output_path=Path("/output/video.mp4"),
            profile=PROFILE_SDR,
            video_filter="scale=3840:2160",
            audio_filter="afade=t=in:st=0:d=0.5",
            has_audio=False,
        )

        # 오디오 필터가 무음에 적용될 필요 없으므로 -af 없어야 한다
        assert "-af" not in cmd


class TestBuildConcatCommand:
    """concat 명령어 빌드 테스트."""

    @pytest.fixture
    def executor(self) -> FFmpegExecutor:
        return FFmpegExecutor()

    def test_basic_structure(self, executor: FFmpegExecutor, tmp_path: Path) -> None:
        """기본 concat 명령어 구조."""
        concat_file = tmp_path / "concat.txt"
        output_path = tmp_path / "output.mp4"
        cmd = executor.build_concat_command(concat_file, output_path)

        assert "-f" in cmd
        assert "concat" in cmd
        assert "-safe" in cmd
        assert "0" in cmd
        assert "-c" in cmd
        assert "copy" in cmd
        assert str(concat_file) in cmd
        assert str(output_path) in cmd

    def test_with_overwrite(self, executor: FFmpegExecutor, tmp_path: Path) -> None:
        """덮어쓰기 옵션 포함."""
        cmd = executor.build_concat_command(
            tmp_path / "concat.txt", tmp_path / "output.mp4", overwrite=True
        )
        assert "-y" in cmd

    def test_without_overwrite(self, executor: FFmpegExecutor, tmp_path: Path) -> None:
        """덮어쓰기 옵션 미포함."""
        cmd = executor.build_concat_command(
            tmp_path / "concat.txt", tmp_path / "output.mp4", overwrite=False
        )
        assert "-y" not in cmd


class TestBuildSilenceDetectionCommand:
    """무음 감지 명령어 빌드 테스트."""

    @pytest.fixture
    def executor(self) -> FFmpegExecutor:
        return FFmpegExecutor()

    def test_basic_structure(self, executor: FFmpegExecutor, tmp_path: Path) -> None:
        """기본 무음 감지 명령어 구조."""
        input_path = tmp_path / "input.mp4"
        cmd = executor.build_silence_detection_command(input_path, "silencedetect=n=-30dB:d=2")

        assert cmd[cmd.index("-map") + 1] == "0:a:0"
        assert "-af" in cmd
        assert "-vn" in cmd
        assert "-f" in cmd
        assert "null" in cmd

    def test_filter_value_position(self, executor: FFmpegExecutor, tmp_path: Path) -> None:
        """필터 문자열이 -af 뒤에 위치."""
        input_path = tmp_path / "input.mp4"
        filter_str = "silencedetect=n=-30dB:d=2"
        cmd = executor.build_silence_detection_command(input_path, filter_str)

        af_idx = cmd.index("-af")
        assert cmd[af_idx + 1] == filter_str


class TestFFmpegErrorStr:
    """FFmpegError 문자열 포맷 테스트."""

    def test_without_stderr(self) -> None:
        """stderr 없는 에러 메시지."""
        error = FFmpegError("FFmpeg failed with exit code 1")
        assert str(error) == "FFmpeg failed with exit code 1"

    def test_with_short_stderr(self) -> None:
        """짧은 stderr 포함."""
        stderr = "Error opening input\nNo such file"
        error = FFmpegError("FFmpeg failed", stderr=stderr)
        result = str(error)

        assert "FFmpeg failed" in result
        assert "Error opening input" in result
        assert "No such file" in result

    def test_truncates_long_stderr(self) -> None:
        """20줄 초과 stderr은 마지막 20줄만 표시."""
        lines = [f"line {i}" for i in range(30)]
        stderr = "\n".join(lines)
        error = FFmpegError("FFmpeg failed", stderr=stderr)
        result = str(error)

        assert "last 20 lines" in result
        assert "line 29" in result
        assert "line 10" in result
        # 처음 10줄은 포함되지 않아야 함
        assert "line 9" not in result


class TestSampleRateInTranscodeCommand:
    """트랜스코딩 명령의 오디오 샘플레이트 고정 회귀 테스트.

    loudnorm 2-pass 처리 시 FFmpeg가 내부적으로 96000 Hz로 업샘플링하는 경우가 있다.
    -ar 48000을 명시적으로 지정하지 않으면 concat demuxer가 샘플레이트 불일치 파일의
    오디오를 무시하여 누락되는 버그가 재발할 수 있다.
    """

    @pytest.fixture
    def executor(self) -> FFmpegExecutor:
        return FFmpegExecutor()

    def test_transcode_command_includes_ar_48000(self, executor: FFmpegExecutor) -> None:
        """-ar 48000이 트랜스코딩 명령에 포함되어야 한다."""
        cmd = executor.build_transcode_command(
            input_path=Path("/input/video.mp4"),
            output_path=Path("/output/video.mp4"),
            profile=PROFILE_SDR,
            video_filter="scale=3840:2160",
        )

        assert "-ar" in cmd
        ar_idx = cmd.index("-ar")
        assert cmd[ar_idx + 1] == "48000"

    def test_transcode_command_ar_value_from_profile(self, executor: FFmpegExecutor) -> None:
        """프로파일의 audio_sample_rate 값이 -ar에 반영되어야 한다."""
        from tubearchive.infra.ffmpeg.profiles import EncodingProfile

        custom_profile = EncodingProfile(
            name="Test",
            video_codec="hevc_videotoolbox",
            video_bitrate="50M",
            pixel_format="p010le",
            audio_codec="aac",
            audio_bitrate="256k",
            audio_sample_rate="44100",
        )
        cmd = executor.build_transcode_command(
            input_path=Path("/input/video.mp4"),
            output_path=Path("/output/video.mp4"),
            profile=custom_profile,
        )

        assert "-ar" in cmd
        ar_idx = cmd.index("-ar")
        assert cmd[ar_idx + 1] == "44100"

    def test_ar_not_applied_when_no_audio(self, executor: FFmpegExecutor) -> None:
        """-ar는 오디오 없는 입력에서도 명령에 포함된다 (프로파일 적용 순서상).

        has_audio=False일 때 anullsrc를 통해 무음 오디오가 추가되므로
        -ar은 여전히 명령에 포함되어야 한다.
        """
        cmd = executor.build_transcode_command(
            input_path=Path("/input/video.mp4"),
            output_path=Path("/output/video.mp4"),
            profile=PROFILE_SDR,
            video_filter="scale=3840:2160",
            has_audio=False,
        )

        # profile.to_ffmpeg_args()는 항상 -ar을 포함
        assert "-ar" in cmd


@pytest.mark.parametrize("audio_end", [0.2, 0.4, 0.421333])
def test_shorter_or_packet_aligned_audio_is_not_remuxed(tmp_path: Path, audio_end: float) -> None:
    from tubearchive.infra.ffmpeg.parsers import ClipTiming

    executor = FFmpegExecutor()
    with (
        patch.object(executor, "probe_clip_timing", return_value=ClipTiming(0.4, audio_end, 12)),
        patch("subprocess.run") as run,
    ):
        executor.trim_padded_audio(tmp_path / "clip.mp4")
    run.assert_not_called()


def test_lost_frame_does_not_replace_transcode(tmp_path: Path) -> None:
    from tubearchive.infra.ffmpeg.parsers import ClipTiming

    path = tmp_path / "clip.mp4"
    path.write_bytes(b"complete")
    executor = FFmpegExecutor()

    def remux(cmd: list[str], **kwargs: object) -> MagicMock:
        Path(cmd[-1]).write_bytes(b"truncated")
        return MagicMock(returncode=0)

    with (
        patch.object(
            executor,
            "probe_clip_timing",
            side_effect=[ClipTiming(0.4, 1.0, 12), ClipTiming(0.4, 0.41, 11)],
        ),
        patch("subprocess.run", side_effect=remux),
        pytest.raises(FFmpegError, match="프레임"),
    ):
        executor.trim_padded_audio(path)

    assert path.read_bytes() == b"complete"
    assert list(tmp_path.iterdir()) == [path]
