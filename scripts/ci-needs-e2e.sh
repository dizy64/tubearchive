#!/usr/bin/env bash
# CI용: 문서와 이미지만 바뀌었으면 e2e=false, 아니면 e2e=true를 GITHUB_OUTPUT에 쓴다.
#
# fetch-depth 2 이상으로 체크아웃한 상태에서 실행한다. push에서는 BEFORE에 직전 커밋을 넘긴다.

set -euo pipefail

# PR의 병합 커밋은 첫 번째 부모가 대상 브랜치다.
base=HEAD^1
if [[ "$GITHUB_EVENT_NAME" == push ]]; then
    git fetch --depth=1 origin "$BEFORE"
    base="$BEFORE"
fi
# 코드가 문서로 이름만 바뀐 경우도 놓치지 않도록 삭제와 추가로 나눠 본다.
changed=$(git -c core.quotePath=false diff --no-renames --name-only "$base" HEAD)
echo "$changed"
e2e=true
if [[ -n "$changed" ]] && ! grep -qvE '^(docs/|assets/|[^/]+\.md$)' <<< "$changed"; then
    e2e=false
fi
echo "e2e=$e2e" | tee -a "$GITHUB_OUTPUT"
