"""CI의 캐시 사용 단계와 유지보수 워크플로의 복원·정리 조건을 대조한다."""

import re
import subprocess
from itertools import pairwise
from pathlib import Path
from textwrap import dedent
from typing import Any

import pytest

WORKFLOWS = Path(__file__).resolve().parents[2] / ".github/workflows"
LINUX = "keep-alive-linux"
LATEST = "keep-alive-ubuntu-latest"
MACOS = "keep-alive-macos"
RESTORES = (LINUX, LATEST, MACOS)
CI_RESTORES = {
    "e2e-test": LINUX,
    "e2e-macos-smoke": MACOS,
    "unit-test": LATEST,
    "ruff-lint": LATEST,
    "ruff-format": LATEST,
    "mypy": LATEST,
    "security-audit": LATEST,
}
AFTER_CHECKOUT = "${{ !cancelled() && steps.checkout.outcome == 'success' }}"


def scalar(value: str) -> object:
    value = value.split(" #", 1)[0].strip()
    if value == "{}":
        return {}
    if value.startswith("[") and value.endswith("]"):
        return [scalar(item) for item in value[1:-1].split(",")]
    if value.startswith(("'", '"')):
        assert value[-1] == value[0]
        return value[1:-1]
    if value.isdecimal():
        return int(value)
    return {"true": True, "false": False, "": None}.get(value, value)


def parse_block(lines: list[str]) -> Any:
    """두 워크플로에서 쓰는 들여쓰기 기반 매핑, 매핑 목록과 여러 줄 값을 읽는다."""
    starts = [i for i, line in enumerate(lines) if not line.startswith(" ")]
    assert starts[0] == 0
    entries = [lines[i:j] for i, j in pairwise([*starts, len(lines)])]
    if lines[0].startswith("- "):
        assert all(entry[0].startswith("- ") for entry in entries)
        return [parse_block([line[2:] for line in entry]) for entry in entries]

    fields: dict[str, Any] = {}
    for head, *body in entries:
        key, sep, value = head.partition(":")
        assert sep and re.fullmatch(r"[\w-]+", key) and key not in fields
        value = value.strip()
        if not body:
            fields[key] = scalar(value)
        else:
            content = dedent("\n".join(body))
            if value == "|":
                fields[key] = content
            elif value == ">-":
                fields[key] = " ".join(content.splitlines())
            else:
                assert not value
                fields[key] = parse_block(content.splitlines())
    return fields


def workflow(name: str) -> dict[str, Any]:
    lines = (WORKFLOWS / name).read_text().splitlines()
    parsed = parse_block([s for s in lines if s.strip() and not s.lstrip().startswith("#")])
    assert isinstance(parsed, dict)
    return parsed


def test_restore_schedule_and_job_guards() -> None:
    maintenance = workflow("cache-maintenance.yml")
    assert maintenance["on"]["schedule"] == [{"cron": "17 3 */3 * *"}]
    for name in RESTORES:
        job = maintenance["jobs"][name]
        assert job["if"] == "${{ github.ref == 'refs/heads/main' }}"
        assert job["timeout-minutes"] == 10
        assert "outputs" not in job


def test_restore_permissions_and_action_pins() -> None:
    jobs = workflow("cache-maintenance.yml")["jobs"]
    for name, job in jobs.items():
        if name != "purge":
            assert job["permissions"] == {"contents": "read"}
        for step in job["steps"]:
            if "uses" not in step:
                continue
            action, _, revision = step["uses"].partition("@")
            assert re.fullmatch(r"[a-f0-9]{40}", revision)
            if name == "purge":
                assert action == "actions/checkout"
            if action == "actions/checkout":
                assert step["with"]["persist-credentials"] is False


def test_purge_requires_linux_success_and_no_cancellation_on_main() -> None:
    purge = workflow("cache-maintenance.yml")["jobs"]["purge"]
    assert set(purge["needs"]) == set(RESTORES)
    assert purge["if"] == (
        "${{ !cancelled() && github.ref == 'refs/heads/main' "
        "&& needs.keep-alive-linux.result == 'success' "
        "&& needs.keep-alive-ubuntu-latest.result == 'success' "
        "&& needs.keep-alive-macos.result != 'cancelled' }}"
    )
    assert purge["timeout-minutes"] == 5


def test_purge_only_runs_checkout_and_cleanup_with_token() -> None:
    purge = workflow("cache-maintenance.yml")["jobs"]["purge"]
    assert purge["permissions"] == {
        "contents": "read",
        "actions": "write",
        "pull-requests": "read",
    }
    checkout, cleanup = purge["steps"]
    assert checkout["uses"].startswith("actions/checkout@")
    assert cleanup["run"] == "python3 -I scripts/cache_maintenance.py"
    assert cleanup["env"] == {"GH_TOKEN": "${{ github.token }}"}


