"""Master 전용 subprocess의 bounded 출력과 실행 수명."""

from __future__ import annotations

import os
import selectors
import subprocess
import time
from collections.abc import Callable
from fractions import Fraction

MAX_COMMAND_OUTPUT = 4 * 1024 * 1024


def media_timeout(duration: Fraction) -> float:
    """최소 60초, 미디어 길이 4배+60초, 최대 24시간의 명시적 deadline."""
    return min(86400.0, max(60.0, float(duration) * 4 + 60))


def run_command(
    command: list[str],
    *,
    timeout: float,
    output_fd: int | None = None,
    stdout_consumer: Callable[[bytes], None] | None = None,
    stderr_consumer: Callable[[bytes], None] | None = None,
) -> str:
    """기본 각 4MiB capture, 지정된 consumer pipe는 비누적 drain한다.

    consumer 예외도 동일한 kill/wait를 거친다. stderr consumer 사용 시 진단용 마지막
    2000byte만 남기며, stdout consumer 사용 시 반환 문자열은 비어 있다.
    """
    started = time.monotonic()
    try:
        environment = os.environ.copy()
        environment.pop("FFREPORT", None)
        environment.pop("AV_LOG_FORCE_COLOR", None)
        environment["AV_LOG_FORCE_NOCOLOR"] = "1"
        process = subprocess.Popen(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=environment,
            pass_fds=(output_fd,) if output_fd is not None else (),
        )
    except OSError as exc:
        raise ValueError("audio-master: media command could not start") from exc
    buffers = {"stdout": bytearray(), "stderr": bytearray()}
    consumers = {"stdout": stdout_consumer, "stderr": stderr_consumer}
    try:
        if process.stdout is None or process.stderr is None:
            raise ValueError("audio-master: media command pipes are unavailable")
        with selectors.DefaultSelector() as selector:
            selector.register(process.stdout, selectors.EVENT_READ, "stdout")
            selector.register(process.stderr, selectors.EVENT_READ, "stderr")
            while selector.get_map():
                remaining = timeout - (time.monotonic() - started)
                if remaining <= 0:
                    raise ValueError("audio-master: media command timed out")
                for key, _ in selector.select(min(remaining, 0.25)):
                    chunk = os.read(key.fd, 65536)
                    if not chunk:
                        selector.unregister(key.fileobj)
                        continue
                    consumer = consumers[key.data]
                    if consumer is not None:
                        if key.data == "stderr":
                            buffers["stderr"].extend(chunk)
                            del buffers["stderr"][:-2000]
                        consumer(chunk)
                    else:
                        buffers[key.data].extend(chunk)
                        if len(buffers[key.data]) > MAX_COMMAND_OUTPUT:
                            raise ValueError("audio-master: media command output limit exceeded")
            process.wait(timeout=max(0.001, timeout - (time.monotonic() - started)))
        if process.returncode != 0:
            detail = buffers["stderr"][-2000:].decode("utf-8", errors="replace")
            raise ValueError(f"audio-master: media command failed ({process.returncode}): {detail}")
        return buffers["stdout"].decode("utf-8")
    except (OSError, UnicodeError, subprocess.SubprocessError) as exc:
        raise ValueError("audio-master: media command I/O failed") from exc
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=5)
        if process.stdout is not None:
            process.stdout.close()
        if process.stderr is not None:
            process.stderr.close()
