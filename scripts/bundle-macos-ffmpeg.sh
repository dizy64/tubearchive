#!/usr/bin/env bash
# macOS CI용: ffmpeg·ffprobe와 필요한 라이브러리를 한 디렉터리에 모아 캐시할 수 있게 한다.
#
# Homebrew의 실행 파일은 라이브러리를 절대 경로로 참조하므로 두 파일만 캐시하면
# 새 러너에서 실행되지 않는다. 참조를 실행 파일 기준 경로로 바꿔 Homebrew 없이도 쓰게 한다.
#
# 사용: scripts/bundle-macos-ffmpeg.sh <출력 디렉터리>

set -euo pipefail

out="${1:?출력 디렉터리를 지정하세요}"

# 기본 ffmpeg 포뮬러에는 vidstab이 없다. ffmpeg-full은 사전 빌드본을 제공해 컴파일하지 않는다.
brew install ffmpeg-full dylibbundler
src="$(brew --prefix ffmpeg-full)/bin"

mkdir -p "$out"
install -m 755 "$src/ffmpeg" "$src/ffprobe" "$out/"
dylibbundler -b -cd -of -x "$out/ffmpeg" -x "$out/ffprobe" -d "$out/lib" -p @executable_path/lib/ </dev/null

# 지금은 Homebrew가 설치돼 있어 참조가 남아도 실행된다. 캐시를 복원한 뒤에야 깨지지 않도록 미리 막는다.
if otool -L "$out/ffmpeg" "$out/ffprobe" "$out"/lib/*.dylib | grep -E "^[[:space:]]+($(brew --prefix)|@rpath|@loader_path)/"; then
    echo "::error::Homebrew 경로를 참조하는 라이브러리가 남아 있습니다."
    exit 1
fi
