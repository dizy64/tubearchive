"""master 공개는 기존 파일을 덮어쓰지 않고 인터럽트에도 소유 파일만 정리한다."""

from __future__ import annotations

import os
from contextlib import ExitStack

import pytest

from tubearchive.app.cli.pipeline.master_publish import Publication, output_paths
from tubearchive.app.cli.pipeline.master_staging import MasterStaging


@pytest.fixture
def stage():
    with ExitStack() as stack:

        def create(parent):
            staging = stack.enter_context(MasterStaging(parent))
            private = staging.write_text("private.mp4", "new", encoding="ascii")
            return staging, private

        yield create


def test_success_and_existing_outputs_are_no_clobber(tmp_path, stage):
    staging, private = stage(tmp_path)
    final = tmp_path / "final.mp4"
    with Publication(staging) as transaction:
        transaction.publish(private, final)
        transaction.commit()
    assert final.read_bytes() == b"new"
    with pytest.raises(FileExistsError), Publication(staging) as transaction:
        transaction.publish(private, final)
    assert final.read_bytes() == b"new"


@pytest.mark.parametrize("collision", ["regular", "symlink", "same-inode"])
def test_failed_link_race_preserves_foreign_destination_and_closes_fd(
    tmp_path, monkeypatch, collision, stage
):
    staging, private = stage(tmp_path)
    final = tmp_path / "final.mp4"
    original_link = os.link
    original_dup = os.dup
    descriptors = []
    identities = []

    def opened(*args, **kwargs):
        descriptor = original_dup(*args, **kwargs)
        descriptors.append(descriptor)
        return descriptor

    def competing_link(*args, **kwargs):
        if args[1] != final.name:
            return original_link(*args, **kwargs)
        if collision == "regular":
            final.write_bytes(b"foreign")
        elif collision == "symlink":
            final.symlink_to(private)
        else:
            original_link(*args, **kwargs)
        identities.append(final.lstat().st_ino)
        return original_link(*args, **kwargs)

    monkeypatch.setattr("tubearchive.app.cli.pipeline.master_publish.os.dup", opened)
    monkeypatch.setattr("tubearchive.app.cli.pipeline.master_publish.os.link", competing_link)
    with pytest.raises(FileExistsError, match="File exists"), Publication(staging) as transaction:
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
    tmp_path, monkeypatch, replacement, stage
):
    parent = tmp_path / "output"
    parent.mkdir()
    staging, private = stage(parent)
    moved = tmp_path / "moved-output"
    foreign = tmp_path / "foreign-output"
    foreign.mkdir()
    original_dup = os.dup
    descriptors = []

    def opened(*args, **kwargs):
        descriptor = original_dup(*args, **kwargs)
        descriptors.append(descriptor)
        return descriptor

    monkeypatch.setattr("tubearchive.app.cli.pipeline.master_publish.os.dup", opened)
    with (
        pytest.raises(ValueError, match="publication directory changed"),
        Publication(staging) as transaction,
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
    assert (moved / staging.name / private.name).read_bytes() == b"new"
    staging.cleanup()
    assert list(moved.iterdir()) == []
    assert len(descriptors) == 1
    for descriptor in descriptors:
        with pytest.raises(OSError):
            os.fstat(descriptor)


def test_registration_precedes_publication_interrupt_gap(tmp_path, monkeypatch, stage):
    staging, private = stage(tmp_path)
    final = tmp_path / "final.mp4"
    link = os.link

    def interrupt_after_link(*args, **kwargs):
        link(*args, **kwargs)
        if args[1] == final.name:
            raise KeyboardInterrupt

    monkeypatch.setattr("tubearchive.app.cli.pipeline.master_publish.os.link", interrupt_after_link)
    with pytest.raises(KeyboardInterrupt), Publication(staging) as transaction:
        transaction.publish(private, final)
    assert not final.exists()
    assert private.read_bytes() == b"new"


def test_rollback_does_not_remove_foreign_replacement(tmp_path, stage):
    staging, private = stage(tmp_path)
    final = tmp_path / "final.mp4"
    with pytest.raises(RuntimeError), Publication(staging) as transaction:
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


def test_parent_directory_swap_cannot_redirect_publication(tmp_path, monkeypatch, stage):
    parent = tmp_path / "output"
    parent.mkdir()
    staging, source = stage(parent)
    moved = tmp_path / "original-output"
    foreign = tmp_path / "foreign"
    foreign.mkdir()
    link = os.link

    def swap_parent(*args, **kwargs):
        if args[1] != "final.mp4":
            return link(*args, **kwargs)
        parent.rename(moved)
        parent.symlink_to(foreign, target_is_directory=True)
        link(*args, **kwargs)

    monkeypatch.setattr("tubearchive.app.cli.pipeline.master_publish.os.link", swap_parent)
    with pytest.raises(ValueError, match="directory changed"), Publication(staging) as transaction:
        transaction.publish(source, parent / "final.mp4")
    assert not list(foreign.iterdir())
    staging.cleanup()
    assert not list(moved.iterdir())


@pytest.mark.parametrize("change", ["replace", "delete", "modify"])
def test_commit_rechecks_published_file_and_rolls_back_marker(tmp_path, change, stage):
    staging, source = stage(tmp_path)
    report = staging.write_text("success", "ok", encoding="ascii")
    video = tmp_path / "final.mp4"
    marker = tmp_path / "final.audio-master.json"

    with (
        pytest.raises(ValueError, match="publication file changed"),
        Publication(staging) as transaction,
    ):
        transaction.publish(source, video)
        transaction.publish(report, marker)
        staging.cleanup()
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


def test_replaced_source_is_never_published(tmp_path):
    with pytest.raises(OSError, match="cleanup was incomplete"), MasterStaging(tmp_path) as staging:
        original = staging.write_text("private.mp4", "verified", encoding="ascii")
        foreign = tmp_path / "foreign"
        foreign.write_bytes(b"replacement")
        foreign.replace(original)
        final = tmp_path / "final.mp4"
        with pytest.raises(ValueError, match="source changed"), Publication(staging) as transaction:
            transaction.publish(original, final)
        assert not final.exists()
    assert original.read_bytes() == b"replacement"


@pytest.mark.parametrize("kind", ["video", "marker"])
def test_link_time_source_replacement_cannot_leave_a_foreign_result(tmp_path, monkeypatch, kind):
    name = "candidate.mp4" if kind == "video" else "success.json"
    final = tmp_path / ("final.mp4" if kind == "video" else "final.audio-master.json")
    link = os.link
    replacement = tmp_path / "replacement"
    replacement.write_bytes(b"foreign")
    with pytest.raises(OSError, match="cleanup was incomplete"), MasterStaging(tmp_path) as staging:
        source = staging.write_text(name, "trusted", encoding="ascii")

        def change_source(src, dst, **kwargs):
            if dst == final.name:
                replacement.replace(source)
            link(src, dst, **kwargs)

        monkeypatch.setattr(os, "link", change_source)
        with pytest.raises(ValueError, match="changed"), Publication(staging) as publication:
            publication.publish(source, final)
        assert not final.exists()
    assert source.read_bytes() == b"foreign"
    assert not final.exists()


@pytest.mark.parametrize("final_name", ["final.mp4", "final.audio-master.json"])
@pytest.mark.parametrize("replace_destination", [False, True])
def test_last_link_rolls_back_only_its_alias_if_private_file_changes(
    tmp_path, monkeypatch, final_name, replace_destination
):
    final = tmp_path / final_name
    link = os.link
    replacement = tmp_path / "replacement"
    replacement.write_bytes(b"private replacement")
    moved = tmp_path / "saved"
    with pytest.raises(OSError, match="cleanup was incomplete"), MasterStaging(tmp_path) as staging:
        source = staging.write_text("original", "trusted", encoding="ascii")

        def change_at_link(src, dst, **kwargs):
            if dst == final.name:
                source.rename(moved)
                replacement.replace(source)
            link(src, dst, **kwargs)
            if dst == final.name and replace_destination:
                final.unlink()
                final.write_bytes(b"separate external result")

        monkeypatch.setattr(os, "link", change_at_link)
        with pytest.raises(ValueError, match="changed"), Publication(staging) as publication:
            publication.publish(source, final)
    assert source.read_bytes() == b"private replacement"
    assert moved.read_bytes() == b"trusted"
    if replace_destination:
        assert final.read_bytes() == b"separate external result"
    else:
        assert not final.exists()


@pytest.mark.parametrize("final_name", ["final.mp4", "final.audio-master.json"])
def test_external_hardlinks_after_publication_are_not_adopted(tmp_path, monkeypatch, final_name):
    final = tmp_path / final_name
    link = os.link
    with pytest.raises(OSError, match="cleanup was incomplete"), MasterStaging(tmp_path) as staging:
        source = staging.write_text("original", "trusted", encoding="ascii")

        def replace_after_link(src, dst, **kwargs):
            link(src, dst, **kwargs)
            if dst == final.name:
                final.unlink()
                final.write_bytes(b"external")
                source.unlink()
                link(final, source)

        monkeypatch.setattr(os, "link", replace_after_link)
        with pytest.raises(ValueError, match="changed"), Publication(staging) as publication:
            publication.publish(source, final)
    assert source.read_bytes() == b"external"
    assert final.read_bytes() == b"external" and source.samefile(final)


@pytest.mark.parametrize("interrupt", [False, True])
def test_renamed_source_links_only_the_verified_inode(tmp_path, monkeypatch, interrupt):
    link = os.link
    final = tmp_path / "final.mp4"
    moved = tmp_path / "saved"
    observed = []
    with pytest.raises(OSError, match="cleanup was incomplete"), MasterStaging(tmp_path) as staging:
        source = staging.write_text("candidate.mp4", "trusted", encoding="ascii")

        def rename_before_link(src, dst, **kwargs):
            if dst == final.name:
                source.rename(moved)
                source.write_bytes(b"external")
            link(src, dst, **kwargs)
            if dst == final.name:
                observed.append(final.read_bytes())
                if interrupt:
                    raise KeyboardInterrupt

        monkeypatch.setattr(os, "link", rename_before_link)
        error = KeyboardInterrupt if interrupt else ValueError
        with pytest.raises(error), Publication(staging) as publication:
            publication.publish(source, final)
    assert source.read_bytes() == b"external"
    assert observed == [b"trusted"]
    assert not final.exists()
    assert moved.read_bytes() == b"trusted"


def test_unavailable_file_reference_cannot_fall_back_to_filename(tmp_path, monkeypatch, stage):
    staging, source = stage(tmp_path)
    final = tmp_path / "final.mp4"
    original = os.stat

    def unavailable(path, *args, **kwargs):
        if str(path).startswith(("/.vol/", "/proc/self/fd/")):
            raise FileNotFoundError("no stable file reference")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(os, "stat", unavailable)
    with (
        pytest.raises(FileNotFoundError, match="stable file reference"),
        Publication(staging) as tx,
    ):
        tx.publish(source, final)
    assert not final.exists()
    assert source.read_bytes() == b"new"


@pytest.mark.parametrize("final_name", ["final.mp4", "final.audio-master.json"])
def test_change_during_fsync_does_not_publish_modified_contents(tmp_path, monkeypatch, final_name):
    final = tmp_path / final_name
    sync = os.fsync
    with pytest.raises(OSError, match="cleanup was incomplete"), MasterStaging(tmp_path) as staging:
        source = staging.write_text("original", "trusted", encoding="ascii")

        def edit_after_sync(fd):
            sync(fd)
            if os.path.samestat(os.fstat(fd), source.stat()):
                with source.open("ab") as stream:
                    stream.write(b" changed")

        monkeypatch.setattr(os, "fsync", edit_after_sync)
        with pytest.raises(ValueError, match="changed"), Publication(staging) as publication:
            publication.publish(source, final)
    assert source.read_bytes() == b"trusted changed"
    assert not final.exists()


def test_missing_parent_after_link_reports_directory_change(tmp_path, monkeypatch, stage):
    parent = tmp_path / "parent"
    moved = tmp_path / "moved"
    parent.mkdir()
    staging, source = stage(parent)
    link = os.link

    def move_parent(*args, **kwargs):
        link(*args, **kwargs)
        parent.rename(moved)

    monkeypatch.setattr(os, "link", move_parent)
    with pytest.raises(ValueError, match="directory changed"), Publication(staging) as publication:
        publication.publish(source, parent / "final.mp4")
    assert not (moved / "final.mp4").exists()
