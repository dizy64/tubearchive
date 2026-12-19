"""Master 모드의 첫 영상 stream 검증, 무손실 copy와 단일 AAC 명령."""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from decimal import Decimal
from fractions import Fraction
from pathlib import Path

from tubearchive.domain.models._audio_master_json import decode_json
from tubearchive.infra.ffmpeg.master_process import media_timeout, run_command

AV_TOLERANCE = Fraction(1, 10)
# 확장자를 바꾼 목록 파일이 manifest 밖의 입력을 읽지 않도록 demuxer도 제한한다.
_LOCAL_VIDEO_OPTIONS = (
    "-protocol_whitelist",
    "file",
    "-format_whitelist",
    "mov,mp4,m4a,3gp,3g2,mj2,avi,matroska,webm,mpegts,mxf",
)
_COPY_CODECS = {"hevc": {"hvc1", "hev1"}, "h264": {"avc1", "avc3"}, "av1": {"av01"}}


def _integer(value: object, field: str) -> int:
    if type(value) is int:
        return value
    if isinstance(value, str) and re.fullmatch(r"-?[0-9]+", value):
        return int(value)
    raise ValueError(f"audio-master video: {field} must be an integer")


def _text(value: object, field: str) -> str:
    if not isinstance(value, str) or not value or value.lower() in {"unknown", "n/a"}:
        raise ValueError(f"audio-master video: {field} is required")
    return value


def _rational(value: object, field: str, *, colon: bool = False) -> Fraction:
    text = _text(value, field)
    separator = ":" if colon else "/"
    if re.fullmatch(rf"[0-9]+{separator}[0-9]+", text) is None:
        raise ValueError(f"audio-master video: invalid {field}")
    try:
        result = Fraction(text.replace(":", "/"))
    except (ValueError, ZeroDivisionError) as exc:
        raise ValueError(f"audio-master video: invalid {field}") from exc
    if result <= 0:
        raise ValueError(f"audio-master video: {field} must be positive")
    return result


@dataclass(frozen=True)
class AudioStreamInfo:
    codec: str
    sample_rate: int
    channels: int
    channel_layout: str
    duration: Fraction
    bitrate_bps: int


@dataclass(frozen=True)
class CopyVideoInfo:
    codec: str
    codec_tag: str
    profile: str
    level: int
    width: int
    height: int
    pixel_format: str
    time_base: Fraction
    duration: Fraction
    frame_rate: Fraction
    nominal_frame_rate: Fraction
    aspect_ratio: Fraction
    field_order: str
    extradata_hash: str
    display: tuple[str | None, ...]
    video_stream_count: int
    audio_streams: tuple[dict[str, object], ...]

    @property
    def compatibility_key(self) -> tuple[object, ...]:
        return (
            self.codec,
            self.codec_tag,
            self.profile,
            self.level,
            self.width,
            self.height,
            self.pixel_format,
            self.time_base,
            self.frame_rate,
            self.nominal_frame_rate,
            self.aspect_ratio,
            self.field_order,
            self.extradata_hash,
            self.display,
        )


