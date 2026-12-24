"""E2E가 CLI를 하위 프로세스로 실행할 때 쓰는 진입점.

``python -m tubearchive``와 같은 ``main()``을 부르되 libx265의 압축 효율 탐색만 줄인다.
"""

from dataclasses import replace

from tubearchive.app.cli.main import main
from tubearchive.infra.ffmpeg.profiles import CODEC_PROFILES, EncodingProfile


def fast_hevc_profiles() -> tuple[EncodingProfile, ...]:
    """코덱·비트레이트·픽셀 포맷·색 태그와 폴백 순서는 배포 프로파일을 그대로 쓴다."""
    *preferred, software = CODEC_PROFILES["hevc"]
    # FFmpeg는 같은 옵션이 반복되면 마지막 값을 쓴다.
    fast = replace(software, extra_args=(*software.extra_args, "-preset", "ultrafast"))
    return (*preferred, fast)


if __name__ == "__main__":
    CODEC_PROFILES["hevc"] = fast_hevc_profiles()
    main()
