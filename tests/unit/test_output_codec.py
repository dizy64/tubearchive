"""출력 코덱의 설정 우선순위와 변환 경계."""

import os
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import patch

import pytest

from tubearchive.app.cli.parser import create_parser
from tubearchive.app.cli.pipeline.transcode import _build_transcode_options
from tubearchive.app.cli.validators import ValidatedArgs, direct_upload_if_single, validate_args
from tubearchive.config import apply_config_to_env, load_config


@pytest.fixture(autouse=True)
def isolate_codec() -> Iterator[None]:
    with patch.dict(os.environ):
        os.environ.pop("TUBEARCHIVE_CODEC", None)
        yield


@pytest.mark.parametrize(
    ("setting", "env", "option", "expected"),
    [
        (None, None, None, "hevc"),
        ("av1", None, None, "av1"),
        ("av1", "vp9", None, "vp9"),
        ("av1", "vp9", "h264", "h264"),
        ("av1", None, "hevc", "hevc"),
    ],
)
def test_output_codec_precedence(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    setting: str | None,
    env: str | None,
    option: str | None,
    expected: str,
) -> None:
    if env:
        monkeypatch.setenv("TUBEARCHIVE_CODEC", env)
    if setting:
        config = tmp_path / "config.toml"
        config.write_text(f'[general]\ncodec = "{setting}"\n')
        apply_config_to_env(load_config(config))
    args = create_parser().parse_args(["--codec", option] if option else [])
    validated = validate_args(args)
    assert _build_transcode_options(validated, {}, None).codec == expected


def test_unsupported_codec_is_rejected() -> None:
    with pytest.raises(SystemExit) as exc:
        create_parser().parse_args(["--codec", "mpeg1"])
    assert exc.value.code == 2


@pytest.mark.parametrize("codec", ["hevc", "h264", "av1", "vp9"])
def test_upload_transcodes_when_codec_requested(codec: str) -> None:
    parse = create_parser().parse_args
    assert direct_upload_if_single(validate_args(parse(["--upload"])))
    assert not direct_upload_if_single(validate_args(parse(["--upload", "--codec", codec])))