def probe_video(path: Path) -> CopyVideoInfo:
    command = [
        "ffprobe",
        "-v",
        "error",
        *_LOCAL_VIDEO_OPTIONS,
        "-show_entries",
        "stream=index,codec_type,codec_name,codec_tag_string,profile,level,width,height,pix_fmt,"
        "time_base,duration_ts,start_pts,avg_frame_rate,r_frame_rate,sample_aspect_ratio,field_order,"
        "extradata_hash,extradata_size,color_range,color_space,color_transfer,color_primaries,"
        "sample_rate,channels,channel_layout,bit_rate:stream_disposition=attached_pic:"
        "stream_tags=rotate:stream_side_data=side_data_type,displaymatrix,rotation",
        "-show_data_hash",
        "sha256",
        "-of",
        "json",
        str(path.resolve()),
    ]
    payload = decode_json(run_command(command, timeout=30), "audio-master video ffprobe")
    if not isinstance(payload, dict) or not isinstance(payload.get("streams"), list):
        raise ValueError("audio-master video: ffprobe streams are required")
    streams: list[dict[str, object]] = []
    for value in payload["streams"]:
        if not isinstance(value, dict):
            raise ValueError("audio-master video: invalid stream object")
        streams.append(dict(value))
    videos = [stream for stream in streams if stream.get("codec_type") == "video"]
    if not videos:
        raise ValueError("audio-master video: no video stream")
    first = videos[0]
    disposition = first.get("disposition")
    if not isinstance(disposition, dict) or disposition.get("attached_pic") != 0:
        raise ValueError("audio-master video: first stream is not verified motion video")
    codec = _text(first.get("codec_name"), "codec_name")
    tag = _text(first.get("codec_tag_string"), "codec_tag_string")
    if tag not in _COPY_CODECS.get(codec, set()):
        raise ValueError("audio-master video: unsupported MP4 stream-copy codec/tag")
    if _integer(first.get("start_pts"), "start_pts") != 0:
        raise ValueError("audio-master video: nonzero presentation start is unsupported")
    time_base = _rational(first.get("time_base"), "time_base")
    if time_base.numerator != 1:
        raise ValueError("audio-master video: time_base must use an integral track timescale")
    duration_ts = _integer(first.get("duration_ts"), "duration_ts")
    width, height = _integer(first.get("width"), "width"), _integer(first.get("height"), "height")
    if min(duration_ts, width, height) <= 0:
        raise ValueError("audio-master video: duration and dimensions must be positive")
    extradata = _text(first.get("extradata_hash"), "extradata_hash")
    if re.fullmatch(r"SHA256:[0-9a-f]{64}", extradata) is None:
        raise ValueError("audio-master video: invalid extradata_hash")
    if _integer(first.get("extradata_size"), "extradata_size") <= 0:
        raise ValueError("audio-master video: extradata is required")
    display: list[str | None] = []
    for key in ("color_range", "color_space", "color_transfer", "color_primaries"):
        value = first.get(key)
        if value is not None and not isinstance(value, str):
            raise ValueError(f"audio-master video: invalid {key}")
        display.append(value)
    # Any unsupported display side data fails closed instead of being silently dropped.
    side_data = first.get("side_data_list", [])
    tags = first.get("tags", {})
    if not isinstance(side_data, list) or not isinstance(tags, dict):
        raise ValueError("audio-master video: invalid display metadata")
    rotation = tags.get("rotate")
    for side in side_data:
        if not isinstance(side, dict) or side.get("side_data_type") != "Display Matrix":
            raise ValueError("audio-master video: unsupported display side data")
        rotation = side.get("rotation")
        matrix = side.get("displaymatrix")
        display.append(_text(matrix, "displaymatrix"))
    display.append(None if rotation is None else str(rotation))
    return CopyVideoInfo(
        codec,
        tag,
        _text(first.get("profile"), "profile"),
        _integer(first.get("level"), "level"),
        width,
        height,
        _text(first.get("pix_fmt"), "pix_fmt"),
        time_base,
        duration_ts * time_base,
        _rational(first.get("avg_frame_rate"), "avg_frame_rate"),
        _rational(first.get("r_frame_rate"), "r_frame_rate"),
        _rational(first.get("sample_aspect_ratio"), "sample_aspect_ratio", colon=True),
        _text(first.get("field_order"), "field_order"),
        extradata,
        tuple(display),
        len(videos),
        tuple(stream for stream in streams if stream.get("codec_type") == "audio"),
    )


def require_copy_compatible(videos: tuple[CopyVideoInfo, ...]) -> None:
    if not videos or any(
        video.compatibility_key != videos[0].compatibility_key for video in videos
    ):
        raise ValueError("audio-master video: inputs are not stream-copy compatible")


def _ffmpeg() -> list[str]:
    return ["ffmpeg", "-hide_banner", "-nostdin", "-nostats", "-loglevel", "error", "-xerror"]


def _mp4_output(output_fd: int) -> list[str]:
    # 사전에 배타 생성한 파일만 자식에게 전달한다. -y의 대상은 임의의 경로가 아니다.
    if type(output_fd) is not int or output_fd < 3:
        raise ValueError("audio-master: invalid output descriptor")
    return ["-f", "mp4", "-y", f"/dev/fd/{output_fd}"]


def _moov_reserve(sample_count: int, frame_rate: Fraction) -> int:
    # macOS에서 +faststart가 /dev/fd/N을 다시 열면 읽기와 쓰기의 seek 위치를
    # 공유해 영상이 손상된다. 메타데이터와 샘플별 시간·크기·위치 표를 앞에 예약한다.
    video_packets = math.ceil(frame_rate * sample_count / 48000)
    audio_packets = math.ceil(Fraction(sample_count, 1024)) + 1
    reserve = 65536 + 64 * (video_packets + audio_packets)
    if reserve > 2**31 - 1:
        raise ValueError("audio-master: MP4 index exceeds supported size")
    return reserve


