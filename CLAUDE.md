# TubeArchive 개발 지침

여러 기기의 영상을 HEVC 10-bit로 표준화하고 병합하는 macOS 도구다. VideoToolbox를 우선 사용하며 실패 시 libx265 경로를 유지한다. Python 3.14+, uv와 strict mypy를 사용한다. `AGENTS.md`는 이 파일을 가리키는 링크다.

## 작업 범위와 실행

- 옵션·설정·사용 예시는 [README](README.md)와 `uv run tubearchive --help`에서 확인한다. 처리 순서와 책임은 [모듈별 참고 문서](docs/architecture.md), TUI는 [사용자 가이드](docs/tui.md)에서 해당 부분을 읽는다. 실제 동작과 기본값은 소스와 테스트로 확인한다.
- FFmpeg·ffprobe가 필요하다. Nikon·Canon·Sony 등의 MakerNote 분석에는 exiftool도 필요하다. 올바른 입력·출력 경로와 원본 보존 정책을 확인한다. 원본 이동·삭제, 외부 업로드와 알림은 승인된 범위에서만 수행한다.
- CLI와 TUI는 같은 검증·옵션 변환 경로를 사용한다. 순수 정책은 `domain/`, 입출력은 `infra/`, 명령 처리와 실행 순서는 `app/`에서 확인한다. 타입 힌트와 logger, Path 객체를 사용한다.
- 안정적인 기능 추가·변경을 마치면 기존 릴리스 관례에 따라 버전을 올린다. `pyproject.toml`과 `tubearchive/__init__.py`를 함께 갱신한다. 개발 중에는 `uv run`으로 현재 소스를 확인한다. 설치본 재사용 문제가 있으면 실행 경로와 버전부터 대조한다.

## 검증

관련 단위 테스트에서 실패 조건부터 확인한다. 새 기능의 실제 FFmpeg 경계는 임시 DB와 합성 입력으로 검증한다. 커밋 훅은 설치 상태에 따라 실행되므로 아래 명령과 실제 결과를 기준으로 판단한다.

```sh
uv run ruff check tubearchive/ tests/
uv run ruff format --check tubearchive/ tests/
uv run mypy tubearchive/
uv run pytest tests/unit/ -q
```

의존성이 바뀌면 `uv run pip-audit`를 실행한다. 실제 FFmpeg가 필요한 `tests/e2e/`는 PR 워크플로에서 검증한다. 기존 `scripts/pre-commit`은 Ruff·mypy·단위 테스트와 의존성 변경 시 보안 감사를 수행한다. `scripts/pre-push`가 설치된 경우 단위 테스트도 실행한다. 설치 스크립트는 기존 훅 경로를 변경하므로 현재 설정을 먼저 확인한다.

### 문서 관리

- `README.md`는 첫인상, 핵심 기능, 빠른 시작, 주요 문서 링크 중심으로 유지한다.
- 다국어 README는 `README.en.md`, `README.ja.md`처럼 루트에 두고, 상단 언어 링크를 서로 갱신한다.
- 사용자 가이드, CLI 레퍼런스, 기여 가이드처럼 공개 가능한 문서는 `docs/` 아래에 둔다.
- 내부 플랜/기획/초안/메모는 공개 문서와 섞지 않고 `docs/plans/`, `docs/planning/`, `docs/proposals/`, `docs/drafts/`, `docs/notes/`에 둔다.
- `.gitignore`는 공개 `docs/` 전체를 무시하지 않고, 내부 문서 디렉토리와 `*plan*.md`, `*proposal*.md`, `*draft*.md`, `*기획*.md`, `*계획*.md` 같은 플랜/기획 파일만 제외한다.
- README에서 참조하는 이미지/스크린샷은 추적 가능한 경로(예: `assets/readme/`)에 저장하고, 링크 검증으로 누락을 확인한다.
- 문서만 바꾸는 작업은 단위 테스트 대신 `git diff --check`, README 링크/자산 존재 검증을 최소 게이트로 삼는다.

## 미디어 변경 시 지킬 계약