@pytest.mark.parametrize(
    "options",
    [
        ["--watermark"],
        ["--trim-silence"],
        ["--bgm", "music.wav"],
        ["--normalize-audio"],
        ["--fade-duration", "0.5"],
        ["--denoise-level", "light"],
        ["--video-denoise"],
        ["--stabilize-strength", "medium"],
        ["--lut", "look.cube"],
        ["--auto-lut"],
        ["--wb-kelvin", "5000"],
        ["--auto-wb"],
        ["--subtitle", "--subtitle-burn"],
    ],
)
def test_single_upload_processes_edits_without_codec(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, options: list[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / "music.wav").touch()
    (tmp_path / "look.cube").touch()
    args = validate_args(create_parser().parse_args(["--upload", *options]))
    assert args.codec is None
    assert not direct_upload_if_single(args)


def test_single_upload_keeps_original_with_defaults_and_upload_metadata() -> None:
    args = validate_args(
        create_parser().parse_args(["--upload", "--upload-title", "공연", "--no-fade"])
    )
    assert direct_upload_if_single(args)


def test_upload_cannot_skip_burn_without_subtitles() -> None:
    with pytest.raises(ValueError, match="--subtitle"):
        validate_args(create_parser().parse_args(["--upload", "--subtitle-burn"]))


@pytest.mark.parametrize(
    ("option", "message"),
    [
        ("--bgm", "BGM"),
        ("--lut", "LUT"),
        ("--external-audio", "External audio file"),
        ("--external-audio-dir", "External audio directory"),
        ("--template-intro", "Template"),
        ("--template-outro", "Template"),
    ],
)
def test_empty_edit_path_does_not_allow_original_upload(option: str, message: str) -> None:
    with pytest.raises(FileNotFoundError, match=message):
        validate_args(create_parser().parse_args(["--upload", option, ""]))


@pytest.mark.parametrize("duration", ["nan", "inf"])
def test_nonfinite_fade_does_not_allow_upload(duration: str) -> None:
    with pytest.raises(ValueError, match="Fade duration"):
        validate_args(create_parser().parse_args(["--upload", "--fade-duration", duration]))


def test_explicit_normalization_cannot_be_skipped_for_single_upload(tmp_path: Path) -> None:
    from tubearchive.app.cli.pipeline.postprocess import _apply_post_merge_processing
    from tubearchive.domain.media.scanner import scan_videos

    source = tmp_path / "source.mp4"
    source.touch()
    output = tmp_path / "out.mp4"
    args = validate_args(create_parser().parse_args(["--upload", "--normalize-audio"]))
    with (
        patch(
            "tubearchive.app.cli.pipeline.postprocess._apply_post_merge_loudnorm",
            return_value=output,
        ),
        pytest.raises(ValueError, match="--normalize-audio"),
    ):
        _apply_post_merge_processing(output, tmp_path, args, scan_videos([source]), [], None)


def test_master_copy_rejects_configured_codec(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TUBEARCHIVE_CODEC", "vp9")
    args = create_parser().parse_args(
        ["--audio-master", "master.wav", "--audio-master-manifest", "index.json"]
    )
    with pytest.raises(ValueError, match="TUBEARCHIVE_CODEC"):
        validate_args(args)


@pytest.mark.parametrize(
    ("codec", "encoder", "pix_fmt", "crf"),
    [
        ("av1", "libsvtav1", "yuv420p10le", "30"),
        ("vp9", "libvpx-vp9", "yuv420p", "31"),
        ("h264", "libx264", "yuv420p", "23"),
    ],
)
def test_software_codec_output(codec: str, encoder: str, pix_fmt: str, crf: str) -> None:
    from tubearchive.infra.ffmpeg.profiles import get_fallback_profile

    args = get_fallback_profile(codec).to_ffmpeg_args()
    assert args[args.index("-c:v") + 1] == encoder
    assert args[args.index("-pix_fmt") + 1] == pix_fmt
    assert args[args.index("-crf") + 1] == crf
    assert "hvc1" not in args
    assert args[args.index("-c:a") + 1] == "aac"
    assert args[args.index("-ar") + 1] == "48000"
    if codec == "vp9":
        assert args[args.index("-b:v") + 1] == "0"
        assert args[args.index("-cpu-used") + 1] == "2"
    else:
        assert "-b:v" not in args


def test_subtitle_burn_preserves_vp9_and_copies_audio(tmp_path: Path) -> None:
    from tubearchive.app.cli.pipeline.postprocess import _apply_subtitle_burn

    subtitle = tmp_path / "captions.srt"
    subtitle.write_text("captions")
    with patch("tubearchive.app.cli.pipeline.postprocess.subprocess.run") as run:
        run.return_value.returncode = 0
        _apply_subtitle_burn(tmp_path / "video.mp4", subtitle, codec="vp9")

    cmd = run.call_args.args[0]
    assert cmd[cmd.index("-c:v") + 1] == "libvpx-vp9"
    assert cmd[cmd.index("-c:a") + 1] == "copy"
    assert "-b:a" not in cmd


def test_missing_av1_hardware_is_probed_once() -> None:
    from tubearchive.infra.ffmpeg.profiles import get_profiles

    with patch("subprocess.run") as run:
        run.return_value.returncode = 8
        for _ in range(2):
            profiles = get_profiles("av1", ffmpeg_path="/test/no-av1-hw/ffmpeg")
            assert [p.video_codec for p in profiles] == ["libsvtav1"]
        run.assert_called_once()
        assert "av1_videotoolbox" in run.call_args.args[0]
        assert run.call_args.kwargs["timeout"] > 0


def test_upload_only_rejects_explicit_conversion(tmp_path: Path) -> None:
    from tubearchive.app.cli.main import main

    config = tmp_path / "settings.toml"
    config.touch()
    source = tmp_path / "input.mp4"
    source.touch()
    argv = ["tubearchive", "--config", str(config), "--upload-only", str(source), "--codec", "vp9"]
    with (
        patch("sys.argv", argv),
        patch("tubearchive.app.cli.main.cmd_upload_only") as upload,
        patch("tubearchive.app.cli.main.setup_logging"),
        pytest.raises(SystemExit) as result,
    ):
        main()
    assert result.value.code == 1
    upload.assert_not_called()


def test_dashboard_honors_configured_codec(monkeypatch: pytest.MonkeyPatch) -> None:
    from tubearchive.app.tui.bridge import build_validated_args
    from tubearchive.app.tui.models import TuiOptionState

    monkeypatch.setenv("TUBEARCHIVE_CODEC", "vp9")
    args = build_validated_args([Path("test.mp4")], TuiOptionState(upload=True))
    assert args.codec == "vp9"
    assert not direct_upload_if_single(args)


def test_dashboard_uses_edited_fade_for_single_upload(monkeypatch: pytest.MonkeyPatch) -> None:
    from tubearchive.app.tui.bridge import build_validated_args
    from tubearchive.app.tui.models import TuiOptionState

    monkeypatch.delenv("TUBEARCHIVE_FADE_DURATION", raising=False)
    state = TuiOptionState(upload=True)
    assert direct_upload_if_single(build_validated_args([Path("test.mp4")], state))
    state.fade_duration = 2.5
    assert not direct_upload_if_single(build_validated_args([Path("test.mp4")], state))


def test_dashboard_upload_cannot_skip_burn_without_subtitles() -> None:
    from tubearchive.app.tui.bridge import build_validated_args
    from tubearchive.app.tui.models import TuiOptionState

    with pytest.raises(ValueError, match="--subtitle"):
        build_validated_args([Path("test.mp4")], TuiOptionState(upload=True, subtitle_burn=True))


@pytest.mark.parametrize(
    ("codec", "options"),
    [
        ("hevc", ["--upload"]),
        ("av1", ["--upload"]),
        (None, ["--upload", "--external-audio", "rec.wav"]),
        (None, ["--upload", "--template-intro", "intro.mp4"]),
        (None, ["--upload", "--watermark"]),
        (None, ["--upload", "--trim-silence"]),
        (None, ["--upload", "--bgm", "rec.wav"]),
        (None, []),
        (None, ["--dry-run"]),
    ],
)
def test_watch_does_not_enqueue_converted_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, codec: str | None, options: list[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    if codec is not None:
        monkeypatch.setenv("TUBEARCHIVE_CODEC", codec)
    watch = tmp_path / "incoming"
    watch.mkdir()
    (tmp_path / "rec.wav").touch()
    (tmp_path / "intro.mp4").touch()
    options = ["--watch", str(watch), *options]
    parse = create_parser().parse_args
    with pytest.raises(ValueError, match="감시 폴더 밖"):
        validate_args(parse([*options, "--output-dir", str(watch)]))
    validated = validate_args(parse([*options, "--output-dir", str(tmp_path)]))
    assert validated.codec == codec
    assert not direct_upload_if_single(validated)


@pytest.mark.parametrize(
    "options", [["--keep-temp", "--codec", "vp9"], [], ["--dry-run"], ["--split-duration", "30m"]]
)
def test_watch_rejects_input_containing_conversion_temp_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, options: list[str]
) -> None:
    incoming = tmp_path / "incoming"
    incoming.mkdir()
    temp = incoming / "work"
    monkeypatch.setattr("tubearchive.app.cli.pipeline.io_utils.TEMP_ROOT", temp)
    args = create_parser().parse_args(
        ["--watch", str(incoming), "--upload", "--output-dir", str(tmp_path), *options]
    )
    with pytest.raises(ValueError, match="감시 폴더 밖"):
        validate_args(args)
    assert not temp.exists()


def test_watch_direct_upload_needs_no_separate_output(tmp_path: Path) -> None:
    args = create_parser().parse_args(
        ["--watch", str(tmp_path), "--upload", "--output-dir", str(tmp_path)]
    )
    assert direct_upload_if_single(validate_args(args))


def test_invalid_codec_does_not_allow_original_upload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = tmp_path / "config.toml"
    config.write_text('[general]\ncodec = "av11"\n')
    with pytest.raises(ValueError, match=r"general\.codec"):
        load_config(config)
    monkeypatch.setenv("TUBEARCHIVE_CODEC", "av11")
    with pytest.raises(ValueError, match="TUBEARCHIVE_CODEC"):
        validate_args(create_parser().parse_args(["--upload"]))


@pytest.mark.parametrize(
    ("filename", "flags"),
    [
        ("result_subtitled.mp4", ["--subtitle", "--subtitle-burn"]),
        ("result_timelapse_2x.mp4", ["--timelapse", "2x"]),
    ],
)
def test_upload_never_overwrites_source_with_derived_video(
    tmp_path: Path, filename: str, flags: list[str]
) -> None:
    from tubearchive.app.cli.pipeline import run_pipeline

    source = tmp_path / filename
    source.write_bytes(b"original")
    output = tmp_path / "result.mp4"
    args = validate_args(
        create_parser().parse_args(
            [str(source), "--upload", "--codec", "vp9", "-o", str(output), *flags]
        )
    )
    with (
        patch("tubearchive.app.cli.pipeline.get_temp_dir", return_value=tmp_path / "work"),
        patch("tubearchive.app.cli.pipeline._run_transcoding") as transcode,
        pytest.raises(ValueError, match="입력 파일"),
    ):
        run_pipeline(args)
    transcode.assert_not_called()
    assert source.read_bytes() == b"original"


@pytest.mark.parametrize(
    ("option", "filename"),
    [("--bgm", "music.mp4"), ("--external-audio", "mic.wav"), ("--lut", "color.cube")],
)
def test_edit_input_cannot_be_overwritten_by_upload(
    tmp_path: Path, option: str, filename: str
) -> None:
    from tubearchive.app.cli.main import main

    source = tmp_path / "source.mp4"
    source.touch()
    asset = tmp_path / filename
    asset.write_bytes(b"original")
    output = asset if option == "--bgm" else tmp_path / "out.mp4"
    if output != asset:
        output.hardlink_to(asset)
    config = tmp_path / "empty.toml"
    config.touch()
    argv = [
        "tubearchive",
        str(source),
        "--config",
        str(config),
        "--upload",
        option,
        str(asset),
        "-o",
        str(output),
    ]
    with (
        patch("sys.argv", argv),
        patch("tubearchive.app.cli.main.setup_logging"),
        patch("tubearchive.app.cli.pipeline.get_temp_dir", return_value=tmp_path / "work"),
        patch("tubearchive.app.cli.pipeline._run_transcoding") as transcode,
        patch("tubearchive.app.cli.main._upload_after_pipeline") as send,
        pytest.raises(SystemExit) as error,
    ):
        main()
    assert error.value.code == 1
    transcode.assert_not_called()
    send.assert_not_called()
    assert asset.read_bytes() == b"original"


@pytest.mark.parametrize("suffix", ["srt", "vtt"])
@pytest.mark.parametrize("symlink", [False, True])
def test_subtitle_link_cannot_overwrite_original(
    tmp_path: Path, suffix: str, symlink: bool
) -> None:
    from tubearchive.app.cli.pipeline import run_pipeline

    source = tmp_path / "source.mp4"
    source.write_bytes(b"original")
    output = tmp_path / "out.mp4"
    subtitle = output.with_suffix(f".{suffix}")
    if symlink:
        subtitle.symlink_to(source)
    else:
        subtitle.hardlink_to(source)
    argv = [
        str(source),
        "--upload",
        "--subtitle",
        "--subtitle-burn",
        "--subtitle-format",
        suffix,
        "-o",
        str(output),
    ]
    args = validate_args(create_parser().parse_args(argv))
    with (
        patch("tubearchive.app.cli.pipeline.get_temp_dir", return_value=tmp_path / "work"),
        patch("tubearchive.app.cli.pipeline._run_transcoding") as transcode,
        pytest.raises(ValueError, match="심볼릭 링크" if symlink else "입력 파일"),
    ):
        run_pipeline(args)
    transcode.assert_not_called()
    assert source.read_bytes() == b"original"


@pytest.mark.parametrize("route", ["archive", "configured_move", "timelapse"])
def test_watch_keeps_other_generated_videos_outside_input(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, route: str
) -> None:
    watch = tmp_path / "incoming"
    watch.mkdir()
    options = ["--watch", str(watch), "--upload", "--codec", "vp9", "-o", str(tmp_path / "out.mp4")]
    if route == "archive":
        options += ["--archive-originals", str(watch / "done")]
    elif route == "configured_move":
        monkeypatch.setenv("TUBEARCHIVE_ARCHIVE_POLICY", "move")
        monkeypatch.setenv("TUBEARCHIVE_ARCHIVE_DESTINATION", str(watch / "done"))
    else:
        options += ["--timelapse", "2x", "--output-dir", str(watch)]
    with pytest.raises(ValueError, match="감시 폴더 밖"):
        validate_args(create_parser().parse_args(options))


def test_empty_environment_codec_cannot_mask_configured_conversion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TUBEARCHIVE_CODEC", "")
    config = tmp_path / "config.toml"
    config.write_text('[general]\ncodec = "vp9"\n')
    apply_config_to_env(load_config(config))
    with pytest.raises(ValueError, match="TUBEARCHIVE_CODEC"):
        validate_args(create_parser().parse_args(["--upload"]))


def test_array_of_tables_cannot_mask_codec(tmp_path: Path) -> None:
    config = tmp_path / "config.toml"
    config.write_text('[[general]]\ncodec = "vp9"\n')
    with pytest.raises(ValueError, match="general"):
        load_config(config)


@pytest.mark.parametrize("option", ["--codec", "--external-audio", "--template-outro", "--bgm"])
def test_watch_uses_distinct_outputs_for_converted_uploads(tmp_path: Path, option: str) -> None:
    from tubearchive.app.cli.watch import _run_watch_pipeline

    watch = tmp_path / "incoming"
    watch.mkdir()
    value = "vp9"
    if option != "--codec":
        extra = tmp_path / ("outro.mp4" if option == "--template-outro" else "rec.wav")
        extra.touch()
        value = str(extra)
    parsed = create_parser().parse_args(
        ["--watch", str(watch), "--upload", option, value, "--output-dir", str(tmp_path)]
    )
    validated = validate_args(parsed)
    source = watch / ("가" * 83 + ".mp4")
    source.write_bytes(b"first")

    def convert(args: ValidatedArgs, **kwargs: object) -> Path:
        assert args.output is not None
        args.output.write_bytes(source.read_bytes())
        return args.output

    with (
        patch("tubearchive.app.cli.watch.run_pipeline", side_effect=convert),
        patch(
            "tubearchive.app.cli.watch._upload_after_pipeline",
            side_effect=[ConnectionError, None],
        ) as send,
    ):
        with pytest.raises(ConnectionError):
            _run_watch_pipeline(source, parsed, validated)
        source.write_bytes(b"second")
        _run_watch_pipeline(source, parsed, validated)
    first, second = [call.kwargs["output_path"] for call in send.call_args_list]
    assert first.read_bytes() == b"first"
    assert second.read_bytes() == b"second"
    assert first != second
    assert first.parent == second.parent == tmp_path
    assert len(second.name.encode("utf-8")) <= 255


def test_watch_upload_rejects_fixed_output_before_monitoring(tmp_path: Path) -> None:
    watch = tmp_path / "incoming"
    watch.mkdir()
    parsed = create_parser().parse_args(
        ["--watch", str(watch), "--upload", "--codec", "vp9", "-o", str(tmp_path / "out.mp4")]
    )
    with pytest.raises(ValueError, match="--output-dir"):
        validate_args(parsed)


@pytest.mark.parametrize("option", ["--codec", "--external-audio"])
def test_single_converted_upload_dry_run_reports_no_reuse(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], option: str
) -> None:
    from tubearchive.app.cli.pipeline import _cmd_dry_run

    source = tmp_path / "one.mp4"
    source.touch()
    value = "av1"
    if option == "--external-audio":
        audio = tmp_path / "rec.wav"
        audio.touch()
        value = str(audio)
    args = validate_args(
        create_parser().parse_args([str(source), "--dry-run", "--upload", option, value])
    )
    _cmd_dry_run(args)
    plan = capsys.readouterr().out
    if option == "--codec":
        assert "Video codec: av1" in plan
    assert "Resume enabled: False" in plan


@pytest.mark.parametrize("burn", [False, True])
def test_single_upload_protects_implicit_outputs(tmp_path: Path, burn: bool) -> None:
    from tubearchive.app.cli.pipeline import run_pipeline

    source = tmp_path / "camera.mp4"
    source.write_bytes(b"source")
    output = tmp_path / "out.mp4"
    existing = tmp_path / "out_subtitled.mp4" if burn else output
    existing.write_bytes(b"existing")
    flags = ["--subtitle", "--subtitle-burn", "-o", str(output)] if burn else ["--denoise"]
    args = validate_args(create_parser().parse_args([str(source), "--upload", *flags]))
    with (
        patch("tubearchive.app.cli.pipeline._resolve_output_path", return_value=output),
        patch("tubearchive.app.cli.pipeline.get_temp_dir", return_value=tmp_path / "work"),
        patch(
            "tubearchive.app.cli.pipeline._run_transcoding", side_effect=AssertionError
        ) as transcode,
        pytest.raises(FileExistsError),
    ):
        run_pipeline(args)
    transcode.assert_not_called()
    assert existing.read_bytes() == b"existing"
    assert source.read_bytes() == b"source"


def test_auto_output_created_during_transcoding_survives(tmp_path: Path) -> None:
    from types import SimpleNamespace

    from tubearchive.app.cli.pipeline import run_pipeline

    video = tmp_path / "camera.mp4"
    video.write_bytes(b"camera")
    output = tmp_path / "auto.mp4"
    converted = tmp_path / "edited.mp4"
    converted.write_bytes(b"edited")
    args = validate_args(create_parser().parse_args([str(video), "--upload", "--denoise"]))

    def finish(*_: object) -> list[SimpleNamespace]:
        output.write_bytes(b"other job")
        return [SimpleNamespace(output_path=converted)]

    with (
        patch("tubearchive.app.cli.pipeline._resolve_output_path", return_value=output),
        patch("tubearchive.app.cli.pipeline.get_temp_dir", return_value=tmp_path / "work"),
        patch("tubearchive.app.cli.pipeline._run_transcoding", side_effect=finish),
        patch(
            "tubearchive.app.cli.pipeline._apply_post_merge_processing", side_effect=AssertionError
        ),
        pytest.raises(FileExistsError),
    ):
        run_pipeline(args)
    assert output.read_bytes() == b"other job"


def test_explicit_thumbnail_survives_automatic_extraction(tmp_path: Path) -> None:
    from tubearchive.app.cli.pipeline.postprocess import _generate_thumbnails

    video = tmp_path / "out.mp4"
    video.touch()
    selected = tmp_path / "out_thumb_01.jpg"
    selected.write_bytes(b"selected")
    args = validate_args(
        create_parser().parse_args(
            [str(video), "--upload", "--denoise", "--thumbnail", "--set-thumbnail", str(selected)]
        )
    )
    args.thumbnail_timestamps = ["00:00:01"]
    with patch("tubearchive.infra.ffmpeg.thumbnail.subprocess.run") as extract:
        assert _generate_thumbnails(video, args) == []
    extract.assert_not_called()
    assert selected.read_bytes() == b"selected"
