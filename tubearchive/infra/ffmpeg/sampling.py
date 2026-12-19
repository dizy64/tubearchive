"""영상 지문용 프레임과 스트림별 비교 정보 추출."""

import hashlib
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
            "format=duration:stream=codec_type,start_time,duration,avg_frame_rate:stream_disposition=attached_pic",
            "-of",
            "json",
            str(path),
        ],
        check=True,
        capture_output=True,
        timeout=30,
    )
    info = json.loads(probe.stdout)
    videos = [
        stream
        for stream in info.get("streams", [])
        if stream.get("codec_type") == "video"
        and not stream.get("disposition", {}).get("attached_pic")
    ]
    if len(videos) != 1:
        raise ValueError("단일 영상 트랙을 확인할 수 없습니다.")
    video = videos[0]
    duration = float(video.get("duration", info.get("format", {}).get("duration", "nan")))
    if not math.isfinite(duration) or not 0.001 <= duration < 10**9:
        raise ValueError("영상 길이가 올바르지 않습니다.")
    # 분할 MP4에는 프레임 수가 없을 수 있다. 저속 영상의 마지막 프레임 뒤로 탐색하지 않는다.
    numerator, denominator = map(int, video.get("avg_frame_rate", "0/0").split("/"))
    if numerator < 0 or denominator < 0:
        raise ValueError("잘못된 영상 프레임 속도입니다.")
    last = max(0, duration - denominator / numerator) if numerator else duration
    offsets = []
    for stream in info["streams"]:
        if stream.get("codec_type") == "audio":
            offset = float(stream.get("start_time", "nan")) - float(video.get("start_time", "nan"))
            if not math.isfinite(offset) or abs(offset) >= 10**9:
                raise ValueError("오디오와 영상의 상대 시작 시각을 확인할 수 없습니다.")
            offsets.append(round(offset * 1000))
    command = ["ffmpeg", "-nostdin", "-v", "error", "-xerror"]
    frames = []
    for position in (0.1, 0.3, 0.5, 0.7, 0.9):
        frame = subprocess.run(
            [
                *command,
                "-ss",
                f"{min(last, duration * position):.6f}",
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
    if len(streams) != 1 + len(offsets):
        raise ValueError("일부 스트림만 읽혔습니다.")
    # 동일한 오디오 패킷이라도 영상과의 싱크가 바뀌면 별개로 보존한다.
    for index, offset_ms in enumerate(offsets, 1):
        streams[index] = hashlib.sha256(f"{offset_ms}:{streams[index]}".encode()).hexdigest()
    return round(duration * 1000), frames, tuple(streams)
