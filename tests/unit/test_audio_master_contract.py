"""RecorderSync v1 파일 계약을 producer 코드 없이 검증한다."""

from __future__ import annotations

import copy
import json
from dataclasses import FrozenInstanceError
from decimal import Decimal
from fractions import Fraction
from pathlib import Path

import pytest

from tubearchive.domain.models.audio_master import (
    AudioMasterValidationError,
    load_audio_master_manifest,
    parse_audio_master_manifest,
)

FIXTURE = Path(__file__).parents[1] / "fixtures/audio-master-manifest-v1.json"


def payload():
    return json.loads(FIXTURE.read_text(encoding="utf-8"))


def node(data, path):
    for key in path:
        data = data[key]
    return data


OBJECT_PATHS = [
    (),
    ("inputs", 0),
    ("sources", 0),
    ("sources", 0, "filters"),
    ("sources", 0, "channel_analysis"),
    ("sources", 0, "timing", 0),
    ("output",),
]
REQUIRED = [
    (path, key)
    for path in OBJECT_PATHS
    if path != ("sources", 0, "filters")
    for key in node(payload(), path)
]
INT_PATHS = [
    ("schema_version",),
    ("inputs", 0, "size_bytes"),
    ("inputs", 0, "mtime_ns"),
    ("sources", 0, "delay_samples"),
    ("sources", 0, "channel_analysis", "analyzed_windows"),
    ("sources", 0, "channel_analysis", "original_channels"),
    ("sources", 0, "channel_analysis", "selected_channels", 0),
    *[
        ("sources", 0, "timing", 0, key)
        for key in (
            "video_start_samples",
            "offset_samples",
            "external_start_samples",
            "duration_samples",
            "sample_rate",
            "precision_samples",
        )
    ],
    *[("output", key) for key in ("size_bytes", "sample_rate", "channels", "sample_count")],
]
NUMBER_PATHS = [
    ("sources", 0, "gain_db"),
    ("sources", 0, "filters", "highpass_hz"),
    ("sources", 0, "filters", "lowpass_hz"),
    ("sources", 0, "filters", "high_shelf_frequency_hz"),
    ("sources", 0, "filters", "high_shelf_gain_db"),
    *[
        ("sources", 0, "channel_analysis", key)
        for key in ("confidence", "correlation", "rms_difference_db")
    ],
    ("sources", 0, "timing", 0, "drift_ratio"),
    ("sources", 0, "timing", 0, "confidence"),
    *[
        ("output", key)
        for key in (
            "duration_seconds",
            "integrated_lufs",
            "loudness_range_lu",
            "true_peak_dbtp",
            "applied_gain_db",
        )
    ],
]


def test_actual_producer_fixture_is_immutable_and_keeps_order():
    manifest = load_audio_master_manifest(FIXTURE)
    assert manifest.schema_version == 1
    assert manifest.recordersync_version == "0.4.2"
    assert manifest.output.path == "마스터.wav"
    assert manifest.output.sample_count == 288000
    assert tuple(item.id for item in manifest.video_inputs) == ("video-0001", "video-0002")
    assert manifest.sources[0].timing[1].video_start_samples == 144000
    with pytest.raises(FrozenInstanceError):
        manifest.schema_version = 2


@pytest.mark.parametrize(("path", "key"), REQUIRED)
def test_all_required_fields_are_required(path, key):
    data = payload()
    del node(data, path)[key]
    with pytest.raises(AudioMasterValidationError, match=rf"\$.*{key}.*required"):
        parse_audio_master_manifest(data)


@pytest.mark.parametrize("path", OBJECT_PATHS)
def test_unknown_fields_at_every_depth_are_rejected(path):
    data = payload()
    node(data, path)["surprise"] = 1
    with pytest.raises(AudioMasterValidationError, match=r"\$.*surprise.*unknown"):
        parse_audio_master_manifest(data)


