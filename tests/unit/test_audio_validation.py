"""독립 AAC 측정의 정밀도와 bounded parser를 FFmpeg stub으로 검증한다."""

from __future__ import annotations

import dataclasses
import math
import tracemalloc
from decimal import Decimal, localcontext
from fractions import Fraction
from pathlib import Path

import pytest

from tubearchive.infra.ffmpeg import audio_validation as meter
from tubearchive.infra.ffmpeg.master_process import media_timeout

SUMMARY = b"""[ebur128@metrics @ 0x1234] Summary:

  Integrated loudness:
    I:         -18.2 LUFS
    Threshold: -28.3 LUFS

  Loudness range:
    LRA:         2.1 LU
    Threshold: -38.1 LUFS
    LRA low:   -19.1 LUFS
    LRA high:  -17.0 LUFS

  Sample peak:
    Peak:       -3.1 dBFS
"""
SCALED_SUMMARY = SUMMARY.replace(b"@metrics", b"@peak").replace(b"-18.2", b"78.1")


def metadata(raw="55000.000", *, frame=0):
    return (
        f"frame:{frame}    pts:{frame * 4800}    pts_time:{frame / 10:g}\n"
        f"lavfi.r128.true_peak={raw}\n"
    ).encode()


def completion(*, frame=0, count=4800):
    return (
        f"[ashowinfo@completion @ 0x1234] n:{frame} pts:{frame * 4800} "
        f"pts_time:{frame / 10:g} fmt:dbl channels:2 chlayout:stereo rate:48000 "
        f"nb_samples:{count} checksum:ABCDEF12 plane_checksums: [ ABCDEF12 ]\n"
    ).encode()


def completed_stream(samples=48000, raw="55000.000"):
    full, partial = divmod(samples + 9600, 4800)
    stdout = b"".join(metadata(raw, frame=frame) for frame in range(full))
    stderr = b"".join(completion(frame=frame) for frame in range(full))
    if partial:
        stderr += completion(frame=full, count=partial)
    return stdout, stderr


def run_stub(
    monkeypatch,
    *,
    stdout=None,
    stderr=SUMMARY,
    chunk_size=17,
    error=None,
    samples=48000,
    completed=None,
):
    default_output, default_completed = completed_stream(samples)
    output = default_output if stdout is None else stdout
    stderr += default_completed if completed is None else completed
    calls = []

    def command_stub(command, *, timeout, stdout_consumer, stderr_consumer):
        calls.append((command, timeout))
        for start in range(0, len(stderr), chunk_size):
            stderr_consumer(stderr[start : start + chunk_size])
        for start in range(0, len(output), chunk_size):
            stdout_consumer(output[start : start + chunk_size])
        if error is not None:
            raise error
        return ""

    monkeypatch.setattr(meter, "run_command", command_stub)
    return calls


@pytest.mark.parametrize("stderr", [SUMMARY + SCALED_SUMMARY, SCALED_SUMMARY + SUMMARY])
def test_original_summary_is_selected_without_scaled_loudness_contamination(monkeypatch, stderr):
    calls = run_stub(monkeypatch, stderr=stderr, samples=168000)
    result = meter.measure_decoded_audio(Path("한글 input.mp4"), duration=Fraction(7, 2))
    assert (result.lufs, result.lra_lu, result.sample_peak_dbfs) == (-18.2, 2.1, -3.1)
    assert result.true_peak_dbtp == pytest.approx(20 * math.log10(55000.0005 / 65536))
    with pytest.raises(dataclasses.FrozenInstanceError):
        result.lufs = 0.0
    command, timeout = calls[0]
    assert command[:1] == ["ffmpeg"] and timeout == 74
    assert command[command.index("-i") + 1] == str(Path("한글 input.mp4").resolve())
    graph = command[command.index("-filter_complex") + 1]
    assert "aformat=sample_fmts=dbl,asplit=2" in graph
    assert "ebur128@metrics=peak=sample:framelog=quiet" in graph
    assert graph.count("volume=65536:precision=double") == 1
    assert graph.count("apad=pad_len=9600") == 1
    assert "ametadata=mode=print:key=lavfi.r128.true_peak:file=-" in graph
    original_branch = next(part for part in graph.split(";") if "@metrics" in part)
    assert "apad" not in original_branch and "volume" not in original_branch
    assert command[-2:] == ["null", "-"]
    assert command[command.index("-c:a") + 1] == "pcm_f64le"
    for forbidden in ("-ss", "-t", "-to", "-shortest", "-y"):
        assert forbidden not in command
    assert "-nostdin" in command and "-xerror" in command


