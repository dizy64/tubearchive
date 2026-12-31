"""캐시 정리 대상과 GitHub 응답을 신뢰할 수 없을 때 삭제를 중단하는지 확인한다."""

import json
import runpy
import subprocess
from pathlib import Path
from unittest.mock import Mock, patch

import pytest

ROOT = Path(__file__).resolve().parents[2]


def cache(
    cache_id: int, key: str = "ffmpeg-legacy", ref: str = "refs/heads/main"
) -> dict[str, str | int]:
    return {"id": cache_id, "key": key, "ref": ref, "size_in_bytes": 1_572_864}


@pytest.fixture
def gh(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Mock:
    monkeypatch.setenv("GITHUB_REPOSITORY", "owner/repo")
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(tmp_path / "summary"))
    run = Mock()
    monkeypatch.setattr(subprocess, "run", run)
    return run


def run_maintenance(*args: str) -> None:
    script = str(ROOT / "scripts/cache_maintenance.py")
    with patch("sys.argv", [script, *args]):
        runpy.run_path(script, run_name="__main__")


def response(data: object) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess([], 0, json.dumps(data))


def pages(*entries: object) -> subprocess.CompletedProcess[str]:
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
    assert all(call.kwargs["timeout"] == 60 for call in gh.call_args_list)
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


def test_only_exact_pr_merge_ref_is_deleted_regardless_of_key(gh: Mock) -> None:
    gh.side_effect = [
        pages(
            cache(1, "ffmpeg-ubuntu22-X64-2026-11-b"),
            cache(2, "setup-uv-1-legacy"),
            cache(3, "other-tool"),
            cache(4, "ffmpeg-legacy", ref="refs/heads/topic"),
            cache(5, "setup-uv-next", ref="refs/tags/v1"),
            cache(6, ref="refs/pull/11/head"),
            cache(7, ref="refs/pull/011/merge"),
            cache(8, ref="refs/pull/11/merge/extra"),
            cache(9, ref="refs/heads/refs/pull/11/merge"),
            cache(10, "other-tool", ref="refs/pull/11/merge"),
        ),
        response([[]]),
        response({"number": 11, "state": "closed"}),
        response(None),
    ]
    run_maintenance()
    assert deleted(gh) == ["repos/owner/repo/actions/caches/10"]


def test_dry_run_checks_pr_without_deleting(
    gh: Mock, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("GITHUB_STEP_SUMMARY")
    gh.side_effect = [
        pages(cache(1, ref="refs/pull/11/merge"), cache(2, "other-tool")),
        response([[]]),
        response({"number": 11, "state": "closed"}),
    ]
    run_maintenance("--dry-run")
    assert not deleted(gh)
    assert gh.call_args_list[-1].args[0][2] == "repos/owner/repo/pulls/11"
    assert "삭제 대상 1개 (1.50 MiB)" in capsys.readouterr().out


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


@pytest.mark.parametrize(
    "invalid_pages",
    [
        [],
        [None],
        [{"total_count": 1, "actions_caches": {}}],
        [{"total_count": True, "actions_caches": [cache(1, ref="refs/pull/1/merge")]}],
        [{"total_count": 2, "actions_caches": [cache(1, ref="refs/pull/1/merge")]}],
        [
            {"total_count": 2, "actions_caches": [cache(1, ref="refs/pull/1/merge")]},
            {"total_count": 3, "actions_caches": [cache(2)]},
        ],
    ],
)
def test_invalid_cache_pages_abort_before_deletion(gh: Mock, invalid_pages: object) -> None:
    gh.side_effect = [response(invalid_pages)]
    with pytest.raises(ValueError):
        run_maintenance()
    assert not deleted(gh)


@pytest.mark.parametrize(
    "invalid",
    [
        {"id": True},
        {"id": 0},
        {"id": "2"},
        {"ref": None},
        {"size_in_bytes": -1},
        {"size_in_bytes": "1"},
    ],
)
def test_invalid_cache_aborts_before_deletion(gh: Mock, invalid: dict[str, object]) -> None:
    gh.side_effect = [pages(cache(1, ref="refs/pull/1/merge"), {**cache(2), **invalid})]
    with pytest.raises(ValueError):
        run_maintenance()
    assert not deleted(gh)


def test_delete_failure_stops_remaining_requests(gh: Mock, tmp_path: Path) -> None:
    gh.side_effect = [
        pages(*(cache(i, ref="refs/pull/11/merge") for i in (1, 2, 3))),
        response([[]]),
        response({"number": 11, "state": "closed"}),
        response(None),
        subprocess.CalledProcessError(1, "gh"),
    ]
    with pytest.raises(subprocess.CalledProcessError):
        run_maintenance()
    assert deleted(gh) == ["repos/owner/repo/actions/caches/1", "repos/owner/repo/actions/caches/2"]
    assert "삭제 확인 1개 (1.50 MiB)" in (tmp_path / "summary").read_text()


@pytest.mark.parametrize("duplicate", [1, "1"])
def test_duplicate_cache_id_across_pages_aborts_before_deletion(
    gh: Mock, duplicate: str | int
) -> None:
    other = cache(2, ref="refs/pull/1/merge")
    other["id"] = duplicate
    gh.side_effect = [
        response(
            [
                {"total_count": 2, "actions_caches": [cache(1)]},
                {"total_count": 2, "actions_caches": [other]},
            ]
        )
    ]
    with pytest.raises(ValueError):
        run_maintenance()
    assert not deleted(gh)


@pytest.mark.parametrize("open_prs", [[], [{}], [[{}]], [[{"number": "1"}]], [[{"number": True}]]])
def test_invalid_open_pr_list_aborts_before_deletion(gh: Mock, open_prs: object) -> None:
    gh.side_effect = [pages(cache(1, ref="refs/pull/1/merge")), response(open_prs)]
    with pytest.raises(ValueError):
        run_maintenance()
    assert not deleted(gh)


@pytest.mark.parametrize(
    "detail",
    [
        [],
        {"number": 2},
        {"number": 3, "state": "closed"},
        {"number": 2.0, "state": "closed"},
        {"number": 2, "state": "unknown"},
    ],
)
def test_invalid_pr_detail_aborts_before_deleting_confirmed_closed_pr(
    gh: Mock, detail: object
) -> None:
    gh.side_effect = [
        pages(cache(1, ref="refs/pull/1/merge"), cache(2, ref="refs/pull/2/merge")),
        response([[]]),
        response({"number": 1, "state": "closed"}),
        response(detail),
    ]
    with pytest.raises(ValueError):
        run_maintenance()
    assert not deleted(gh)