@pytest.mark.parametrize(
    ("path", "value"),
    [
        (path, value)
        for path in INT_PATHS
        for value in (True, 1.0, "1", None)
        if not (path[-1] == "precision_samples" and value is None)
    ],
)
def test_integer_fields_do_not_coerce(path, value):
    data = payload()
    node(data, path[:-1])[path[-1]] = value
    with pytest.raises(AudioMasterValidationError, match=r"\$.*integer"):
        parse_audio_master_manifest(data)


@pytest.mark.parametrize("path", NUMBER_PATHS)
@pytest.mark.parametrize("value", [True, float("nan"), float("inf"), float("-inf"), "1"])
def test_numeric_fields_reject_nonfinite_and_nonnumber(path, value):
    data = payload()
    node(data, path[:-1])[path[-1]] = value
    with pytest.raises(AudioMasterValidationError, match=r"\$.*finite number"):
        parse_audio_master_manifest(data)


@pytest.mark.parametrize(
    "stamp",
    [
        "2026-09-07",
        "2026-09-07T12:00:00",
        "2026-09-07T12:00:00+09:00",
        "2026-02-30T00:00:00Z",
        "2026-09-07 00:00:00Z",
    ],
)
def test_created_at_requires_utc_rfc3339(stamp):
    data = payload()
    data["created_at"] = stamp
    with pytest.raises(AudioMasterValidationError, match=r"\$\.created_at.*UTC"):
        parse_audio_master_manifest(data)


@pytest.mark.parametrize(
    "name",
    [
        "",
        ".",
        "..",
        "../master.wav",
        "/master.wav",
        "x\\master.wav",
        "a\n.wav",
        "a\r.wav",
        "a\0.wav",
    ],
)
@pytest.mark.parametrize("path", [("output", "path"), ("inputs", 0, "name")])
def test_manifest_names_are_basenames_not_paths(path, name):
    data = payload()
    node(data, path[:-1])[path[-1]] = name
    with pytest.raises(AudioMasterValidationError, match="basename"):
        parse_audio_master_manifest(data)


@pytest.mark.parametrize(
    "path", [("profile_sha256",), ("inputs", 0, "sha256"), ("output", "sha256")]
)
@pytest.mark.parametrize("digest", ["a" * 63, "A" * 64, "g" * 64, "a" * 64 + "\n"])
def test_every_digest_is_lowercase_sha256(path, digest):
    data = payload()
    node(data, path[:-1])[path[-1]] = digest
    with pytest.raises(AudioMasterValidationError, match="SHA-256"):
        parse_audio_master_manifest(data)


@pytest.mark.parametrize("expression", ["NaN", "Infinity", "-Infinity", "1e999"])
def test_json_constants_and_overflow_are_rejected(tmp_path, expression):
    path = tmp_path / "manifest.json"
    path.write_text(
        FIXTURE.read_text().replace(
            '"applied_gain_db": 5.199999999999999', f'"applied_gain_db": {expression}'
        )
    )
    with pytest.raises(AudioMasterValidationError):
        load_audio_master_manifest(path)


@pytest.mark.parametrize("path", OBJECT_PATHS)
def test_duplicate_json_keys_are_rejected_at_every_depth(tmp_path, path):
    data = payload()
    node(data, path)["duplicate_marker"] = 987654
    encoded = json.dumps(data).replace(
        '"duplicate_marker": 987654', '"id": "first", "id": "second"'
    )
    manifest_path = tmp_path / "manifest.json"
    manifest_path.write_text(encoded)
    with pytest.raises(AudioMasterValidationError, match=r"duplicate JSON key.*id"):
        load_audio_master_manifest(manifest_path)