@pytest.mark.parametrize("level", [-1.49, -1.4, -0.5, -1.500001, -80.0, -100.0])
def test_conservative_scaled_peak_distinguishes_boundary_and_low_level(monkeypatch, level):
    # TP scalar 정밀도만 격리한다. 실제 저레벨의 ungated LUFS 성공을 의미하지 않는다.
    with localcontext() as context:
        context.prec = 50
        exact = Decimal(65536) * (Decimal(10) ** (Decimal(str(level)) / 20))
        raw = f"{exact:.3f}"
    run_stub(monkeypatch, stdout=completed_stream(raw=raw)[0])
    result = meter.measure_decoded_audio(Path("candidate.mp4"), duration=Fraction(1))
    assert result.true_peak_dbtp >= level
    assert result.true_peak_dbtp - level < (0.02 if level < -70 else 0.000001)
    assert (result.true_peak_dbtp > -1.5) == (level > -1.5)


def test_tail_frame_updates_peak_and_silent_leading_frames_are_permitted(monkeypatch):
    # 100ms 경계 직전의 피크가 리샘플링 지연으로 다음 온전한 프레임에서 검출된다.
    output = b"".join(metadata("0.000" if n == 0 else "100.000", frame=n) for n in range(10))
    output += metadata("60000.000", frame=10)
    run_stub(monkeypatch, stdout=output, samples=47999)
    result = meter.measure_decoded_audio(Path("tail.mp4"), duration=Fraction(47999, 48000))
    assert result.true_peak_dbtp == pytest.approx(20 * math.log10(60000.0005 / 65536))


def test_eight_hour_duration_cannot_pass_with_one_metadata_frame_and_valid_summary(monkeypatch):
    run_stub(monkeypatch, stdout=metadata(), completed=completion())
    with pytest.raises(ValueError, match="decoded measurement duration"):
        meter.measure_decoded_audio(Path("early-eof.mp4"), duration=Fraction(28800))


@pytest.mark.parametrize("samples", [47999, 49024, 50000])
def test_missing_sample_or_more_than_one_aac_frame_padding_fails(monkeypatch, samples):
    run_stub(monkeypatch, samples=samples)
    with pytest.raises(ValueError, match="decoded measurement duration"):
        meter.measure_decoded_audio(Path("length.mp4"), duration=Fraction(1))


@pytest.mark.parametrize("samples", [48000, 48001, 49023])
def test_exact_duration_and_up_to_1023_aac_padding_samples_are_accepted(monkeypatch, samples):
    run_stub(monkeypatch, samples=samples)
    assert meter.measure_decoded_audio(Path("padding.mp4"), duration=Fraction(1)).lufs == -18.2


@pytest.mark.parametrize(
    "duration", [Fraction(48001, 48000), Fraction(52799, 48000), Fraction(52800, 48000)]
)
def test_final_partial_frame_is_counted_without_inventing_peak_metadata(monkeypatch, duration):
    run_stub(monkeypatch, samples=int(duration * 48000))
    assert meter.measure_decoded_audio(Path("partial.mp4"), duration=duration).lufs == -18.2


