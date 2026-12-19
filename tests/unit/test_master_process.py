"""실제 자식 프로세스 없이 pipe stub으로 출력/수명 상한을 검증한다."""

from __future__ import annotations

import os
import tracemalloc
from unittest.mock import Mock

import pytest

from tubearchive.infra.ffmpeg.master_process import run_command


def fake_process(stdout=b"ok", stderr=b"", code=0):
    process = Mock()
    for name, content in (("stdout", stdout), ("stderr", stderr)):
        read_fd, write_fd = os.pipe()
        os.write(write_fd, content)
        os.close(write_fd)
        setattr(process, name, os.fdopen(read_fd, "rb", buffering=0))
    process.returncode = code
    process.poll.return_value = code
    return process


def test_stdout_stderr_are_drained_and_handles_closed(monkeypatch):
    process = fake_process(b"SHA256=example\n", b"diagnostic")
    monkeypatch.setattr(
        "tubearchive.infra.ffmpeg.master_process.subprocess.Popen", lambda *a, **k: process
    )
    assert run_command(["ffmpeg-stub"], timeout=1) == "SHA256=example\n"
    assert process.stdout.closed and process.stderr.closed
    process.kill.assert_not_called()


@pytest.mark.parametrize(("stdout", "stderr"), [(b"x" * 10, b""), (b"", b"x" * 10)])
def test_output_limit_is_enforced_on_both_pipes(monkeypatch, stdout, stderr):
    process = fake_process(stdout, stderr, None)
    monkeypatch.setattr(
        "tubearchive.infra.ffmpeg.master_process.subprocess.Popen", lambda *a, **k: process
    )
    monkeypatch.setattr("tubearchive.infra.ffmpeg.master_process.MAX_COMMAND_OUTPUT", 8)
    with pytest.raises(ValueError, match="output limit"):
        run_command(["ffmpeg-stub"], timeout=1)
    process.kill.assert_called_once()
    assert process.stdout.closed and process.stderr.closed


def test_timeout_kills_and_reaps_running_process(monkeypatch):
    process = fake_process(code=None)
    monkeypatch.setattr(
        "tubearchive.infra.ffmpeg.master_process.subprocess.Popen", lambda *a, **k: process
    )
    monkeypatch.setattr(
        "tubearchive.infra.ffmpeg.master_process.time.monotonic", Mock(side_effect=[0, 2])
    )
    with pytest.raises(ValueError, match="timed out"):
        run_command(["ffmpeg-stub"], timeout=1)
    process.kill.assert_called_once()
    process.wait.assert_called_once_with(timeout=5)


def test_interrupt_also_reaps_process(monkeypatch):
    process = fake_process(code=None)
    monkeypatch.setattr(
        "tubearchive.infra.ffmpeg.master_process.subprocess.Popen", lambda *a, **k: process
    )
    monkeypatch.setattr(
        "tubearchive.infra.ffmpeg.master_process.selectors.DefaultSelector",
        Mock(side_effect=KeyboardInterrupt),
    )
    with pytest.raises(KeyboardInterrupt):
        run_command(["ffmpeg-stub"], timeout=1)
    process.kill.assert_called_once()
    assert process.stdout.closed


def test_nonzero_and_launch_failure_are_actionable(monkeypatch):
    process = fake_process(stderr=b"failed to parse", code=1)
    monkeypatch.setattr(
        "tubearchive.infra.ffmpeg.master_process.subprocess.Popen", lambda *a, **k: process
    )
    with pytest.raises(ValueError, match=r"failed \(1\).*failed to parse"):
        run_command(["ffmpeg-stub"], timeout=1)
    monkeypatch.setattr(
        "tubearchive.infra.ffmpeg.master_process.subprocess.Popen", Mock(side_effect=OSError)
    )
    with pytest.raises(ValueError, match="could not start"):
        run_command(["ffmpeg-stub"], timeout=1)


def test_consumers_bypass_only_their_pipe_capture_limits(monkeypatch):
    process = fake_process(b"a" * 32, b"b" * 32)
    monkeypatch.setattr(
        "tubearchive.infra.ffmpeg.master_process.subprocess.Popen", lambda *a, **k: process
    )
    monkeypatch.setattr("tubearchive.infra.ffmpeg.master_process.MAX_COMMAND_OUTPUT", 8)
    stdout, stderr = [], []
    assert (
        run_command(
            ["ffmpeg-stub"], timeout=1, stdout_consumer=stdout.append, stderr_consumer=stderr.append
        )
        == ""
    )
    assert b"".join(stdout) == b"a" * 32
    assert b"".join(stderr) == b"b" * 32
    assert process.stdout.closed and process.stderr.closed


