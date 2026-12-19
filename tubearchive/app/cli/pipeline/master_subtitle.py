"""Master sidecar 전용 local-only Whisper 호출. 모델 다운로드 경로를 사용하지 않는다."""

from __future__ import annotations

import os
import re
from pathlib import Path, PurePosixPath
from urllib.parse import urlsplit

from tubearchive.domain.media.subtitle import _build_srt, _build_vtt, _load_whisper_module
from tubearchive.infra.ffmpeg.audio_master import FileFingerprint, fingerprint_file


def _check_whisper_environment() -> None:
    # Whisper가 내부에서 실행하는 FFmpeg는 별도의 환경을 주입할 수 없다.
    if "FFREPORT" in os.environ:
        raise ValueError("audio-master subtitle: unset FFREPORT before running Whisper")


def local_subtitle_model(model: str) -> tuple[Path, FileFingerprint]:
    """설치된 Whisper의 모델 registry와 일치하는 기존 checkpoint만 허용한다."""
    _check_whisper_environment()
    whisper = _load_whisper_module()
    registry = getattr(whisper, "_MODELS", None)
    if not isinstance(registry, dict) or not isinstance(registry.get(model), str):
        raise ValueError("audio-master subtitle: unsupported local model registry")
    remote_path = PurePosixPath(urlsplit(registry[model]).path)
    expected = remote_path.parent.name
    if re.fullmatch(r"[0-9a-f]{64}", expected) is None or remote_path.suffix != ".pt":
        raise ValueError("audio-master subtitle: invalid model checksum metadata")
    cache = Path(os.environ.get("XDG_CACHE_HOME", str(Path.home() / ".cache"))).expanduser()
    checkpoint = cache / "whisper" / remote_path.name
    if not checkpoint.is_file():
        raise ValueError("audio-master subtitle: local model checkpoint is required; no download")
    checkpoint = checkpoint.resolve(strict=True)
    fingerprint = fingerprint_file(checkpoint)
    if fingerprint.sha256 != expected:
        raise ValueError("audio-master subtitle: local checkpoint checksum mismatch; no download")
    return checkpoint, fingerprint


def generate_master_subtitle(
    candidate: Path, *, checkpoint: Path, language: str | None, output_format: str
) -> tuple[str, str | None]:
    """기존 formatter만 재사용하고 checkpoint 절대 경로로 network loader를 우회한다."""
    _check_whisper_environment()
    whisper = _load_whisper_module()
    model = whisper.load_model(str(checkpoint), device="cpu")
    options: dict[str, object] = {"fp16": False}
    if language is not None:
        options["language"] = language
    result = model.transcribe(str(candidate), **options)
    if not isinstance(result, dict) or not isinstance(result.get("segments"), list):
        raise ValueError("audio-master subtitle: invalid transcription result")
    segments: list[dict[str, object]] = []
    for segment in result["segments"]:
        if not isinstance(segment, dict):
            raise ValueError("audio-master subtitle: invalid segment")
        segments.append(dict(segment))
    if output_format not in {"srt", "vtt"}:
        raise ValueError("audio-master subtitle: unsupported format")
    content = _build_srt(segments) if output_format == "srt" else _build_vtt(segments)
    detected = result.get("language")
    return content, detected if isinstance(detected, str) else None
