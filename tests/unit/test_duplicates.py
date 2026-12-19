"""영상 지문과 건너뛰기 조건 검증."""

from dataclasses import replace

import pytest

from tubearchive.domain.media.fingerprint import Fingerprint, frame_hash


def sample() -> Fingerprint:
    return Fingerprint(
        duration_ms=4000,
        hashes=(15, 240, 15, 240, 15),
        colors=bytes([50, 100, 150] * 5),
        streams=("a" * 64, "b" * 64),
    )


def test_fingerprint_round_trip() -> None:
    fp = sample()
    assert Fingerprint.parse(fp.serialize()) == fp
    assert fp.similarity(fp) == 1
    assert fp.can_skip(fp)


@pytest.mark.parametrize("text", ["", "old:1", "1:inf", "a" * 10000])
def test_unknown_or_malformed_fingerprint_is_ignored(text: str) -> None:
    assert Fingerprint.parse(text) is None


def test_bad_field_in_saved_fingerprint_is_ignored() -> None:
    assert Fingerprint.parse(sample().serialize()[:-1] + "z") is None


def test_poorly_sampled_frame_is_rejected() -> None:
    with pytest.raises(ValueError):
        frame_hash(bytes(3))


def test_same_gray_scene_with_other_audio_is_not_skippable() -> None:
    fp = sample()
    dubbed = replace(fp, streams=("a" * 64, "c" * 64))
    assert fp.similarity(dubbed) == 1
    assert not fp.can_skip(dubbed)


def test_visual_hash_matches_recoded_motion() -> None:
    fp = sample()
    recoded = replace(fp, hashes=(14, 240, 15, 241, 15), streams=("f" * 64, "b" * 64))
    assert 0.95 <= fp.similarity(recoded) < 1
    assert fp.can_skip(recoded)


def test_static_scenes_need_matching_packets() -> None:
    fp = replace(sample(), hashes=(15,) * 5)
    assert fp.can_skip(fp)
    assert not fp.can_skip(replace(fp, streams=("f" * 64, "b" * 64)))


def test_different_colors_do_not_match_uniform_images() -> None:
    fp = sample()
    assert fp.similarity(replace(fp, colors=bytes([255] * 15))) < 0.95


def test_short_clip_is_not_a_copy_of_a_longer_clip() -> None:
    fp = sample()
    assert fp.similarity(replace(fp, duration_ms=5000)) == 0
