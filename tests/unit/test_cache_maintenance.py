"""캐시 정리 정책과 CI에서 실제로 복원하는 키의 일치 여부를 확인한다."""

import json
import re
import runpy
import subprocess
from pathlib import Path
from unittest.mock import Mock

import pytest

ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS = ROOT / ".github/workflows"
FFMPEG = "ffmpeg-ubuntu24-X64-"
MAC_FFMPEG = "ffmpeg-full-macos26-ARM64-"
UV = "setup-uv-2-x86_64-unknown-linux-gnu-ubuntu-24.04-unknown-"
LATEST_UV = "setup-uv-2-x86_64-unknown-linux-gnu-ubuntu-26.04-unknown-"
MAC_UV = "setup-uv-2-aarch64-apple-darwin-macos-16-unknown-"
MAIN = "refs/heads/main"


def cache(
    cache_id: int,
    key: str = "old",
    ref: str = MAIN,
    *,
    accessed: str = "2026-12-10T00:00:00Z",
    created: str = "2026-12-01T00:00:00Z",
) -> dict[str, str | int]:
    return {
        "id": cache_id,
        "key": key,
        "ref": ref,
        "last_accessed_at": accessed,
        "created_at": created,
        "size_in_bytes": 1_572_864,
    }


@pytest.fixture
def gh(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Mock:
    monkeypatch.setenv("GITHUB_REPOSITORY", "owner/repo")
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(tmp_path / "summary"))
    monkeypatch.setenv("LINUX_FFMPEG_PREFIX", FFMPEG)
    monkeypatch.setenv("MACOS_FFMPEG_PREFIX", MAC_FFMPEG)
    monkeypatch.setenv("LINUX_UV_KEY", UV + "a" * 64)
    monkeypatch.setenv("LATEST_UV_KEY", LATEST_UV + "a" * 64)
    monkeypatch.setenv("MACOS_UV_KEY", MAC_UV + "a" * 64)
    run = Mock()
    monkeypatch.setattr(subprocess, "run", run)
    return run


def run_maintenance() -> None:
    runpy.run_path(str(ROOT / "scripts/cache_maintenance.py"), run_name="__main__")


def response(data: object) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess([], 0, json.dumps(data))


def pages(*entries: dict[str, str | int]) -> subprocess.CompletedProcess[str]:
    return response([{"total_count": len(entries), "actions_caches": entries}])


def deleted(gh: Mock) -> list[str]:
    return [call.args[0][2] for call in gh.call_args_list if "DELETE" in call.args[0]]


def test_only_closed_pr_caches_deleted_across_pages(gh: Mock, tmp_path: Path) -> None:
    gh.side_effect = [
        response(
            [
                {
                    "total_count": 5,
                    "actions_caches": [
                        cache(1, ref="refs/pull/11/merge"),
                        cache(2, ref="refs/pull/12/merge"),
                    ],
                },
                {
                    "total_count": 5,
                    "actions_caches": [
                        cache(3, ref="refs/pull/11/merge"),
                        cache(4, ref="refs/pull/13/merge"),
                        cache(5, ref="refs/pull/12/merge"),
                    ],
                },
            ]
        ),
        response([[], [{"number": 12}]]),
        response({"number": 11, "state": "closed"}),
        response({"number": 13, "state": "open"}),
        response(None),
        response(None),
    ]
    run_maintenance()
    commands = [call.args[0] for call in gh.call_args_list]
    assert all(cmd[:2] == ["gh", "api"] for cmd in commands)
    assert all("--paginate" in cmd and "--slurp" in cmd for cmd in commands[:2])
    assert commands[0][2].startswith("repos/owner/repo/actions/caches?")
    assert "repos/owner/repo/pulls?state=open" in commands[1][2]
    assert [cmd[2] for cmd in commands[2:4]] == [
        "repos/owner/repo/pulls/11",
        "repos/owner/repo/pulls/13",
    ]
    assert deleted(gh) == ["repos/owner/repo/actions/caches/1", "repos/owner/repo/actions/caches/3"]
    summary = (tmp_path / "summary").read_text()
    assert "유지 3개 (4.50 MiB)" in summary
    assert "삭제 2개 (3.00 MiB)" in summary


def test_keep_most_recent_access_even_after_rollback(gh: Mock) -> None:
    gh.side_effect = [
        pages(
            cache(1, FFMPEG + "2026-11-old", accessed="2026-12-10T00:00:00.123456Z"),
            cache(2, FFMPEG + "2026-12-new", created="2026-12-09T00:00:00Z"),
        ),
        response([[]]),
        response(None),
    ]
    run_maintenance()
    assert deleted(gh) == ["repos/owner/repo/actions/caches/2"]


def test_break_access_ties_by_creation_then_id(gh: Mock) -> None:
    gh.side_effect = [
        pages(
            cache(4, UV + "a", created="2026-12-02T01:00:00Z"),
            cache(5, UV + "b"),
            cache(3, UV + "c", created="2026-12-02T01:00:00Z"),
        ),
        response([[]]),
        response(None),
        response(None),
    ]
    run_maintenance()
    assert sorted(deleted(gh)) == [
        "repos/owner/repo/actions/caches/3",
        "repos/owner/repo/actions/caches/5",
    ]


