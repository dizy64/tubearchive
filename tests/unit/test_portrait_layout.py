from pathlib import Path
from unittest.mock import patch

import pytest

from tubearchive.app.cli.parser import create_parser
from tubearchive.app.cli.validators import validate_args
from tubearchive.domain.media.detector import detect_metadata
from tubearchive.infra.ffmpeg.effects import create_combined_filter


@pytest.mark.parametrize("color", ["black", "white"])
def test_solid_portrait_background(color: str) -> None:
    video, _ = create_combined_filter(1080, 1920, 5, True, portrait_background=color)
    assert "boxblur" not in video
    assert "pad=3840:2160" in video and f"color={color}" in video


def test_portrait_cli(tmp_path: Path) -> None:
    args = validate_args(
        create_parser().parse_args(
            [str(tmp_path), "--portrait-background", "white", "--auto-portrait"]
        )
    )
    assert args.auto_portrait and args.portrait_background == "white"


def test_rotated_display_dimensions(tmp_path: Path) -> None:
    path = tmp_path / "clip.mov"
    path.touch()
    stream = {
        "codec_type": "video",
        "codec_name": "h264",
        "width": 1920,
        "height": 1080,
        "pix_fmt": "yuv420p",
        "r_frame_rate": "30/1",
        "avg_frame_rate": "30/1",
        "side_data_list": [{"rotation": -90}],
    }
    with patch(
        "tubearchive.domain.media.detector._run_ffprobe",
        return_value={"streams": [stream], "format": {"duration": "5"}},
    ):
        metadata = detect_metadata(path)
    assert metadata.is_portrait
    assert (metadata.width, metadata.height) == (1920, 1080)


def test_tui_portrait_defaults(tmp_path: Path) -> None:
    from tubearchive.app.tui.bridge import build_validated_args
    from tubearchive.app.tui.models import TuiOptionState, save_state_as_defaults, state_from_config
    from tubearchive.config import apply_config_to_env, load_config

    path = tmp_path / "config.toml"
    save_state_as_defaults(TuiOptionState(auto_portrait=True, portrait_background="black"), path)
    config = load_config(path)
    with patch.dict("os.environ", clear=True):
        apply_config_to_env(config)
        args = build_validated_args([tmp_path], state_from_config(config))
        assert args.auto_portrait and args.portrait_background == "black"
        cli = validate_args(create_parser().parse_args([str(tmp_path), "--no-auto-portrait"]))
        assert not cli.auto_portrait and cli.portrait_background == "black"
