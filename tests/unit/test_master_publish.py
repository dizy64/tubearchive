"""master 공개는 기존 파일을 덮어쓰지 않고 인터럽트에도 소유 파일만 정리한다."""

from __future__ import annotations

import os

import pytest

from tubearchive.app.cli.pipeline.master_publish import Publication, output_paths


def test_success_and_existing_outputs_are_no_clobber(tmp_path):
    private = tmp_path / "private.mp4"
    private.write_bytes(b"new")
    final = tmp_path / "final.mp4"
    with Publication() as transaction:
        transaction.publish(private, final)
        transaction.commit()
    assert final.read_bytes() == b"new"
    with pytest.raises(FileExistsError), Publication() as transaction:
        transaction.publish(private, final)
    assert final.read_bytes() == b"new"


@pytest.mark.parametrize("collision", ["regular", "symlink", "same-inode"])
def test_failed_link_race_preserves_foreign_destination_and_closes_fd(
    tmp_path, monkeypatch, collision
):
    private = tmp_path / "private.mp4"
    private.write_bytes(b"new")
    final = tmp_path / "final.mp4"
    original_link = os.link
    original_open = os.open
    descriptors = []
    identities = []

    def opened(*args, **kwargs):
        descriptor = original_open(*args, **kwargs)
        descriptors.append(descriptor)
        return descriptor

    def competing_link(*args, **kwargs):
        if collision == "regular":
            final.write_bytes(b"foreign")
        elif collision == "symlink":
            final.symlink_to(private)
        else:
            original_link(*args, **kwargs)
        identities.append(final.lstat().st_ino)
        return original_link(*args, **kwargs)

    monkeypatch.setattr("tubearchive.app.cli.pipeline.master_publish.os.open", opened)
    monkeypatch.setattr("tubearchive.app.cli.pipeline.master_publish.os.link", competing_link)
    with pytest.raises(FileExistsError, match="File exists"), Publication() as transaction:
        transaction.publish(private, final)

    assert len(identities) == 1
    assert final.lstat().st_ino == identities[0]
    if collision == "symlink":
        assert final.is_symlink() and final.readlink() == private
    else:
        assert final.read_bytes() == (b"foreign" if collision == "regular" else b"new")
    assert private.read_bytes() == b"new"
    assert len(descriptors) == 1
    for descriptor in descriptors:
        with pytest.raises(OSError):
            os.fstat(descriptor)


@pytest.mark.parametrize("replacement", ["directory", "symlink"])
def test_commit_rejects_changed_parent_and_closes_publication_fd(
    tmp_path, monkeypatch, replacement
):
    private = tmp_path / "private.mp4"
    private.write_bytes(b"new")
    parent = tmp_path / "output"
    parent.mkdir()
    moved = tmp_path / "moved-output"
    foreign = tmp_path / "foreign-output"
    foreign.mkdir()
    original_open = os.open
    descriptors = []

    def opened(*args, **kwargs):
        descriptor = original_open(*args, **kwargs)
        descriptors.append(descriptor)
        return descriptor

    monkeypatch.setattr("tubearchive.app.cli.pipeline.master_publish.os.open", opened)
    with (
        pytest.raises(ValueError, match="publication directory changed"),
        Publication() as transaction,
    ):
        transaction.publish(private, parent / "final.mp4")
        parent.rename(moved)
        if replacement == "directory":
            parent.mkdir()
        else:
            parent.symlink_to(foreign, target_is_directory=True)
        (parent / "sentinel.txt").write_bytes(b"foreign")
        transaction.commit()

    assert (parent / "sentinel.txt").read_bytes() == b"foreign"
    assert list(moved.iterdir()) == []
    assert private.read_bytes() == b"new"
    assert len(descriptors) == 1
    for descriptor in descriptors:
        with pytest.raises(OSError):
            os.fstat(descriptor)


def test_registration_precedes_publication_interrupt_gap(tmp_path, monkeypatch):
    private = tmp_path / "private.mp4"
    private.write_bytes(b"new")
    final = tmp_path / "final.mp4"
    link = os.link

    def interrupt_after_link(*args, **kwargs):
        link(*args, **kwargs)
        raise KeyboardInterrupt

    monkeypatch.setattr("tubearchive.app.cli.pipeline.master_publish.os.link", interrupt_after_link)
    with pytest.raises(KeyboardInterrupt), Publication() as transaction:
        transaction.publish(private, final)
    assert not final.exists()
    assert private.read_bytes() == b"new"


def test_rollback_does_not_remove_foreign_replacement(tmp_path):
    private = tmp_path / "private.mp4"
    private.write_bytes(b"new")
    final = tmp_path / "final.mp4"
    with pytest.raises(RuntimeError), Publication() as transaction:
        transaction.publish(private, final)
        final.unlink()
        final.write_bytes(b"other")
        raise RuntimeError("after publish")
    assert final.read_bytes() == b"other"


def test_output_paths_reject_dangling_symlink_and_report_collision(tmp_path):
    final = tmp_path / "한글.mp4"
    report = tmp_path / "한글.audio-master.json"
    paths = output_paths(final, subtitle_format="srt")
    assert paths.report == report
    assert paths.subtitle == tmp_path / "한글.srt"
    report.write_text("existing")
    with pytest.raises(FileExistsError):
        output_paths(final)
    assert report.read_text() == "existing"
    report.unlink()
    final.symlink_to(tmp_path / "missing")
    with pytest.raises(FileExistsError):
        output_paths(final)


def test_parent_directory_swap_cannot_redirect_publication(tmp_path, monkeypatch):
    source = tmp_path / "private.mp4"
    source.write_bytes(b"private")
    parent = tmp_path / "output"
    parent.mkdir()
    moved = tmp_path / "original-output"
    foreign = tmp_path / "foreign"
    foreign.mkdir()
    link = os.link

    def swap_parent(*args, **kwargs):
        parent.rename(moved)
        parent.symlink_to(foreign, target_is_directory=True)
        link(*args, **kwargs)

    monkeypatch.setattr("tubearchive.app.cli.pipeline.master_publish.os.link", swap_parent)
    with pytest.raises(ValueError, match="directory changed"), Publication() as transaction:
        transaction.publish(source, parent / "final.mp4")
    assert not list(foreign.iterdir())
    assert not list(moved.iterdir())


@pytest.mark.parametrize("change", ["replace", "delete", "modify"])
def test_commit_rechecks_published_file_and_rolls_back_marker(tmp_path, change):
    source = tmp_path / "source"
    source.write_bytes(b"verified")
    report = tmp_path / "success"
    report.write_bytes(b"ok")
    video = tmp_path / "final.mp4"
    marker = tmp_path / "final.audio-master.json"

    with pytest.raises(ValueError, match="publication file changed"), Publication() as transaction:
        transaction.publish(source, video)
        transaction.publish(report, marker)
        if change != "modify":
            video.unlink()
        if change != "delete":
            video.write_bytes(b"external data")
        transaction.commit()

    assert not marker.exists()
    if change == "delete":
        assert not video.exists()
    else:
        assert video.read_bytes() == b"external data"