def test_every_ci_cache_job_has_a_restore_job() -> None:
    ci = workflow("ci.yml")["jobs"]
    assert {
        name
        for name, job in ci.items()
        if any(
            step.get("uses", "").startswith(("astral-sh/setup-uv@", "actions/cache"))
            for step in job["steps"]
        )
    } == CI_RESTORES.keys()


@pytest.mark.parametrize(("ci_name", "restore_name"), CI_RESTORES.items())
def test_restore_actions_match_ci(ci_name: str, restore_name: str) -> None:
    ci = workflow("ci.yml")["jobs"][ci_name]
    restore = workflow("cache-maintenance.yml")["jobs"][restore_name]
    assert restore["runs-on"] == ci["runs-on"]
    checkout, *ffmpeg, uv, verify = restore["steps"]
    assert checkout["id"] == "checkout"
    assert uv["if"] == verify["if"] == AFTER_CHECKOUT
    assert uv["id"] == "uv"
    (ci_uv,) = [s for s in ci["steps"] if s.get("uses", "").startswith("astral-sh/setup-uv@")]
    assert uv["uses"] == ci_uv["uses"]
    assert ci_uv["with"]["enable-cache"] is True
    assert uv["with"] == {**ci_uv["with"], "save-cache": False}
    ci_caches = [s for s in ci["steps"] if s.get("uses", "").startswith("actions/cache")]
    if restore_name == LATEST:
        assert not ffmpeg and not ci_caches
        return

    (ci_cache,) = ci_caches
    (ci_key,) = [s for s in ci["steps"] if s.get("id") == "ffmpeg-key"]
    key, cache = ffmpeg
    assert key["id"] == "ffmpeg-key"
    assert key["run"].splitlines() == [
        ': "${ImageOS:?}" "${RUNNER_ARCH:?}"',
        ci_key["run"],
        ci_key["run"].replace("prefix=", "restore-prefix=").replace("$(date -u +%Y-%m)", ""),
    ]
    assert cache["id"] == ci_cache["id"] == "ffmpeg-cache"
    assert ci_cache["uses"].startswith("actions/cache@")
    assert cache["uses"] == ci_cache["uses"].replace("actions/cache@", "actions/cache/restore@")
    assert cache["with"] == {
        **ci_cache["with"],
        "restore-keys": "${{ steps.ffmpeg-key.outputs.restore-prefix }}",
        "fail-on-cache-miss": True,
    }


@pytest.mark.parametrize(
    ("name", "missing"),
    [(name, outcome) for name in RESTORES for outcome in (None, "uv", "uv-key")]
    + [(LINUX, "ffmpeg"), (MACOS, "ffmpeg")],
)
def test_restore_summary_and_failure(name: str, missing: str | None, tmp_path: Path) -> None:
    verify = workflow("cache-maintenance.yml")["jobs"][name]["steps"][-1]
    report = tmp_path / "summary"
    uv_hit = "false" if missing == "uv" else "true"
    env = {
        "GITHUB_STEP_SUMMARY": str(report),
        "UV_HIT": uv_hit,
        "UV_KEY": "" if missing == "uv-key" else "setup-uv-example",
    }
    expected = {
        "UV_HIT": "${{ steps.uv.outputs.cache-hit || 'false' }}",
        "UV_KEY": "${{ steps.uv.outputs.cache-key }}",
    }
    if name != LATEST:
        # 이전 달 FFmpeg 키를 복원하면 cache-hit은 false여도 cache-matched-key가 있다.
        env["FFMPEG_HIT"] = "false"
        env["FFMPEG_KEY"] = "" if missing == "ffmpeg" else "ffmpeg-previous-month"
        expected.update(
            {
                "FFMPEG_HIT": "${{ steps.ffmpeg-cache.outputs.cache-hit || 'false' }}",
                "FFMPEG_KEY": "${{ steps.ffmpeg-cache.outputs.cache-matched-key }}",
            }
        )
    assert verify["env"] == expected
    result = subprocess.run(
        ["bash", "-eu", "-c", verify["run"]],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=5,
    )
    assert f"uv cache-hit={uv_hit}" in report.read_text()
    if missing is None:
        assert result.returncode == 0, result.stderr
    else:
        assert result.returncode == 1
        assert "::error::" in result.stdout
        for output in (result.stdout, report.read_text()):
            assert "main" in output and "CI" in output and "다시 실행" in output
