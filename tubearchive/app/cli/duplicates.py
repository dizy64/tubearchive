"""중복 스캔과 조회 전용 CLI. 제외 판단은 보존할 대표 영상과 직접 비교한다."""

import argparse
import logging
import sqlite3
import subprocess
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path

from tubearchive.app.cli.parser import DEFAULT_DUPLICATE_THRESHOLD, NON_PIPELINE_COMMANDS
from tubearchive.app.cli.validators import ValidatedArgs
from tubearchive.config import AppConfig, apply_config_to_env
from tubearchive.domain.media import scanner
from tubearchive.domain.media.fingerprint import Fingerprint
from tubearchive.domain.models.video import VideoFile
from tubearchive.infra.db.read_only import read_only_database_session
from tubearchive.infra.db.repository import VideoRepository
from tubearchive.infra.db.schema import get_default_db_path

logger = logging.getLogger(__name__)


class AllVideosSkippedError(Exception):
    """자동 제외 후 처리할 입력이 없어 결과 파일이 생기지 않았다."""


@dataclass(frozen=True)
class _Candidate:
    path: Path
    fingerprint: Fingerprint
    processed_at: str | None = None


def _stamp(path: Path) -> tuple[int, int, int, int]:
    info = path.stat()
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


@dataclass
class DuplicateScan:
    retained: list[VideoFile] = field(default_factory=list)
    fingerprints: dict[Path, str] = field(default_factory=dict)
    stamps: dict[Path, tuple[int, int, int, int]] = field(default_factory=dict)
    _source_error: OSError | ValueError | None = field(default=None, init=False)

    def check_source(self, path: Path) -> None:
        """현재 파일이 스캔 당시의 원본인지 확인한다."""
        try:
            if _stamp(path) != self.stamps.get(path):
                raise ValueError(f"중복 확인 중 원본이 변경됐습니다. {path}")
        except (OSError, ValueError) as exc:
            # 일시적인 접근 실패도 최종 검증까지 유지해 미백업 원본 보관을 막고 원인을 전달한다.
            if self._source_error is None:
                self._source_error = exc
            raise

    def check_sources(self) -> None:
        """스캔 중 또는 처리 중 원본이 바뀌면 오래된 지문을 확정하지 않는다."""
        if self._source_error is not None:
            raise self._source_error
        for path in self.stamps:
            self.check_source(path)


def _history() -> list[_Candidate]:
    if not get_default_db_path(create_directory=False).exists():
        return []
    try:
        with read_only_database_session() as conn:
            rows = VideoRepository(conn).processed_fingerprints()
    except sqlite3.Error as exc:
        raise ValueError("이전 영상 지문을 읽지 못했습니다.") from exc
    result = []
    for row in rows:
        fp = Fingerprint.parse(row.phash)
        if fp is not None:
            result.append(_Candidate(row.original_path, fp, row.processed_at))
        else:
            logger.warning("읽을 수 없는 영상 지문을 제외합니다. %s", row.original_path)
    return result


