"""TOML에 정의한 CLI 프리셋 조회와 미디어 옵션 조합."""

import argparse
import logging

from tubearchive.app.cli.validators import parse_timelapse_speed, validate_timelapse_resolution
from tubearchive.config import AppConfig, parse_preset

# 프리셋과 함께 요청해도 미디어 파이프라인에 진입하지 않는 명령.
_COMMANDS = {
    "--detect-silence",
    "--init-config",
    "--reset-build",
    "--reset-upload",
    "--fix-device-models",
    "--export-db",
    "--import-db",
    "--run-hook",
    "--notify-test",
    "--upload-only",
    "--setup-youtube",
    "--youtube-auth",
    "--list-playlists",
    "--project-list",
    "--project-detail",
    "--status",
    "--status-detail",
    "--stats",
    "--catalog",
    "--search",
    "--device",
}
_IMPLIED = {
    "denoise": {"denoise_level"},
    "video_denoise": {"video_denoise_level"},
    "stabilize": {"stabilize_strength", "stabilize_crop"},
}
# TOML 항목과 CLI가 다른 이름을 쓰거나, 켜기와 끄기가 별도 옵션인 경우.
_OPTIONS = {
    "bgm_path": ("--bgm",),
    "group_sequences": ("--group", "--no-group"),
    "auto_lut": ("--auto-lut", "--no-auto-lut"),
    "auto_white_balance": ("--auto-wb", "--no-auto-wb"),
    "fade_duration": ("--fade-duration", "--no-fade"),
}


def _read(table: dict[str, object], name: str) -> dict[str, object]:
    if name not in table:
        available = ", ".join(_available(table)) or "없음"
        raise ValueError(f"알 수 없는 프리셋 {name!r}. 사용 가능한 프리셋: {available}")
    values = parse_preset(name, table[name])
    speed = values.get("timelapse")
    if isinstance(speed, str):
        try:
            parse_timelapse_speed(speed)
        except ValueError:
            raise ValueError(f"presets.{name}.timelapse 배속을 확인하세요.") from None
    resolution = values.get("timelapse_resolution")
    if isinstance(resolution, str):
        try:
            validate_timelapse_resolution(resolution)
        except ValueError:
            raise ValueError(f"presets.{name}.timelapse_resolution 해상도를 확인하세요.") from None
    return values


def _available(table: dict[str, object]) -> list[str]:
    available = []
    for name in sorted(table):
        try:
            _read(table, name)
        except ValueError:
            logging.getLogger(__name__).warning(
                "설정이 올바르지 않은 프리셋을 제외했습니다. %s", name
            )
        else:
            available.append(name)
    return available


def _apply(args: argparse.Namespace, provided: frozenset[str], values: dict[str, object]) -> None:
    disabled = set()
    for key, value in values.items():
        flags = _OPTIONS.get(key, ("--" + key.replace("_", "-"),))
        if provided.intersection(flags) or (key == "parallel" and args.parallel is not None):
            continue
        if key in _IMPLIED and any(
            "--" + item.replace("_", "-") in provided for item in _IMPLIED[key]
        ):
            continue
        if key == "group_sequences":
            args.group, args.no_group = value, not value
        elif key == "bgm_path":
            args.bgm = value
            args.preset_bgm = True
        else:
            setattr(args, key, value)
        if value is False:
            disabled.add(key)
    # argparse의 store_true 기본값과 프리셋에 명시된 false를 구분한다.
    args.preset_disabled = disabled


def handle_presets(
    args: argparse.Namespace, config: AppConfig, provided: frozenset[str], *, master: bool
) -> bool:
    """조회 명령이면 결과를 출력하고 True를 반환한다."""
    if not provided.intersection({"--preset", "--preset-list", "--preset-show"}):
        return False
    if (
        master
        or config.general.audio_master is not None
        or config.general.audio_master_manifest is not None
    ):
        raise ValueError("--audio-master와 CLI 프리셋은 함께 사용할 수 없습니다.")
    table = config.presets
    if table is None:
        raise ValueError("[presets]는 테이블이어야 합니다.")
    names = {
        key: value
        for key, value in table.items()
        if key
        and key == key.strip()
        and key.isprintable()
        and "," not in key
        and not key.startswith("-")
    }
    if len(names) != len(table):
        logging.getLogger(__name__).warning("사용할 수 없는 프리셋 이름을 목록에서 제외했습니다.")
    table = names
    if "--preset" not in provided:
        # -j2 또는 -voFILE처럼 붙여 입력한 단축 옵션도 파싱된 값으로 확인한다.
        if (
            args.targets
            or args.parallel is not None
            or args.output is not None
            or args.verbose
            or provided - {"--config", "--preset-list", "--preset-show"}
        ):
            raise ValueError("프리셋 조회에는 --config만 함께 사용할 수 있습니다.")
        if "--preset-list" in provided:
            print("\n".join(_available(table)) or "등록된 CLI 프리셋이 없습니다.")
        else:
            import tomlkit

            name = args.preset_show
            print(tomlkit.dumps({"presets": {name: _read(table, name)}}), end="")
        return True
    if conflicts := provided & _COMMANDS:
        raise ValueError(f"--preset과 {min(conflicts)}는 함께 사용할 수 없습니다.")

    combined: dict[str, object] = {}
    for group in args.preset:
        for name in group.split(","):
            values = _read(table, name.strip())
            for effect, settings in _IMPLIED.items():
                if settings.intersection(values):
                    values.setdefault(effect, True)
            combined.update(values)
    # 프리셋이 배속을 정하고 CLI가 해상도를 지정한 경우에만 둘을 함께 검증한다.
    if (
        "timelapse" in combined
        and "--timelapse" not in provided
        and "--timelapse-resolution" in provided
    ):
        validate_timelapse_resolution(args.timelapse_resolution)
    _apply(args, provided, combined)
    return False
