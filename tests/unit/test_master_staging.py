"""생성 파일과 directory fd의 소유·오류 수명을 작은 임시 파일로 검증한다."""

from __future__ import annotations

import os

import pytest

from tubearchive.app.cli.pipeline.master_staging import MasterStaging


def test_owned_output_remove_and_reuse_then_cleanup(tmp_path):
    """명시 생성 파일은 완료 inode만 지우고 재시도 이름을 재사용한다."""
    with MasterStaging(tmp_path) as staging:
        assert staging.path.stat().st_mode & 0o777 == 0o700
        with staging.output("candidate.mp4") as (output, _):
            output.write_bytes(b"first")
        staging.remove(output.name)
        with staging.output("candidate.mp4") as (output, _):
            output.write_bytes(b"second")
        staging.cleanup()
        with pytest.raises(ValueError, match="already closed"):
            staging.assert_location()
    assert not list(tmp_path.iterdir())


def test_exclusive_text_writer_uses_private_fd_and_cleans_owned_file(tmp_path, monkeypatch):
    original = os.open
    calls = []

    def opened(path, flags, *args, **kwargs):
        descriptor = original(path, flags, *args, **kwargs)
        if path == "video.ffconcat":
            calls.append((flags, args, kwargs, descriptor))
        return descriptor

    monkeypatch.setattr("tubearchive.app.cli.pipeline.master_staging.os.open", opened)
    with MasterStaging(tmp_path) as staging:
        output = staging.write_text("video.ffconcat", "ffconcat version 1.0\n", encoding="ascii")
        assert output.read_text(encoding="ascii") == "ffconcat version 1.0\n"
        assert len(calls) == 1
        flags, arguments, keywords, descriptor = calls[0]
        assert flags & (os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW) == (
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
        )
        assert arguments == (0o600,) and keywords == {"dir_fd": staging.directory_fd}
        with pytest.raises(OSError):
            os.fstat(descriptor)
    assert not list(tmp_path.iterdir())


def test_exclusive_text_collision_is_not_adopted_or_deleted(tmp_path, monkeypatch):
    original = os.open
    sentinel = None

    def raced(path, flags, *args, **kwargs):
        nonlocal sentinel
        if path == "video.ffconcat":
            sentinel = staging.path / path
            sentinel.write_bytes(b"foreign")
        return original(path, flags, *args, **kwargs)

    with pytest.raises(OSError, match="cleanup was incomplete"), MasterStaging(tmp_path) as staging:
        monkeypatch.setattr("tubearchive.app.cli.pipeline.master_staging.os.open", raced)
        with pytest.raises(FileExistsError):
            staging.write_text("video.ffconcat", "do not overwrite", encoding="ascii")
    assert sentinel is not None and sentinel.read_bytes() == b"foreign"
    assert staging.directory_fd == staging.parent_fd == -1


def test_text_encoding_failure_closes_fd_and_cleans_created_file(tmp_path, monkeypatch):
    original = os.open
    descriptors = []

    def opened(path, flags, *args, **kwargs):
        descriptor = original(path, flags, *args, **kwargs)
        if path == "video.ffconcat":
            descriptors.append(descriptor)
        return descriptor

    monkeypatch.setattr("tubearchive.app.cli.pipeline.master_staging.os.open", opened)
    with pytest.raises(UnicodeEncodeError), MasterStaging(tmp_path) as staging:
        staging.write_text("video.ffconcat", "한글", encoding="ascii")
    assert len(descriptors) == 1
    with pytest.raises(OSError):
        os.fstat(descriptors[0])
    assert not list(tmp_path.iterdir())


def test_partial_failed_output_is_owned_but_absent_output_needs_no_cleanup(tmp_path):
    """renderer 실패 직후의 부분 파일도 캡처하고 미생성 출력은 정리하지 않는다."""
    with MasterStaging(tmp_path) as staging:
        with (
            pytest.raises(RuntimeError, match="render failed"),
            staging.output("partial") as (output, _),
        ):
            output.write_bytes(b"partial")
            raise RuntimeError("render failed")
        with staging.output("absent"):
            pass
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("name", ["", ".", "..", "../foreign", "/absolute", "nested/file"])
def test_non_flat_output_name_is_rejected(tmp_path, name):
    """상대 탈출·절대·중첩 이름을 생성 전에 거부한다."""
    with (
        MasterStaging(tmp_path) as staging,
        pytest.raises(ValueError, match="flat filename"),
        staging.output(name),
    ):
        pytest.fail("invalid output must not be yielded")


def test_existing_and_duplicate_output_declarations_preserve_file(tmp_path):
    """선언 중복과 기존 파일 충돌은 해당 파일을 수정하지 않는다."""
    with MasterStaging(tmp_path) as staging:
        with staging.output("owned") as (output, _):
            output.write_bytes(b"original")
        with pytest.raises(FileExistsError, match="already declared"), staging.output("owned"):
            pytest.fail("duplicate output")
        assert output.read_bytes() == b"original"
        foreign = staging.path / "foreign"
        foreign.write_bytes(b"user")
        with pytest.raises(FileExistsError, match="already exists"), staging.output("foreign"):
            pytest.fail("existing output")
        assert foreign.read_bytes() == b"user"
        foreign.unlink()  # This test created and owns the sentinel.