- loudnorm은 클립 간 상대 음량을 보존하도록 병합 후 전체에 한 번 적용한다. 외부 오디오가 짧을 때도 영상 길이를 보존한다.
- 긴 녹음의 구간 선택·신뢰도·중복 보정 방지와 회귀 기준은 [외부 오디오 설계](docs/architecture.md#외부-오디오-설계-메모)를 따른다. 인트로·아웃트로는 매칭 대상에서 제외한다.

### 입력 스트림 변형 테스트 체크리스트
새 기능(특히 오디오/필터 관련)을 추가할 때 아래 케이스를 반드시 고려:

| 케이스 | 발생 조건 | 테스트 포인트 |
|--------|----------|--------------|
| 비디오 + 정상 오디오 | Nikon, iPhone, GoPro 일반 촬영 | 기본 Happy Path |
| 비디오만 (오디오 스트림 없음) | DJI/GoPro 타임랩스 모드 | `-map 0:a:0` 실패 방지, `has_audio=False` 분기 |
| 비디오 + 무음 오디오 | DJI 드론 고고도 등 | loudnorm `-inf` 처리, FFmpeg 분석 결과 극단값 검증 |
| 비디오 + 다중 오디오 트랙 | 외부 마이크 + 내장 마이크 | 스트림 선택 로직, `audio_stream_count > 1` → 트랜스코딩 스킵 차단 |
| 비디오 + 외부 레코더 오디오 | 전용 보이스레코더 등 별도 WAV 녹음 | replace/mix 매핑, 후보 선택, offset, clap sync 신뢰도, drift tempo |
| 세로 영상 (`is_portrait`) | iPhone 세로 촬영 | blur background + overlay 필터 체인, 트랜스코딩 스킵 차단 |
| HDR 영상 (HLG/PQ) | iPhone Dolby Vision, DJI D-Log | colorspace 변환 필터, 트랜스코딩 스킵 차단 |

- FFmpeg 분석 출력(`loudnorm`, `silencedetect` 등)은 `float()` 변환 후 **유한성(`math.isfinite`) 및 범위 검증** 필수
- 새 기기 지원 추가 시 `ffprobe -show_streams`로 스트림 구성을 먼저 확인할 것
- **트랜스코딩 스킵 안전 조건**: LUT/vidstab/denoise/template intro·outro/HDR/portrait/VFR/다중오디오 중 하나라도 활성이면 반드시 스킵 차단 (`_can_skip_transcoding` early-exit 목록 참고)
- 외부 오디오 자동 싱크는 “음역대가 비슷함”만으로 확정하지 않는다. 음역대/스펙트럼은 후보 점수로만 쓰고, 최종 offset은 clap/tone transient 또는 시간축 envelope correlation으로 검증한다.
- 긴 외부 녹음 구간 매칭은 `--external-audio-scope long`에서 사전 분석으로 수행한다. 각 클립에 카메라 내장 오디오가 없으면 envelope 매칭을 할 수 없으므로 실패시킨다.
- `external_audio_mode=mix`는 카메라 오디오가 있어야 의미가 있다. 오디오 없는 영상에서는 replace와 동일하게 외부 오디오만 사용하는 경로를 유지한다.

### FFmpeg 필터 검증
모든 필터 체인은 구현 전 CLI로 사전 검증:
```bash
ffprobe -v quiet -print_format json -show_streams input.mov  # 메타데이터 확인
ffmpeg -i input.mov -filter_complex "..." -c:v hevc_videotoolbox -t 5 test.mp4
```

### DB 작업
- **모든 DB 접근은 Repository 패턴** (`VideoRepository`, `TranscodingJobRepository`, `MergeJobRepository`, `SplitJobRepository`, `ArchiveHistoryRepository`, `BackupHistoryRepository`, `ProjectRepository`)
- CLI에서 raw SQL 직접 실행 금지 — 새 쿼리가 필요하면 Repository에 메서드 추가
- DB 연결은 `database_session()` context manager 사용 (자동 close 보장)
- 상태 변경은 트랜잭션 사용
- `progress_percent`: 0–100 범위 체크 제약
- `status`: ENUM 제약 ('pending', 'processing', 'completed', 'failed', 'merged')

### 플랫폼 고려사항
- 파일 생성 시간: macOS `stat.st_birthtime` (st_ctime 아님)
- 임시 파일: `/tmp/tubearchive/` (작업 완료 시 자동 삭제)
