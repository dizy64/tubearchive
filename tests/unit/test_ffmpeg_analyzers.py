"""FFmpeg 분석기가 DB나 Transcoder를 만들지 않고 지정한 실행기를 쓰는지 검증한다."""

from pathlib import Path
from unittest.mock import Mock

import pytest

from tubearchive.domain.media.analyzers import LoudnormAnalyzer, SilenceAnalyzer, VidstabAnalyzer
from tubearchive.infra.ffmpeg.effects import StabilizeCrop, StabilizeStrength
from tubearchive.infra.ffmpeg.executor import FFmpegError, FFmpegExecutor
from tubearchive.infra.ffmpeg.parsers import LoudnormAnalysis, SilenceSegment


def test_loudnorm_passes_peak_target_and_preserves_negative_offset():
    executor = FFmpegExecutor("test-ffmpeg")
    run = Mock(
        return_value=(
            '[Parsed_loudnorm_0 @ 0x1]\n{"input_i":"-15", "input_tp":"-2",'
            ' "input_lra":"2.9","input_thresh":"-27","target_offset":"-0.2"}'
        )
    )
    executor.run_analysis = run
    result = LoudnormAnalyzer(executor).analyze(Path("merged.mp4"), target_tp=-2.8)
    assert result == LoudnormAnalysis(-15, -2, 2.9, -27, -0.2)
    run.assert_called_once()
    assert run.call_args.args[0][:6] == [
        "test-ffmpeg",
        "-i",
        "merged.mp4",
        "-af",
        "aresample=async=1:min_hard_comp=0.001,loudnorm=I=-14.0:TP=-2.8:LRA=11.0:print_format=json",
        "-vn",
    ]


def test_silence_analyzer_uses_external_track_and_requested_threshold():
    executor = FFmpegExecutor("test-ffmpeg")
    run = Mock(return_value="silence_start: 2\nsilence_end: 4.25 | silence_duration: 2.25")
    executor.run_analysis = run
    segments = SilenceAnalyzer(executor).analyze(
        Path("external.wav"), threshold="-35dB", min_duration=1.25
    )
    assert segments == [SilenceSegment(2, 4.25, 2.25)]
    run.assert_called_once()
    assert run.call_args.args[0][:6] == [
        "test-ffmpeg",
        "-i",
        "external.wav",
        "-af",
        "silencedetect=noise=-35dB:d=1.25",
        "-vn",
    ]


@pytest.mark.parametrize("unsupported", [False, True])
def test_vidstab_retries_only_unsupported_fileformat_once(unsupported):
    executor = FFmpegExecutor("test-ffmpeg")
    error = FFmpegError(
        "invalid filter", "fileformat: Option not found" if unsupported else "denied"
    )
    run = Mock(side_effect=error)
    executor.run_analysis = run
    with pytest.raises(FFmpegError):
        VidstabAnalyzer(executor).analyze(Path("a.mov"), StabilizeStrength.LIGHT, Path("a.trf"))
    assert run.call_count == (2 if unsupported else 1)
    command = run.call_args_list[0].args[0]
    assert command[:4] == ["test-ffmpeg", "-i", "a.mov", "-vf"]
    assert command[4].endswith("result=a.trf:fileformat=ascii")
    if unsupported:
        assert run.call_args_list[1].args[0][4] == command[4].removesuffix(":fileformat=ascii")


def test_replaced_motion_file_is_neither_used_nor_deleted(tmp_path):
    executor = FFmpegExecutor()
    foreign = tmp_path / "other"
    foreign.write_text("external")

    def replace(command: list[str]) -> str:
        path = Path(command[4].split("result=")[1].split(":fileformat")[0])
        foreign.replace(path)
        return ""

    executor.run_analysis = replace
    with VidstabAnalyzer(executor).transform_filter(
        Path("a.mov"), tmp_path, StabilizeStrength.MEDIUM, StabilizeCrop.CROP
    ) as transform:
        assert not transform
    (remaining,) = tmp_path.iterdir()
    assert remaining.read_text() == "external"


def test_motion_file_creation_failure_skips_only_stabilization(tmp_path, monkeypatch, caplog):
    def no_space(**kwargs):
        raise OSError("No space left on device")

    monkeypatch.setattr("tubearchive.domain.media.analyzers.vidstab.NamedTemporaryFile", no_space)
    executor = Mock(spec=FFmpegExecutor)
    analyzer = VidstabAnalyzer(executor)
    with (
        pytest.raises(OSError, match="encoder failed"),
        analyzer.transform_filter(
            Path("a.mov"), tmp_path, StabilizeStrength.LIGHT, StabilizeCrop.CROP
        ) as transform,
    ):
        assert not transform
        raise OSError("encoder failed")
    assert "No space left on device" in caplog.text
    executor.run_analysis.assert_not_called()