def test_missing_last_peak_frame_cannot_hide_behind_valid_completion(monkeypatch):
    output = b"".join(metadata(frame=frame) for frame in range(10))
    run_stub(monkeypatch, stdout=output)
    with pytest.raises(ValueError, match="metadata frame count"):
        meter.measure_decoded_audio(Path("missing-tail.mp4"), duration=Fraction(1))


@pytest.mark.parametrize(
    "old,new",
    [(b"pts:4800", b"pts:4799"), (b"pts:4800", b"pts:-4800"), (b"pts_time:0.1", b"pts_time:0.2")],
)
def test_metadata_timestamp_must_match_sample_grid(monkeypatch, old, new):
    output = completed_stream()[0].replace(old, new, 1)
    run_stub(monkeypatch, stdout=output)
    with pytest.raises(ValueError, match="metadata timestamp"):
        meter.measure_decoded_audio(Path("pts.mp4"), duration=Fraction(1))


@pytest.mark.parametrize(
    "old,new",
    [
        (b"n:1 ", b"n:0 "),
        (b"pts:4800 ", b"pts:4801 "),
        (b"pts_time:0.1 ", b"pts_time:0.2 "),
        (b"pts_time:0.1 ", b"pts_time:nan "),
        (b"rate:48000", b"rate:44100"),
        (b"channels:2", b"channels:1"),
        (b"nb_samples:4800", b"nb_samples:0"),
        (b"nb_samples:4800", b"nb_samples:4801"),
        (b"nb_samples:4800", b"nb_samples:4799"),
        (b"n:0", b"n:invalid"),
    ],
)
def test_completion_requires_contiguous_finite_48k_stereo_sample_frames(monkeypatch, old, new):
    completed = completed_stream()[1].replace(old, new, 1)
    run_stub(monkeypatch, completed=completed)
    with pytest.raises(ValueError, match="completion"):
        meter.measure_decoded_audio(Path("completion.mp4"), duration=Fraction(1))


def test_completion_cannot_be_absent_even_when_all_peak_frames_exist(monkeypatch):
    run_stub(monkeypatch, completed=b"")
    with pytest.raises(ValueError, match="decoded measurement duration"):
        meter.measure_decoded_audio(Path("missing-completion.mp4"), duration=Fraction(1))


@pytest.mark.parametrize(
    "raw", ["nan", "NaN", "inf", "-inf", "Infinity", "-0.001", "1e999", "9" * 400 + ".000"]
)
def test_invalid_peak_metadata_fails_closed(monkeypatch, raw):
    run_stub(monkeypatch, stdout=metadata(raw))
    with pytest.raises(ValueError, match=r"audio-master.*(peak|metadata)"):
        meter.measure_decoded_audio(Path("bad.mp4"), duration=Fraction(1))


@pytest.mark.parametrize(
    "output",
    [
        b"",
        metadata("0.000"),
        b"lavfi.r128.true_peak=1.000\n",
        metadata() + b"lavfi.r128.true_peak=1.000\n",
        metadata() + metadata(frame=0),
        metadata() + metadata(frame=2),
        b"frame:0 pts:0 pts_time:0\n" + metadata(frame=1),
        b"frame:0 pts:0 pts_time:nan\nlavfi.r128.true_peak=1.000\n",
        b"frame:0 pts:0 pts_time:invalid\nlavfi.r128.true_peak=1.000\n",
        b"frame:0 pts:0 pts_time:\xff\nlavfi.r128.true_peak=1.000\n",
        b"frame:0 pts:0 pts_time:0\n",
        metadata() + b"frame:1 pts:4800 pts_time:0.1\n",
        metadata().rstrip(b"\n"),
        b"unexpected stdout\n",
        b"\xff\n",
    ],
)
def test_missing_duplicate_or_incomplete_metadata_is_rejected(monkeypatch, output):
    run_stub(monkeypatch, stdout=output)
    with pytest.raises(ValueError, match="audio-master"):
        meter.measure_decoded_audio(Path("bad.mp4"), duration=Fraction(1))


