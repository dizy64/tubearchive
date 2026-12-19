"""영상 지문용 프레임과 스트림별 비교 정보 추출."""

import json
import math
import re
import subprocess
from pathlib import Path


def sample_video(path: Path) -> tuple[int, list[bytes], tuple[str, ...]]:
    """영상 중간 지점들을 개별 탐색해 전체 영상 디코딩을 피한다."""
    probe = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-show_entries",
            "format=duration:stream=codec_type",
            "-of",
            "json",
            str(path),
        ],
        check=True,
        capture_output=True,
        timeout=30,
    )
    info = json.loads(probe.stdout)
    duration = float(info.get("format", {}).get("duration", "nan"))
    if not math.isfinite(duration) or not 0.001 <= duration < 10**9:
        raise ValueError("영상 길이가 올바르지 않습니다.")
    audio_count = sum(s.get("codec_type") == "audio" for s in info.get("streams", []))
    command = ["ffmpeg", "-nostdin", "-v", "error", "-xerror"]
    frames = []
    for position in (0.1, 0.3, 0.5, 0.7, 0.9):
        frame = subprocess.run(
            [
                *command,
                "-ss",
                f"{duration * position:.6f}",
                "-i",
                str(path),
                "-map",
                "0:V:0",
                "-vf",
                "scale=32:32:flags=area,format=rgb24",
                "-frames:v",
                "1",
                "-threads",
                "1",
                "-f",
                "rawvideo",
                "pipe:1",
            ],
            check=True,
            capture_output=True,
            timeout=60,
        )
        frames.append(frame.stdout)

    data = subprocess.run(
        [
            *command,
            "-i",
            str(path),
            "-map",
            "0:V:0",
            "-map",
            "0:a?",
            "-c",
            "copy",
            "-f",
            "streamhash",
            "-hash",
            "sha256",
            "pipe:1",
        ],
        check=True,
        capture_output=True,
        timeout=600,
    )
    # FFmpeg 6은 '0,v,SHA256=…', 9는 '0, 바이트수, …'를 출력한다.
    streams: list[str] = []
    for line in data.stdout.splitlines():
        if line.startswith(b"#"):
            continue
        match = re.fullmatch(rb"(\d+),\s*(?:[va],SHA256=|\d+,\s*)([0-9a-f]{64})", line.strip())
        if not match or int(match[1]) != len(streams):
            raise ValueError("스트림 해시를 읽을 수 없습니다.")
        streams.append(match[2].decode("ascii"))
    if len(streams) != 1 + audio_count:
        raise ValueError("일부 스트림만 읽혔습니다.")
    return round(duration * 1000), frames, tuple(streams)
