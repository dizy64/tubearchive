"""종료가 확인된 PR의 GitHub Actions 캐시만 정리한다."""

import argparse
import json
import os
import re
import subprocess
from pathlib import Path
from typing import TypedDict


class Cache(TypedDict):
    id: int
    ref: str
    size_in_bytes: int


def gh_api(endpoint: str, *options: str) -> str:
    path = f"repos/{os.environ['GITHUB_REPOSITORY']}/{endpoint}"
    return subprocess.run(
        ["gh", "api", path, *options], check=True, stdout=subprocess.PIPE, text=True, timeout=60
    ).stdout


def list_caches() -> list[Cache]:
    pages = json.loads(gh_api("actions/caches?per_page=100", "--paginate", "--slurp"))
    if not isinstance(pages, list) or not pages:
        raise ValueError("전체 캐시 목록을 확인할 수 없습니다.")

    caches: list[Cache] = []
    for page in pages:
        if (
            not isinstance(page, dict)
            or type(page.get("total_count")) is not int
            or not isinstance(page.get("actions_caches"), list)
        ):
            raise ValueError("캐시 목록 형식을 확인할 수 없습니다.")
        caches.extend(page["actions_caches"])

    for cache in caches:
        if (
            not isinstance(cache, dict)
            or type(cache.get("id")) is not int
            or cache["id"] <= 0
            or not isinstance(cache.get("ref"), str)
            or type(cache.get("size_in_bytes")) is not int
            or cache["size_in_bytes"] < 0
        ):
            raise ValueError("캐시 정보를 확인할 수 없습니다.")

    # 조회 중 페이지가 밀려 항목이 빠지거나 중복된 경우 정리하지 않는다.
    ids = {cache["id"] for cache in caches}
    if len(ids) != len(caches) or any(page["total_count"] != len(caches) for page in pages):
        raise ValueError("전체 캐시 목록을 확인할 수 없습니다.")
    return caches


def pr_number(pr: object) -> int:
    number = pr.get("number") if isinstance(pr, dict) else None
    if type(number) is not int or number <= 0:
        raise ValueError("PR 번호를 확인할 수 없습니다.")
    return number


def closed_pr_refs(caches: list[Cache]) -> set[str]:
    pages = json.loads(gh_api("pulls?state=open&per_page=100", "--paginate", "--slurp"))
    if (
        not isinstance(pages, list)
        or not pages
        or not all(isinstance(page, list) for page in pages)
    ):
        raise ValueError("열린 PR 목록을 확인할 수 없습니다.")
    open_numbers = {pr_number(pr) for page in pages for pr in page}
    numbers = {
        int(match[1])
        for cache in caches
        if (match := re.fullmatch(r"refs/pull/([1-9][0-9]*)/merge", cache["ref"]))
    }
    closed = set()
    # 목록에서 빠졌거나 다시 열린 PR을 보호한다. 모든 확인이 끝나야 삭제를 시작한다.
    for number in sorted(numbers - open_numbers):
        pr = json.loads(gh_api(f"pulls/{number}"))
        if pr_number(pr) != number or pr.get("state") not in ("open", "closed"):
            raise ValueError(f"PR #{number} 상태를 확인할 수 없습니다.")
        if pr["state"] == "closed":
            closed.add(f"refs/pull/{number}/merge")
    return closed


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true", help="삭제 대상 수와 용량만 표시")
    args = parser.parse_args()

    caches = list_caches()
    closed = closed_pr_refs(caches)
    targets = [cache for cache in caches if cache["ref"] in closed]
    total_bytes = sum(cache["size_in_bytes"] for cache in caches)
    if args.dry_run:
        target_bytes = sum(cache["size_in_bytes"] for cache in targets)
        print(
            f"전체 {len(caches)}개 ({total_bytes / 2**20:.2f} MiB), "
            f"종료된 PR {len(closed)}건, "
            f"삭제 대상 {len(targets)}개 ({target_bytes / 2**20:.2f} MiB)"
        )
        return

    summary = Path(os.environ["GITHUB_STEP_SUMMARY"])
    deleted_count = deleted_bytes = 0
    with summary.open("a", encoding="utf-8") as report:
        print("### CI 캐시 정리", file=report)
        try:
            for cache in targets:
                gh_api(f"actions/caches/{cache['id']}", "--method", "DELETE", "--silent")
                deleted_count += 1
                deleted_bytes += cache["size_in_bytes"]
        except (OSError, subprocess.SubprocessError) as exc:
            print(
                f"- 정리 중단 ({type(exc).__name__}), "
                f"삭제 확인 {deleted_count}개 ({deleted_bytes / 2**20:.2f} MiB)",
                file=report,
            )
            raise
        kept_count = len(caches) - deleted_count
        kept_bytes = total_bytes - deleted_bytes
        print(f"- 유지 {kept_count}개 ({kept_bytes / 2**20:.2f} MiB)", file=report)
        print(f"- 삭제 {deleted_count}개 ({deleted_bytes / 2**20:.2f} MiB)", file=report)


if __name__ == "__main__":
    main()
