#!/usr/bin/env bash
# 커밋 전 검사를 동시에 실행한다. 통과한 검사는 한 줄로, 실패한 검사는 출력 전체를 보여 준다.
# 고칠 곳을 한 번에 알 수 있도록 하나가 실패해도 나머지를 끝까지 실행한다.

set -euo pipefail

cd "$(git rev-parse --show-toplevel)"

logs="$(mktemp -d)"
names=()
pids=()
trap 'rm -rf "$logs"' EXIT
trap 'kill "${pids[@]}" 2>/dev/null || true; exit 130' INT TERM

start() {
    local name="$1"
    shift
    (
        status=0
        SECONDS=0
        "$@" >"${logs}/${name}.log" 2>&1 || status=$?
        echo "$SECONDS" >"${logs}/${name}.seconds"
        exit "$status"
    ) &
    names+=("$name")
    pids+=("$!")
}

start ruff-lint uv run ruff check tubearchive/ tests/
start ruff-format uv run ruff format --check tubearchive/ tests/
start mypy uv run mypy tubearchive/
start unit-tests uv run pytest tests/unit/ -q --tb=short -n auto

failed=0
for i in "${!pids[@]}"; do
    name="${names[$i]}"
    if wait "${pids[$i]}"; then
        printf '통과 %s (%s초): %s\n' "$name" "$(cat "${logs}/${name}.seconds")" "$(tail -n 1 "${logs}/${name}.log")"
    else
        failed=1
        printf '실패 %s\n' "$name"
        cat "${logs}/${name}.log"
    fi
done
exit "$failed"