@pytest.mark.parametrize(
    "summary",
    [
        b"",
        SCALED_SUMMARY,
        SUMMARY + SUMMARY,
        SUMMARY.replace(b"    I:         -18.2 LUFS\n", b""),
        SUMMARY.replace(b"    LRA:         2.1 LU\n", b""),
        SUMMARY.replace(b"    Peak:       -3.1 dBFS\n", b""),
        SUMMARY.replace(b"-18.2", b"NaN"),
        SUMMARY.replace(b"-18.2", b"invalid"),
        SUMMARY.replace(b"2.1 LU", b"inf LU"),
        SUMMARY.replace(b"-3.1", b"-inf"),
        SUMMARY.replace(b"2.1 LU", b"-1.0 LU"),
        SUMMARY.replace(b"-18.2 LUFS", b"-18.2 LU"),
        SUMMARY.replace(b"    I:         -18.2 LUFS", b"    I: -18.2 LUFS\n    I: -18.2 LUFS"),
        SUMMARY.replace(b"    LRA:         2.1 LU", b"    LRA: 2.1 LU\n    LRA: 2.1 LU"),
        SUMMARY + b"    Peak: -3.1 dBFS\n",
        SUMMARY.rstrip(b"\n"),
    ],
)
def test_missing_duplicate_nonfinite_or_incomplete_named_summary_fails(monkeypatch, summary):
    run_stub(monkeypatch, stderr=summary)
    with pytest.raises(ValueError, match="audio-master"):
        meter.measure_decoded_audio(Path("bad.mp4"), duration=Fraction(1))


def test_general_stderr_allows_long_unicode_input_paths_but_metadata_is_1024_bounded(monkeypatch):
    long_path_line = ("Input #0, from '/" + "경로/" * 600 + "file.mp4':\n").encode()
    assert 1024 < len(long_path_line) < 65536
    run_stub(monkeypatch, stderr=long_path_line + SUMMARY)
    assert meter.measure_decoded_audio(Path("ok.mp4"), duration=Fraction(1)).lufs == -18.2
    run_stub(monkeypatch, stdout=b"x" * 1025 + b"\n")
    with pytest.raises(ValueError, match=r"metadata.*line.*1024"):
        meter.measure_decoded_audio(Path("bad.mp4"), duration=Fraction(1))


def test_stderr_has_separate_explicit_64k_line_cap(monkeypatch):
    run_stub(monkeypatch, stderr=b"x" * 65537 + b"\n" + SUMMARY, chunk_size=65536)
    with pytest.raises(ValueError, match=r"stderr.*line.*65536"):
        meter.measure_decoded_audio(Path("bad.mp4"), duration=Fraction(1))


@pytest.mark.parametrize("error", [ValueError("command failed"), KeyboardInterrupt()])
def test_process_failure_is_not_converted_to_successful_metrics(monkeypatch, error):
    run_stub(monkeypatch, error=error)
    with pytest.raises(type(error)):
        meter.measure_decoded_audio(Path("bad.mp4"), duration=Fraction(1))


@pytest.mark.parametrize("duration", [Fraction(0), Fraction(-1)])
def test_nonpositive_duration_fails_before_spawning(monkeypatch, duration):
    calls = run_stub(monkeypatch)
    with pytest.raises(ValueError, match="duration"):
        meter.measure_decoded_audio(Path("bad.mp4"), duration=duration)
    assert not calls


@pytest.mark.parametrize("field", dataclasses.fields(meter.DecodedAudioMetrics))
@pytest.mark.parametrize("value", [math.nan, math.inf, -math.inf])
def test_metrics_model_guarantees_finite_values(field, value):
    values = {"lufs": -18.0, "lra_lu": 0.0, "sample_peak_dbfs": -3.0, "true_peak_dbtp": -2.9}
    values[field.name] = value
    with pytest.raises(ValueError, match="finite"):
        meter.DecodedAudioMetrics(**values)


