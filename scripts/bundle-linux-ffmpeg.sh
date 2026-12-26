#!/usr/bin/env bash
# Linux CI용: Ubuntu 패키지의 ffmpeg·ffprobe와 필요한 라이브러리를 한 디렉터리에 모아 캐시할 수 있게 한다.
#
# 패키지 200개를 샤드마다 내려받으면 미러 속도에 따라 20초에서 3분까지 걸린다.
# 라이브러리 경로를 시스템 전체에 노출하면 Python 등 다른 프로그램도 영향을 받으므로
# 래퍼가 ffmpeg·ffprobe를 실행할 때만 지정한다.
#
# 사용: scripts/bundle-linux-ffmpeg.sh <출력 디렉터리>

set -euo pipefail

out="${1:?출력 디렉터리를 지정하세요}"

# 러너의 apt는 미러가 응답하면 아무리 느려도 기다린다. 초당 50KB로 떨어져 20분 넘게 걸리지 않도록
# 내려받기에만 시간을 제한하고, 넘기면 러너의 1순위 미러를 빼고 다음 미러에서 이어받는다.
download() {
    sudo timeout "$1" sh -c \
        'apt-get update && apt-get install -y --no-install-recommends --download-only ffmpeg'
}
status=0
download 60 || status=$?
if [[ $status == 124 ]]; then
    if ! grep -q 'priority:1$' /etc/apt/apt-mirrors.txt; then
        echo "::error::FFmpeg 패키지를 60초 안에 받지 못했고, apt-mirrors.txt에서 1순위 미러를 찾지 못했습니다."
        exit 1
    fi
    echo "::warning::FFmpeg 패키지를 60초 안에 받지 못해 다음 미러로 바꿉니다."
    sudo sed -i '/priority:1$/d' /etc/apt/apt-mirrors.txt
    download 180
elif [[ $status != 0 ]]; then
    exit "$status"
fi
sudo apt-get install -y --no-install-recommends --no-download ffmpeg

mkdir -p "$out/bin" "$out/lib"
# glibc는 커널·로더와 짝이 맞아야 하므로 러너의 것을 쓴다.
ldd /usr/bin/ffmpeg /usr/bin/ffprobe |
    awk '$2 == "=>" && $3 ~ /^\// { print $3 }' | sort -u |
    grep -vE '/lib(c|m|dl|rt|pthread|resolv)\.so' |
    xargs -I{} cp -L {} "$out/lib/"

for tool in ffmpeg ffprobe; do
    install -m 755 "/usr/bin/$tool" "$out/bin/$tool"
    cat > "$out/$tool" <<EOF
#!/bin/sh
dir=\${0%/*}
LD_LIBRARY_PATH="\$dir/lib" exec "\$dir/bin/$tool" "\$@"
EOF
    chmod 755 "$out/$tool"
done

# 지금은 패키지가 설치돼 있어 빠진 라이브러리가 있어도 실행된다. 캐시를 복원한 뒤에야 깨지지 않도록 미리 막는다.
if LD_LIBRARY_PATH="$out/lib" ldd "$out/bin/ffmpeg" "$out/bin/ffprobe" |
    awk '$2 == "=>"' | grep -vF " $out/lib/" | grep -vE '^[[:space:]]*lib(c|m|dl|rt|pthread|resolv)\.so'; then
    echo "::error::번들에 들어가지 않은 라이브러리가 있습니다."
    exit 1
fi