@pytest.mark.parametrize(
    ("path", "value", "message"),
    [
        (("schema_version",), 2, "schema_version"),
        (("recordersync_version",), "0.5.0rc1", "recordersync_version"),
        (("inputs",), [], "inputs"),
        (("sources",), [], "sources"),
        (("inputs", 0, "id"), "1bad", "id"),
        (("inputs", 0, "kind"), "image", "kind"),
        (("inputs", 0, "size_bytes"), 0, "size_bytes"),
        (("inputs", 0, "mtime_ns"), -1, "mtime_ns"),
        (("sources", 0, "role"), "ambience", "main"),
        (("sources", 0, "input_ids"), ["missing"], "reference"),
        (("sources", 0, "input_ids"), ["audio-0001", "audio-0001"], "unique"),
        (("sources", 0, "gain_db"), 25, "gain_db"),
        (("sources", 0, "polarity"), "auto", "polarity"),
        (("sources", 0, "delay_samples"), 480001, "delay_samples"),
        (("sources", 0, "filters", "high_shelf_gain_db"), 1, "high_shelf_gain_db"),
        (("sources", 0, "channel_analysis", "overridden"), 1, "boolean"),
        (("sources", 0, "channel_analysis", "selected_channels"), [0, 0], "unique"),
        (("sources", 0, "channel_analysis", "selected_channels"), [0, 2], "original_channels"),
        (("sources", 0, "channel_analysis", "mode"), "auto", "mode"),
        (("sources", 0, "timing", 0, "video_input_id"), "audio-0001", "video"),
        (("sources", 0, "timing", 0, "video_start_samples"), 1, "contiguous"),
        (("sources", 0, "timing", 0, "external_start_samples"), 1, "offset"),
        (("sources", 0, "timing", 0, "offset_samples"), 9007199254740992, "offset_samples"),
        (("sources", 0, "timing", 0, "drift_ratio"), 0.24, "drift_ratio"),
        (("sources", 0, "timing", 0, "precision_samples"), 1, "manual"),
        (("sources", 0, "timing", 0, "duration_samples"), 0, "duration_samples"),
        (("output", "codec"), "pcm_s24le", "codec"),
        (("output", "sample_format"), "dbl", "sample_format"),
        (("output", "byte_order"), "big", "byte_order"),
        (("output", "sample_rate"), 44100, "sample_rate"),
        (("output", "channels"), 1, "channels"),
        (("output", "channel_layout"), "dual_mono", "channel_layout"),
        (("output", "sample_count"), 0, "sample_count"),
        (("output", "duration_seconds"), 6.001, "sample_count"),
        (("output", "true_peak_dbtp"), 0.1, "true_peak_dbtp"),
        (("output", "rf64"), 1, "boolean"),
    ],
)
def test_invalid_values_have_path_named_errors(path, value, message):
    data = payload()
    node(data, path[:-1])[path[-1]] = value
    with pytest.raises(AudioMasterValidationError, match=message):
        parse_audio_master_manifest(data)


def test_semantic_duplicates_filters_and_cross_source_timeline():
    for mutate, message in [
        (lambda d: d["inputs"].append(copy.deepcopy(d["inputs"][0])), "duplicate input id"),
        (lambda d: d["sources"].append(copy.deepcopy(d["sources"][0])), "duplicate source id"),
        (
            lambda d: d["sources"][0]["filters"].update(highpass_hz=500, lowpass_hz=100),
            "highpass_hz",
        ),
        (lambda d: d["sources"][0]["timing"].reverse(), "ordered|contiguous"),
    ]:
        data = payload()
        mutate(data)
        with pytest.raises(AudioMasterValidationError, match=message):
            parse_audio_master_manifest(data)
    data = payload()
    support = copy.deepcopy(data["sources"][0])
    support.update(id="support", role="ambience")
    support["timing"][0]["duration_samples"] += 1
    support["timing"][1]["duration_samples"] -= 1
    support["timing"][1]["video_start_samples"] += 1
    data["sources"].append(support)
    with pytest.raises(AudioMasterValidationError, match="same video durations"):
        parse_audio_master_manifest(data)


