# TubeArchive 개발 지침

여러 기기의 영상을 HEVC 10-bit로 표준화하고 병합하는 macOS 도구다. VideoToolbox를 우선 사용하며 실패 시 libx265 경로를 유지한다. Python 3.14+, uv와 strict mypy를 사용한다. `AGENTS.md`는 이 파일을 가리키는 링크다.

## 작업 범위와 실행

- 옵션·설정·사용 예시는 [README](README.md)와 `uv run tubearchive --help`에서 확인한다. 처리 순서와 책임은 [모듈별 참고 문서](docs/architecture.md), TUI는 [사용자 가이드](docs/tui.md)에서 해당 부분을 읽는다. 실제 동작과 기본값은 소스와 테스트로 확인한다.
- FFmpeg·ffprobe가 필요하다. Nikon·Canon·Sony 등의 MakerNote 분석에는 exiftool도 필요하다. 올바른 입력·출력 경로와 원본 보존 정책을 확인한다. 원본 이동·삭제, 외부 업로드와 알림은 승인된 범위에서만 수행한다.
- CLI와 TUI는 같은 검증·옵션 변환 경로를 사용한다. 순수 정책은 `domain/`, 입출력은 `infra/`, 명령 처리와 실행 순서는 `app/`에서 확인한다. 타입 힌트와 logger, Path 객체를 사용한다.
- 개발 중에는 `uv run`으로 현재 소스를 확인한다. 설치본 재사용 문제가 있으면 실행 경로와 버전부터 대조한다.

## `main`에 바로 반영하는 변경

기능이 바뀌지 않는 변경은 프로젝트 버전을 올리지 않고 `main`에 바로 반영한다. 문서, 테스트, CI, 개발 도구와 환경, 저장소 지침처럼 설치한 프로그램의 동작과 배포 의존성에 영향이 없는 작업이 해당한다.

- 최신 `main`에서 분기해 PR 없이 직접 push하거나, `main` 대상 PR을 만들어 CI와 리뷰를 확인하고 병합한다.
- 직접 push하기 전에는 변경에 맞는 검사를 통과시키고, push한 뒤 `main` CI 결과를 확인한다.
- 기능 변경이 섞였거나 영향이 분명하지 않으면 아래 릴리스 절차를 따른다.
- 릴리스 PR을 병합한 뒤 `publish`가 끝날 때까지는 `main`에 반영하지 않는다.

## 릴리스 절차

기능이 바뀌는 변경은 다음 순서로 릴리스한다.

1. 최신 `main`에서 한 주기 동안 공유할 `release/next`를 만든다. 진행 중인 브랜치가 있으면 이어서 쓴다. 기능 작업 브랜치는 여기서 분기하고 개별 PR의 대상도 `release/next`로 지정한다. 각 PR의 최종 CI·자동 리뷰와 미해결 의견을 확인한 뒤 병합한다. 개별 작업에서는 프로젝트 버전을 올리거나 태그를 만들지 않는다.
2. 포함할 작업을 모두 병합한 뒤 `main`의 최신 변경을 반영하고 함께 검증한다. GitHub Actions의 [Release](.github/workflows/release.yml)는 항상 `main`에서 수동 실행한다. `preview`로 직전 태그 이후의 변경과 다음 버전을 확인한다. 호환되는 기능 추가는 minor, 수정은 patch로 정하고 한 묶음에서 가장 큰 변경을 기준으로 삼는다. 호환성을 깨는 변경은 1.0.0 전까지는 minor, 그 뒤에는 major로 올리고 릴리스 노트의 **업데이트 시 참고 사항**에 필요한 조치를 적는다.
3. 아래 기준으로 `docs/releases/vX.Y.Z.md`를 작성해 `release/next`에 포함한다. 같은 증가 단위와 확인한 버전으로 `prepare`를 한 번 실행한다. `pyproject.toml`, `tubearchive/__init__.py`, `uv.lock`의 프로젝트 버전만 함께 바뀌었는지 확인한다. 검증 중 수정이 생기면 같은 버전에서 고치고 재검증한다.
4. `release/next`에서 `main`으로 릴리스 PR 하나를 연다. 포함된 PR·종료할 이슈·통합 검증 결과·릴리스 노트를 연결한다. 최종 CI와 자동 리뷰를 통과하고 미해결 의견이 없을 때 병합한다.
5. 병합한 `main` 커밋의 CI 성공을 확인하고 게시 승인을 받은 범위에서 `publish`를 실행한다. 게시가 끝날 때까지 `main`에 다른 변경을 넣지 않는다. `vX.Y.Z` 태그가 해당 커밋을 가리키고 GitHub 릴리스 본문이 검토한 노트와 일치하는지 확인한다. 다음 주기는 최신 `main`에서 시작한다.