@pytest.mark.parametrize("change", ["bytes", "symlink", "directory"])
def test_changed_completed_output_is_preserved(tmp_path, change):
    """완성 후 내용·타입이 바뀐 파일은 remove와 cleanup 모두 보존한다."""
    staging = MasterStaging(tmp_path).__enter__()
    with staging.output("owned") as (output, _):
        output.write_bytes(b"original")
    if change == "bytes":
        output.write_bytes(b"foreign modified contents")
    else:
        output.unlink()
        if change == "symlink":
            output.symlink_to(tmp_path / "missing-target")
        else:
            output.mkdir()
    with pytest.raises(OSError, match="foreign file preserved"):
        staging.remove("owned")
    with pytest.raises(OSError, match="cleanup was incomplete"):
        staging.cleanup()
    assert os.path.lexists(output)
    assert staging.parent_fd == staging.directory_fd == -1


def test_unknown_remove_is_rejected(tmp_path):
    """선언하지 않은 이름은 삭제 API에 전달할 수 없다."""
    with MasterStaging(tmp_path) as staging, pytest.raises(ValueError, match="not owned"):
        staging.remove("foreign")


def test_generated_symlink_is_not_adopted(tmp_path):
    """생성 경계에서 반환한 symlink는 소유 파일로 채택하지 않는다."""
    staging = MasterStaging(tmp_path).__enter__()
    with pytest.raises(OSError, match="not a regular file"), staging.output("owned") as (output, _):
        output.unlink()
        output.symlink_to(tmp_path / "missing")
    with pytest.raises(OSError, match="cleanup was incomplete"):
        staging.cleanup()
    assert output.is_symlink()


def test_creation_collision_has_bounded_attempts_and_preserves_existing(tmp_path, monkeypatch):
    """private 이름 충돌을 열 번 시도하고 기존 파일을 보존한다."""
    monkeypatch.setattr(
        "tubearchive.app.cli.pipeline.master_staging.secrets.token_hex", lambda n: "x"
    )
    existing = tmp_path / ".audio-master-x"
    existing.write_bytes(b"user")
    staging = MasterStaging(tmp_path)
    with pytest.raises(FileExistsError, match="cannot allocate"):
        staging.__enter__()
    assert existing.read_bytes() == b"user" and staging.parent_fd == -1


def test_creation_open_error_removes_only_created_directory(tmp_path, monkeypatch):
    """child open 실패 시 방금 만든 빈 디렉터리만 회수한다."""
    original = os.open

    def fail_child(path, flags, **kwargs):
        if "dir_fd" in kwargs:
            raise PermissionError("child open denied")
        return original(path, flags, **kwargs)

    monkeypatch.setattr("tubearchive.app.cli.pipeline.master_staging.os.open", fail_child)
    with pytest.raises(PermissionError, match="child open denied"):
        MasterStaging(tmp_path).__enter__()
    assert not list(tmp_path.iterdir())


def test_creation_identity_race_does_not_clean_foreign_open_descriptor(tmp_path, monkeypatch):
    """생성 inode와 다른 fd가 반환되면 외부 디렉터리를 정리하지 않는다."""
    foreign = tmp_path / "foreign"
    foreign.mkdir()
    sentinel = foreign / "user"
    sentinel.write_bytes(b"user")
    original = os.open

    def swap_child(path, flags, **kwargs):
        if "dir_fd" in kwargs:
            return original(foreign, flags)
        return original(path, flags, **kwargs)

    monkeypatch.setattr("tubearchive.app.cli.pipeline.master_staging.os.open", swap_child)
    with pytest.raises(ValueError, match="changed during creation"):
        MasterStaging(tmp_path).__enter__()
    assert sentinel.read_bytes() == b"user"
    assert list(tmp_path.iterdir()) == [foreign]


def test_staging_identity_replacement_preserves_foreign_and_reports_residual(tmp_path):
    """staging 자체가 rename되면 동명 외부 디렉터리를 보존하고 잔존을 숨기지 않는다."""
    staging = MasterStaging(tmp_path).__enter__()
    with staging.output("owned") as (output, _):
        output.write_bytes(b"generated")
    moved = tmp_path / "moved"
    staging.path.rename(moved)
    staging.path.mkdir()
    sentinel = staging.path / "foreign"
    sentinel.write_bytes(b"user")
    with pytest.raises(ValueError, match="staging directory changed"):
        staging.assert_location()
    with pytest.raises(OSError, match="cleanup was incomplete"):
        staging.cleanup()
    assert sentinel.read_bytes() == b"user" and not list(moved.iterdir())


def test_staging_renamed_outside_parent_reports_residual_directory(tmp_path):
    """staging 자체가 소유 부모 밖으로 옮겨져도 열린 파일만 회수하고 잔존을 보고한다."""
    parent = tmp_path / "parent"
    parent.mkdir()
    staging = MasterStaging(parent).__enter__()
    with staging.output("owned") as (output, _):
        output.write_bytes(b"generated")
    moved = tmp_path / "moved"
    staging.path.rename(moved)
    with pytest.raises(OSError, match="cleanup was incomplete"):
        staging.cleanup()
    assert not list(moved.iterdir()) and not list(parent.iterdir())


def test_output_replaced_before_writer_exits_is_never_adopted(tmp_path):
    with pytest.raises(OSError, match="cleanup was incomplete"), MasterStaging(tmp_path) as stage:
        other = stage.path / "candidate.mp4"
        with pytest.raises(OSError, match="changed"), stage.output(other.name):
            replacement = tmp_path / "external"
            replacement.write_bytes(b"foreign data")
            replacement.replace(other)
    assert other.read_bytes() == b"foreign data"
