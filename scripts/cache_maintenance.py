"""CI에서 복원한 캐시의 접두사와 PR 상태를 기준으로 GitHub Actions 캐시를 정리한다."""

import json
import os
import re
import subprocess
from datetime import datetime
from pathlib import Path
from typing import TypedDict


class Cache(TypedDict):
    id: int
    ref: str
    key: str
    last_accessed_at: str
    created_at: str
    size_in_bytes: int


def gh_api(endpoint: str, *options: str) -> str:
    path = f"repos/{os.environ['GITHUB_REPOSITORY']}/{endpoint}"
    return subprocess.run(
        ["gh", "api", path, *options], check=True, stdout=subprocess.PIPE, text=True, timeout=60
    ).stdout


def list_caches() -> list[Cache]:
    pages = json.loads(gh_api("actions/caches?per_page=100", "--paginate", "--slurp"))
    caches: list[Cache] = [cache for page in pages for cache in page["actions_caches"]]
    # 조회 중 페이지가 밀려 최신 항목이 빠졌을 수 있는 경우 정리하지 않는다.
    if (
        not pages
        or any(page["total_count"] != len(caches) for page in pages)
        or len({cache["id"] for cache in caches}) != len(caches)
    ):
        raise ValueError("전체 캐시 목록을 확인할 수 없습니다.")
    return caches


def closed_pr_refs(caches: list[Cache]) -> set[str]:
    pages = json.loads(gh_api("pulls?state=open&per_page=100", "--paginate", "--slurp"))
    if not pages or not all(isinstance(page, list) for page in pages):
        raise ValueError("열린 PR 목록을 확인할 수 없습니다.")
    open_numbers = {pr["number"] for page in pages for pr in page}
    numbers = {
        int(match[1])
        for cache in caches
        if (match := re.fullmatch(r"refs/pull/([1-9][0-9]*)/merge", cache["ref"]))
    }
    closed = set()
    # 목록에서 빠졌거나 다시 열린 PR을 보호한다. 모든 확인이 끝나야 삭제를 시작한다.
    for number in sorted(numbers - open_numbers):
        pr = json.loads(gh_api(f"pulls/{number}"))
        if pr["number"] != number or pr["state"] not in ("open", "closed"):
            raise ValueError(f"PR #{number} 상태를 확인할 수 없습니다.")
        if pr["state"] == "closed":
            closed.add(f"refs/pull/{number}/merge")
    return closed


def uv_prefix(key: str) -> str:
    # setup-uv는 실행 환경별 접두사 뒤에 의존성 파일의 SHA-256을 붙인다.
    match = re.fullmatch(r"(setup-uv-.+-)[0-9a-f]{64}", key)
    if not match:
        raise ValueError("setup-uv 캐시 키 형식을 확인할 수 없습니다.")
    return match[1]


def recency(cache: Cache) -> tuple[datetime, datetime, int]:
    return (
        datetime.fromisoformat(cache["last_accessed_at"]),
        datetime.fromisoformat(cache["created_at"]),
        cache["id"],
    )


def obsolete_main_ids(caches: list[Cache]) -> set[int]:
    linux_ffmpeg = os.environ["LINUX_FFMPEG_PREFIX"]
    macos_ffmpeg = os.environ["MACOS_FFMPEG_PREFIX"]
    macos_uv = os.environ["MACOS_UV_KEY"]
    if not linux_ffmpeg.startswith("ffmpeg-"):
        raise ValueError("Linux FFmpeg 캐시 접두사가 없습니다.")
    prefixes = [
        linux_ffmpeg,
        uv_prefix(os.environ["LINUX_UV_KEY"]),
        uv_prefix(os.environ["LATEST_UV_KEY"]),
    ]
    if macos_ffmpeg:
        prefixes.append(macos_ffmpeg)
    if macos_uv:
        prefixes.append(uv_prefix(macos_uv))

    seen = set()
    obsolete = set()
    main = (cache for cache in caches if cache["ref"] == "refs/heads/main")
    for cache in sorted(main, key=recency, reverse=True):
        key = cache["key"]
        # macOS 잡은 실패해도 정리를 진행하므로 출력이 없는 종류는 다음 실행까지 보존한다.
        if (not macos_ffmpeg and key.startswith("ffmpeg-full-")) or (
            not macos_uv and key.startswith("setup-uv-") and "-apple-darwin-" in key
        ):
            continue
        prefix = next((p for p in prefixes if key.startswith(p)), None)
        if prefix is None or prefix in seen:
            obsolete.add(cache["id"])
        else:
            seen.add(prefix)
    return obsolete


def main() -> None:
    summary = Path(os.environ["GITHUB_STEP_SUMMARY"])
    caches = list_caches()
    closed = closed_pr_refs(caches)
    obsolete = obsolete_main_ids(caches)
    targets = [cache for cache in caches if cache["ref"] in closed or cache["id"] in obsolete]
    total_bytes = sum(cache["size_in_bytes"] for cache in caches)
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
