# TubeArchive CLI 사용 가이드

[한국어 README](../README.md) · [English README](../README.en.md) · [터미널 대시보드](tui.md)

| 하려는 작업 | 찾아볼 내용 |
| --- | --- |
| 처음 실행하기 | [설치](#설치) · [기본 사용](#기본-사용) · [네트워크 공유와 외장 디스크](#네트워크-공유와-외장-디스크에서-읽기) |
| 병합 순서 정하기 | [필터링 및 정렬](#파일-필터링-및-정렬) · [중복 영상 확인과 제외](#중복-영상-확인과-제외) |
| 소리 맞추기 | [RecorderSync](#recordersync-처리-방식-선택) · [외부 오디오와 음량](#오디오-처리) · [무음 구간](#무음-구간-감지제거) · [BGM](#bgm-믹싱) · [PCM master](audio-master.md) |
| 영상 보정하기 | [코덱과 출력 규격](#지원-기기-및-프로파일) · [안정화](#영상-안정화) · [LUT](#lut-컬러-그레이딩) · [타임랩스](#타임랩스-생성) |
| 결과 활용하기 | [영상 분할](#영상-분할) · [썸네일](#썸네일) · [YouTube 업로드](#youtube-업로드) · [원본 아카이브](#원본-파일-아카이브) |
| 반복 작업 관리하기 | [설정 파일](#설정-파일-configtoml) · [프리셋](#cli-프리셋) · [프로젝트](#프로젝트-관리) · [중단 후 재개](#resume-재시작) |
| 개발 및 문제 해결 | [개발](#개발) · [트러블슈팅](#트러블슈팅) · [모듈 구조](architecture.md) |

저장소 디렉토리에서는 `uv run tubearchive`로 바로 실행할 수 있습니다. 현재 설치된 버전의 전체 옵션은 `tubearchive --help`로 확인하세요.

## 주요 기능

- **인터랙티브 TUI**: 파일 선택, 옵션 조정, 프리셋, 진행률, 프로젝트/통계/이력 조회
- **스마트 파일 스캔**: 3가지 케이스 지원 (현재 디렉토리 / 특정 파일 / 디렉토리)
- [세로 영상 레이아웃](#세로-영상-레이아웃)에서 블러·검정·흰색 배경과 세로 9:16 출력을 선택할 수 있습니다.
- **Resume 기능**: SQLite 기반 상태 추적, 중단된 작업 자동 재개
- **VideoToolbox 하드웨어 가속**: Mac M1/M2에서 고속 인코딩
- **기기별 자동 감지**: Nikon N-Log, iPhone, GoPro, DJI 자동 인식
- **연속 시퀀스 그룹핑**: GoPro/DJI 분할 파일 자동 감지, 그룹 내 이음새 없이 연결
- **Dip-to-Black 효과**: 0.5초 Fade In/Out 자동 적용 (그룹 경계에서만)
- **오디오 라우드니스 정규화**: EBU R128 loudnorm 2-pass와 AAC true-peak 여유 자동 보정
- **오디오 노이즈 제거**: FFmpeg afftdn 기반 바람소리/배경 소음 저감
- **외부 마이크 오디오 치환**: 박수/피크 기반 자동 싱크 후 외부 음원 사용
- **PCM master 소비**: [RecorderSync master 검증, 영상 stream-copy와 AAC 재디코드 검증](audio-master.md)
- **무음 구간 감지/제거**: 시작/끝 무음 자동 감지 및 트리밍
- **영상 안정화**: vidstab 2-pass 기반 손떨림 보정 (light/medium/heavy)
- **BGM 믹싱**: 배경음악 자동 믹싱, 볼륨 조절, 루프 재생
- **LUT 컬러 그레이딩**: .cube/.3dl LUT 파일 적용, 기기별 자동 매칭
- **타임랩스 생성**: 2x~60x 배속, 해상도 변환, 오디오 가속 지원
- **영상 분할**: 시간/크기 기준 분할 (segment muxer, 재인코딩 없음)
- **썸네일 자동 생성**: 병합 영상에서 주요 지점 JPEG 썸네일 추출
- **YouTube 업로드**: OAuth 인증, 병합 후 자동 업로드, 챕터 타임스탬프 자동 삽입
- **원본 파일 아카이브**: 처리 완료 후 원본 이동/삭제 관리
- **파일 필터링/정렬**: 글로브 패턴 필터, 정렬 기준 변경, 수동 순서 편집
- **설정 파일**: `~/.tubearchive/config.toml`로 기본값 관리
- **프로젝트 관리**: 여러 날의 촬영을 하나의 프로젝트로 묶어 관리, 날짜별 그룹핑 및 상태 조회
- **작업 현황 조회**: 트랜스코딩/병합/업로드 이력 확인
- **통계 대시보드**: 전체 처리 통계, 기기별 분포, 기간별 필터

## 지원 기기 및 프로파일

재인코딩 시 기본 출력은 **HEVC 50Mbps 10-bit, 29.97fps**입니다. 다른 코덱으로 병합하려면 `--codec`을 지정하세요.

```bash
tubearchive --codec av1 ~/Videos/Trip/ -o trip.mp4
```

| `--codec` | 우선 인코더 | 소프트웨어 인코더 | 출력 |
|---|---|---|---|
| `hevc` (기본) | VideoToolbox | `libx265` | 10비트, 50Mbps |
| `av1` | VideoToolbox 지원 시 | `libsvtav1` | 10비트, 소프트웨어 CRF 30 |
| `vp9` | 소프트웨어 전용 | `libvpx-vp9` | 8비트, CRF 31 |
| `h264` | VideoToolbox | `libx264` | 8비트, 소프트웨어 CRF 23 |

코덱은 `--codec`, 환경변수 `TUBEARCHIVE_CODEC`, 설정 파일의 `[general].codec` 순으로 적용합니다. TUI에서는 환경변수와 설정 파일을 사용합니다. 자막을 영상에 입힐 때도 선택한 코덱을 유지합니다. 별도로 생성하는 타임랩스는 H.264를 사용합니다.

기본 설정에서 단일 영상에 `--upload`만 지정하면 원본을 전송합니다. `--watermark`·`--trim-silence`·`--bgm` 같은 편집 옵션이나 외부 오디오·인트로·아웃트로를 지정하면 코덱을 생략해도 현재 원본을 처리해 결과물을 전송합니다.

설정 파일이나 환경변수에서 켠 오디오·영상 노이즈 제거, 영상 안정화, 자동 LUT, 자동 화이트 밸런스, BGM도 편집으로 처리합니다. 자막 입히기 설정은 `--subtitle`로 자막을 생성할 때 적용합니다. 예를 들어 `[general]`에서 `denoise = true`로 설정하면 오디오 트랙이 없는 영상은 노이즈 제거를 적용할 수 없어 전송 전에 중단합니다.

일반 변환의 기본 효과인 음량 정규화와 페이드는 기본값만으로 단일 업로드의 변환을 시작하지 않습니다. 이 효과로 변환하려면 CLI에서 `--normalize-audio`나 0보다 큰 `--fade-duration`을 지정하세요. TUI에서는 기본으로 꺼진 정규화를 켜거나 페이드 시간을 기본값과 다른 양수로 바꾸면 변환합니다.

원본에 위치 정보가 있으면 워터마크에 촬영 장소나 GPS 좌표가 표시될 수 있습니다. FFmpeg에 `drawtext`가 없어 워터마크를 넣을 수 없으면 전송 전에 중단합니다. 단일 편집 업로드는 자동 출력 이름이 기존 파일과 겹치면 중단합니다. 출력 디스크가 하드 링크를 지원하지 않거나 이름이 겹치면 `-o`로 새 경로를 지정하세요.

기본 코덱인 HEVC도 명시하면 변환 절차를 거칩니다. 기존 파일을 그대로 전송할 때는 `--upload-only`를 사용하세요. `--upload-only`는 설정 파일의 코덱으로 변환하지 않으며 `--codec`과 함께 쓸 수 없습니다. 영상을 복사하는 `--audio-master`에서는 환경변수와 설정 파일을 포함해 코덱 지정을 해제하세요.

감시 모드에서는 병합본·타임랩스·분할 영상·이동할 원본의 저장 위치를 감시 경로 밖에 두세요. 다른 작업의 임시 영상이 전송되지 않도록 `/tmp/tubearchive`나 그 상위 폴더를 감시할 수 없습니다. `--dry-run`에서도 이 경로들을 검사합니다. 영상을 만들거나 전송하지 않는 무음 분석 전용 실행(`--detect-silence`)은 이 검사에서 제외합니다.

`--watch`와 `--upload`로 변환본을 전송할 때는 입력 파일 이름에 고유 식별자를 붙여 앞서 전송에 실패한 영상을 보존합니다. 이때 고정 출력명(`-o`)은 허용되지 않습니다. 저장 폴더는 `--output-dir`으로 지정하세요. 원본을 그대로 전송하고 분할하지 않으면 별도 출력 폴더는 필요 없습니다.

재인코딩 생략은 HEVC 출력에만 적용됩니다. 모든 클립이 제한 범위(`color_range=tv`)로 확인되고 다른 병합 조건도 충족할 때만 재인코딩을 생략합니다. 전체 범위(`pc`)이거나 범위를 확인할 수 없는 클립이 하나라도 있으면 모든 클립을 재인코딩하므로 처리 시간이 늘어날 수 있습니다. 기기나 인코더 설정이 달라 HEVC 디코딩 설정이 서로 다른 클립도 그대로 합치면 화면이 깨지므로 모두 재인코딩합니다. 전체 범위로 촬영한 영상에 색 범위 정보가 없으면 재인코딩해도 밝기가 정확히 변환되지 않을 수 있습니다.

| 기기 | 감지 기준 | 출력 프로파일 |
|------|----------|--------------|
| Nikon (N-Log) | color_transfer: arib-std-b67 / smpte2084 | SDR BT.709 (HDR→SDR 변환) |
| iPhone | 기본 SDR 소스 | SDR BT.709 |
| GoPro | 기본 SDR 소스 | SDR BT.709 |
| DJI | 기본 SDR 소스 | SDR BT.709 |
| 기타 | 자동 감지 | SDR BT.709 (기본) |

> **참고**: 일반 처리에서는 concat 병합 호환성을 위해 출력을 SDR (BT.709)로 통일하고 HDR 소스를 자동 변환합니다. PCM master 모드는 색상 변환 없이 복사 호환성을 검사하며, 비호환 입력은 실패합니다.

## RecorderSync 처리 방식 선택

[기본 연동 예제](../README.md#recordersync와-함께-쓰기)는 외부 녹음으로 카메라 소리를 교체합니다. 먼저 `recordersync analyze`가 표시한 파일별 매칭 결과와 추천 명령을 확인하세요. 부분 일치가 있으면 영상마다 외부 녹음으로 바꿀 수 있는 구간이 다릅니다.

| 원하는 결과 | RecorderSync에서 선택할 옵션 |
| --- | --- |
| 카메라 소리를 외부 녹음으로 교체 | `--mode replace`는 전체가 일치한 클립만 처리합니다. |
| 카메라에 담긴 현장음도 유지 | `--mode mix`로 카메라 소리와 외부 녹음을 섞습니다. |
| 일치한 구간만 교체 | `--mode fallback`은 나머지 구간에 카메라 소리를 씁니다. 추천 명령에 `--recommended-only`가 있다면 그대로 두어 안전 기준을 통과한 부분 매칭만 처리하세요. |

- **분석 결과 재사용** — `analysis.json`은 RecorderSync의 `--analysis-report`에 전달합니다. 이때 `--audio-dir`을 다시 지정하면 오류가 납니다. 원본 경로, 크기, 수정 시각이 달라졌다면 새 이름으로 분석 리포트를 만드세요.
- **누락과 중복 방지** — 매칭이 모호하거나 실패한 영상은 처리 결과에 포함되지 않습니다. 작업마다 비어 있는 출력 폴더를 사용하고, `synced/recordersync-report.json`과 TubeArchive의 `--dry-run` 목록을 대조하세요. 원본과 결과를 함께 선택하면 같은 장면이 두 번 들어갈 수 있습니다.
- **병합 순서** — 새 MP4의 생성 시각은 촬영 순서와 다를 수 있습니다. `01.mp4`, `02.mp4`처럼 이름에 순번이 있으면 `--sort name`을 사용하세요. 순서를 직접 바꾸려면 `tubearchive --reorder -o Trip.mp4 ./synced`를 실행하세요.
- **대시보드 사용** — `tubearchive tui ./synced`로 결과 폴더를 열 수도 있습니다. **Dry Run**으로 순서를 확인하고 완성본은 `synced/` 밖에 저장하세요. 이미 소리를 교체했으므로 **Audio**에서 외부 녹음을 다시 선택할 필요가 없습니다.

## RecorderSync PCM master 사용

완성된 PCM WAV와 RecorderSync 매니페스트 v1이 있다면 두 파일을 원본 영상과 함께 TubeArchive에 전달하세요. `analyze`가 만든 `analysis.json`은 매니페스트로 쓸 수 없습니다. 새로 만들려면 `recordersync master --help`로 명령 지원 여부를 먼저 확인하세요.

```bash
tubearchive ./videos --audio-master master.wav \
  --audio-master-manifest master.recordersync.json --output final.mp4
```

두 옵션은 필수 쌍입니다. 영상 SHA-256/size와 manifest 순서를 확인하고, 영상은 stream-copy하며 오디오만 AAC 320k/48 kHz/stereo로 인코딩합니다. 전체 AAC를 재디코드한 true peak가 `-1.5 dBTP`를 넘으면 원본 PCM을 감쇠해 한 번만 다시 인코딩합니다. 성공 산출물은 `final.mp4`와 마지막으로 공개되는 `final.audio-master.json`이며, 기존 파일은 덮어쓰지 않습니다.

이 모드는 CLI 전용·로컬 출력 전용입니다. 추가 DSP·영상 필터·업로드·원본 이동/삭제 옵션은 상충하며, 읽기 전용 metadata 조회와 이미 설치된 로컬 모델의 sidecar 자막만 허용합니다. 상충 옵션, 길이·음량 검증과 보고서 해석은 [PCM master 워크플로](audio-master.md)를 참고하세요.

## 요구사항

- macOS 12+ (VideoToolbox 필수)
- Python 3.14+
- FFmpeg 6.0+ (VideoToolbox 지원 빌드)
- uv (패키지 관리)

## 설치

### 0. 시스템 의존성 설치 (새 Mac에서 시작하는 경우)

#### Homebrew 설치
```bash
/bin/bash -c "$(curl -fsSL https://raw.githubusercontent.com/Homebrew/install/HEAD/install.sh)"

# Apple Silicon Mac의 경우 PATH 설정
echo 'eval "$(/opt/homebrew/bin/brew shellenv)"' >> ~/.zshrc
source ~/.zshrc
```

#### FFmpeg 설치 (Brewfile 사용)
```bash
# 프로젝트 디렉토리에서 한 번에 설치
brew bundle

# 설치 확인 (videotoolbox 지원 여부)
ffmpeg -encoders 2>/dev/null | grep hevc_videotoolbox
# 출력 예: V..... hevc_videotoolbox    VideoToolbox H.265 Encoder (codec hevc)
```

또는 개별 설치:
```bash
brew install ffmpeg
```

#### Python & uv 설치
```bash
# uv 설치 (Python 버전 관리 포함)
curl -LsSf https://astral.sh/uv/install.sh | sh
source ~/.zshrc

# Python 3.14 설치
uv python install 3.14
```

#### 설치 확인
```bash
# 모든 의존성 확인
ffmpeg -version | head -1          # FFmpeg 버전
uv --version                       # uv 버전
uv python list | grep 3.14         # Python 3.14 설치 확인
```

### 1. 프로젝트 설치

```bash
# 저장소 클론
git clone https://github.com/dizy64/tubearchive.git
cd tubearchive

# 의존성 설치 (uv가 자동으로 Python 버전 관리)
uv sync
```

### 2. 전역 CLI 도구로 설치 (권장)

프로젝트 디렉토리 외부에서도 `tubearchive` 명령어를 사용하려면:

```bash
# tubearchive 디렉토리에서 실행
cd /path/to/tubearchive
uv tool install .

# PATH 설정 (최초 1회, 쉘 재시작 필요)
uv tool update-shell
source ~/.zshrc  # 또는 터미널 재시작
```

설치 확인:
```bash
tubearchive --version
```

업데이트:
```bash
cd /path/to/tubearchive
uv tool install . --force
```

제거:
```bash
uv tool uninstall tubearchive
```

## 사용법

### 기본 사용

전역 설치 후:
```bash
# TUI 대시보드 실행
tubearchive tui ~/Videos/Trip2026/

# Case 1: 현재 디렉토리의 모든 영상 병합
tubearchive

# Case 2: 특정 파일들만 병합 (파일 생성 시간 순 정렬)
tubearchive video1.mp4 video2.mov video3.mts

# Case 3: 특정 디렉토리의 영상 병합
tubearchive ~/Videos/Trip2024/
```

프로젝트 디렉토리에서 직접 실행:
```bash
cd /path/to/tubearchive
uv run tubearchive ~/Videos/Trip2024/
```

### TUI 대시보드

```bash
tubearchive tui ~/Videos/Trip2026/
```

TUI는 Pipeline, Projects, Stats, History, YouTube 탭을 제공하며 터미널 안에서 바로 실행됩니다. 자세한 실행 방식과 단축키는 [TUI 가이드](tui.md)를 참고하세요.

### 다른 경로에서 실행

전역 설치 없이 다른 경로에서 실행하려면 `--project` 옵션 사용:

```bash
# 어디서든 실행 가능
uv run --project /path/to/tubearchive tubearchive ~/Videos/Trip2024/

# 예시
cd ~/Downloads
uv run --project ~/Workspaces/dizy64/tubearchive tubearchive ./videos/ -o merged.mp4
```

### 네트워크 공유와 외장 디스크에서 읽기

SMB·NFS 공유나 외장 디스크를 운영체제에서 먼저 연결하세요. 일반 병합은 마운트된 폴더를 입력으로 받고 `-o`로 로컬 출력 경로를 지정할 수 있습니다.

```bash
tubearchive "/Volumes/Media Share/Trip" -o "$HOME/Movies/trip.mp4"
```

`/Volumes/<이름>`과 `/mnt/<이름>`은 경로로 감지하고, macOS에서는 다른 위치의 SMB·NFS 마운트도 확인합니다. 폴더에서 발견한 심볼릭 링크는 따라가지 않습니다. 링크가 가리키는 파일을 사용하려면 링크를 직접 지정하세요. 필터와 수동 정렬을 거쳐 남은 영상 중 볼륨별로 가장 큰 파일에서 최대 8 MiB를 읽습니다. 속도가 30 MiB/s 미만이면 로컬 복사를 권장합니다. 이 수치는 캐시와 파일 크기에 따라 달라질 수 있습니다.

폴더를 스캔할 때 macOS 관리 폴더(`.Spotlight-V100`, `.Trashes`, `.fseventsd`, `.DocumentRevisions-V100`)와 공유 휴지통(`#recycle`)은 제외합니다. 이 폴더도 직접 입력으로 지정하면 읽습니다. 그 밖의 숨김 폴더는 일반 폴더와 같이 탐색합니다.

속도 측정만 실패하면 경고 후 진행합니다. 하위 폴더 탐색 중 오류가 발생하면 일부 클립이 빠진 채 병합되지 않도록 중단합니다. 로컬·원격 입력 모두 FFmpeg가 읽기·디코딩 오류를 보고하면 불완전한 결과를 저장하지 않도록 작업을 중단합니다. 출력은 원본과 다른 경로에 지정하세요. 기존 출력은 본인 소유의 쓰기 가능한 일반 파일만 교체하며 심볼릭 링크는 거부합니다. 파일 교체 시 POSIX 권한 비트는 제한하지만 기존 파일의 개별 ACL은 보존하지 않으므로 별도 접근 정책이 있다면 새 출력 경로를 사용하세요. 중복 제외 병합(`--skip-duplicates`)에는 하드 링크를 지원하는 출력 디스크가 필요합니다. 실제 실행에서는 변환 전에 링크 생성을 확인하고, `--dry-run`에서는 파일을 만들지 않습니다.

연결이 끊겼다면 같은 볼륨과 원본을 다시 연결했는지 확인하세요. 원본이 바뀌었을 수 있으면 새 출력 경로와 `--no-resume`을 지정해 이전 변환본을 재사용하지 마세요. 작업이 끝나면 운영체제에서 추출하세요. TubeArchive는 공유나 디스크를 자동으로 해제하지 않습니다.

### 옵션

```bash
# 출력 파일 지정
tubearchive -o merged_output.mp4 ~/Videos/

# 실행 계획만 확인 (Dry Run)
tubearchive --dry-run ~/Videos/

# Resume 기능 비활성화
tubearchive --no-resume ~/Videos/

# 임시 파일을 보존하고 다음 실행에서 변환본 재사용
tubearchive --keep-temp ~/Videos/

# 상세 로그 출력
tubearchive -v ~/Videos/

# 병렬 트랜스코딩 (4개 파일 동시 처리)
tubearchive -j 4 ~/Videos/

# 훅 이벤트 수동 실행
tubearchive --run-hook on_merge
```

### 오디오 처리

```bash
# EBU R128 오디오 라우드니스 정규화
tubearchive --normalize-audio ~/Videos/

# 오디오 노이즈 제거 (바람소리/배경 소음 저감)
tubearchive --denoise --denoise-level medium ~/Videos/

# 외부 마이크 오디오를 영상 오디오 대신 사용
tubearchive --external-audio ~/Audio/mic.wav video.mp4

# 디렉토리에서 영상 길이/촬영 시각에 가장 가까운 외부 오디오 자동 선택
tubearchive --external-audio-dir ~/Audio/Takes video.mp4

# 외부 마이크를 메인으로 쓰되 카메라 내장 오디오를 낮게 섞기
tubearchive --external-audio ~/Audio/mic.wav --external-audio-mode mix --camera-audio-volume 0.1 video.mp4

# 박수/클랩 같은 공통 피크를 찾아 외부 오디오 자동 싱크
tubearchive --external-audio ~/Audio/mic.wav --sync-audio-clap video.mp4

# 긴 외부 녹음 하나에서 촬영 시각에 맞는 구간을 클립별로 사용
tubearchive --external-audio ~/Audio/recorder.wav --external-audio-scope long ~/Videos/day1/

# WAV 디렉토리의 BEXT 타임스탬프로 클립별 자동 매핑 (TASCAM 등 BWF 녹음)
tubearchive --external-audio-dir ~/Audio/WAVs --external-audio-scope long ~/Videos/day1/

# WAV 시작 보정(초, 양수=WAV가 클립보다 먼저 시작) + 클립별 수동 보정
tubearchive --external-audio-dir ~/Audio/WAVs --external-audio-scope long \
  --external-audio-wav-offset 1.5 --external-audio-clip-adjust "DJI_0003:-0.4" ~/Videos/

# 시작/끝 기준음 2개 이상으로 장시간 drift 보정
tubearchive --external-audio ~/Audio/mic.wav --sync-audio-clap --external-audio-drift-correction video.mp4

# 자동 싱크 결과에 수동 offset을 추가 보정
tubearchive --external-audio ~/Audio/mic.wav --sync-audio-clap --external-audio-offset 0.12 video.mp4
```

> `--external-audio-scope long`은 긴 외부 녹음 1개에서 각 영상의 촬영 시각에 맞는 구간을 골라 씁니다. 모든 영상에 서로 다른 촬영 시각(`creation_time`)이 필요합니다. 촬영 시각이 없거나 카메라 소리를 비교해 구간을 찾아야 하면 [RecorderSync](../README.md#recordersync와-함께-쓰기)로 먼저 소리를 맞추세요.
>
> `--external-audio-dir`을 `--external-audio-scope long`과 함께 쓰면, WAV 파일의 BEXT `time_reference`(녹음 시작 시각)와 영상 촬영 시각을 비교해 클립별로 알맞은 WAV 구간을 자동 매핑합니다. 클립이 두 WAV 경계에 걸치면 자동으로 이어 붙입니다. 시계 오차가 있으면 `--external-audio-wav-offset`(초)로 보정하세요. 선택한 세션 폴더의 WAV 중 BEXT가 없거나 material gap/overlap이 있으면 누락·무음 padding을 막기 위해 실패합니다.

TUI에서는 Pipeline 탭 오른쪽의 **외부 오디오 선택** 패널에서 오디오 파일이나 후보 폴더를 바로 적용할 수 있습니다.

| TUI 버튼 | 적용 옵션 | 용도 |
|----------|-----------|------|
| 단일 파일 | `--external-audio ... --external-audio-scope single` | 영상 1개에 외부 오디오 파일 1개를 적용합니다. |
| 긴 녹음 | `--external-audio ... --external-audio-scope long` | 긴 외부 녹음 1개에서 클립별 구간을 촬영 시각으로 정해 적용합니다. |
| 긴 녹음 폴더 | `--external-audio-dir ... --external-audio-scope long` | 2GB 단위로 분할된 BEXT WAV 세션을 타임라인으로 이어 여러 클립에 적용합니다. |
| 후보 폴더 | `--external-audio-dir ...` | 폴더 안의 오디오 파일 중 길이/시각이 가까운 후보를 자동 선택합니다. |

Audio 옵션 섹션에서 `replace`/`mix`, 카메라 오디오 볼륨, clap sync, drift 보정, 수동 offset, 최소 신뢰도, 후보 매칭 창을 조정할 수 있습니다.

#### 외부 마이크 오디오 싱크 가이드

전용 보이스레코더로 녹음한 외부 음원은 영상 내장 오디오와 함께 녹음된 공통 소리를 기준으로 싱크합니다.

##### 적용 범위 선택

| 상황 | 권장 옵션 | 설명 |
|------|-----------|------|
| 영상 1개와 외부 오디오 1개 | `--external-audio ... --external-audio-scope single` | 기본값입니다. 외부 오디오 전체를 해당 영상에 적용합니다. |
| 영상 1개와 외부 오디오 후보 폴더 | `--external-audio-dir ...` | 후보 폴더에서 영상 길이와 파일 시각이 가까운 파일을 자동 선택합니다. |
| 여러 영상 클립과 긴 외부 녹음 1개 | `--external-audio ... --external-audio-scope long` | 긴 외부 녹음에서 각 영상의 촬영 시각에 해당하는 구간을 잘라 씁니다. |

`long` 모드는 아래 순서로 동작합니다.

1. 영상 클립을 촬영 시간/정렬 규칙에 따라 최종 순서로 정렬합니다.
2. 각 클립의 `creation_time`을 읽습니다. 하나라도 없거나 서로 같으면 변환을 시작하지 않고 멈춥니다.
3. 첫 클립과의 촬영 시각 차이에 녹음 시작 보정값을 더해 녹음에서 읽을 위치를 정합니다.
4. 트랜스코딩 시 외부 오디오 입력에 `-ss <시작초> -t <클립길이>`를 적용해 해당 구간만 사용합니다.

녹음 시작 보정값은 DJI 파일명과 WAV의 BEXT 시각이 모두 있으면 자동으로 계산합니다. 그 밖에는 녹음과 첫 클립이 동시에 시작했다고 보므로, 녹음을 먼저 켰다면 그 차이를 `--external-audio-wav-offset`(초)으로 지정하세요. 소리를 비교하지 않으므로 `--sync-audio-clap`과 `--external-audio-min-confidence`는 이 모드에 적용되지 않습니다.

##### 주요 옵션

- `--external-audio-mode replace`: 영상 내장 오디오를 외부 오디오로 완전 교체합니다. 기본값입니다.
- `--external-audio-dir`: 디렉토리 안의 지원 오디오 파일 중 영상 길이와 파일 시각이 가장 가까운 후보를 자동 선택합니다.
- `--external-audio-scope single`: 외부 오디오 파일 1개를 영상 1개에 적용합니다. 기본값입니다.
- `--external-audio-scope long`: 긴 외부 녹음에서 각 영상의 촬영 시각에 맞는 구간을 잘라 적용합니다.
- `--external-audio-mode mix`: 외부 오디오를 메인으로 사용하고 카메라 내장 오디오를 낮은 볼륨으로 섞습니다.
- `--camera-audio-volume`: `mix` 모드에서 카메라 내장 오디오 볼륨을 지정합니다. 권장 시작값은 `0.08`~`0.12`입니다.
- `--sync-audio-clap`: 양쪽 오디오에서 박수/딱 소리 같은 공통 피크를 찾아 자동 offset을 계산합니다.
- `--external-audio-drift-correction`: 두 개 이상의 공통 피크가 있으면 외부 오디오 `atempo` 비율을 추정해 장시간 drift를 보정합니다.
- `--external-audio-offset`: 자동 싱크 결과에 수동 보정값을 추가합니다. 양수는 외부 오디오를 늦추고, 음수는 앞당깁니다.
- `--external-audio-match-window`: `--external-audio-dir` 후보 선택 시 파일 시각을 비교할 시간 창입니다. 기본값은 `300`초입니다.

##### 합성 방식

| 모드 | 결과 | 권장 상황 |
|------|------|-----------|
| `replace` | 출력 영상의 오디오를 외부 오디오로 교체 | 전용 보이스레코더 음질을 최종 오디오로 쓸 때 |
| `mix` | 외부 오디오에 카메라 내장 오디오를 낮은 볼륨으로 섞음 | 현장감이나 싱크 검증용 카메라 오디오를 조금 남기고 싶을 때 |

`mix`에서 카메라 오디오가 너무 크게 들리면 `--camera-audio-volume 0.05`처럼 낮추고, 카메라 오디오가 필요 없으면 기본 `replace`를 사용하세요.

촬영 팁:

- 녹화 시작 직후 박수 1회 또는 보이스레코더의 카메라 싱크용 톤처럼 명확한 기준음을 넣으면 자동 싱크 성공률이 높습니다.
- 장시간 촬영은 시작/끝에 기준음을 한 번씩 넣어야 drift 보정을 사용할 수 있습니다.
- 여러 클립에 긴 외부 녹음 하나를 쓸 때는 촬영 전에 카메라와 레코더의 시계를 맞추세요.
- 전용 보이스레코더는 영상 작업 기준으로 WAV 48kHz, 가능하면 32-bit float로 녹음하는 것을 권장합니다.
- 자동 싱크 실패 시 먼저 `--external-audio-offset`으로 수동 보정하고, 디렉토리 자동 매칭은 길이/시각이 가까운 파일명 구조와 함께 사용합니다.

##### 실패 조건과 대응

| 증상 | 원인 | 대응 |
|------|------|------|
| `long` 모드에서 `creation_time` 또는 같은 촬영 시각 오류 | 편집이나 변환 과정에서 촬영 시각이 사라졌거나 여러 클립의 시각이 같음 | 촬영 시각이 남아 있는 원본을 사용하거나 RecorderSync로 카메라 소리와 녹음을 맞춘 뒤 병합합니다. |
| 모든 클립의 소리가 같은 간격으로 어긋남 | 녹음과 첫 클립의 시작 시각이 다름 | `--external-audio-wav-offset`에 녹음을 먼저 시작한 시간(초)을 지정합니다. |
| 일부 클립의 소리만 어긋남 | 카메라가 기록한 촬영 시각의 오차 | `--external-audio-clip-adjust`로 해당 클립만 보정합니다. |
| BEXT/세션 연속성 오류 | 분할 WAV 일부의 BEXT가 없거나 파일 사이 gap/overlap이 큼 | 원본 WAV 전체를 같은 폴더에 두고 BEXT를 보존합니다. 실제 gap/coverage 부족은 자동 무음 padding하지 않고 중단합니다. |
| 긴 촬영 후반부 싱크가 조금 밀림 | 카메라와 외부 레코더의 클럭 차이 | 단일 긴 클립에는 `--external-audio-drift-correction`을 사용하고, 여러 클립은 클립마다 촬영 시각으로 구간을 다시 정해 누적 drift를 줄입니다. |
| 출력이 너무 일찍 끝남 | 외부 오디오가 영상보다 짧음 | `replace` 경로는 짧은 외부 오디오를 패딩해 영상 길이를 보존합니다. 계속 재현되면 원본 길이를 `ffprobe`로 확인하세요. |

권장 검증 절차:

1. 먼저 `--dry-run`으로 정렬 순서와 옵션을 확인합니다.
2. 짧은 샘플 폴더로 `--external-audio-scope long`을 실행합니다.
3. 결과 영상 초반/클립 경계/후반부를 들어보고 싱크가 유지되는지 확인합니다.
4. 어긋나면 `--external-audio-wav-offset`으로 전체를, `--external-audio-clip-adjust`로 클립별 위치를 보정합니다. 소리로 맞춰야 하면 RecorderSync를 사용합니다.

### 무음 구간 감지/제거

`--trim-silence`는 첫 오디오 트랙에서 감지한 시작과 끝의 무음만 영상과 함께 자릅니다. 중간 무음과 짧은 발음은 유지합니다. 전체가 무음이거나 오디오 트랙이 없는 영상은 자르지 않습니다. 외부 오디오를 교체하거나 섞을 때는 싱크를 보존하기 위해 경고를 표시하고 무음 제거를 건너뜁니다. 이 조합으로 바로 업로드하면 요청한 편집이 빠질 수 있어 전송 전에 중단합니다. 먼저 외부 오디오를 적용한 뒤 결과 영상에 `--trim-silence`를 사용하세요.

```bash
# 무음 구간 감지만 (제거하지 않음)
tubearchive --detect-silence ~/Videos/

# 시작/끝 무음 자동 제거
tubearchive --trim-silence ~/Videos/

# 커스텀 설정 (기준 dB, 최소 무음 길이)
tubearchive --trim-silence --silence-threshold -35dB --silence-duration 3.0 ~/Videos/
```

### 화질 지표 리포트

트랜스코딩 전/후 품질을 SSIM/PSNR/VMAF로 출력합니다.

```bash
# 트랜스코딩 후 지표(가능한 필터만) 출력
tubearchive --quality-report ~/Videos/
```

지원되지 않는 필터는 실패하지 않고 미지원 항목으로 표시되며, 파이프라인은 계속 진행됩니다.

### 영상 안정화

vidstab 2-pass 기반 손떨림 보정. 트랜스코딩 시간이 증가합니다.

```bash
# 기본 안정화 (medium strength, crop 모드)
tubearchive --stabilize ~/Videos/

# 강한 안정화
tubearchive --stabilize --stabilize-strength heavy ~/Videos/

# 가장자리 확장 (crop 대신 검은색 채움)
tubearchive --stabilize --stabilize-crop expand ~/Videos/

# strength 지정 시 --stabilize 암묵적 활성화
tubearchive --stabilize-strength light ~/Videos/
```

| 강도 | 설명 |
|------|------|
| `light` | 미세한 흔들림만 보정, 원본 느낌 유지 |
| `medium` | 일반적 손떨림 보정 (기본값) |
| `heavy` | 강한 흔들림 보정, 크롭 영역 증가 |

### BGM 믹싱

병합 영상에 배경음악을 자동으로 믹싱합니다.

```bash
# BGM 믹싱
tubearchive --bgm ~/Music/bgm.mp3 ~/Videos/

# 볼륨 조절 (0.0~1.0, 기본: 0.2)
tubearchive --bgm ~/Music/bgm.mp3 --bgm-volume 0.3 ~/Videos/

# BGM 루프 재생 (BGM이 영상보다 짧을 때)
tubearchive --bgm ~/Music/bgm.mp3 --bgm-loop ~/Videos/
```

### LUT 컬러 그레이딩

.cube 또는 .3dl 형식의 LUT 파일을 트랜스코딩 시 적용합니다.

```bash
# LUT 직접 지정
tubearchive --lut ~/LUTs/nikon_rec709.cube ~/Videos/

# 기기별 자동 LUT 매칭 (config.toml의 device_luts 설정 필요)
tubearchive --auto-lut ~/Videos/

# 자동 LUT 매칭 비활성화
tubearchive --no-auto-lut ~/Videos/

# HDR 변환 전에 LUT 적용 (Nikon N-Log 등)
tubearchive --lut ~/LUTs/nlog.cube --lut-before-hdr ~/Videos/
```

> **우선순위**: `--lut`(직접 지정) > `--auto-lut`(기기 매칭) > 없음

### 타임랩스 생성

병합 영상에서 배속 타임랩스를 생성합니다.

```bash
# 10배속 타임랩스
tubearchive --timelapse 10x ~/Videos/

# 오디오 유지 (atempo 가속)
tubearchive --timelapse 30x --timelapse-audio ~/Videos/

# 해상도 변환 (프리셋: 4k, 1080p, 720p 또는 WIDTHxHEIGHT)
tubearchive --timelapse 5x --timelapse-resolution 1080p ~/Videos/
```

- 배속 범위: 2x ~ 60x
- 비디오: libx264, CRF 23
- 오디오: 기본 제거, `--timelapse-audio` 시 atempo 체인으로 가속

### 영상 분할

FFmpeg segment muxer를 사용하여 재인코딩 없이 분할합니다.

```bash
# 시간 기준 분할 (1시간 단위)
tubearchive --split-duration 1h ~/Videos/

# 파일 크기 기준 분할 (10GB 단위)
tubearchive --split-size 10G ~/Videos/

# 분할 + YouTube 업로드 (분할 파일별 챕터 리매핑 + "Part N/M" 제목)
tubearchive --split-duration 1h --upload ~/Videos/
```

시간 형식: `1h`, `30m`, `1h30m15s`
크기 형식: `10G`, `500M`, `1.5G`

### 썸네일

```bash
# 기본 지점(10%, 33%, 50%) 썸네일
tubearchive --thumbnail ~/Videos/

# 특정 시점에서 썸네일 추출
tubearchive --thumbnail --thumbnail-at 00:01:30 --thumbnail-at 00:03:00 ~/Videos/

# 업로드 시 썸네일 직접 지정
tubearchive --set-thumbnail /path/to/cover.jpg --upload --thumbnail ~/Videos/

# 병합 없이 파일 업로드 + 썸네일 지정
tubearchive --set-thumbnail /path/to/cover.jpg --upload-only merged_output.mp4
```

`--set-thumbnail`은 YouTube 업로드에서 우선 사용됩니다. 값이 없으면 `--thumbnail`로 생성한 썸네일을 다음 순서로 선택합니다.

- 생성된 썸네일이 1개면 자동 사용
- 생성된 썸네일이 여러 개면 업로드 단계에서 0~N 선택 대화형 입력

YouTube는 썸네일 규격을 `최소 1280x720`, `최대 2MB`로 요구합니다. 조건 미달/초과 시 업로드 전에 자동으로 `*_youtube.jpg`로 재인코딩합니다.

### 원본 파일 아카이브

트랜스코딩 완료 후 원본 파일을 관리합니다.

```bash
# 원본 파일을 지정 경로로 이동
tubearchive --archive-originals ~/Videos/archive ~/Videos/

# delete 정책 시 확인 프롬프트 우회
tubearchive --archive-force ~/Videos/
```

config.toml에서 기본 정책을 설정할 수도 있습니다 (`[archive]` 섹션 참조).

### 파일 필터링 및 정렬

```bash
# 특정 패턴의 파일 제외 (글로브, 반복 가능)
tubearchive --exclude "GH*" --exclude "*.mts" ~/Videos/

# 특정 패턴의 파일만 포함
tubearchive --include-only "*.mp4" ~/Videos/

# 정렬 기준 변경 (기본: time)
tubearchive --sort name ~/Videos/     # 이름순
tubearchive --sort size ~/Videos/     # 크기순
tubearchive --sort device ~/Videos/   # 기기순

# 인터랙티브 모드로 클립 순서 수동 편집
tubearchive --reorder ~/Videos/
```

### 중복 영상 확인과 제외

```bash
tubearchive --check-duplicates ~/Videos/
tubearchive --check-duplicates --duplicate-threshold 0.98 ~/Videos/
tubearchive --skip-duplicates --dry-run ~/Videos/
tubearchive --skip-duplicates -o ~/Movies/trip-new.mp4 ~/Videos/
```

- `--check-duplicates`는 파일 경로와 유사도, 기록이 있으면 이전 처리 시각을 표시합니다. 원본과 DB를 변경하지 않습니다. `--duplicate-threshold`만 지정해도 조회합니다. 기본값은 `0.95`이고 0보다 크고 1 이하인 값을 받습니다.
- `--skip-duplicates`는 필터링과 정렬을 마친 입력을 이전 병합 기록 및 이번에 남길 클립과 비교합니다. 이전 기록에 없는 중복 그룹에서는 첫 클립을 남깁니다. 제외한 파일은 이동·삭제하지 않습니다. 모두 중복이면 결과 생성이나 업로드 없이 종료합니다.
- 비슷한 길이의 영상에서 다섯 프레임의 모양과 색을 비교합니다. 압축된 오디오 트랙이나 영상 대비 오디오 시작 시점이 다르거나, 움직임이 적고 영상 데이터가 다르거나, 분석에 실패하면 자동으로 제외하지 않습니다. 샘플 사이의 편집은 놓칠 수 있으므로 중요한 촬영본은 먼저 조회하고 원본을 보관하세요. 외부 음원과 효과는 비교에 포함하지 않습니다.
- 지문은 `--skip-duplicates`로 실제 병합한 원본에만 저장합니다. 기존 DB에 지문이 없는 영상은 이번 입력끼리 비교할 수 있습니다. 일반 실행에서는 지문을 계산하지 않습니다. 중복 검사에는 스트림 전체를 읽는 비용이 있습니다.
- 중복 제외 실행에서는 현재 입력과 동일한지 확인할 수 없는 임시 변환본을 재사용하지 않습니다. 한 클립만 남아도 처리한 결과로 병합 이력을 남깁니다. 기존 병합본이나 자막 번인·타임랩스 영상과 겹치지 않는 새 출력 파일명을 지정하세요. 감시 중에는 각 파일의 기본 출력명이 겹치므로 자동 제외를 쓰려면 CLI와 설정에서 감시 경로를 해제하세요.

### 병렬 트랜스코딩

여러 파일을 동시에 트랜스코딩하여 처리 속도를 높일 수 있습니다.

```bash
# CLI 옵션으로 지정
tubearchive -j 4 ~/Videos/           # 4개 파일 동시 처리
tubearchive --parallel 2 ~/Videos/   # 2개 파일 동시 처리

# 환경 변수로 기본값 설정 (~/.zshrc에 추가)
export TUBEARCHIVE_PARALLEL=4

# 환경 변수 설정 후 자동 적용
tubearchive ~/Videos/  # 4개 파일 동시 처리
```

**주의사항:**
- VideoToolbox 하드웨어 인코더는 동시 세션 수에 제한이 있을 수 있음
- 시스템 리소스(CPU, 메모리)에 따라 적절한 값 설정 권장
- 기본값: 1 (순차 처리)

### 설정 파일 (config.toml)

설정은 **명시한 CLI 옵션 > 선택한 프리셋 > 환경변수 > TOML 기본 설정 > 내장 기본값** 순서로 적용합니다. 프리셋을 선택하지 않으면 기존 우선순위를 유지합니다. [기본 설정 예시](../tubearchive/default_config.toml)에서 사용할 항목의 주석을 해제하세요.

```bash
# 기본 설정 파일 생성
tubearchive --init-config
# → ~/.tubearchive/config.toml 생성

# 커스텀 설정 파일 사용
tubearchive --config /path/to/config.toml ~/Videos/
```

기본 설정 파일이 없으면 기본값을 사용합니다. CLI와 TUI에서 `--config`로 직접 지정한 파일이 없거나 설정 파일의 문법·인코딩이 잘못된 경우에는 처리를 시작하지 않습니다.

잘못된 출력 코덱은 단일 영상의 원본 전송으로 이어질 수 있어 실행을 중단합니다. 그 밖의 일반 설정은 타입이나 허용 범위가 잘못된 필드만 경고와 함께 무시합니다. 예를 들어 감시 간격에는 양수를 입력해야 하며 `true`나 `inf`를 사용할 수 없습니다. `--audio-master`와 충돌할 수 있는 옵션이 잘못된 경우에는 실행을 중단합니다. 환경변수에 넣을 값에 널 문자가 포함된 경우에도 설정을 적용하기 전에 중단합니다.

```toml
[general]
# codec = "hevc"                       # hevc/av1/vp9/h264
# output_dir = "~/Videos/output"
# parallel = 1
# db_path = "~/.tubearchive/tubearchive.db"
# denoise = false
# denoise_level = "medium"              # light/medium/heavy
# normalize_audio = true                # EBU R128 loudnorm
# stabilize = false                     # 영상 안정화
# stabilize_strength = "medium"         # light/medium/heavy
# stabilize_crop = "crop"               # crop/expand
# group_sequences = true
# fade_duration = 0.5

[bgm]
# bgm_path = "~/Music/bgm.mp3"         # 기본 BGM 파일 경로
# bgm_volume = 0.2                      # 상대 볼륨 0.0~1.0
# bgm_loop = false                      # 루프 재생 여부

[archive]
# policy = "keep"                       # keep/move/delete
# destination = "~/Videos/archive"      # move 정책 시 이동 경로

[color_grading]
# auto_lut = true                       # 기기별 자동 LUT 매칭

[color_grading.device_luts]             # 키워드=LUT경로 (부분 문자열 매칭, 대소문자 무시)
# nikon = "~/LUTs/nikon_nlog_to_rec709.cube"
# gopro = "~/LUTs/gopro_flat_to_rec709.cube"
# iphone = "~/LUTs/apple_log_to_rec709.cube"

[youtube]
# client_secrets = "~/.tubearchive/client_secrets.json"
# token = "~/.tubearchive/youtube_token.json"
# playlist = ["PLxxxxxxxx"]
# upload_chunk_mb = "single"            # 단일 요청 또는 1 MiB 이상
# upload_privacy = "unlisted"           # public/unlisted/private

[hooks]
# timeout_sec = 60                     # 훅 타임아웃(초)
# on_transcode = ["/path/to/transcode_hook.sh"]
# on_merge = "/path/to/merge_hook.sh"
# on_upload = ["/path/to/upload_hook.sh"]
# on_error = "/path/to/error_hook.sh"
```

### CLI 프리셋

자주 쓰는 옵션을 `~/.tubearchive/config.toml` 또는 `--config`로 지정한 파일에 묶어 두세요.

```toml
[presets.travel]
normalize_audio = true
stabilize = true
stabilize_strength = "medium"
auto_lut = true
thumbnail = true

[presets.vlog]
normalize_audio = true
denoise = true
bgm_path = "~/Music/vlog_bgm.mp3"
bgm_volume = 0.15

[presets.drone]
stabilize = true
stabilize_strength = "heavy"
timelapse = "5x"
timelapse_resolution = "1080p"
```

```bash
tubearchive --preset-list
tubearchive --preset-show travel
tubearchive --preset travel,drone --dry-run ~/Videos/
tubearchive --preset vlog --bgm-volume 0.3 ~/Videos/
```

여러 이름을 쉼표로 구분하거나 `--preset`을 반복할 수 있습니다. `travel,drone`은 썸네일 생성을 유지하면서 손떨림 보정 강도를 `heavy`로 바꿉니다. 같은 키는 뒤에 나온 값이 우선하며 `false`와 `0`도 적용합니다. `--no-auto-lut` 같은 명시적인 CLI 옵션은 프리셋보다 우선합니다. 이름을 모르면 `--preset-list`로 확인하세요.

| 묶음 | 지원하는 키 |
| --- | --- |
| 처리와 연결 | `parallel`, `group_sequences`, `fade_duration` |
| 오디오 | `normalize_audio`, `denoise`, `denoise_level`, `bgm_path`, `bgm_volume`, `bgm_loop` |
| 영상 | `stabilize`, `stabilize_strength`, `stabilize_crop`, `video_denoise`, `video_denoise_level`, `auto_lut`, `auto_white_balance` |
| 부가 출력 | `thumbnail`, `thumbnail_quality`, `timelapse`, `timelapse_audio`, `timelapse_resolution` |

- 잡음 제거 수준이나 보정 강도·크롭 옵션은 해당 효과를 켭니다. 같은 프리셋에서 효과를 명시적으로 끄면 꺼진 상태가 우선합니다.
- CLI는 TOML의 프리셋을 읽고 TUI는 `~/.tubearchive/presets/`의 JSON 파일을 사용합니다. 이름이 같아도 서로 덮어쓰거나 대신 불러오지 않습니다.
- 조회 명령은 `--config`와 함께 쓸 수 있습니다. 사용하려는 프리셋에 지원하지 않는 키나 잘못된 값이 있으면 처리를 시작하지 않습니다. 업로드, 원본 이동, 백업, 알림, 훅은 프리셋에 넣을 수 없습니다. 일반 설정과 명시적인 명령행 옵션은 계속 적용됩니다. 입력 경로 누락 같은 일반 오류는 기존 명령처럼 `--dry-run`에서도 설정된 `on_error` 훅을 실행합니다.
- 출력 경로와 재개 정책은 직접 옵션을 지정할 때와 같습니다. 원본이 있는 경로를 출력에 쓰지 마세요. 효과나 외부 음원을 바꾼 클립은 [재개 시](#resume-재시작) 다시 변환합니다.
- 단일 파일을 그대로 보내는 `--upload` 경로에서는 프리셋을 적용할 수 없어 전송 전에 중단합니다. 영상을 먼저 처리한 뒤 결과 파일에 `--upload-only`를 사용하세요. 감시는 한 번에 한 파일을 처리하므로 이 조합을 시작 전에 거부합니다. 감시 중 프리셋 정의를 변경했다면 감시를 재시작하세요.
- PCM 마스터 모드나 무음 분석 전용 명령과는 함께 사용할 수 없습니다. `--dry-run`으로 확인할 때는 감시 경로를 해제하세요.

### 훅 사용

훅은 파이프라인 이벤트(`on_transcode`, `on_merge`, `on_upload`, `on_error`)에 따라
실행됩니다. `--run-hook`은 특정 이벤트 훅을 즉시 수동 실행합니다.

```bash
# 훅 이벤트 수동 실행
tubearchive --run-hook on_upload --config /path/to/config.toml
```

훅 실행 환경 변수:

- `TUBEARCHIVE_OUTPUT_PATH`: 이벤트 대상 출력 경로
- `TUBEARCHIVE_YOUTUBE_ID`: 업로드 이벤트의 YouTube ID. 분할 업로드 시에는 여러 ID가 세미콜론(`;`)으로 구분되어 전달됩니다.
- `TUBEARCHIVE_INPUT_PATHS`: `;`로 연결한 입력 경로 목록
- `TUBEARCHIVE_INPUT_COUNT`: 입력 파일 개수
- `TUBEARCHIVE_ERROR_MESSAGE`: `on_error` 예외 메시지

### 작업 현황 조회

```bash
# 전체 작업 현황 (트랜스코딩, 병합, 업로드)
tubearchive --status

# 특정 작업 상세 조회 (merge_job ID)
tubearchive --status-detail 1
```

### 통계 대시보드

```bash
# 전체 처리 통계 (트랜스코딩, 병합, 기기별 분포, 아카이브)
tubearchive --stats

# 특정 기간 통계 (연-월)
tubearchive --stats --period "2026-01"
```

### 프로젝트 관리

여행, 이벤트 등 여러 날에 걸친 촬영을 하나의 프로젝트로 묶어 관리할 수 있습니다.

```bash
# 병합 결과를 프로젝트에 자동 연결 (프로젝트가 없으면 생성)
tubearchive --project "제주도 여행" ~/Videos/Day1/
tubearchive --project "제주도 여행" ~/Videos/Day2/

# 프로젝트 목록 조회
tubearchive --project-list

# 프로젝트 상세 조회 (날짜별 영상 그룹핑, 업로드 상태)
tubearchive --project-detail 1

# JSON 형식 출력
tubearchive --project-list --json
tubearchive --project-detail 1 --json
```

프로젝트에 영상을 추가하면 날짜 범위가 자동으로 갱신됩니다. `--upload` 옵션과 함께 사용하면 프로젝트 전용 YouTube 플레이리스트가 자동 생성됩니다.

### 메타데이터 카탈로그

DB에 저장된 영상 메타데이터를 날짜/기기/상태별로 조회합니다.

```bash
# 전체 영상 목록 (기기별 그룹핑)
tubearchive --catalog

# 날짜 패턴 검색
tubearchive --search "2026-01"

# 기기 필터 + 상태 필터
tubearchive --search --device "GoPro" --status completed

# JSON / CSV 출력
tubearchive --catalog --json
tubearchive --search "2026-01" --csv
```

### 리셋 기능

이미 처리된 기록을 초기화하여 다시 작업할 수 있습니다.

```bash
# 빌드 기록 초기화 (트랜스코딩/병합 다시 수행)
tubearchive --reset-build                    # 목록에서 선택
tubearchive --reset-build /path/to/output.mp4  # 특정 파일 지정

# 업로드 기록 초기화 (YouTube 다시 업로드)
tubearchive --reset-upload                   # 목록에서 선택
tubearchive --reset-upload /path/to/output.mp4 # 특정 파일 지정
```

### 출력 요약 및 YouTube 정보

일반 병합이 끝나면 터미널의 **SUMMARY (Copy & Paste)** 부분에서 각 클립의 파일명, 기종, 길이와 YouTube 챕터 목록을 복사할 수 있습니다. `촬영시간` 열에는 macOS의 파일 생성 시각이 표시되므로 복사한 영상은 실제 촬영 시각과 다를 수 있습니다. 별도의 `*_summary.md` 파일은 만들지 않습니다.

예를 들어 6초짜리 클립 세 개를 이어 붙이면 각 클립의 시작 시각이 다음과 같이 출력됩니다.

```text
0:00 01_ferry
0:06 02_beach
0:12 03_sunset
```

병합 이력에는 출력 경로, 클립별 시작 시각과 길이, 전체 재생 시간, 파일 크기, YouTube 설명이 함께 저장됩니다. 나중에 다시 보려면 `tubearchive --status`로 작업 ID를 확인한 뒤 `tubearchive --status-detail ID`로 조회하세요.

### YouTube 업로드

병합된 영상을 YouTube에 바로 업로드할 수 있습니다.

#### 설정 상태 확인

```bash
# 현재 인증 상태 확인 및 설정 가이드 출력
tubearchive --setup-youtube
```

#### 사전 설정 (최초 1회)

1. **Google Cloud Console 설정**
   - [Google Cloud Console](https://console.cloud.google.com/) 접속
   - 새 프로젝트 생성 또는 기존 프로젝트 선택
   - "APIs & Services" → "Enabled APIs & services" → "YouTube Data API v3" 활성화
   - "APIs & Services" → "Credentials" → "Create Credentials" → "OAuth client ID"
   - Application type: "Desktop app" 선택
   - JSON 다운로드

2. **클라이언트 시크릿 설정**
   ```bash
   # 다운로드한 JSON 파일을 설정 디렉토리에 저장
   mkdir -p ~/.tubearchive
   mv ~/Downloads/client_secret_*.json ~/.tubearchive/client_secrets.json
   ```

3. **첫 실행 시 인증**
   ```bash
   # 영상을 전송하기 전에 브라우저에서 인증
   tubearchive --youtube-auth
   # → 브라우저에서 Google 계정 로그인 및 권한 승인
   # → 토큰이 ~/.tubearchive/youtube_token.json에 자동 저장
   ```

#### 업로드 방법

```bash
# 방법 1: 병합 후 바로 업로드
tubearchive ~/Videos/2024-01-15\ 도쿄\ 여행/ --upload

# 방법 2: 기존 파일 업로드 (병합 없이)
tubearchive --upload-only merged_output.mp4

# 썸네일을 지정해 업로드
tubearchive --set-thumbnail /path/to/cover.jpg --upload-only merged_output.mp4

# 제목 지정
tubearchive --upload-only video.mp4 --upload-title "나의 여행 영상"

# 공개 설정 변경 (기본: unlisted)
tubearchive --upload-only video.mp4 --upload-privacy public

# 분할 + 업로드 (분할 파일별 챕터 리매핑 + "Part N/M" 제목)
tubearchive --split-duration 1h --upload ~/Videos/
```

#### 업로드 옵션

| 옵션 | 설명 | 기본값 |
|------|------|--------|
| `--upload` | 병합 완료 후 YouTube에 업로드 | - |
| `--upload-only FILE` | 지정된 파일을 YouTube에 업로드 (병합 없이) | - |
| `--upload-title TITLE` | 직접 입력한 제목을 그대로 사용 (분할 시 파트 번호 추가) | 파일명 또는 디렉토리명 |
| `--set-thumbnail PATH` | 업로드 썸네일 이미지 경로 (jpg/jpeg/png) | - |
| `--upload-privacy` | 공개 설정 (public/unlisted/private) | unlisted |
| `--upload-chunk` | 단일 요청(`single`) 또는 청크 크기(1 MiB 이상) | `single` |
| `--playlist ID` | 업로드 후 플레이리스트에 추가 (여러 번 사용 가능) | - |
| `--list-playlists` | 내 플레이리스트 목록 조회 | - |

`--upload`와 `--upload-only` 모두 직접 지정한 제목을 우선합니다. 파일명이나 폴더명에서 자동으로 만든 제목만 앞의 날짜를 한국어 형식으로 변환합니다.

#### 전송 방식 선택

기본값은 단일 요청(`single`)입니다. 정상 전송 시 세션을 만든 뒤 영상 본문을 한 번의 요청으로 스트리밍합니다. 파일 전체를 메모리에 올리지 않습니다. 청크마다 서버의 수신 확인을 받으려면 `tubearchive --upload-only video.mp4 --upload-chunk 1024`처럼 MiB 단위로 1 이상의 정수를 지정하세요. 청크 크기가 파일 크기 이상이면 본문을 한 번에 전송합니다. 두 방식 모두 영상 한 편으로 게시됩니다.

CLI 옵션, 환경변수, 설정 파일 순으로 우선합니다. 기존 설정에 청크 크기를 지정했다면 그대로 적용됩니다. 이번 업로드만 단일 요청으로 보내려면 `--upload-chunk single`을 지정하세요. 0 이하의 값을 CLI에 입력하면 오류로 중단합니다. 환경변수나 설정 파일의 잘못된 값은 경고 후 무시하고 기본값을 사용합니다.

단일 요청의 진행률은 파일을 읽은 위치로 추정하며, YouTube가 영상 ID를 반환해야 100%가 됩니다. 일시적인 서버 오류나 연결 끊김이 발생하면 실행 중인 세션에서 서버가 받은 위치를 확인하고 재시도합니다.

완료 시 전송 방식, 소요 시간과 평균 Mbps를 표시합니다. 평균은 파일 크기를 기준으로 계산하며 세션 생성과 재시도 시간을 포함합니다. 중단된 업로드를 이어 보냈다면 이번 실행에서 보낸 크기만 계산합니다. YouTube 자체 영상 처리 시간은 포함하지 않습니다. 실제 속도는 회선과 YouTube 응답 시간에 따라 달라집니다.

#### 중단된 업로드 이어 보내기

전송 도중 프로그램이 종료되거나 Mac이 재부팅되면 같은 파일을 같은 설정으로 다시 업로드하세요. YouTube가 이미 받은 위치를 확인하고 남은 부분만 보냅니다. 90%에서 중단됐다면 나머지 10%만 전송합니다. 전송은 끝났지만 결과를 받기 전에 종료됐다면 다시 올리지 않고 게시된 영상으로 완료 처리합니다. 영상 ID를 받은 뒤 종료됐다면 썸네일과 재생목록 같은 나머지 단계만 진행합니다.

다음 경우에는 이어 보내지 않고 처음부터 새로 올립니다.

- 영상 파일이 바뀐 경우. 크기, 수정 시각, 파일 번호, 상태 변경 시각과 파일 앞뒤 1 MiB의 내용을 비교합니다. 내용이 같아도 파일을 복사하거나 권한·태그를 바꾸면 새로 올립니다.
- 로그인한 계정이 다르거나 다시 인증한 경우
- 제목, 설명, 공개 범위, 예약 시각, 재생목록, 썸네일, 자막 중 하나라도 다른 경우
- 업로드 세션이 만료됐거나 저장된 정보가 손상된 경우. 세션은 보통 1주 동안 유효합니다.

`--upload`로 여러 클립을 병합하거나 영상을 분할해 올리다가 중단됐다면 같은 명령을 다시 실행하지 마세요. 결과물을 새로 만들어 처음부터 전송합니다. 이미 만들어진 병합본을 `--upload-only`로 지정하고, 처음과 같은 제목과 설정을 사용하세요. 분할본은 `(Part 1/3)`처럼 파트 번호가 붙은 제목까지 같아야 합니다.

끝까지 보냈지만 게시 여부를 확인할 수 없으면 중복 게시를 막기 위해 한 번 멈추고 안내합니다. YouTube Studio에서 영상을 확인한 뒤 없으면 다시 실행하세요. 같은 파일을 같은 설정으로 올리는 작업이 이미 실행 중일 때도 두 번째 실행을 중단합니다.

이어 보낼 때 필요한 세션 주소는 OAuth 토큰 옆의 `upload_sessions` 폴더(기본 위치 `~/.tubearchive/upload_sessions/`)에 소유자만 읽을 수 있게 저장합니다. 이 주소를 가진 사람은 해당 업로드에 데이터를 보낼 수 있으므로 공유하지 마세요. 업로드가 끝나거나 세션이 만료되면 지웁니다. 업로드 확인 질문에서 취소하거나 1주가 지났을 때도 지웁니다. 이미 게시됐을 수 있는 업로드라면 주소만 지우고, 그 사실은 남겨 다음 실행에서 안내합니다. 이어 보내지 않고 처음부터 올리려면 `tubearchive --reset-upload /path/to/video.mp4`를 먼저 실행하세요. 업로드 이력이 없는 파일이면 기록이 없다고 표시되지만 저장된 세션 주소는 지워집니다.

#### 영상 분할 업로드

분할 업로드하려면 `--upload`와 `--split-duration` 또는 `--split-size`를 함께 사용합니다. 단일 원본과 병합본 모두 분할할 때마다 출력 경로 아래 새 `parts-*` 폴더에 저장합니다. 분할 과정에서 재인코딩하지 않습니다. 오디오가 여러 개면 첫 번째 트랙을 사용하고, 오디오가 없으면 영상만 유지합니다. 이 폴더는 상위 경로를 다시 스캔할 때 제외하며, 직접 지정하면 입력으로 사용할 수 있습니다. 분할본은 이력 조회와 재사용을 위해 업로드 후에도 보존합니다. 분할 실패 시에도 폴더를 자동 삭제하지 않으므로 안내된 경로에서 미완성 파일을 확인하세요.

감시 모드에서 분할하려면 출력 경로를 감시 폴더 밖으로 지정하세요. `--upload-only`는 기존 파일을 그대로 전송하므로 분할 옵션과 함께 쓸 수 없습니다.

업로드 전에 모든 파트가 있는지 확인합니다. 도중에 취소하면 이후 파트를 전송하지 않습니다. 일부만 성공하면 해당 파트의 YouTube ID를 보존합니다. 모든 파트가 성공해야 완료 알림을 보내고 `on_upload` 훅을 실행합니다.

#### 플레이리스트에 추가

업로드 후 자동으로 플레이리스트에 추가할 수 있습니다.

```bash
# 플레이리스트 목록 조회 (ID 확인용)
tubearchive --list-playlists

# 출력 예시:
# 번호  제목                                     영상수   ID
# --------------------------------------------------------------------------------
# 1    여행 브이로그                              12       PLxxxxxxxxxxxxxxx
# 2    일상 기록                                  8        PLyyyyyyyyyyyyyyy
#
# 💡 환경 변수 설정 예시:
#    export TUBEARCHIVE_YOUTUBE_PLAYLIST=PLxxxxxxxxxxxxxxx

# 특정 플레이리스트에 추가
tubearchive ~/Videos/ --upload --playlist PLxxxxxxxxxxxxxxx

# 여러 플레이리스트에 동시 추가
tubearchive ~/Videos/ --upload --playlist PLaaaaa --playlist PLbbbbb

# 환경 변수로 기본 플레이리스트 설정 (~/.zshrc에 추가)
export TUBEARCHIVE_YOUTUBE_PLAYLIST=PLxxxxxxxxxxxxxxx
# 또는 여러 개 (쉼표로 구분)
export TUBEARCHIVE_YOUTUBE_PLAYLIST=PLaaaaa,PLbbbbb

# 환경 변수 설정 후에는 --playlist 없이도 자동 추가
tubearchive ~/Videos/ --upload
```

#### 자동 설명 생성

`--upload` 옵션 사용 시 Summary의 YouTube 챕터 타임스탬프가 자동으로 설명에 삽입됩니다.

```
# 자동 생성되는 설명 예시
0:00 clip1
1:30 clip2
3:45 clip3
```

### 환경 변수

| 환경 변수 | 설명 | 기본값 |
|-----------|------|--------|
| `TUBEARCHIVE_OUTPUT_DIR` | 기본 출력 디렉토리 | 출력 파일과 같은 위치 |
| `TUBEARCHIVE_DB_PATH` | 데이터베이스 파일 경로 | `~/.tubearchive/tubearchive.db` |
| `TUBEARCHIVE_PARALLEL` | 병렬 트랜스코딩 수 | 1 (순차 처리) |
| `TUBEARCHIVE_DENOISE` | 오디오 노이즈 제거 (true/false) | false |
| `TUBEARCHIVE_DENOISE_LEVEL` | 노이즈 제거 강도 (light/medium/heavy) | medium |
| `TUBEARCHIVE_NORMALIZE_AUDIO` | EBU R128 loudnorm 정규화 (true/false) | true |
| `TUBEARCHIVE_AUDIO_MASTER` | 최종 타임라인 PCM WAV 경로 (manifest와 필수 쌍) | - |
| `TUBEARCHIVE_AUDIO_MASTER_MANIFEST` | RecorderSync master manifest JSON 경로 | - |
| `TUBEARCHIVE_STABILIZE` | 영상 안정화 vidstab (true/false) | false |
| `TUBEARCHIVE_STABILIZE_STRENGTH` | 안정화 강도 (light/medium/heavy) | medium |
| `TUBEARCHIVE_STABILIZE_CROP` | 안정화 크롭 모드 (crop/expand) | crop |
| `TUBEARCHIVE_GROUP_SEQUENCES` | 연속 파일 시퀀스 그룹핑 (true/false) | true |
| `TUBEARCHIVE_FADE_DURATION` | 기본 페이드 시간(초) | 0.5 |
| `TUBEARCHIVE_TRIM_SILENCE` | 무음 구간 제거 (true/false) | false |
| `TUBEARCHIVE_SILENCE_THRESHOLD` | 무음 기준 데시벨 | -30dB |
| `TUBEARCHIVE_SILENCE_MIN_DURATION` | 최소 무음 길이(초) | 2.0 |
| `TUBEARCHIVE_BGM_PATH` | 기본 BGM 파일 경로 | - |
| `TUBEARCHIVE_BGM_VOLUME` | BGM 상대 볼륨 (0.0~1.0) | 0.2 |
| `TUBEARCHIVE_BGM_LOOP` | BGM 루프 재생 (true/false) | false |
| `TUBEARCHIVE_ARCHIVE_POLICY` | 아카이브 정책 (keep/move/delete) | keep |
| `TUBEARCHIVE_ARCHIVE_DESTINATION` | move 정책 시 이동 경로 | - |
| `TUBEARCHIVE_AUTO_LUT` | 기기별 자동 LUT 매칭 (true/false) | false |
| `TUBEARCHIVE_YOUTUBE_CLIENT_SECRETS` | OAuth 클라이언트 시크릿 경로 | `~/.tubearchive/client_secrets.json` |
| `TUBEARCHIVE_YOUTUBE_TOKEN` | OAuth 토큰 저장 경로 | `~/.tubearchive/youtube_token.json` |
| `TUBEARCHIVE_YOUTUBE_PLAYLIST` | 기본 플레이리스트 ID (쉼표로 여러 개 지정) | - |
| `TUBEARCHIVE_UPLOAD_CHUNK_MB` | 단일 요청(`single`) 또는 청크 크기(1 MiB 이상) | `single` |

```bash
# 환경 변수 설정 (~/.zshrc 또는 ~/.bashrc에 추가)
export TUBEARCHIVE_OUTPUT_DIR="$HOME/Videos/Processed"
export TUBEARCHIVE_DB_PATH="$HOME/.tubearchive/tubearchive.db"  # 기본값

# YouTube 설정 (기본 경로 외 다른 위치 사용 시)
export TUBEARCHIVE_YOUTUBE_CLIENT_SECRETS="/path/to/client_secrets.json"
export TUBEARCHIVE_YOUTUBE_TOKEN="/path/to/youtube_token.json"

# 또는 일회성 실행
TUBEARCHIVE_OUTPUT_DIR=~/Videos tubearchive ~/Downloads/clips/
```

### 데이터베이스 위치

모든 작업 이력은 `~/.tubearchive/tubearchive.db`에 저장됩니다.
- 어디서 실행해도 동일한 DB 사용 (중앙화된 관리)
- `TUBEARCHIVE_DB_PATH` 환경 변수로 경로 변경 가능

### 임시 파일 경로

트랜스코딩 중 생성되는 임시 파일은 `/tmp/tubearchive/run-…/`에 저장됩니다.
- 실행마다 고유한 서브디렉토리를 생성하여 **동시 실행 시 서로 간섭하지 않음**
- **작업 완료 시 자동 삭제** (해당 실행의 서브디렉토리만 정리)
- 시스템 재부팅 시에도 자동 정리
- `--keep-temp`를 지정하면 삭제하지 않고 [다음 실행에서 변환본을 다시 씁니다](#resume-재시작)

## 프로젝트 구조

```
tubearchive/
├── __init__.py           # 버전 정보
├── __main__.py           # python -m 진입점
├── config.py             # TOML 설정 파일 관리 (환경변수 Shim)
├── app/                  # CLI 진입점 및 오케스트레이션
│   ├── cli/
│   │   └── main.py       # 파서·검증·파이프라인·업로드 라우팅
│   └── queries/
│       ├── catalog.py    # 메타데이터 카탈로그/검색 CLI
│       ├── project.py    # 프로젝트 관리 CLI (목록/상세 조회)
│       └── stats.py      # 통계 대시보드 CLI
├── domain/               # 순수 비즈니스 로직
│   ├── media/
│   │   ├── scanner.py    # 파일 스캔 (3가지 케이스)
│   │   ├── grouper.py    # 연속 파일 시퀀스 그룹핑 (GoPro/DJI)
│   │   ├── ordering.py   # 파일 정렬/필터링/수동 재배열
│   │   ├── analyzers/    # FFmpeg 음량·무음·손떨림 분석
│   │   ├── transcoder.py # 트랜스코딩 엔진 (Resume 지원)
│   │   ├── merger.py     # concat 병합 (codec copy, 병합 후 길이 검증)
│   │   ├── splitter.py   # 영상 분할 (segment muxer, 재인코딩 없음)
│   │   ├── timelapse.py  # 타임랩스 생성 (배속/해상도/오디오)
│   │   └── archiver.py   # 원본 파일 아카이브 관리
│   └── models/
│       ├── video.py      # VideoFile, VideoMetadata, FadeConfig
│       └── job.py        # TranscodingJob, MergeJob, SplitJob, Project, JobStatus
├── infra/                # 외부 시스템 연동
│   ├── ffmpeg/
│   │   ├── executor.py   # FFmpeg 실행 및 진행률
│   │   ├── parsers.py    # FFmpeg 분석 로그와 필터 지원 여부 판별
│   │   ├── effects.py    # 필터 (Portrait, Fade, Loudnorm, Denoise, Vidstab, BGM, LUT, Timelapse, Silence)
│   │   ├── profiles.py   # 기기별 인코딩 프로파일 (-ar 48000 고정)
│   │   └── thumbnail.py  # 썸네일 추출
│   ├── db/
│   │   ├── schema.py     # SQLite 스키마
│   │   ├── repository.py # CRUD Repository (Video/TranscodingJob/MergeJob/Split/Archive/Project)
│   │   └── resume.py     # Resume 상태 추적
│   ├── youtube/
│   │   ├── auth.py       # OAuth 2.0 인증
│   │   ├── uploader.py   # YouTube 업로드 (Resumable)
│   │   ├── upload_session.py # 중단된 업로드 기록
│   │   └── playlist.py   # 플레이리스트 관리
│   └── notification/     # 훅 이벤트 알림
└── shared/               # 공통 유틸리티
    ├── validators.py     # 입력 검증
    ├── progress.py       # 진행률 표시 (MultiProgressBar)
    ├── summary_generator.py  # 콘솔 요약 / YouTube 챕터 생성
    └── temp_manager.py   # 임시 파일 관리
```

## 개발

### 테스트 실행

PCM master 파이프라인의 FFmpeg/ffprobe 자동 검증은 mock/stub 단위 테스트만 사용합니다. 실제 CLI 상호운용 검증은 pytest 밖에서 합성 임시 미디어로 수행하고, 명령·측정값·입력 SHA-256 및 임시 파일/프로세스 정리 증거를 남깁니다. 아래 전체 테스트 명령은 기존 E2E도 포함하므로 단위 테스트만 실행하려면 `uv run pytest tests/unit/ -q -n auto`를 사용하세요.

```bash
# 전체 테스트
uv run pytest tests/ -v

# 특정 테스트
uv run pytest tests/unit/test_scanner.py -v

# 커버리지 포함
uv run pytest tests/ --cov=tubearchive --cov-report=term-missing
```

### 품질 검사

```bash
# 아래 검사와 단위 테스트를 동시에 실행
bash scripts/check.sh

# 타입 체크 (mypy strict mode)
uv run mypy tubearchive/

# 린트와 복잡도 (ruff)
uv run ruff check tubearchive/ tests/

# 포맷팅
uv run ruff format tubearchive/ tests/
```

### 버전/빌드

기능이 바뀌지 않는 문서, 테스트, CI, 개발 환경 변경은 버전을 올리지 않고 `main`에 바로 반영합니다. 기능 변경은 버전을 유지한 채 `release/next`에 모읍니다. 릴리스 담당자는 GitHub의 **Actions → Release → Run workflow**에서 실행 브랜치로 `main`을 선택합니다. 작업을 모두 합친 뒤 한 번만 버전을 올립니다.

| 순서 | 실행 | 결과 |
|---|---|---|
| 1 | `preview`와 증가 단위 선택 | 변경 목록과 다음 버전을 확인합니다. 저장소는 변경하지 않습니다. |
| 2 | `release/next`에 `docs/releases/vX.Y.Z.md` 추가 | 사용자에게 달라지는 점, 관련 PR과 업데이트 시 필요한 조치를 한국어로 작성합니다. |
| 3 | `prepare`에 같은 증가 단위와 버전 입력 | `release/next`에 프로젝트 버전 세 곳을 갱신하는 커밋을 하나 만듭니다. |
| 4 | `release/next` → `main` 릴리스 PR 병합 | CI와 리뷰를 통과한 뒤 병합하고 `main`의 CI도 확인합니다. |
| 5 | `publish`에 같은 버전 입력 | 병합한 커밋에 `vX.Y.Z` 태그를 붙이고 검토한 노트를 GitHub 릴리스로 게시합니다. |

버전 입력란에는 `v`를 빼고 숫자 세 부분을 입력합니다. 릴리스 PR 병합부터 게시까지 `main`을 유지하세요. 태그만 생성되고 게시에 실패했다면 같은 커밋과 버전으로 `publish`를 재실행할 수 있습니다.

로컬 빌드는 `uv build`로 패키징하며 태그 생성이나 게시를 수행하지 않습니다.

```bash
# 리패키징 (dist/ 생성)
scripts/repackage.py
```

### 커밋 규칙

```
<type>: <subject>

# Type:
# - feat: 새 기능
# - fix: 버그 수정
# - refactor: 리팩터링
# - test: 테스트 추가
# - docs: 문서 수정
```

## FFmpeg 필터 참조

### 세로 영상 레이아웃

기본 출력은 가로 16:9(3840×2160)입니다. 세로 영상 양옆에 원본을 흐리게 채우는 대신 검정이나 흰색을 선택할 수 있습니다.

```bash
tubearchive --portrait-background black ~/Videos/
tubearchive --portrait-background white ~/Videos/
tubearchive --auto-portrait --portrait-background black ~/Videos/
```

마지막 명령은 인트로·아웃트로까지 모두 세로이면 9:16(2160×3840)으로 저장합니다. 9:16 원본은 화면을 가득 채우고, 비율이 다른 세로 원본은 자르지 않고 남는 공간만 검정으로 채웁니다. 가로 또는 정사각형 영상이 하나라도 있으면 가로로 저장하고 세로 영상 양옆을 검정으로 채웁니다.

설정 파일의 `[general]`에 `auto_portrait = true`와 `portrait_background = "black"`을 저장할 수 있습니다. 한 번만 가로 출력으로 바꾸려면 `--no-auto-portrait`를 사용하세요. 배경은 `blur`(기본), `black`, `white` 중에서 고릅니다.

회전 정보가 있는 영상은 회전 후 화면 비율로 세로 여부를 판단합니다. 방향 판정이나 전경 크기가 달라진 클립은 작업을 재개할 때 다시 변환합니다.

기본 블러 필터의 구성은 다음과 같습니다. 배경은 가로·세로를 4분의 1로 줄여 흐리게 한 뒤 다시 키우고, 가운데 영상은 원본에서 바로 출력 크기로 맞춥니다.

```bash
[0:v]split=2[bg][fg];
[bg]scale=960:540:force_original_aspect_ratio=increase,crop=960:540,
format=yuv420p|yuv420p10le,boxblur=5:1,scale=3840:2160,setsar=sar[bg_blur];
[fg]scale=<width>:<height>[fg_scaled];
[bg_blur][fg_scaled]overlay=(W-w)/2:(H-h)/2,
fade=t=in:st=0:d=0.5,fade=t=out:st=<end>:d=0.5[v_out]
```

### 가로 영상

```bash
scale=3840:2160:force_original_aspect_ratio=decrease,
pad=3840:2160:(ow-iw)/2:(oh-ih)/2,
fade=t=in:st=0:d=0.5,fade=t=out:st=<end>:d=0.5
```

## 트러블슈팅

### PATH 설정 문제

`uv tool install` 후 `tubearchive: command not found` 오류가 발생하면:

```bash
# 방법 1: uv 자동 설정 (권장)
uv tool update-shell
source ~/.zshrc  # 또는 터미널 재시작

# 방법 2: 수동 설정 (~/.zshrc 또는 ~/.bashrc에 추가)
export PATH="$HOME/.local/bin:$PATH"
```

### VideoToolbox 실패

AV1은 한 프레임을 시험 인코딩해 하드웨어 지원 여부를 확인합니다. 하드웨어 인코딩에 실패하면 같은 코덱의 소프트웨어 인코더로 재시도합니다. 사용할 수 있는 인코더가 없으면 처리를 중단합니다.

여러 클립 중 일부만 하드웨어 인코딩에 실패하면 결과를 그대로 합칠 수 없습니다. H.264가 아니면 실패한 클립을 한 번 더 변환하고, 그래도 하드웨어를 쓸 수 없으면 나머지 클립도 모두 소프트웨어로 다시 변환합니다. 소프트웨어 변환은 하드웨어보다 훨씬 느려 이때는 전체 처리 시간이 크게 늘어날 수 있습니다.

아래 명령으로 설치된 FFmpeg의 인코더 목록을 확인하세요.

```bash
ffmpeg -hide_banner -encoders | grep -E 'videotoolbox|libsvtav1|libvpx-vp9|libx26[45]'
```

### Resume 재시작

다시 실행하면 클립별로 가장 최근 작업을 확인합니다. 원본·선택된 외부 음원·LUT의 파일 정보와 해상도·페이드·오디오 구간 등 변환 설정이 같고, 임시 파일의 식별 번호·크기·수정 시각·상태 변경 시각이 변환 완료 시점과 일치해야 재사용합니다. 이 정보를 기록하지 않은 이전 버전의 임시 변환본은 다시 변환합니다.

`--keep-temp`로 실행하면 병합에 성공한 뒤에도 클립별 변환본이 남습니다. 같은 원본을 다시 처리할 때 위 조건을 만족하는 변환본은 그대로 쓰고 나머지 클립만 변환합니다. 타임랩스·썸네일·분할·배경음악처럼 병합한 뒤에 적용하는 옵션만 바꾸거나 클립 하나만 더할 때 시간이 줄어듭니다. 첫 실행과 `--keep-temp` 없이 만든 결과의 재실행에는 영향이 없습니다. 다음 중 하나에 해당하면 파일이 남아 있어도 다시 변환합니다.

- 마지막 실행 이후 페이드처럼 클립에 적용하는 설정이 달라졌거나 TubeArchive를 업데이트한 경우
- FFmpeg에 필요한 필터가 없거나 분석에 실패해 워터마크·손떨림 보정·무음 제거·녹음 속도 보정을 빼고 변환했던 경우
- 합칠 클립의 인코더나 FFmpeg 버전이 서로 다른 경우. 하드웨어 인코더를 쓸 수 없어 소프트웨어로 변환한 결과가 섞이면 화면이 깨지므로 이전 변환본을 모두 다시 변환합니다.

남긴 파일은 `--keep-temp` 없이 다시 실행해도 지우지 않습니다. 다 쓴 뒤에는 `/tmp/tubearchive/`에서 직접 삭제하세요.

단일 파일을 편집하거나 코덱을 지정해 업로드할 때는 이전 변환본을 재사용하지 않고 현재 원본을 처리합니다. 작업 도중 중단된 클립은 같은 작업 기록으로 첫 프레임부터 다시 변환합니다. 새 출력 파일에 앞부분이 빠지는 것을 막기 위해 저장된 진행률만큼 건너뛰지 않습니다.

0.7.0 이하에서 중단 후 재실행한 결과가 원본보다 짧거나, 이전 설정으로 만든 변환본이 남아 있다면 원본을 보존하고 0.7.1 이상에서 `--no-resume`과 새 출력 경로를 사용하세요. 이전 결과가 자동 복구되지는 않습니다.

```bash
# 중단 후 재실행
uv run tubearchive ~/Videos/Trip2024/

# 기존 완료본과 작업 ID를 재사용하지 않고 새 출력 파일 생성
uv run tubearchive ~/Videos/Trip2024/ --no-resume --output rebuilt.mp4
```

### 디버깅

```bash
# 상세 로그 + 임시 파일 보존
uv run tubearchive -v --keep-temp ~/Videos/

# FFmpeg 명령어 확인
# 로그에서 "Running FFmpeg:" 라인 확인
```

### YouTube 업로드 오류

**인증 오류 (client_secrets.json not found)**
```bash
# client_secrets.json 위치 확인
ls -la ~/.tubearchive/client_secrets.json

# 환경 변수로 경로 지정
export TUBEARCHIVE_YOUTUBE_CLIENT_SECRETS=/path/to/client_secrets.json
```

**토큰 만료 (Invalid Credentials)**
```bash
# 토큰 파일 삭제 후 재인증
rm ~/.tubearchive/youtube_token.json
tubearchive --upload-only video.mp4  # 브라우저 인증 다시 진행
```

**API 할당량 초과**
- Google Cloud Console에서 해당 프로젝트의 YouTube Data API 할당량과 사용량을 확인하세요.

**업로드 실패 (네트워크 오류)**
- 업로드가 시작된 뒤 연결이 끊기면 최대 10회(대기 시간 합계 약 2분) 재시도하며, 그 안에 회복하면 서버가 받은 위치부터 이어서 전송
- 더 오래 끊기면 실패로 끝나지만, 같은 설정으로 다시 실행하면 [남은 부분만 전송](#중단된-업로드-이어-보내기)
- 지속적 실패 시 네트워크 연결 확인

## 라이선스

MIT