def build_copy_command(source: Path, output_fd: int, info: CopyVideoInfo) -> list[str]:
    return [
        *_ffmpeg(),
        *_LOCAL_VIDEO_OPTIONS,
        "-i",
        str(source),
        "-map",
        "0:v:0",
        "-c:v",
        "copy",
        "-tag:v",
        info.codec_tag,
        "-video_track_timescale",
        str(info.time_base.denominator),
        "-an",
        "-sn",
        "-dn",
        "-map_chapters",
        "-1",
        *_mp4_output(output_fd),
    ]


def concat_input(path: Path) -> list[str]:
    return [
        "-protocol_whitelist",
        "file",
        "-f",
        "concat",
        "-safe",
        "1",
        "-auto_convert",
        "0",
        "-i",
        str(path),
    ]


def build_concat_command(concat: Path, output_fd: int, info: CopyVideoInfo) -> list[str]:
    return (
        _ffmpeg()
        + concat_input(concat)
        + [
            "-map",
            "0:v:0",
            "-c:v",
            "copy",
            "-tag:v",
            info.codec_tag,
            "-video_track_timescale",
            str(info.time_base.denominator),
            "-an",
            "-sn",
            "-dn",
            *_mp4_output(output_fd),
        ]
    )


def build_mux_command(
    video: Path,
    pcm: Path,
    output_fd: int,
    sample_count: int,
    *,
    video_info: CopyVideoInfo,
    attenuation_db: Decimal = Decimal(0),
) -> list[str]:
    if sample_count <= 0 or not attenuation_db.is_finite() or attenuation_db < 0:
        raise ValueError("audio-master: invalid mux duration/attenuation")
    filters = f"apad,atrim=end_sample={sample_count},asetpts=PTS-STARTPTS"
    if attenuation_db:
        filters += f",volume=-{attenuation_db}dB:precision=double"
    return [
        *_ffmpeg(),
        *_LOCAL_VIDEO_OPTIONS,
        "-i",
        str(video),
        "-protocol_whitelist",
        "file",
        "-f",
        "wav",
        "-i",
        str(pcm),
        "-map",
        "0:v:0",
        "-map",
        "1:a:0",
        "-c:v",
        "copy",
        "-tag:v",
        video_info.codec_tag,
        "-video_track_timescale",
        str(video_info.time_base.denominator),
        "-af",
        filters,
        "-c:a",
        "aac",
        "-b:a",
        "320k",
        "-ar",
        "48000",
        "-ac",
        "2",
        "-sn",
        "-dn",
        "-map_chapters",
        "-1",
        "-moov_size",
        str(_moov_reserve(sample_count, video_info.frame_rate)),
        *_mp4_output(output_fd),
    ]


def video_stream_hash(path: Path, duration: Fraction, *, concat: bool = False) -> str:
    command = (
        _ffmpeg()
        + (concat_input(path) if concat else [*_LOCAL_VIDEO_OPTIONS, "-i", str(path)])
        + [
            "-map",
            "0:v:0",
            "-c:v",
            "copy",
            "-an",
            "-sn",
            "-dn",
            "-f",
            "hash",
            "-hash",
            "sha256",
            "-",
        ]
    )
    output = run_command(command, timeout=media_timeout(duration)).strip()
    if re.fullmatch(r"SHA256=[0-9a-f]{64}", output) is None:
        raise ValueError("audio-master video: invalid stream hash output")
    return output.removeprefix("SHA256=")


def verify_mux_output(info: CopyVideoInfo, expected_duration: Fraction) -> AudioStreamInfo:
    if info.video_stream_count != 1 or len(info.audio_streams) != 1:
        raise ValueError("audio-master output: exactly one video and one audio stream are required")
    stream = info.audio_streams[0]
    try:
        rate = _integer(stream.get("sample_rate"), "audio sample_rate")
        channels = _integer(stream.get("channels"), "audio channels")
        duration = _integer(stream.get("duration_ts"), "audio duration_ts") * _rational(
            stream.get("time_base"), "audio time_base"
        )
        bitrate = _integer(stream.get("bit_rate"), "audio bit_rate")
        if (
            (stream.get("codec_name"), rate, channels, stream.get("channel_layout"))
            != ("aac", 48000, 2, "stereo")
            or bitrate <= 0
            or duration <= 0
        ):
            raise ValueError("AAC/48000/stereo with positive bitrate/duration required")
        if (
            abs(duration - expected_duration) > AV_TOLERANCE
            or abs(info.duration - expected_duration) > AV_TOLERANCE
            or abs(duration - info.duration) > AV_TOLERANCE
        ):
            raise ValueError("audio/video duration mismatch exceeds 100ms")
    except ValueError as exc:
        raise ValueError(f"audio-master output: {exc}") from exc
    return AudioStreamInfo("aac", rate, channels, "stereo", duration, bitrate)