def find_duplicates(videos: list[VideoFile], threshold: float, *, skip: bool) -> DuplicateScan:
    """기존 병합 기록과 이번 입력에서 실제로 남는 영상만 대표로 사용한다."""
    result = DuplicateScan()
    buckets: dict[int, list[_Candidate]] = defaultdict(list)
    for previous in _history():
        buckets[previous.fingerprint.duration_ms // 100].append(previous)

    groups: dict[_Candidate, list[tuple[Path, float, bool]]] = defaultdict(list)
    print(f"\n=== 중복 영상 확인 (기준 {threshold:.1%}) ===")
    for video in videos:
        path = video.path
        try:
            result.stamps[path] = _stamp(path)
            fp = scanner.scan_fingerprint(path)
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            if skip and path not in result.stamps:
                # 최초 파일 정보 없이 처리하면 보관 전에 같은 원본인지 검증할 수 없다.
                raise
            print(f"확인 불가 · 자동 제외 안 함 · {path}")
            logger.warning("영상 지문 분석 실패 (%s) %s", type(exc).__name__, path)
            result.retained.append(video)
            continue
        # 길이 차이가 100ms를 넘는 영상은 유사도 계산에서 제외된다.
        key = fp.duration_ms // 100
        best: _Candidate | None = None
        safe = False
        score = 0.0
        for nearby in (key, key - 1, key + 1):
            for candidate in buckets.get(nearby, []):
                similarity = fp.similarity(candidate.fingerprint)
                if similarity < threshold:
                    continue
                eligible = fp.can_skip(candidate.fingerprint)
                if best is None or (eligible, similarity) > (safe, score):
                    best, safe, score = candidate, eligible, similarity
        if best is not None:
            groups[best].append((path, score, safe))
            if safe:
                if skip:
                    logger.info("중복 영상 제외 %s (기준 %s, %.1f%%)", path, best.path, score * 100)
                continue
        buckets[key].append(_Candidate(path, fp))
        result.retained.append(video)
        result.fingerprints[path] = fp.serialize()

    result.check_sources()
    for index, (representative, matches) in enumerate(groups.items(), 1):
        when = (
            f"이전 처리 {representative.processed_at}"
            if representative.processed_at
            else "이번 입력"
        )
        print(f"그룹 {index} · {representative.path} ({when})")
        for member, confidence, allowed in matches:
            decision = ("제외" if skip else "중복") if allowed else "유사 · 자동 제외 안 함"
            print(f"  {confidence:.1%} · {decision} · {member}")
    count = len(result.retained)
    print(f"총 {len(videos)}개 · 중복 {len(videos) - count}개 · 유지 {count}개")
    return result


def handle_duplicate_options(
    args: argparse.Namespace, config: AppConfig, provided: frozenset[str], *, master: bool
) -> bool:
    """조회를 수행할 때는 DB 설정을 적용하되 훅·감시·업로드는 시작하지 않는다."""
    if not provided.intersection(
        {"--check-duplicates", "--skip-duplicates", "--duplicate-threshold"}
    ):
        return False
    if (
        master
        or config.general.audio_master is not None
        or config.general.audio_master_manifest is not None
    ):
        raise ValueError("--audio-master와 중복 검사는 함께 실행할 수 없습니다.")
    if "--skip-duplicates" in provided:
        conflicts = provided & (NON_PIPELINE_COMMANDS | {"--preset-list", "--preset-show"})
        if conflicts:
            raise ValueError(f"--skip-duplicates와 {min(conflicts)}는 함께 실행할 수 없습니다.")
        return False

    allowed = {
        "--check-duplicates",
        "--duplicate-threshold",
        "--sort",
        "--include-only",
        "--exclude",
        "--config",
        "--dry-run",
        "--verbose",
        "-v",
    }
    if provided - allowed or args.output is not None or args.parallel is not None:
        raise ValueError("중복 조회에는 입력과 필터, 정렬, 임계값만 지정할 수 있습니다.")

    from tubearchive.app.cli.pipeline import _apply_ordering

    apply_config_to_env(config)

    try:
        targets = [Path(target).expanduser() for target in args.targets]
    except RuntimeError as exc:
        raise ValueError("입력 경로를 해석하지 못했습니다.") from exc
    options = ValidatedArgs(
        targets=targets,
        output=None,
        output_dir=None,
        no_resume=True,
        keep_temp=False,
        dry_run=True,
        sort_key=args.sort or "time",
        exclude_patterns=args.exclude,
        include_only_patterns=args.include_only,
    )
    try:
        videos = scanner.scan_videos(targets)
    except OSError as exc:
        raise ValueError(f"중복 검사 입력을 읽지 못했습니다. {exc}") from exc
    if not videos:
        raise ValueError("No video files found")
    videos = _apply_ordering(videos, options, allow_interactive=False)
    scanner.check_source_speeds(videos)
    find_duplicates(
        videos, getattr(args, "duplicate_threshold", DEFAULT_DUPLICATE_THRESHOLD), skip=False
    )
    return True
