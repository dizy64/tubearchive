"""E2E가 CLI를 하위 프로세스로 실행할 때 쓰는 진입점.

``python -m tubearchive``와 같은 ``main()``을 부르되 libx265 인코딩 비용만 줄인다.
"""

from dataclasses import replace

from tubearchive.app.cli.main import main
from tubearchive.infra.ffmpeg.profiles import CODEC_PROFILES, EncodingProfile


def fast_hevc_profiles(*, full_resolution: bool = False) -> tuple[EncodingProfile, ...]:
    """코덱·비트레이트·픽셀 포맷·색 태그와 폴백 순서는 배포 프로파일을 그대로 쓴다."""
    *preferred, software = CODEC_PROFILES["hevc"]
    # FFmpeg는 같은 옵션이 반복되면 마지막 값을 쓴다.
    extra_args = (*software.extra_args, "-preset", "ultrafast")
    if not full_resolution:
        # -s는 필터 체인 맨 끝에 축소를 붙인다. 제품의 4K 필터는 그대로 돌고 인코딩만 가벼워진다.
        extra_args = (*extra_args, "-s", "640x360")
    return (*preferred, replace(software, extra_args=extra_args))


if __name__ == "__main__":
    CODEC_PROFILES["hevc"] = fast_hevc_profiles()
    main()