@pytest.mark.parametrize("pipe", ["stdout", "stderr"])
def test_other_pipe_keeps_legacy_capture_limit_with_one_consumer(monkeypatch, pipe):
    process = fake_process(b"a" * 32, b"b" * 32, None)
    monkeypatch.setattr(
        "tubearchive.infra.ffmpeg.master_process.subprocess.Popen", lambda *a, **k: process
    )
    monkeypatch.setattr("tubearchive.infra.ffmpeg.master_process.MAX_COMMAND_OUTPUT", 8)
    with pytest.raises(ValueError, match="output limit"):
        run_command(["ffmpeg-stub"], timeout=1, **{f"{pipe}_consumer": lambda chunk: None})
    process.kill.assert_called_once()
    process.wait.assert_called_once_with(timeout=5)


@pytest.mark.parametrize("error", [ValueError("invalid metadata"), KeyboardInterrupt()])
def test_consumer_failure_kills_reaps_and_closes_both_pipes(monkeypatch, error):
    process = fake_process(b"x", b"", None)
    monkeypatch.setattr(
        "tubearchive.infra.ffmpeg.master_process.subprocess.Popen", lambda *a, **k: process
    )
    with pytest.raises(type(error)):
        run_command(["ffmpeg-stub"], timeout=1, stdout_consumer=Mock(side_effect=error))
    process.kill.assert_called_once()
    process.wait.assert_called_once_with(timeout=5)
    assert process.stdout.closed and process.stderr.closed


def test_consumer_stderr_retains_only_bounded_failure_tail(monkeypatch):
    process = fake_process(stderr=b"x" * 2100 + b"failure-tail", code=2)
    monkeypatch.setattr(
        "tubearchive.infra.ffmpeg.master_process.subprocess.Popen", lambda *a, **k: process
    )
    with pytest.raises(ValueError, match="failure-tail") as caught:
        run_command(["ffmpeg-stub"], timeout=1, stderr_consumer=lambda chunk: None)
    assert len(str(caught.value)) < 2100
    assert process.stdout.closed and process.stderr.closed


def test_large_consumer_stream_never_accumulates_output_in_runner(monkeypatch):
    process = fake_process()
    monkeypatch.setattr(
        "tubearchive.infra.ffmpeg.master_process.subprocess.Popen", lambda *a, **k: process
    )
    block = b"x" * 65536
    remaining = 257
    received = 0
    stdout_fd = process.stdout.fileno()

    def read_stub(fd, size):
        nonlocal remaining
        assert size == 65536
        if fd == stdout_fd and remaining:
            remaining -= 1
            return block
        return b""

    def consume(chunk):
        nonlocal received
        received += len(chunk)

    monkeypatch.setattr("tubearchive.infra.ffmpeg.master_process.os.read", read_stub)
    tracemalloc.start()
    try:
        assert run_command(["ffmpeg-stub"], timeout=5, stdout_consumer=consume) == ""
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert received == 257 * 65536
    assert peak < 512 * 1024
    assert process.stdout.closed and process.stderr.closed


def test_invalid_utf8_capture_preserves_io_failure_and_cleanup(monkeypatch):
    process = fake_process(stdout=b"\xff")
    monkeypatch.setattr(
        "tubearchive.infra.ffmpeg.master_process.subprocess.Popen", lambda *a, **k: process
    )
    with pytest.raises(ValueError, match="I/O failed"):
        run_command(["ffmpeg-stub"], timeout=1)
    assert process.stdout.closed and process.stderr.closed


def test_unavailable_pipe_fails_and_closes_other_handle(monkeypatch):
    process = fake_process(code=None)
    process.stdout.close()
    process.stdout = None
    monkeypatch.setattr(
        "tubearchive.infra.ffmpeg.master_process.subprocess.Popen", lambda *a, **k: process
    )
    with pytest.raises(ValueError, match="pipes are unavailable"):
        run_command(["ffmpeg-stub"], timeout=1)
    process.kill.assert_called_once()
    process.wait.assert_called_once_with(timeout=5)
    assert process.stderr.closed


def test_master_does_not_inherit_ffmpeg_file_reporting(monkeypatch):
    monkeypatch.setenv("FFREPORT", "file=protected.mp4")
    start = Mock(return_value=fake_process())
    monkeypatch.setattr("tubearchive.infra.ffmpeg.master_process.subprocess.Popen", start)
    run_command(["probe-stub"], timeout=1)
    assert start.call_args.kwargs["env"].get("FFREPORT") is None
    assert os.environ["FFREPORT"] == "file=protected.mp4"


def test_master_forces_parseable_logs_only_in_its_children(monkeypatch):
    monkeypatch.setenv("AV_LOG_FORCE_COLOR", "1")
    monkeypatch.delenv("AV_LOG_FORCE_NOCOLOR", raising=False)
    start = Mock(return_value=fake_process())
    monkeypatch.setattr("tubearchive.infra.ffmpeg.master_process.subprocess.Popen", start)
    run_command(["probe-stub"], timeout=1)
    child = start.call_args.kwargs["env"]
    assert child.get("AV_LOG_FORCE_COLOR") is None
    assert child["AV_LOG_FORCE_NOCOLOR"] == "1"
    assert os.environ["AV_LOG_FORCE_COLOR"] == "1"
    assert os.environ.get("AV_LOG_FORCE_NOCOLOR") is None