def test_measurement_deadline_is_capped_at_one_day():
    assert media_timeout(Fraction(28800)) == 86400


def test_long_metadata_uses_constant_python_memory(monkeypatch):
    # 한 시간 분량이면 프레임마다 값 하나(약 32바이트)만 쌓아도 1MB를 넘어 상한에 걸린다.
    def streaming_stub(command, *, timeout, stdout_consumer, stderr_consumer):
        stderr_consumer(SUMMARY)
        for frame in range(36002):
            stdout_consumer(metadata(frame=frame))
            stderr_consumer(completion(frame=frame))
        return ""

    monkeypatch.setattr(meter, "run_command", streaming_stub)
    tracemalloc.start()
    try:
        result = meter.measure_decoded_audio(Path("1h.mp4"), duration=Fraction(3600))
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert result.lufs == -18.2
    assert peak < 512 * 1024


@pytest.mark.parametrize("scaled_first", [True, False])
@pytest.mark.parametrize("duration", [Fraction(1), Fraction(1, 20)])
def test_ungated_integrated_sentinel_is_not_success_even_with_positive_peak(
    monkeypatch, scaled_first, duration
):
    invalid = SUMMARY.replace(b"-18.2", b"-70.0").replace(b"-28.3", b"0.0")
    summary = SCALED_SUMMARY + invalid if scaled_first else invalid + SCALED_SUMMARY
    run_stub(monkeypatch, stderr=summary, samples=int(duration * 48000))
    with pytest.raises(ValueError, match=r"integrated loudness.*unavailable"):
        meter.measure_decoded_audio(Path("ungated.mp4"), duration=duration)


@pytest.mark.parametrize(
    ("lufs", "threshold"), [("-70.0", "-79.9"), ("-70.0", "-80.0"), ("-69.9", "-79.9")]
)
def test_valid_rounded_gate_boundary_is_not_rejected_as_minus_seventy(monkeypatch, lufs, threshold):
    summary = SUMMARY.replace(b"-18.2", lufs.encode()).replace(b"-28.3", threshold.encode())
    summary = summary.replace(b"-38.1", b"0.0")  # LRA gate is independent of integrated validity.
    run_stub(monkeypatch, stderr=summary)
    result = meter.measure_decoded_audio(Path("boundary.mp4"), duration=Fraction(1))
    assert result.lufs == float(lufs)


@pytest.mark.parametrize(
    "summary",
    [
        SUMMARY.replace(b"    Threshold: -28.3 LUFS\n", b""),
        SUMMARY.replace(b"-28.3", b"NaN"),
        SUMMARY.replace(b"-28.3", b"Infinity"),
        SUMMARY.replace(b"-28.3", b"-inf"),
        SUMMARY.replace(b"-28.3", b"1e999"),
        SUMMARY.replace(b"-28.3", b"invalid"),
        SUMMARY.replace(b"-28.3 LUFS", b"-28.3 LU"),
        SUMMARY.replace(
            b"    Threshold: -28.3 LUFS",
            b"    Threshold: -28.3 LUFS\n    Threshold: -28.3 LUFS",
        ),
    ],
)
def test_integrated_threshold_is_required_finite_unique_and_not_taken_from_lra(
    monkeypatch, summary
):
    run_stub(monkeypatch, stderr=summary)
    with pytest.raises(ValueError, match=r"audio-master.*(summary|threshold)"):
        meter.measure_decoded_audio(Path("invalid-gate.mp4"), duration=Fraction(1))


def test_integrated_threshold_zero_without_sentinel_is_not_blanket_rejected(monkeypatch):
    summary = SUMMARY.replace(b"-28.3", b"0.0")
    run_stub(monkeypatch, stderr=summary)
    assert meter.measure_decoded_audio(Path("valid.mp4"), duration=Fraction(1)).lufs == -18.2
