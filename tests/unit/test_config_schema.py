"""일반 설정과 PCM 입력의 검증 경계 및 환경변수 우선순위."""

import os
from pathlib import Path
from unittest.mock import patch

import pytest

from tubearchive import config


@pytest.mark.parametrize(
    ("section", "name", "value"),
    [
        ("watch", "stability_checks", "true"),
        ("watch", "poll_interval", "true"),
        ("watch", "poll_interval", "inf"),
        ("general", "fade_duration", "inf"),
        ("general", "silence_min_duration", "inf"),
        ("general", "fade_duration", "9" * 400),
    ],
)
def test_invalid_numeric_setting_does_not_affect_other_fields(
    tmp_path: Path, section: str, name: str, value: str, caplog: pytest.LogCaptureFixture
) -> None:
    path = tmp_path / "config.toml"
    path.write_text(f"{section}.{name} = {value}\ngeneral.denoise = true\n")

    parsed = config.load_config(path)
    assert getattr(getattr(parsed, section), name) is None
    assert parsed.general.denoise is True
    assert f"{section}.{name}" in caplog.text


@pytest.mark.parametrize("value", ["inf", "-inf", "nan", "1e400"])
def test_nonfinite_env_times_use_defaults(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    monkeypatch.setenv(config.ENV_WATCH_POLL_INTERVAL, value)
    monkeypatch.setenv(config.ENV_FADE_DURATION, value)
    assert config.get_default_watch_poll_interval() == 1.0
    assert config.get_default_fade_duration() == 0.5


@pytest.mark.parametrize("setting", ["watch.poll_interval = true", "general.fade_duration = inf"])
def test_invalid_pcm_option_still_fails_before_field_can_be_ignored(
    tmp_path: Path, setting: str
) -> None:
    path = tmp_path / "config.toml"
    path.write_text(setting)
    with pytest.raises(ValueError, match="--audio-master"):
        config.load_config(path, strict_audio_master=True)


def test_overwrite_only_updates_mapped_values(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    path = tmp_path / "config.toml"
    path.write_text(
        "general.fade_duration = 0\n"
        "general.normalize_audio = false\n"
        "notification.macos.sound = false\n"
        "notification.on_error = true\n"
        "watch.paths = [' a ', '', 'b']\n"
        "youtube.playlist = 'list-1'\n"
        "youtube.upload_privacy = 'private'\n"
        "archive.policy = 'keep'\n"
    )
    parsed = config.load_config(path)
    env = {
        config.ENV_NORMALIZE_AUDIO: "",
        config.ENV_FADE_DURATION: "1",
        config.ENV_BACKUP_INCLUDE_ORIGINALS: "true",
        config.ENV_ARCHIVE_DESTINATION: "unchanged",
    }
    monkeypatch.setattr(config.os, "environ", env.copy())
    config.apply_config_to_env(parsed)
    assert config.os.environ == {
        **env,
        config.ENV_NOTIFY_MACOS_SOUND: "false",
        config.ENV_WATCH_PATHS: "a,b",
        config.ENV_YOUTUBE_PLAYLIST: "list-1",
        config.ENV_ARCHIVE_POLICY: "keep",
    }
    config.apply_config_to_env(parsed, overwrite=True)
    assert config.os.environ[config.ENV_NORMALIZE_AUDIO] == "false"
    assert config.os.environ[config.ENV_BACKUP_INCLUDE_ORIGINALS] == "false"
    assert config.get_default_fade_duration() == 0.0
    assert config.os.environ[config.ENV_ARCHIVE_DESTINATION] == "unchanged"


def test_explicit_env_takes_priority_over_config_and_falsy_values_survive(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(config.ENV_NORMALIZE_AUDIO, raising=False)
    assert config.get_default_normalize_audio() is True
    file_defaults = config.AppConfig(general=config.GeneralConfig(normalize_audio=False))
    with patch.dict(os.environ):
        config.apply_config_to_env(file_defaults)
        assert config.get_default_normalize_audio() is False
    monkeypatch.setenv(config.ENV_NORMALIZE_AUDIO, " YES ")
    with patch.dict(os.environ):
        config.apply_config_to_env(file_defaults)
        assert config.get_default_normalize_audio() is True
    monkeypatch.setenv(config.ENV_NORMALIZE_AUDIO, "")
    assert config.get_default_normalize_audio() is False


@pytest.mark.parametrize(
    "entry",
    [
        'general.output_dir = " "',
        'archive.policy = "DELETE"',
        "general.parallel = true",
        'watch.paths = ["ok", " "]',
        'hooks.on_merge = ["demo", 5]',
        'notification.telegram = "invalid"',
        'notification.macos.enabled = "no"',
        '[[general]]\naudio_master = "example.wav"',
    ],
)
def test_master_rejects_invalid_options_instead_of_discarding_them(
    tmp_path: Path, entry: str
) -> None:
    path = tmp_path / "config.toml"
    path.write_text(entry)
    with pytest.raises(ValueError, match="--audio-master"):
        config.load_config(path, strict_audio_master=not entry.startswith("[[general]]"))


def test_invalid_table_in_regular_mode_preserves_other_sections(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    path = tmp_path / "config.toml"
    path.write_text('notification.telegram = "bad"\narchive.policy = "keep"\n')
    parsed = config.load_config(path)
    assert parsed.notification.telegram == config.TelegramConfig()
    assert parsed.archive.policy == "keep"
    assert "notification.telegram" in caplog.text


def test_pcm_leaves_nonconflicting_fields_on_standard_validation(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    path.write_text('youtube.upload_privacy = "bad"\nnotification.macos.sound = 1\n')
    parsed = config.load_config(path, strict_audio_master=True)
    assert parsed.youtube.upload_privacy is None
    assert parsed.notification.macos.sound is None


@pytest.mark.parametrize("overwrite", [True, False])
def test_invalid_env_string_leaves_entire_environment_unchanged(
    tmp_path: Path, overwrite: bool
) -> None:
    path = tmp_path / "config.toml"
    path.write_text(r'archive.policy = "delete"' + "\n" + r'watch.log_path = "bad\u0000log"')
    parsed = config.load_config(path)
    before = {config.ENV_ARCHIVE_POLICY: "keep"} if overwrite else {}
    with patch.dict(os.environ, before, clear=True):
        with pytest.raises(ValueError):
            config.apply_config_to_env(parsed, overwrite=overwrite)
        assert dict(os.environ) == before


def test_preserved_env_key_skips_invalid_file_value() -> None:
    parsed = config.AppConfig(watch=config.WatchConfig(log_path="bad\x00path"))
    with patch.dict(os.environ, {config.ENV_WATCH_LOG: "existing.log"}, clear=True):
        config.apply_config_to_env(parsed)
        assert os.environ[config.ENV_WATCH_LOG] == "existing.log"


@pytest.mark.parametrize("prefix", [[], ["tui"]])
def test_cli_rejects_invalid_environment_without_printing_input(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], prefix: list[str]
) -> None:
    from tubearchive.app.cli.main import main

    path = tmp_path / "config.toml"
    path.write_text(r'notification.telegram.chat_id = "private-value\u0000bad"')
    with (
        patch.dict(os.environ, {}, clear=True),
        patch("sys.argv", ["tubearchive", *prefix, "--config", str(path)]),
        patch("tubearchive.app.cli.main.run_pipeline") as pipeline,
        patch("tubearchive.app.tui.launch_tui") as launch,
        pytest.raises(SystemExit) as error,
    ):
        main()
    assert error.value.code == 2
    pipeline.assert_not_called()
    launch.assert_not_called()
    message = capsys.readouterr().err
    assert "private-value" not in message
    assert config.ENV_TELEGRAM_CHAT_ID in message


@pytest.mark.parametrize(
    ("model", "raw", "expected"),
    [
        (config.WatchConfig, {"paths": "a"}, config.WatchConfig()),
        (config.WatchConfig, {"paths": [" a ", " "]}, config.WatchConfig(paths=("a",))),
        (
            config.ColorGradingConfig,
            {"device_wb": {"one": "cloudy", "two": "unknown"}},
            config.ColorGradingConfig(device_wb={"one": "cloudy"}),
        ),
        (config.GeneralConfig, {"subtitle_lang": " Ko "}, config.GeneralConfig(subtitle_lang="ko")),
    ],
)
def test_section_rules_do_not_depend_on_diagnostic_prefix(
    model: type[object], raw: dict[str, object], expected: object
) -> None:
    assert config._parse_section(model, raw) == expected


@pytest.mark.parametrize(
    ("model", "raw"),
    [
        (config.GeneralConfig, {"parallel": 0}),
        (config.HooksConfig, {"on_merge": ["ok", " "]}),
        (config.WatchConfig, {"paths": ["ok", "bad\x00path"]}),
    ],
)
def test_pcm_checks_original_values_under_another_prefix(
    model: type[object], raw: dict[str, object]
) -> None:
    with pytest.raises(ValueError, match=r"--audio-master: invalid config value at custom\."):
        config._parse_section(model, raw, "custom", master=True)


def test_file_and_environment_share_the_declared_limits(monkeypatch: pytest.MonkeyPatch) -> None:
    from dataclasses import dataclass

    @dataclass(frozen=True)
    class Limits(config.AppConfig):
        volume: float | None = config._setting(None, "TEST_VOLUME", minimum=0, maximum=2)
        interval: float | None = config._setting(None, "TEST_INTERVAL", positive=True, fallback=1.0)
        quality: str | None = config._setting(None, "TEST_QUALITY", choices=("custom",))

    volume = config.ConfigDefaults[float | None].bind(Limits, "volume")
    interval = config.ConfigDefaults[float].bind(Limits, "interval")
    quality = config.ConfigDefaults[str | None].bind(Limits, "quality")
    parsed = config._parse_section(Limits, {"volume": 1.5, "interval": 0.5, "quality": "custom"})
    with patch.dict(os.environ, {}, clear=True):
        config.apply_config_to_env(parsed)
        assert (volume(), interval(), quality()) == (1.5, 0.5, "custom")

    monkeypatch.setenv("TEST_VOLUME", "2.1")
    monkeypatch.setenv("TEST_INTERVAL", "0")
    monkeypatch.setenv("TEST_QUALITY", "standard")
    assert (volume(), interval(), quality()) == (None, 1.0, None)


def test_list_field_round_trips_through_the_environment() -> None:
    original = config.AppConfig(youtube=config.YouTubeConfig(playlist=["first", "second"]))
    with patch.dict(os.environ, {}, clear=True):
        config.apply_config_to_env(original)
        assert config.get_default_youtube_playlist() == original.youtube.playlist


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ([" first ", "", "second ", "  "], ["first", "second"]),
        (["first, second", "third"], ["first", "second", "third"]),
        (["", "  "], []),
    ],
)
def test_playlist_uses_the_same_ids_as_upload(
    source: list[str], expected: list[str], tmp_path: Path
) -> None:
    from tubearchive.app.cli.upload import resolve_playlist_ids

    path = tmp_path / "config.toml"
    original = config.AppConfig(youtube=config.YouTubeConfig(playlist=source))
    config.save_config(original, path)
    loaded = config.load_config(path)
    assert loaded.youtube.playlist == source
    with patch.dict(os.environ, {}, clear=True):
        config.apply_config_to_env(loaded)
        assert resolve_playlist_ids(None) == expected
        assert config.get_default_youtube_playlist() == expected
        assert resolve_playlist_ids(["explicit"]) == ["explicit"]