def test_only_obsolete_main_prefixes_deleted(gh: Mock) -> None:
    gh.side_effect = [
        pages(
            cache(1, FFMPEG + "2026-12-a"),
            cache(2, MAC_FFMPEG + "2026-12-b"),
            cache(3, UV + "a"),
            cache(4, LATEST_UV + "a"),
            cache(5, MAC_UV + "a"),
            cache(6, "setup-uv-1-legacy"),
            cache(7, "ffmpeg-ubuntu22-X64-2026-11-b"),
            cache(8, ref="refs/heads/topic"),
            cache(9, ref="refs/tags/v1"),
            cache(10, ref="refs/pull/123/head"),
        ),
        response([[]]),
        response(None),
        response(None),
    ]
    run_maintenance()
    assert deleted(gh) == ["repos/owner/repo/actions/caches/6", "repos/owner/repo/actions/caches/7"]


def test_missing_macos_outputs_do_not_make_macos_caches_obsolete(
    gh: Mock, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MACOS_FFMPEG_PREFIX", "")
    monkeypatch.setenv("MACOS_UV_KEY", "")
    gh.side_effect = [
        pages(cache(1, MAC_FFMPEG + "2026-12-a"), cache(2, MAC_UV + "a"), cache(3)),
        response([[]]),
        response(None),
    ]
    run_maintenance()
    assert deleted(gh) == ["repos/owner/repo/actions/caches/3"]


@pytest.mark.parametrize("failed_lookup", range(4))
def test_lookup_failure_aborts_before_any_deletion(gh: Mock, failed_lookup: int) -> None:
    lookups = [
        pages(cache(1), cache(2, ref="refs/pull/3/merge"), cache(3, ref="refs/pull/4/merge")),
        response([[]]),
        response({"number": 3, "state": "closed"}),
    ]
    gh.side_effect = [*lookups[:failed_lookup], subprocess.CalledProcessError(1, "gh")]
    with pytest.raises(subprocess.CalledProcessError):
        run_maintenance()
    assert not deleted(gh)
    assert all(call.kwargs["check"] for call in gh.call_args_list)


def test_incomplete_cache_list_aborts_before_deletion(gh: Mock) -> None:
    gh.side_effect = [response([{"total_count": 2, "actions_caches": [cache(1)]}])]
    with pytest.raises(ValueError):
        run_maintenance()
    assert not deleted(gh)


@pytest.mark.parametrize("field", ["LINUX_FFMPEG_PREFIX", "LINUX_UV_KEY", "LATEST_UV_KEY"])
def test_missing_required_output_aborts_before_deletion(
    field: str, gh: Mock, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(field, "")
    gh.side_effect = [pages(cache(1)), response([[]])]
    with pytest.raises(ValueError):
        run_maintenance()
    assert not deleted(gh)


def test_delete_failure_stops_remaining_requests(gh: Mock, tmp_path: Path) -> None:
    gh.side_effect = [
        pages(cache(1), cache(2), cache(3)),
        response([[]]),
        response(None),
        subprocess.CalledProcessError(1, "gh"),
    ]
    with pytest.raises(subprocess.CalledProcessError):
        run_maintenance()
    assert deleted(gh) == ["repos/owner/repo/actions/caches/1", "repos/owner/repo/actions/caches/2"]
    assert "삭제 확인 1개 (1.50 MiB)" in (tmp_path / "summary").read_text()


def job(workflow: str, name: str) -> str:
    text = (WORKFLOWS / workflow).read_text()
    body = text.split(f"\n  {name}:\n", 1)[1]
    return re.split(r"^  [\w-]+:", body, maxsplit=1, flags=re.MULTILINE)[0]


@pytest.mark.parametrize(
    ("ci_name", "keep_name"),
    [
        ("e2e-test", "keep-alive-linux"),
        ("e2e-macos-smoke", "keep-alive-macos"),
        ("unit-test", "keep-alive-ubuntu-latest"),
        ("ruff-lint", "keep-alive-ubuntu-latest"),
        ("ruff-format", "keep-alive-ubuntu-latest"),
        ("mypy", "keep-alive-ubuntu-latest"),
    ],
)
def test_keep_alive_matches_ci(ci_name: str, keep_name: str) -> None:
    ci = job("ci.yml", ci_name)
    keep = job("cache-maintenance.yml", keep_name)
    lines = {line.strip() for line in keep.splitlines()}
    for field in ("runs-on", "uses: astral-sh/setup-uv@", "version:", "enable-cache:"):
        expected = next(line.strip() for line in ci.splitlines() if field in line)
        assert expected in lines
    assert "save-cache: false" in lines
    if "actions/cache@" in ci:
        for field in ("prefix=ffmpeg-", "uses: actions/cache@", "path:", "key: "):
            expected = next(line.strip() for line in ci.splitlines() if field in line)
            expected = expected.removeprefix("run: ").replace(
                "actions/cache@", "actions/cache/restore@"
            )
            assert expected in lines
        assert "restore-keys: ${{ steps.ffmpeg-key.outputs.restore-prefix }}" in lines
        prefix = next(line for line in lines if line.startswith('echo "prefix='))
        assert (
            prefix.replace("prefix=", "restore-prefix=").replace("$(date -u +%Y-%m)", "") in lines
        )


def test_only_purge_can_write_and_actions_are_pinned() -> None:
    workflow = (WORKFLOWS / "cache-maintenance.yml").read_text()
    actions = re.findall(r"uses: (\S+)", workflow)
    assert actions and all(re.fullmatch(r"[\w/-]+@[a-f0-9]{40}", action) for action in actions)
    assert workflow.count("actions: write") == 1
    assert "actions: write" in job("cache-maintenance.yml", "purge")
