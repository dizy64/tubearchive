"""RecorderSync audio-master v1의 독립 typed 소비 계약.

원본 profile/녹음 파일은 요구하지 않는다. JSON 모델은 파일 경로를 탐색하거나
DSP를 재실행하지 않으며 실제 PCM 검증은 infra 경계에서 수행한다.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Context, Decimal
from pathlib import Path

from tubearchive.domain.models._audio_master_json import (
    AudioMasterValidationError as AudioMasterValidationError,
)
from tubearchive.domain.models._audio_master_json import (
    array,
    basename,
    boolean,
    choice,
    decimal_number,
    decode_json,
    digest,
    fail,
    identifier,
    integer,
    number,
    object_fields,
    string,
    unique,
)

MAX_MANIFEST_BYTES = 16 * 1024 * 1024
SAMPLE_RATE = 48000
MAX_SAMPLES = 9007199254740991
ROLES = "main low_support presence_support ambience"


@dataclass(frozen=True)
class ManifestInput:
    id: str
    kind: str
    name: str
    sha256: str
    size_bytes: int
    mtime_ns: int


@dataclass(frozen=True)
class SourceFilters:
    highpass_hz: float | None
    lowpass_hz: float | None
    high_shelf_frequency_hz: float
    high_shelf_gain_db: float


@dataclass(frozen=True)
class ChannelAnalysis:
    mode: str
    confidence: float
    overridden: bool
    correlation: float | None
    rms_difference_db: float | None
    analyzed_windows: int
    original_channels: int
    selected_channels: tuple[int, ...]


@dataclass(frozen=True)
class ClipTiming:
    video_input_id: str
    video_start_samples: int
    offset_samples: int
    external_start_samples: int
    duration_samples: int
    sample_rate: int
    drift_ratio: float
    precision_samples: int | None
    confidence: float
    method: str


@dataclass(frozen=True)
class ManifestSource:
    id: str
    role: str
    input_ids: tuple[str, ...]
    gain_db: float
    polarity: str
    delay_samples: int
    filters: SourceFilters
    channel_analysis: ChannelAnalysis
    timing: tuple[ClipTiming, ...]


@dataclass(frozen=True)
class MasterOutput:
    path: str
    sha256: str
    size_bytes: int
    codec: str
    sample_format: str
    byte_order: str
    sample_rate: int
    channels: int
    channel_layout: str
    sample_count: int
    duration_seconds: Decimal
    integrated_lufs: float
    loudness_range_lu: float
    true_peak_dbtp: float
    rf64: bool
    applied_gain_db: float


@dataclass(frozen=True)
class AudioMasterManifest:
    schema_version: int
    recordersync_version: str
    created_at: datetime
    profile_sha256: str
    inputs: tuple[ManifestInput, ...]
    sources: tuple[ManifestSource, ...]
    output: MasterOutput

    @property
    def video_inputs(self) -> tuple[ManifestInput, ...]:
        """생성 시간/이름 대신 manifest의 연결 순서를 보존한다."""
        return tuple(item for item in self.inputs if item.kind == "video")


def _input(value: object, path: str) -> ManifestInput:
    d = object_fields(value, path, "id kind name sha256 size_bytes mtime_ns")
    return ManifestInput(
        identifier(d["id"], f"{path}.id"),
        choice(d["kind"], f"{path}.kind", "video audio"),
        basename(d["name"], f"{path}.name"),
        digest(d["sha256"], f"{path}.sha256"),
        integer(d["size_bytes"], f"{path}.size_bytes", 1),
        integer(d["mtime_ns"], f"{path}.mtime_ns"),
    )


def _optional_number(
    value: object, path: str, low: float, high: float | None = None
) -> float | None:
    return None if value is None else number(value, path, low, high)


def _filters(value: object, path: str) -> SourceFilters:
    d = object_fields(
        value, path, "", "highpass_hz lowpass_hz high_shelf_frequency_hz high_shelf_gain_db"
    )
    highpass = _optional_number(d.get("highpass_hz"), f"{path}.highpass_hz", 10, 1000)
    lowpass = _optional_number(d.get("lowpass_hz"), f"{path}.lowpass_hz", 40, 24000)
    if highpass is not None and lowpass is not None and highpass >= lowpass:
        fail(f"{path}.highpass_hz", "must be lower than lowpass_hz")
    return SourceFilters(
        highpass,
        lowpass,
        number(
            d.get("high_shelf_frequency_hz", 6000), f"{path}.high_shelf_frequency_hz", 1000, 20000
        ),
        number(d.get("high_shelf_gain_db", 0), f"{path}.high_shelf_gain_db", -24, 0),
    )


def _channels(value: object, path: str) -> ChannelAnalysis:
    d = object_fields(
        value,
        path,
        "mode confidence overridden correlation rms_difference_db "
        "analyzed_windows original_channels selected_channels",
    )
    original = integer(d["original_channels"], f"{path}.original_channels", 1, 64)
    selected = unique(
        tuple(
            integer(v, f"{path}.selected_channels[{i}]", 0, 63)
            for i, v in enumerate(
                array(d["selected_channels"], f"{path}.selected_channels", maximum=2)
            )
        ),
        f"{path}.selected_channels",
    )
    if any(channel >= original for channel in selected):
        fail(f"{path}.selected_channels", "index exceeds original_channels")
    return ChannelAnalysis(
        choice(d["mode"], f"{path}.mode", "mono dual_mono stereo independent"),
        number(d["confidence"], f"{path}.confidence", 0, 1),
        boolean(d["overridden"], f"{path}.overridden"),
        _optional_number(d["correlation"], f"{path}.correlation", -1, 1),
        _optional_number(d["rms_difference_db"], f"{path}.rms_difference_db", 0),
        integer(d["analyzed_windows"], f"{path}.analyzed_windows", 0, 3),
        original,
        selected,
    )


def _timing(value: object, path: str) -> ClipTiming:
    d = object_fields(
        value,
        path,
        "video_input_id video_start_samples offset_samples external_start_samples "
        "duration_samples sample_rate drift_ratio precision_samples confidence method",
    )
    method = choice(d["method"], f"{path}.method", "manual fine")
    precision = (
        None
        if d["precision_samples"] is None
        else integer(d["precision_samples"], f"{path}.precision_samples", 0, 1200)
    )
    confidence = number(d["confidence"], f"{path}.confidence", 0, 1)
    if method == "manual" and precision is not None:
        fail(f"{path}.precision_samples", "manual timing must use null")
    if method == "fine" and (
        precision is None or decimal_number(d["confidence"], f"{path}.confidence") < Decimal("0.7")
    ):
        fail(path, "fine timing requires precision_samples and confidence >= 0.7")
    offset = integer(d["offset_samples"], f"{path}.offset_samples", -MAX_SAMPLES, MAX_SAMPLES)
    external = integer(
        d["external_start_samples"], f"{path}.external_start_samples", 0, MAX_SAMPLES
    )
    if external != max(0, offset):
        fail(f"{path}.external_start_samples", "does not match offset_samples")
    return ClipTiming(
        identifier(d["video_input_id"], f"{path}.video_input_id"),
        integer(d["video_start_samples"], f"{path}.video_start_samples", 0, MAX_SAMPLES),
        offset,
        external,
        integer(d["duration_samples"], f"{path}.duration_samples", 1, MAX_SAMPLES),
        integer(d["sample_rate"], f"{path}.sample_rate", SAMPLE_RATE, SAMPLE_RATE),
        number(d["drift_ratio"], f"{path}.drift_ratio", 0.25, 4),
        precision,
        confidence,
        method,
    )


def _source(value: object, path: str) -> ManifestSource:
    d = object_fields(
        value,
        path,
        "id role input_ids gain_db polarity delay_samples filters channel_analysis timing",
    )
    input_ids = unique(
        tuple(
            identifier(v, f"{path}.input_ids[{i}]")
            for i, v in enumerate(array(d["input_ids"], f"{path}.input_ids"))
        ),
        f"{path}.input_ids",
    )
    return ManifestSource(
        identifier(d["id"], f"{path}.id"),
        choice(d["role"], f"{path}.role", ROLES),
        input_ids,
        number(d["gain_db"], f"{path}.gain_db", -60, 24),
        choice(d["polarity"], f"{path}.polarity", "normal inverted"),
        integer(d["delay_samples"], f"{path}.delay_samples", -480000, 480000),
        _filters(d["filters"], f"{path}.filters"),
        _channels(d["channel_analysis"], f"{path}.channel_analysis"),
        tuple(
            _timing(v, f"{path}.timing[{i}]")
            for i, v in enumerate(array(d["timing"], f"{path}.timing"))
        ),
    )


def _output(value: object) -> MasterOutput:
    path = "$.output"
    d = object_fields(
        value,
        path,
        "path sha256 size_bytes codec sample_format byte_order sample_rate channels "
        "channel_layout sample_count duration_seconds integrated_lufs loudness_range_lu "
        "true_peak_dbtp rf64 applied_gain_db",
    )
    count = integer(d["sample_count"], f"{path}.sample_count", 1, MAX_SAMPLES)
    duration = decimal_number(d["duration_seconds"], f"{path}.duration_seconds")
    # 48 kHz에서 반 샘플은 0.00001초보다 길다.
    if duration < Decimal("0.00001") or duration > Decimal(MAX_SAMPLES):
        fail(f"{path}.duration_seconds", "must be a positive supported duration")
    # 소수 자릿수가 긴 입력도 거대한 정수 분모로 변환하지 않는다. 곱셈에서
    # 늘어날 수 있는 자릿수까지 확보하면 경계 바로 밖의 값이 반올림되지 않는다.
    context = Context(prec=len(str(duration)) + len(str(2 * SAMPLE_RATE)))
    half_samples = context.multiply(duration, Decimal(2 * SAMPLE_RATE))
    if not 2 * count - 1 <= half_samples <= 2 * count + 1:
        fail(f"{path}.duration_seconds", "does not match sample_count within half a sample")
    return MasterOutput(
        basename(d["path"], f"{path}.path"),
        digest(d["sha256"], f"{path}.sha256"),
        integer(d["size_bytes"], f"{path}.size_bytes", 1),
        choice(d["codec"], f"{path}.codec", "pcm_f32le"),
        choice(d["sample_format"], f"{path}.sample_format", "flt"),
        choice(d["byte_order"], f"{path}.byte_order", "little"),
        integer(d["sample_rate"], f"{path}.sample_rate", SAMPLE_RATE, SAMPLE_RATE),
        integer(d["channels"], f"{path}.channels", 2, 2),
        choice(d["channel_layout"], f"{path}.channel_layout", "stereo"),
        count,
        duration,
        number(d["integrated_lufs"], f"{path}.integrated_lufs", -99, 10),
        number(d["loudness_range_lu"], f"{path}.loudness_range_lu", 0, 99),
        number(d["true_peak_dbtp"], f"{path}.true_peak_dbtp", -200, 0),
        boolean(d["rf64"], f"{path}.rf64"),
        number(d["applied_gain_db"], f"{path}.applied_gain_db", -200, 200),
    )


def _references(manifest: AudioMasterManifest) -> None:
    ids = {item.id for item in manifest.inputs}
    if len(ids) != len(manifest.inputs):
        fail("$.inputs", "duplicate input id")
    if len({source.id for source in manifest.sources}) != len(manifest.sources):
        fail("$.sources", "duplicate source id")
    if sum(source.role == "main" for source in manifest.sources) != 1:
        fail("$.sources", "exactly one main role is required")
    videos = tuple(item.id for item in manifest.video_inputs)
    if not videos:
        fail("$.inputs", "at least one video input is required")
    durations: dict[str, int] = {}
    for index, source in enumerate(manifest.sources):
        path = f"$.sources[{index}]"
        if not set(source.input_ids) <= ids:
            fail(f"{path}.input_ids", "reference does not exist")
        if tuple(t.video_input_id for t in source.timing) != videos:
            fail(f"{path}.timing", "must cover the ordered video input ids")
        cursor = 0
        for i, timing in enumerate(source.timing):
            location = f"{path}.timing[{i}]"
            if timing.video_start_samples != cursor:
                fail(f"{location}.video_start_samples", "timeline must be contiguous from zero")
            previous = durations.setdefault(timing.video_input_id, timing.duration_samples)
            if previous != timing.duration_samples:
                fail(location, "all sources must use the same video durations")
            cursor += timing.duration_samples
        if cursor != manifest.output.sample_count:
            fail(f"{path}.timing", "duration sum must equal output sample_count")


def parse_audio_master_manifest(payload: object) -> AudioMasterManifest:
    """모든 nested 필드와 참조를 독립 검증한다. 원본 파일 I/O는 없다."""
    d = object_fields(
        payload,
        "$",
        "schema_version recordersync_version created_at profile_sha256 inputs sources output",
    )
    version = integer(d["schema_version"], "$.schema_version", 1, 1)
    producer = string(d["recordersync_version"], "$.recordersync_version")
    if re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", producer) is None:
        fail("$.recordersync_version", "must be a numeric release version")
    stamp = string(d["created_at"], "$.created_at")
    try:
        if (
            re.fullmatch(
                r"\d{4}-\d{2}-\d{2}[Tt]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:[Zz]|[+-]\d{2}:\d{2})", stamp
            )
            is None
        ):
            raise ValueError("not RFC 3339")
        created = datetime.fromisoformat(stamp.upper())
        if created.utcoffset() != timedelta(0):
            raise ValueError("not UTC")
    except ValueError as exc:
        raise AudioMasterValidationError(
            "$.created_at: must be a valid UTC RFC 3339 timestamp"
        ) from exc
    manifest = AudioMasterManifest(
        version,
        producer,
        created,
        digest(d["profile_sha256"], "$.profile_sha256"),
        tuple(_input(v, f"$.inputs[{i}]") for i, v in enumerate(array(d["inputs"], "$.inputs"))),
        tuple(
            _source(v, f"$.sources[{i}]") for i, v in enumerate(array(d["sources"], "$.sources"))
        ),
        _output(d["output"]),
    )
    _references(manifest)
    return manifest


def check_manifest_file(path: Path) -> Path:
    """경로가 뒤바뀌어도 대형 WAV를 manifest로 해시하거나 읽지 않는다."""
    try:
        marker = path.expanduser().resolve(strict=True)
        if not marker.is_file():
            raise AudioMasterValidationError("manifest: expected a regular file")
        if marker.stat().st_size > MAX_MANIFEST_BYTES:
            raise AudioMasterValidationError("manifest: size exceeds 16 MiB")
    except (OSError, RuntimeError) as exc:
        raise AudioMasterValidationError("manifest: cannot resolve input path") from exc
    return marker


def load_audio_master_manifest(path: Path) -> AudioMasterManifest:
    """사용자가 지정한 manifest만 읽는다. basename에서 경로를 유추하지 않는다."""
    try:
        with check_manifest_file(path).open("rb") as stream:
            data = stream.read(MAX_MANIFEST_BYTES + 1)
        if len(data) > MAX_MANIFEST_BYTES:
            raise AudioMasterValidationError("manifest: size exceeds 16 MiB")
        text = data.decode("utf-8")
    except (OSError, UnicodeError) as exc:
        raise AudioMasterValidationError("manifest: cannot read UTF-8 JSON") from exc
    return parse_audio_master_manifest(decode_json(text, "manifest"))