def test_fine_confidence_and_precision_requirements():
    data = payload()
    timing = data["sources"][0]["timing"][0]
    timing.update(method="fine", confidence=0.7, precision_samples=1200)
    assert parse_audio_master_manifest(data).sources[0].timing[0].precision_samples == 1200
    for update in (
        {"confidence": 0.6999},
        {"confidence": Decimal("0.69999999999999999")},
        {"precision_samples": None},
        {"precision_samples": 1201},
    ):
        changed = copy.deepcopy(data)
        changed["sources"][0]["timing"][0].update(update)
        with pytest.raises(AudioMasterValidationError, match=r"fine|precision_samples"):
            parse_audio_master_manifest(changed)


def test_single_video_can_also_be_audio_source_without_profile_or_originals():
    data = payload()
    data["inputs"] = data["inputs"][:1]
    data["sources"][0]["input_ids"] = ["video-0001"]
    data["sources"][0]["timing"] = data["sources"][0]["timing"][:1]
    data["sources"][0]["timing"][0]["duration_samples"] = 288000
    data["recordersync_version"] = "42.3.9"
    assert len(parse_audio_master_manifest(data).inputs) == 1


def test_fractional_duration_tolerance_and_path_resolution(tmp_path, monkeypatch):
    data = payload()
    data["output"]["duration_seconds"] = Decimal("6.000010416666666666666")
    assert parse_audio_master_manifest(data).output.sample_count == 288000
    data["output"]["duration_seconds"] = Decimal("6.000010416666666666667")
    with pytest.raises(AudioMasterValidationError, match="sample_count"):
        parse_audio_master_manifest(data)
    path = tmp_path / "한글 manifest.json"
    path.write_bytes(FIXTURE.read_bytes())
    monkeypatch.chdir(tmp_path)
    assert load_audio_master_manifest(Path(path.name)) == load_audio_master_manifest(path)


@pytest.mark.parametrize("content", [b"{", b"\xff", b"[]", b"null"])
def test_invalid_json_file_is_contract_error(tmp_path, content):
    path = tmp_path / "bad.json"
    path.write_bytes(content)
    with pytest.raises(AudioMasterValidationError, match=r"manifest|object"):
        load_audio_master_manifest(path)


def test_impossible_tiny_duration_rejected_before_big_fraction_allocation(monkeypatch):
    data = payload()
    data["output"]["duration_seconds"] = Decimal("1e-1000000000")

    def unexpected_fraction(*args, **kwargs):
        raise AssertionError("unbounded denominator allocation")

    monkeypatch.setattr(Fraction, "__new__", unexpected_fraction)
    with pytest.raises(AudioMasterValidationError, match="duration_seconds"):
        parse_audio_master_manifest(data)


def test_manifest_rejects_unrepresentable_decimal_as_contract_error(tmp_path):
    path = tmp_path / "oversized-number.json"
    path.write_text('{"schema_version": 1e10000000000000000000}')
    with pytest.raises(AudioMasterValidationError, match="invalid JSON"):
        load_audio_master_manifest(path)


def test_manifest_limits_bytes_read_even_if_file_grows(tmp_path, monkeypatch):
    from io import BytesIO

    marker = tmp_path / "master.json"
    marker.write_bytes(b"{}")
    limit = 16 * 1024 * 1024

    class GrowingFile(BytesIO):
        def read(self, size=-1):
            assert 0 < size <= limit + 1
            return super().read(size)

    growing = GrowingFile(b" " * (limit + 1))
    monkeypatch.setattr(Path, "open", lambda *args, **kwargs: growing)
    with pytest.raises(AudioMasterValidationError, match=r"manifest.*size"):
        load_audio_master_manifest(marker)


def test_long_decimal_duration_does_not_build_a_large_fraction(monkeypatch):
    data = payload()
    data["output"]["duration_seconds"] = Decimal("6." + "0" * 200000)

    def fail_fraction(cls, value, *args, **kwargs):
        raise AssertionError("unbounded duration conversion")

    monkeypatch.setattr(Fraction, "__new__", fail_fraction)
    assert parse_audio_master_manifest(data).output.sample_count == 288000