태그 생성 후 게시만 실패하면 같은 버전과 커밋으로 `publish`를 다시 실행한다. `main`이 먼저 바뀌었다면 검증한 릴리스 PR 병합 커밋과 새 변경을 대조하고, 게시 대상을 확인한 뒤 해당 커밋과 노트로 수동 복구한다. 기존 태그는 옮기지 않는다.

### 릴리스 노트 작성 기준

- 한국어 첫 문단에 사용자가 체감할 핵심 변화와 필요한 조치를 요약한다. 추가·변경·수정 중 해당하는 항목만 두고, 각 항목에 영향받는 조건과 달라진 결과, 관련 PR 또는 이슈 번호를 적는다.
- 기본값·호환성·데이터 처리 방식이 바뀌거나 재처리·설정 변경이 필요하면 **업데이트 시 참고 사항**에 대상, 조치 순서와 제한을 적는다. 필요한 경우 실제로 검증한 CLI 예시를 넣는다.
- 직전 릴리스 태그와 대상 커밋 사이의 변경을 병합된 PR과 대조한다. 중복·취소된 변경, 미완료 작업, 내부 작업 기록, 개인 경로와 비밀정보는 제외한다. 공개할 Markdown 본문만 파일에 담는다.

## 검증

관련 단위 테스트에서 실패 조건부터 확인한다. 새 기능의 실제 FFmpeg 경계는 임시 DB와 합성 입력으로 검증한다. 커밋 훅은 설치 상태에 따라 실행되므로 아래 명령과 실제 결과를 기준으로 판단한다.

```sh
uv run pytest tests/unit/test_scanner.py -q   # 수정 중인 파일만
bash scripts/check.sh                         # 커밋 전 전체 검사
```

`scripts/check.sh`는 Ruff(복잡도 포함)·포맷·mypy·단위 테스트를 동시에 실행한다. 통과한 검사는 한 줄, 실패한 검사는 전체 출력을 표시한다. 단위 테스트만 병렬로 돌릴 때는 `uv run pytest tests/unit/ -q -n auto`를 쓴다. 커버리지는 필요할 때 `--cov`로 확인한다. 의존성이 바뀌면 `uv run pip-audit`도 실행한다.

실제 FFmpeg가 필요한 `tests/e2e/`는 PR 워크플로에서 샤드 일곱으로 나눠 검증한다. 테스트는 수집 순서대로 자동 배정되므로 샤드 마커를 붙이지 않는다. CI의 한 샤드는 `--e2e-shard 1/7`으로 재현한다. 로컬에서는 `uv run pytest tests/e2e/ -q -n 2 --dist worksteal`로 실행한다. 루트 Markdown, `docs/`, `assets/`만 바뀌면 E2E를 건너뛴다. VideoToolbox가 없는 CI에서 E2E는 libx265 폴백을 `ultrafast`로 바꿔 실행한다. 배포 preset을 확인해야 하는 테스트에는 `production_encoder` 마커를 붙인다. 이 패치는 하위 프로세스에 닿지 않으므로 인코딩하는 CLI 테스트는 `conftest.py`의 `FAST_CLI`로 실행한다. 파이프라인 결과물만 읽는 후처리 테스트는 `pipeline_output`을 함께 쓴다.

E2E의 libx265 폴백은 4K 필터를 모두 실행한 뒤 640x360으로 줄여 인코딩한다. 출력 크기를 확인하는 테스트에는 `full_resolution` 마커를 붙인다. `FAST_CLI`에는 마커가 닿지 않아 항상 640x360으로 인코딩하므로, 본편 출력 크기를 확인하는 CLI 테스트는 `python -m tubearchive`로 실행한다.

`scripts/pre-commit`은 `scripts/check.sh`를 실행하고, 의존성이 바뀌면 보안 감사를 더한다. 문서와 이미지만 스테이징하면 공백 오류만 확인한다. `scripts/pre-push`가 설치된 경우 단위 테스트를 다시 실행한다. 설치 스크립트는 기존 훅 경로를 변경하므로 현재 설정을 먼저 확인한다.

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
- 외부 오디오 자동 싱크는 “음역대가 비슷함”만으로 확정하지 않는다. 음역대/스펙트럼은 후보 점수로만 쓰고, 최종 offset은 clap/tone transient 또는 시간축 파형 상관으로 검증한다.
- 긴 외부 녹음의 구간은 `--external-audio-scope long`에서 촬영 시각으로 정한다. 촬영 시각이 없거나 겹치면 소리로 추측하지 않고 실패시키며, 소리로 구간을 찾는 작업은 RecorderSync에 맡긴다.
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
