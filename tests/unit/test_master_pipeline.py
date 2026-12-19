"""Master orchestration은 ffmpeg/probe/hash 경계를 stub으로 검증한다."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import time
from dataclasses import dataclass, replace
from decimal import Decimal
from fractions import Fraction
from pathlib import Path
from unittest.mock import Mock

import pytest

from tubearchive.app.cli.pipeline import run_pipeline
from tubearchive.app.cli.pipeline.audio_master import (
    estimate_temp_bytes,
    prepare_master_inputs,
    run_audio_master_pipeline,
)
from tubearchive.app.cli.validators import ValidatedArgs
from tubearchive.infra.ffmpeg.audio_master import PCMInfo, VerifiedAudioMaster, fingerprint_file
from tubearchive.infra.ffmpeg.master_video import CopyVideoInfo

FIXTURE = Path(__file__).parents[1] / "fixtures/audio-master-manifest-v1.json"


@dataclass(frozen=True)
class Metrics:
    lufs: float = -18.0
    lra_lu: float = 0.5
    sample_peak_dbfs: float = -2.0
    true_peak_dbtp: float = -1.6


def info(duration=Fraction(3), *, audio=False):
    streams = (
        (
            {
                "codec_name": "aac",
                "sample_rate": "48000",
                "channels": 2,
                "channel_layout": "stereo",
                "duration_ts": int(duration * 48000),
                "time_base": "1/48000",
                "bit_rate": "319000",
            },
        )
        if audio
        else ()
    )
    return CopyVideoInfo(
        "hevc",
        "hvc1",
        "Main",
        30,
        320,
        240,
        "yuv420p",
        Fraction(1, 10240),
        duration,
        Fraction(10),
        Fraction(10),
        Fraction(1),
        "progressive",
        "SHA256:" + "a" * 64,
        (None,) * 5,
        1,
        streams,
    )


@pytest.fixture
def case(tmp_path, monkeypatch):
    videos = tmp_path / "videos"
    videos.mkdir()
    paths = (videos / "renamed2.mp4", videos / "renamed1.mp4")
    for path, content in zip(paths, (b"first", b"second"), strict=True):
        path.write_bytes(content)
    pcm = tmp_path / "master.wav"
    pcm.write_bytes(b"pcm")
    payload = json.loads(FIXTURE.read_text())
    for item, path in zip(payload["inputs"][:2], paths, strict=True):
        item.update(
            sha256=hashlib.sha256(path.read_bytes()).hexdigest(), size_bytes=path.stat().st_size
        )
    payload["output"].update(sha256=hashlib.sha256(pcm.read_bytes()).hexdigest(), size_bytes=3)
    marker = tmp_path / "master.json"
    marker.write_text(json.dumps(payload))
    args = ValidatedArgs(
        [videos],
        tmp_path / "final.mp4",
        None,
        False,
        False,
        False,
        audio_master=pcm,
        audio_master_manifest=marker,
        fade_duration=0,
    )

    def verify(path, manifest):
        return VerifiedAudioMaster(
            path,
            manifest,
            fingerprint_file(path),
            PCMInfo("pcm_f32le", "flt", "little", 48000, 2, "stereo", 288000, False),
        )

    monkeypatch.setattr("tubearchive.app.cli.pipeline.audio_master.verify_audio_master", verify)
    probe = Mock(
        side_effect=lambda path: info(
            Fraction(6) if path.name in {"video-only.mp4", "candidate.mp4"} else Fraction(3),
            audio=path.name == "candidate.mp4",
        )
    )
    monkeypatch.setattr("tubearchive.app.cli.pipeline.audio_master.probe_video", probe)

    def media_hash(path, duration, **kwargs):
        if path.name in {paths[0].name, "clip-000001.mp4"}:
            return "1" * 64
        if path.name in {paths[1].name, "clip-000002.mp4"}:
            return "2" * 64
        return "3" * 64

    hash_stub = Mock(side_effect=media_hash)
    monkeypatch.setattr("tubearchive.app.cli.pipeline.audio_master.video_stream_hash", hash_stub)
    commands = []

    def execute(command, **kwargs):
        commands.append(command)
        assert command[-1] == f"/dev/fd/{kwargs['output_fd']}"
        os.write(kwargs["output_fd"], b"generated")
        return ""

    monkeypatch.setattr("tubearchive.app.cli.pipeline.audio_master.run_command", execute)
    monkeypatch.setattr(
        "tubearchive.app.cli.pipeline.audio_master.measure_decoded_audio",
        Mock(return_value=Metrics()),
        raising=False,
    )
    monkeypatch.setattr(
        "tubearchive.app.cli.pipeline.audio_master.shutil.disk_usage",
        lambda path: shutil._ntuple_diskusage(10**12, 0, 10**12),
    )
    return args, paths, marker, probe, hash_stub, commands


def test_input_change_after_marker_link_rolls_back_success(case, monkeypatch):
    from tubearchive.app.cli.pipeline.master_publish import Publication

    args, _, marker, _, _, _ = case
    original = Publication.publish

    def change_after_marker(self, source, destination):
        original(self, source, destination)
        if source.name == "success.json":
            marker.write_bytes(b"concurrent edit")

    monkeypatch.setattr(Publication, "publish", change_after_marker)
    with pytest.raises(ValueError, match="changed"):
        run_audio_master_pipeline(args)
    assert marker.read_bytes() == b"concurrent edit"
    assert not args.output.exists()
    assert not args.output.with_suffix(".audio-master.json").exists()


def test_manifest_hash_order_wins_over_names_and_mtime(case):
    args, paths, _, _, _, commands = case
    plan = prepare_master_inputs(args)
    assert tuple(video.path for video in plan.videos) == paths
    assert plan.video_duration == 6
    assert plan.target_samples == 288000
    assert not commands


def test_cleanup_failure_after_success_marker_rolls_back_all_published_outputs(case, monkeypatch):
    """성공 marker 공개 뒤 정리에 실패해도 성공 산출물을 확정하지 않는다."""
    from tubearchive.app.cli.pipeline.master_staging import MasterStaging

    args, _, _, _, _, _ = case
    original = MasterStaging._cleanup
    injected = False

    def fail_after_marker(self):
        nonlocal injected
        original(self)
        if args.output.with_suffix(".audio-master.json").exists() and not injected:
            injected = True
            raise OSError("injected staging cleanup failure")

    monkeypatch.setattr(MasterStaging, "_cleanup", fail_after_marker)
    with pytest.raises(OSError, match="injected staging cleanup failure"):
        run_audio_master_pipeline(args)
    assert injected
    assert not args.output.exists()
    assert not args.output.with_suffix(".audio-master.json").exists()
    assert not list(args.output.parent.glob(".audio-master-*"))


@pytest.mark.parametrize("replacement", ["directory", "symlink"])
def test_parent_swap_during_final_cleanup_fails_and_rolls_back_owned_pair(
    case, monkeypatch, replacement
):
    from tubearchive.app.cli.pipeline.master_staging import MasterStaging

    args, paths, marker, _, _, _ = case
    protected = {path: fingerprint_file(path) for path in (*paths, marker, args.audio_master)}
    parent = args.output.parent / "output"
    parent.mkdir()
    args.output = parent / "final.mp4"
    moved = parent.with_name("moved-output")
    foreign = parent.with_name("foreign-output")
    foreign.mkdir()
    original = MasterStaging.cleanup
    injected = False

    def swap_after_cleanup(self):
        nonlocal injected
        original(self)
        if args.output.with_suffix(".audio-master.json").exists() and not injected:
            injected = True
            parent.rename(moved)
            if replacement == "directory":
                parent.mkdir()
            else:
                parent.symlink_to(foreign, target_is_directory=True)
            (parent / "sentinel.txt").write_bytes(b"foreign")

    monkeypatch.setattr(MasterStaging, "cleanup", swap_after_cleanup)
    with pytest.raises(ValueError, match="publication directory changed"):
        run_audio_master_pipeline(args)

    assert injected
    assert (parent / "sentinel.txt").read_bytes() == b"foreign"
    assert not args.output.exists()
    assert not args.output.with_suffix(".audio-master.json").exists()
    assert list(moved.iterdir()) == []
    assert {path: fingerprint_file(path) for path in protected} == protected


@pytest.mark.parametrize("existing_concat", [False, True])
def test_concat_creation_uses_owned_directory_fd_when_parent_changes(
    case, monkeypatch, existing_concat
):
    args, _, _, _, _, _ = case
    parent = args.output.parent / "output"
    parent.mkdir()
    args.output = parent / "final.mp4"
    moved = parent.with_name("moved-output")
    foreign = parent.with_name("foreign-output")
    foreign.mkdir()
    original_path_open, original_fd_open = Path.open, os.open
    injected = False
    foreign_concat = None
    before = None

    def inject():
        nonlocal injected, foreign_concat, before
        if injected:
            return
        injected = True
        owned_stage = next(parent.glob(".audio-master-*"))
        parent.rename(moved)
        parent.symlink_to(foreign, target_is_directory=True)
        foreign_stage = foreign / owned_stage.name
        foreign_stage.mkdir()
        foreign_concat = foreign_stage / "video.ffconcat"
        if existing_concat:
            foreign_concat.write_bytes(b"foreign concat sentinel")
            before = fingerprint_file(foreign_concat)

    def path_open(path, *args, **kwargs):
        if path.name == "video.ffconcat":
            inject()
        return original_path_open(path, *args, **kwargs)

    def fd_open(path, *args, **kwargs):
        if str(path) == "video.ffconcat":
            inject()
        return original_fd_open(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", path_open)
    monkeypatch.setattr("tubearchive.app.cli.pipeline.master_staging.os.open", fd_open)
    with pytest.raises(ValueError, match="staging parent directory changed"):
        run_audio_master_pipeline(args)

    assert injected and foreign_concat is not None
    if existing_concat:
        assert fingerprint_file(foreign_concat) == before
        assert foreign_concat.read_bytes() == b"foreign concat sentinel"
    else:
        assert not foreign_concat.exists()
    assert list(moved.iterdir()) == []
    assert not args.output.exists()
    assert not args.output.with_suffix(".audio-master.json").exists()


@pytest.mark.parametrize("foreign_name", ["user-data.txt", "candidate.mp4"])
def test_cleanup_preserves_unknown_or_replaced_staging_file(case, monkeypatch, foreign_name):
    """외부 이름 또는 완성 후 교체 inode는 보존하며 정리 실패로 공개를 취소한다."""
    from tubearchive.app.cli.pipeline.master_publish import Publication

    args, _, _, _, _, _ = case
    original = Publication.publish
    foreign = None

    def inject_after_marker(self, source, destination):
        nonlocal foreign
        original(self, source, destination)
        if source.name == "success.json":
            foreign = source.parent / foreign_name
            replacement = args.output.parent / "foreign-replacement"
            replacement.write_bytes(b"foreign data")
            replacement.replace(foreign)

    monkeypatch.setattr(Publication, "publish", inject_after_marker)
    with pytest.raises(OSError, match="staging cleanup was incomplete"):
        run_audio_master_pipeline(args)
    assert foreign is not None and foreign.read_bytes() == b"foreign data"
    assert not args.output.exists()
    assert not args.output.with_suffix(".audio-master.json").exists()


@pytest.mark.parametrize("difference_ms", [0, 99, 100, 101])
def test_exact_duration_boundary_before_encode(case, difference_ms):
    args, _, _, probe, _, commands = case
    difference = Fraction(difference_ms, 1000)
    probe.side_effect = lambda path: info(Fraction(3) + difference / 2)
    if difference_ms <= 100:
        assert prepare_master_inputs(args).video_duration == 6 + difference
    else:
        with pytest.raises(ValueError, match="100ms"):
            prepare_master_inputs(args)
    assert not commands


@pytest.mark.parametrize("drift_ms", [99, 100, 101, 180])
def test_intermediate_clip_drift_cannot_cancel_out(case, drift_ms):
    """개별 클립과 총 길이의 오차가 작아도 중간 경계 오차를 제한한다."""
    args, paths, marker, probe, _, commands = case
    payload = json.loads(marker.read_text())
    timeline = payload["sources"][0]["timing"]
    for index in (3, 4):
        path = paths[0].with_name(f"extra{index}.mp4")
        path.write_bytes(f"clip {index}".encode())
        video = dict(payload["inputs"][0])
        video.update(
            id=f"video-{index:04d}",
            name=path.name,
            sha256=hashlib.sha256(path.read_bytes()).hexdigest(),
            size_bytes=path.stat().st_size,
        )
        payload["inputs"].insert(index - 1, video)
        timeline.append(dict(timeline[0], video_input_id=video["id"]))
    for index, timing in enumerate(timeline):
        timing.update(video_start_samples=index * 72000, duration_samples=72000)
    marker.write_text(json.dumps(payload))
    half = Fraction(drift_ms, 2000)
    probe.side_effect = lambda path: info(Fraction(3, 2) + (half if path in paths else -half))
    if drift_ms <= 100:
        assert prepare_master_inputs(args).video_duration == 6
    else:
        with pytest.raises(ValueError, match="clip start"):
            prepare_master_inputs(args)
    assert not commands


def test_unknown_extra_duplicate_and_missing_videos_fail(case):
    args, paths, _, _, _, _ = case
    extra = paths[0].with_name("extra.mp4")
    extra.write_bytes(b"extra")
    with pytest.raises(ValueError, match="video"):
        prepare_master_inputs(args)
    extra.write_bytes(paths[0].read_bytes())
    with pytest.raises(ValueError, match=r"ambiguous|duplicate"):
        prepare_master_inputs(args)
    extra.unlink()
    paths[1].unlink()
    with pytest.raises(ValueError, match="video"):
        prepare_master_inputs(args)


def test_space_budget_and_insufficient_free_space(case, monkeypatch):
    args, _, _, _, _, commands = case
    minimum = estimate_temp_bytes(10_000_000, Fraction(6), clip_count=2)
    assert minimum > 22_000_000
    monkeypatch.setattr(
        "tubearchive.app.cli.pipeline.audio_master.shutil.disk_usage",
        lambda path: shutil._ntuple_diskusage(1, 1, 0),
    )
    with pytest.raises(ValueError, match="space"):
        prepare_master_inputs(args)
    assert not commands


def test_initial_disk_budget_is_enough_through_two_aac_attempts(case, monkeypatch):
    """최초 전체예산만큼의 공간에서 조립된 video-only를 이중계상하지 않는다."""
    args, paths, _, _, _, commands = case
    initial = estimate_temp_bytes(
        sum(path.stat().st_size for path in paths), Fraction(6), clip_count=2
    )
    free_observations = []

    def disk_usage(path):
        used = sum(
            entry.stat().st_size
            for folder in args.output.parent.glob(".audio-master-*")
            for entry in folder.iterdir()
            if entry.is_file()
        )
        free_observations.append(initial - used)
        return shutil._ntuple_diskusage(initial, used, initial - used)

    monkeypatch.setattr("tubearchive.app.cli.pipeline.audio_master.shutil.disk_usage", disk_usage)
    monkeypatch.setattr(
        "tubearchive.app.cli.pipeline.audio_master.measure_decoded_audio",
        Mock(side_effect=[Metrics(true_peak_dbtp=-0.5), Metrics()]),
    )
    run_audio_master_pipeline(args)
    assert free_observations[0] == initial
    assert all(free < initial for free in free_observations[1:])
    assert len(free_observations) == 3
    assert sum("aac" in command for command in commands) == 2


def test_new_external_disk_consumption_still_stops_before_aac(case, monkeypatch):
    """조립 후 외부 사용량이 증가하면 남은 AAC 추가 예산을 다시 확인한다."""
    args, _, _, _, _, commands = case
    checks = iter([10**12, 0])
    monkeypatch.setattr(
        "tubearchive.app.cli.pipeline.audio_master.shutil.disk_usage",
        lambda path: shutil._ntuple_diskusage(10**12, 0, next(checks)),
    )
    with pytest.raises(ValueError, match="space"):
        run_audio_master_pipeline(args)
    assert not any("aac" in command for command in commands)
    assert not args.output.exists()


def test_changed_subtitle_checkpoint_is_rejected_before_model_load(case, monkeypatch):
    """렌더 중 교체된 로컬 checkpoint는 checksum 확인 당시의 모델로 간주하지 않는다."""
    args, _, _, _, _, _ = case
    args.subtitle = True
    checkpoint = args.output.parent / "tiny.pt"
    checkpoint.write_bytes(b"verified model")
    monkeypatch.setattr(
        "tubearchive.app.cli.pipeline.audio_master.local_subtitle_model",
        lambda name: (checkpoint, fingerprint_file(checkpoint)),
    )
    subtitle = Mock(side_effect=AssertionError("must not load changed model"))
    monkeypatch.setattr(
        "tubearchive.app.cli.pipeline.audio_master.generate_master_subtitle", subtitle
    )

    def execute(command, **kwargs):
        assert command[-1] == f"/dev/fd/{kwargs['output_fd']}"
        os.write(kwargs["output_fd"], b"generated")
        if "aac" in command:
            checkpoint.write_bytes(b"changed model")
        return ""

    monkeypatch.setattr("tubearchive.app.cli.pipeline.audio_master.run_command", execute)
    with pytest.raises(ValueError, match="changed"):
        run_audio_master_pipeline(args)
    subtitle.assert_not_called()
    assert not args.output.exists()


def test_pipeline_stream_copy_proof_report_and_no_legacy_tail(case, monkeypatch):
    args, paths, marker, _, _, commands = case
    originals = {path: path.read_bytes() for path in (*paths, marker, args.audio_master)}
    legacy = Mock(side_effect=AssertionError("legacy tail"))
    for target in (
        "scan_videos",
        "_apply_post_merge_processing",
        "save_merge_job_to_db",
        "run_hooks",
        "_archive_originals",
    ):
        monkeypatch.setattr("tubearchive.app.cli.pipeline." + target, legacy)
    final = run_pipeline(args)
    assert final == args.output and final.read_bytes() == b"generated"
    report = json.loads(final.with_suffix(".audio-master.json").read_text())
    assert report["video_copied"] is True and report["encode_attempts"] == 1
    assert report["audio_compliance_validated"] is True
    assert report["status"] == "success"
    assert report["ordered_video_ids"] == ["video-0001", "video-0002"]
    assert sum("aac" in cmd for cmd in commands) == 1
    assert all("-c:v" in cmd and cmd[cmd.index("-c:v") + 1] == "copy" for cmd in commands)
    assert originals == {path: path.read_bytes() for path in originals}
    assert not list(final.parent.glob(".audio-master-*"))
    legacy.assert_not_called()


@pytest.mark.parametrize("failure", ["encode", "hash", "source_race", "manifest_race"])
def test_failure_keeps_originals_and_does_not_publish_candidate(case, monkeypatch, failure):
    args, paths, marker, _, hashes, _ = case

    def execute(command, **kwargs):
        os.write(kwargs["output_fd"], b"partial")
        if "aac" in command:
            if failure == "encode":
                raise ValueError("FFmpeg failed")
            if failure == "source_race":
                paths[0].write_bytes(b"changed by external actor")
            if failure == "manifest_race":
                marker.write_text(marker.read_text() + " ")
        return ""

    monkeypatch.setattr("tubearchive.app.cli.pipeline.audio_master.run_command", execute)
    if failure == "hash":
        old = hashes.side_effect
        hashes.side_effect = (
            lambda path, duration, **kwargs: "bad"
            if path.name == "candidate.mp4"
            else old(path, duration, **kwargs)
        )
    with pytest.raises(ValueError):
        run_audio_master_pipeline(args)
    assert not args.output.exists()
    report = json.loads(args.output.with_suffix(".audio-master.json").read_text())
    assert report["status"] == "failed"
    assert not list(args.output.parent.glob(".audio-master-*"))


def test_existing_report_and_output_are_preserved(case):
    args, _, _, _, _, commands = case
    report = args.output.with_suffix(".audio-master.json")
    report.write_bytes(b"existing")
    with pytest.raises(FileExistsError):
        run_audio_master_pipeline(args)
    assert report.read_bytes() == b"existing" and not args.output.exists()
    assert not commands


@pytest.mark.parametrize("preflight_failure", [False, True])
def test_parent_swap_before_first_publication_rejects_lookalike_staging(
    case, monkeypatch, preflight_failure
):
    from tubearchive.app.cli.pipeline.master_publish import Publication

    args, _, _, probe, _, _ = case
    if preflight_failure:
        probe.side_effect = ValueError("preflight failure")
    parent = args.output.parent / "output"
    parent.mkdir()
    args.output = parent / "final.mp4"
    moved = parent.with_name("moved")
    original = Publication.publish
    foreign = None

    def replace_before_link(self, source, destination):
        nonlocal foreign
        if foreign is None:
            parent.rename(moved)
            foreign = parent / source.parent.name
            foreign.mkdir(parents=True)
            for child in (moved / foreign.name).iterdir():
                (foreign / child.name).write_bytes(b"foreign")
        original(self, source, destination)

    monkeypatch.setattr(Publication, "publish", replace_before_link)
    with pytest.raises(ValueError, match=r"directory changed|preflight failure"):
        run_audio_master_pipeline(args)
    assert foreign is not None
    assert list(parent.iterdir()) == [foreign]
    assert all(child.read_bytes() == b"foreign" for child in foreign.iterdir())
    assert not list(moved.iterdir())


def test_parent_swap_after_publication_cleans_original_staging_and_preserves_foreign_files(
    case, monkeypatch
):
    """MP4 공개 직후 부모가 바뀌어도 원래 staging만 지우고 외부 동명 staging은 보존한다."""
    args, paths, marker, _, _, _ = case
    root = args.output.parent
    parent = root / "output"
    parent.mkdir()
    moved = root / "moved-output"
    foreign = root / "foreign"
    foreign.mkdir()
    args.output = parent / "final.mp4"
    original = {path: path.read_bytes() for path in (*paths, marker, args.audio_master)}
    link = os.link
    sentinels = []

    def swap_after_link(source, destination, **kwargs):
        link(source, destination, **kwargs)
        if destination == "final.mp4":
            parent.rename(moved)
            parent.symlink_to(foreign, target_is_directory=True)
            foreign_staging = foreign / next(moved.glob(".audio-master-*")).name
            foreign_staging.mkdir()
            sentinel = foreign_staging / "failure.json"
            sentinel.write_bytes(b"foreign user data")
            sentinels.append(sentinel)

    monkeypatch.setattr("tubearchive.app.cli.pipeline.master_publish.os.link", swap_after_link)
    with pytest.raises(ValueError, match="directory changed"):
        run_audio_master_pipeline(args)
    assert not list(moved.iterdir())
    assert len(sentinels) == 1 and sentinels[0].read_bytes() == b"foreign user data"
    assert not (foreign / "final.mp4").exists()
    assert not (foreign / "final.audio-master.json").exists()
    assert original == {path: path.read_bytes() for path in original}


def test_preflight_failure_report_keeps_unmeasured_contract_fields(case):
    """encode 전 실패도 미측정값을 null로 명시한 고정 보고 필드를 보존한다."""
    args, _, _, probe, _, commands = case
    probe.side_effect = lambda path: info(Fraction(6101, 2000))
    with pytest.raises(ValueError, match="100ms"):
        run_audio_master_pipeline(args)
    report = json.loads(args.output.with_suffix(".audio-master.json").read_text())
    assert report["status"] == "failed" and report["audio_compliance_validated"] is False
    assert report["video_copied"] is False and report["encode_attempts"] == 0
    assert report["attempts"] == []
    assert report["correction_gain_db"] == report["attenuation_db"] == 0
    assert report["first_metrics"] is None and report["final_metrics"] is None
    assert report["true_peak_limit_dbtp"] == -1.5
    assert not commands and not args.output.exists()


@pytest.mark.parametrize(
    ("measured", "expected"),
    [(-1.6, "0"), (-1.5, "0"), (-1.49, "0.2"), (-1.4, "0.2"), (-0.5, "1.1")],
)
def test_true_peak_correction_uses_exact_decimal_ceiling(measured, expected):
    """0.1dB 안전 여유와 올림을 binary float 오차 없이 계산한다."""
    from tubearchive.app.cli.pipeline.audio_master import correction_attenuation_db

    assert correction_attenuation_db(measured) == Decimal(expected)


@pytest.mark.parametrize("measured", [float("nan"), float("inf"), -float("inf"), True])
def test_true_peak_correction_rejects_nonfinite_or_boolean(measured):
    """잘못된 측정값을 0dB 또는 무음 폴백으로 처리하지 않는다."""
    from tubearchive.app.cli.pipeline.audio_master import correction_attenuation_db

    with pytest.raises(ValueError, match=r"true.peak"):
        correction_attenuation_db(measured)


@pytest.mark.parametrize("peak", [-1.6, -1.5])
def test_first_pass_compliance_publishes_without_retry(case, monkeypatch, peak):
    """최초 실제 AAC 측정이 상한 이하이면 추가 encode 없이 보고서를 공개한다."""
    args, _, _, _, _, commands = case
    meter = Mock(return_value=Metrics(true_peak_dbtp=peak))
    monkeypatch.setattr(
        "tubearchive.app.cli.pipeline.audio_master.measure_decoded_audio", meter, raising=False
    )
    result = run_audio_master_pipeline(args)
    report = json.loads(result.with_suffix(".audio-master.json").read_text())
    assert report["status"] == "success" and report["audio_compliance_validated"] is True
    assert report["encode_attempts"] == len(report["attempts"]) == 1
    assert report["correction_gain_db"] == report["attenuation_db"] == 0
    assert report["first_metrics"] == report["final_metrics"]
    assert report["final_metrics"]["true_peak_dbtp"] == peak
    assert report["final_metrics"]["codec"] == "aac"
    assert report["final_metrics"]["sample_rate"] == 48000
    assert report["final_metrics"]["channels"] == 2
    assert sum("aac" in command for command in commands) == 1
    meter.assert_called_once()


def test_completion_measurement_receives_actual_probed_audio_duration(case, monkeypatch):
    """완료성 측정은허용오차내의계획길이가아니라실제AAC duration을기준으로한다."""
    args, _, _, probe, _, _ = case
    previous = probe.side_effect
    actual_duration = Fraction(121, 20)

    def candidate_probe(path):
        value = previous(path)
        if path.name == "candidate.mp4":
            value = replace(
                value,
                audio_streams=(
                    {**value.audio_streams[0], "duration_ts": int(actual_duration * 48000)},
                ),
            )
        return value

    probe.side_effect = candidate_probe
    meter = Mock(return_value=Metrics())
    monkeypatch.setattr("tubearchive.app.cli.pipeline.audio_master.measure_decoded_audio", meter)
    run_audio_master_pipeline(args)
    assert meter.call_args.kwargs["duration"] == actual_duration


@pytest.mark.parametrize(("peak", "attenuation"), [(-1.49, 0.2), (-1.4, 0.2), (-0.5, 1.1)])
def test_peak_retry_uses_original_pcm_once_and_reports_signed_gain(
    case, monkeypatch, peak, attenuation
):
    """원본 PCM만 다시 입력하고 낮아진 최종 LUFS를 producer 목표로 재거부하지 않는다."""
    args, _, _, _, _, commands = case
    original = args.audio_master.read_bytes()
    meter = Mock(
        side_effect=[Metrics(true_peak_dbtp=peak), Metrics(lufs=-20.0, true_peak_dbtp=-1.6)]
    )
    monkeypatch.setattr(
        "tubearchive.app.cli.pipeline.audio_master.measure_decoded_audio", meter, raising=False
    )
    result = run_audio_master_pipeline(args)
    report = json.loads(result.with_suffix(".audio-master.json").read_text())
    encodes = [command for command in commands if "aac" in command]
    assert len(encodes) == report["encode_attempts"] == len(report["attempts"]) == 2
    assert all(str(args.audio_master) in command for command in encodes)
    assert all(command[command.index("-c:v") + 1] == "copy" for command in encodes)
    first_filter = encodes[0][encodes[0].index("-af") + 1]
    second_filter = encodes[1][encodes[1].index("-af") + 1]
    assert "volume=" not in first_filter
    assert f"volume=-{attenuation}dB" in second_filter
    assert "loudnorm" not in second_filter and "limiter" not in second_filter
    assert report["correction_gain_db"] == -attenuation
    assert report["attenuation_db"] == attenuation
    assert report["first_metrics"]["true_peak_dbtp"] == peak
    assert report["final_metrics"]["lufs"] == -20.0
    assert report["final_metrics"]["true_peak_dbtp"] == -1.6
    assert report["status"] == "success" and report["audio_compliance_validated"] is True
    assert args.audio_master.read_bytes() == original
    assert meter.call_count == 2


def test_second_peak_failure_never_encodes_a_third_time_or_publishes(case, monkeypatch):
    """두 번째 TP 초과는 최종 MP4 없이 두 측정값이 든 실패 report만 남긴다."""
    args, _, _, _, _, commands = case
    meter = Mock(side_effect=[Metrics(true_peak_dbtp=-0.5), Metrics(true_peak_dbtp=-1.49)])
    monkeypatch.setattr(
        "tubearchive.app.cli.pipeline.audio_master.measure_decoded_audio", meter, raising=False
    )
    with pytest.raises(ValueError, match=r"true.peak"):
        run_audio_master_pipeline(args)
    report = json.loads(args.output.with_suffix(".audio-master.json").read_text())
    assert report["status"] == "failed" and report["audio_compliance_validated"] is False
    assert report["encode_attempts"] == len(report["attempts"]) == 2
    assert report["first_metrics"]["true_peak_dbtp"] == -0.5
    assert report["final_metrics"]["true_peak_dbtp"] == -1.49
    assert report["video_copied"] is True
    assert report["correction_gain_db"] == -1.1
    assert sum("aac" in command for command in commands) == 2
    assert not args.output.exists() and not list(args.output.parent.glob(".audio-master-*"))


@pytest.mark.parametrize(
    ("failure", "attempt"), [("meter", 1), ("meter", 2), ("probe", 1), ("probe", 2)]
)
def test_measurement_or_probe_failure_does_not_gracefully_skip(case, monkeypatch, failure, attempt):
    """각 시도의 ffprobe·ebur128 오류는 실패로 종료하며 최종 경로로 승격하지 않는다."""
    args, _, _, probe, _, commands = case
    meter = Mock(side_effect=[Metrics(true_peak_dbtp=-0.5), Metrics()])
    if failure == "meter":
        meter.side_effect = [Metrics(true_peak_dbtp=-0.5)] * (attempt - 1) + [ValueError("parse")]
    else:
        previous = probe.side_effect

        def candidate_probe(path):
            if path.name == "candidate.mp4" and sum("aac" in c for c in commands) == attempt:
                raise ValueError("probe")
            return previous(path)

        probe.side_effect = candidate_probe
    monkeypatch.setattr(
        "tubearchive.app.cli.pipeline.audio_master.measure_decoded_audio", meter, raising=False
    )
    with pytest.raises(ValueError, match=r"parse|probe"):
        run_audio_master_pipeline(args)
    report = json.loads(args.output.with_suffix(".audio-master.json").read_text())
    assert report["status"] == "failed" and report["encode_attempts"] == attempt
    assert sum("aac" in command for command in commands) == attempt
    assert not args.output.exists() and not list(args.output.parent.glob(".audio-master-*"))


@pytest.mark.parametrize(
    "change", [{"codec_name": "mp3"}, {"sample_rate": "44100"}, {"duration_ts": 292848}]
)
def test_invalid_final_codec_rate_or_duration_fails_before_metrics(case, monkeypatch, change):
    """완성 후보의 codec/rate/101ms mismatch는 decoded meter 전에 차단한다."""
    args, _, _, probe, _, commands = case
    previous = probe.side_effect

    def candidate_probe(path):
        value = previous(path)
        if path.name == "candidate.mp4":
            value = replace(value, audio_streams=({**value.audio_streams[0], **change},))
        return value

    probe.side_effect = candidate_probe
    meter = Mock(side_effect=AssertionError("invalid container must not be measured"))
    monkeypatch.setattr(
        "tubearchive.app.cli.pipeline.audio_master.measure_decoded_audio", meter, raising=False
    )
    with pytest.raises(ValueError, match="output"):
        run_audio_master_pipeline(args)
    assert sum("aac" in command for command in commands) == 1
    assert not args.output.exists()
    meter.assert_not_called()


@pytest.mark.parametrize("failure", [None, "audio", "subtitle"])
def test_local_sidecar_runs_only_after_audio_compliance_and_is_published_together(
    case, monkeypatch, failure
):
    """자막은 최종 AAC 통과 뒤 실행하며 두 산출물의 성공 공개 또는 실패 정리를 함께 한다."""
    args, _, _, _, _, _ = case
    args.subtitle = True
    checkpoint = args.output.parent / "tiny.pt"
    checkpoint.write_bytes(b"verified model")
    monkeypatch.setattr(
        "tubearchive.app.cli.pipeline.audio_master.local_subtitle_model",
        lambda name: (checkpoint, fingerprint_file(checkpoint)),
    )
    meter = Mock(return_value=Metrics(true_peak_dbtp=-0.5 if failure == "audio" else -1.6))
    monkeypatch.setattr("tubearchive.app.cli.pipeline.audio_master.measure_decoded_audio", meter)

    def generate(candidate, **kwargs):
        assert meter.call_count == 1
        assert candidate.name == "candidate.mp4" and kwargs["checkpoint"] == checkpoint
        if failure == "subtitle":
            raise ValueError("subtitle failure")
        return "로컬 자막", "ko"

    subtitle = Mock(side_effect=generate)
    monkeypatch.setattr(
        "tubearchive.app.cli.pipeline.audio_master.generate_master_subtitle", subtitle
    )
    generated: list[Path] = []
    if failure is None:
        run_audio_master_pipeline(args, generated)
        assert generated == [args.output.with_suffix(".srt")]
        assert generated[0].read_text() == "로컬 자막"
        report = json.loads(args.output.with_suffix(".audio-master.json").read_text())
        assert report["subtitle"] == generated[0].name and report["subtitle_language"] == "ko"
        subtitle.assert_called_once()
    else:
        with pytest.raises(ValueError):
            run_audio_master_pipeline(args, generated)
        assert not generated and not args.output.exists()
        assert not args.output.with_suffix(".srt").exists()
        if failure == "audio":
            subtitle.assert_not_called()
        report = json.loads(args.output.with_suffix(".audio-master.json").read_text())
        assert report["status"] == "failed" and report["audio_compliance_validated"] is False
    assert checkpoint.read_bytes() == b"verified model"
    assert not list(args.output.parent.glob(".audio-master-*"))


def test_fractional_clip_boundaries_do_not_accumulate_microsecond_rounding(case):
    from tubearchive.app.cli.pipeline.audio_master import _assemble_video
    from tubearchive.app.cli.pipeline.master_staging import MasterStaging

    args, _, _, probe, hashes, _ = case
    plan = prepare_master_inputs(args)
    # 29.97fps 영상 10프레임씩 10개를 90kHz 타임베이스로 이어 붙인다.
    duration = Fraction(1001, 3000)
    clip = replace(plan.videos[0], info=info(duration))
    plan = replace(plan, videos=(clip,) * 10, video_duration=10 * duration)
    probe.side_effect = lambda path: info(
        plan.video_duration if path.name == "video-only.mp4" else duration
    )
    hashes.side_effect = lambda *args, **kwargs: clip.stream_hash
    with MasterStaging(args.output.parent) as staging:
        _assemble_video(plan, staging)
        lines = (staging.path / "video.ffconcat").read_text().splitlines()
    elapsed = Fraction()
    durations = [line.split()[1] for line in lines if line.startswith("duration ")]
    assert len(durations) == 10
    for index, value in enumerate(durations, start=1):
        elapsed += Fraction(value)
        assert (elapsed * 1_000_000).denominator == 1
        assert abs(elapsed - index * duration) <= Fraction(1, 2_000_000)
    assert round(elapsed * 90000) == 300300


def test_explicit_unsupported_file_is_not_silently_skipped(case):
    args, paths, _, _, _, _ = case
    additional = paths[0].with_suffix(".3gp")
    additional.write_bytes(b"another explicit input")
    args.targets = [*paths, additional]
    with pytest.raises(ValueError, match="unsupported"):
        prepare_master_inputs(args)


def test_oversized_manifest_rejected_before_hashing(case, monkeypatch):
    args, _, marker, _, _, _ = case
    with marker.open("wb") as stream:
        stream.truncate(16 * 1024 * 1024 + 1)
    calculate = Mock(side_effect=AssertionError("must not hash oversized manifest"))
    monkeypatch.setattr("tubearchive.app.cli.pipeline.audio_master.fingerprint_file", calculate)
    with pytest.raises(ValueError, match=r"manifest.*size"):
        prepare_master_inputs(args)
    calculate.assert_not_called()


def test_candidate_swapped_then_restored_during_measurement_is_rejected(case, monkeypatch):
    args, _, _, _, _, _ = case
    foreign = args.output.parent / "other.mp4"
    foreign.write_bytes(b"external")

    def swap_during_measurement(candidate, **kwargs):
        saved = candidate.with_name("saved.mp4")
        # 실제 디코딩과 달리 mock은 한 파일시스템 시각 단위 안에 끝날 수 있다.
        before = max(candidate.stat().st_ctime_ns, candidate.parent.stat().st_ctime_ns)
        deadline = time.monotonic() + 2
        while foreign.stat().st_ctime_ns <= before:
            assert time.monotonic() < deadline, "filesystem timestamp did not advance"
            time.sleep(0.001)
            foreign.touch()
        candidate.rename(saved)
        foreign.rename(candidate)
        assert candidate.read_bytes() == b"external"
        candidate.rename(foreign)
        saved.rename(candidate)
        return Metrics(true_peak_dbtp=-2.2)

    monkeypatch.setattr(
        "tubearchive.app.cli.pipeline.audio_master.measure_decoded_audio", swap_during_measurement
    )
    with pytest.raises(ValueError, match="changed"):
        run_audio_master_pipeline(args)
    assert foreign.read_bytes() == b"external"
    assert not args.output.exists()
    report = json.loads(args.output.with_suffix(".audio-master.json").read_text())
    assert report["status"] == "failed"
    assert not report["audio_compliance_validated"]
