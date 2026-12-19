"""Master sidecar는 기존 local checkpoint만 읽으며 다운로드하지 않는다."""

from __future__ import annotations

import hashlib
import os
from unittest.mock import Mock

import pytest

from tubearchive.app.cli.pipeline.master_subtitle import (
    generate_master_subtitle,
    local_subtitle_model,
)


@pytest.fixture
def whisper(tmp_path, monkeypatch):
    monkeypatch.delenv("FFREPORT", raising=False)
    module = Mock()
    checksum = hashlib.sha256(b"local model").hexdigest()
    module._MODELS = {"tiny": f"https://example.invalid/{checksum}/tiny.pt"}
    module.load_model.return_value.transcribe.return_value = {
        "language": "ko",
        "segments": [{"start": 0.0, "end": 1.0, "text": "자막"}],
    }
    monkeypatch.setattr(
        "tubearchive.app.cli.pipeline.master_subtitle._load_whisper_module", lambda: module
    )
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
    return module


def test_missing_model_never_downloads(tmp_path, whisper):
    with pytest.raises(ValueError, match=r"local.*checkpoint"):
        local_subtitle_model("tiny")
    whisper.load_model.assert_not_called()
    assert not (tmp_path / "whisper").exists()


def test_cached_model_is_loaded_by_filepath_and_only_sidecar_is_written(tmp_path, whisper):
    cache = tmp_path / "whisper"
    cache.mkdir()
    checkpoint = cache / "tiny.pt"
    checkpoint.write_bytes(b"local model")
    model, fingerprint = local_subtitle_model("tiny")
    assert fingerprint.sha256 == hashlib.sha256(b"local model").hexdigest()
    content, language = generate_master_subtitle(
        tmp_path / "candidate.mp4", checkpoint=model, language=None, output_format="srt"
    )
    whisper.load_model.assert_called_once_with(str(checkpoint), device="cpu")
    assert "자막" in content
    assert language == "ko"
    checkpoint.write_bytes(b"corrupt model")
    with pytest.raises(ValueError, match="checksum"):
        local_subtitle_model("tiny")


@pytest.mark.parametrize("phase", ["preflight", "transcription"])
def test_whisper_cannot_overwrite_a_file_via_ffreport(tmp_path, monkeypatch, whisper, phase):
    cache = tmp_path / "whisper"
    cache.mkdir()
    checkpoint = cache / "tiny.pt"
    checkpoint.write_bytes(b"local model")
    report = "file=master.wav"
    monkeypatch.setenv("FFREPORT", report)
    with pytest.raises(ValueError, match="FFREPORT"):
        if phase == "preflight":
            local_subtitle_model("tiny")
        else:
            generate_master_subtitle(
                tmp_path / "candidate.mp4",
                checkpoint=checkpoint,
                language=None,
                output_format="srt",
            )
    whisper.load_model.assert_not_called()
    assert os.environ["FFREPORT"] == report
