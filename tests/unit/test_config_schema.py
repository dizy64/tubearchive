"""일반 설정과 PCM 입력의 검증 경계 및 환경변수 우선순위."""

from pathlib import Path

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
    default = config.ConfigDefaults(
        config.ENV_NORMALIZE_AUDIO, config.parse_env_bool, fallback=True, config_value=False
    )
    assert default.get() is False
    monkeypatch.setenv(config.ENV_NORMALIZE_AUDIO, " YES ")
    assert default.get() is True
    monkeypatch.setenv(config.ENV_NORMALIZE_AUDIO, "")
    assert default.get() is False
    monkeypatch.delenv(config.ENV_NORMALIZE_AUDIO)
    assert config.get_default_normalize_audio() is True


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
