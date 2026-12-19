"""vidstab 1차 분석과 2차 변환이 공유하는 모션 파일의 수명 관리."""

import logging
import os
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path
from tempfile import NamedTemporaryFile

from tubearchive.infra.ffmpeg.effects import (
    StabilizeCrop,
    StabilizeStrength,
    create_vidstab_detect_filter,
    create_vidstab_transform_filter,
)
from tubearchive.infra.ffmpeg.executor import FFmpegError, FFmpegExecutor
from tubearchive.infra.ffmpeg.parsers import is_vidstab_fileformat_unsupported

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class VidstabAnalyzer:
    executor: FFmpegExecutor

    def analyze(self, media_path: Path, strength: StabilizeStrength, trf_path: Path) -> None:
        """구버전이 fileformat 옵션을 거부한 경우에만 한 번 더 분석한다."""
        for include_format in (True, False):
            command = self.executor.build_vidstab_detect_command(
                input_path=media_path,
                video_filter=create_vidstab_detect_filter(
                    strength=strength,
                    trf_path=str(trf_path),
                    include_fileformat=include_format,
                ),
            )
            try:
                self.executor.run_analysis(command)
                return
            except FFmpegError as exc:
                if not include_format or not is_vidstab_fileformat_unsupported(
                    str(exc), exc.stderr
                ):
                    raise
                logger.info("Retrying vidstabdetect without fileformat")

    @contextmanager
    def transform_filter(
        self, media_path: Path, temp_dir: Path, strength: StabilizeStrength, crop: StabilizeCrop
    ) -> Iterator[str]:
        """인코더 재시도까지 같은 파일을 사용하고 분석 실패 시에는 보정을 생략한다."""
        with ExitStack() as stack:
            try:
                trf = stack.enter_context(
                    NamedTemporaryFile(dir=temp_dir, prefix="vidstab_", suffix=".trf", delete=False)
                )
            except OSError as exc:
                logger.warning("Vidstab analysis failed, skipping stabilization: %s", exc)
                yield ""
                return

            path = Path(trf.name)
            owned = os.fstat(trf.fileno())
            try:
                try:
                    self.analyze(media_path, strength, path)
                    if not os.path.samestat(path.lstat(), owned):
                        raise ValueError("Vidstab motion file changed")
                    transform = create_vidstab_transform_filter(
                        strength=strength, crop=crop, trf_path=str(path)
                    )
                except (FFmpegError, ValueError, FileNotFoundError) as exc:
                    logger.warning("Vidstab analysis failed, skipping stabilization: %s", exc)
                    transform = ""
                # 2차 인코딩 실패를 분석 실패로 처리하지 않도록 예외 처리 밖에서 넘긴다.
                yield transform
            finally:
                try:
                    current = path.lstat()
                except FileNotFoundError:
                    pass
                else:
                    if os.path.samestat(current, owned):
                        path.unlink()
                    else:
                        logger.warning("Preserving replaced vidstab file: %s", path)
