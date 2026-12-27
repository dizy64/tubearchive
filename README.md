<p align="center">
  <img src="assets/readme/tubearchive-logo.svg" width="480" alt="TubeArchive">
</p>

<p align="center">
  <strong>한국어</strong> · <a href="README.en.md">English</a>
</p>

# TubeArchive

**Mac에서 여러 기기로 찍은 영상을 하나의 4K MP4로 합칩니다.** iPhone 세로 영상은 흐린 배경 위에 배치하고, GoPro·DJI가 분할 저장한 연속 촬영분은 끊김 없이 이어 붙입니다. 기본 변환 규격은 HEVC 10비트, 29.97fps입니다.

터미널 대시보드에서 파일과 옵션을 고르거나, 명령 한 줄로 같은 작업을 반복할 수 있습니다. 아래는 여행 클립 세 개를 한 편으로 합치는 예시입니다.

[설치](#설치) · [첫 병합](#첫-병합) · [명령줄 사용법](#명령줄-사용법) · [RecorderSync](#recordersync와-함께-쓰기) · [상세 가이드](docs/cli.md) · [CI](https://github.com/dizy64/tubearchive/actions/workflows/ci.yml)

![Pipeline 탭에서 Trip 폴더의 클립 세 개를 펼치고 출력 디렉토리를 ~/Movies로 지정한 화면. Dry Run이 켜져 있습니다.](assets/readme/tui-pipeline.png)

## 설치

### 요구사항

macOS 12 이상, Python 3.14 이상, uv, VideoToolbox를 지원하는 FFmpeg 6 이상과 ffprobe가 필요합니다. ExifTool은 카메라 기종을 식별할 때 사용합니다. Homebrew와 Git이 설치된 Mac에서 아래 명령을 실행하세요.

```bash
brew install uv ffmpeg exiftool
uv python install 3.14
git clone https://github.com/dizy64/tubearchive.git
cd tubearchive
uv tool install . --python 3.14
uv tool update-shell
```

설치가 끝나면 터미널을 새로 열고 `tubearchive --version`으로 확인하세요. 전역 설치 없이 바로 쓰려면 저장소 디렉토리에서 `uv run tubearchive`를 실행하면 됩니다.

## 첫 병합

아래 명령에서 `~/Videos/Trip/`을 원본 영상이 있는 폴더 경로로 바꿔 실행하세요. 대시보드에서 폴더를 여는 것만으로는 변환이 시작되지 않습니다.

```bash
tubearchive tui ~/Videos/Trip/
```

1. **입력을 확인합니다.** 왼쪽 **선택된 파일/폴더**에는 `Trip`이, 하단에는 `준비됨 (1개)`가 표시됩니다. 여기서 1개는 폴더 수입니다. 일부 파일만 합치려면 **전체 삭제**로 선택 목록을 비운 뒤, 원하는 파일을 하나씩 선택하고 **추가**를 누르세요.
2. **저장 위치를 정합니다.** 오른쪽 **General → 출력 디렉토리**에 `~/Movies`를 입력하면 결과 파일이 `~/Movies/Trip.mp4`로 저장됩니다. 같은 이름의 파일이 이미 있다면 다른 폴더를 지정하세요.
3. **순서를 미리 확인합니다.** **Dry Run**을 켜고 **실행**을 누릅니다. [실행 계획](assets/readme/tui-plan.png) 화면에서 클립 세 개의 순서와 `Output` 경로가 맞는지 확인하세요. Dry Run 단계에서는 MP4 파일이 만들어지지 않습니다.
4. **영상을 합칩니다.** **다시 실행**을 눌러 옵션 화면으로 돌아간 뒤 **Dry Run**을 끄고 **실행**을 누릅니다. [변환 진행률](assets/readme/tui-progress.png)이 100%가 되어도 병합이 남아 있습니다. **병합 완료**가 표시되면 출력 경로를 확인하세요.

![세 파일 병합이 완료된 화면. 상단에 Trip.mp4 경로가, 하단에 각 클립의 시작 시각이 표시됩니다.](assets/readme/tui-complete.png)

이 예제에서는 6초짜리 클립 세 개를 합쳤습니다. 하단 로그의 `0:00`, `0:06`, `0:12`는 완성된 영상에서 각 클립이 시작하는 시각입니다. 기본 설정에서는 원본을 그대로 보관합니다. YouTube 업로드는 선택 사항입니다.

## 명령줄 사용법

기본 병합 순서는 macOS의 **파일 생성 시각**을 따릅니다. 다른 디스크에서 복사하면서 생성 시각이 바뀌었다면, `01_ferry.mp4`처럼 파일명 앞에 번호를 붙이고 `--sort name`으로 정렬하세요.

먼저 실행 계획을 확인합니다.

```bash
tubearchive --dry-run --sort name -o ~/Movies/Trip-by-name.mp4 ~/Videos/Trip/
```

순서와 저장 경로가 맞으면 같은 순서로 병합합니다. `--progress rich`를 붙이면 파일별 변환 속도와 예상 남은 시간을 볼 수 있습니다.

```bash
tubearchive --progress rich --sort name -o ~/Movies/Trip-by-name.mp4 ~/Videos/Trip/
```

## RecorderSync와 함께 쓰기

녹음기를 켜 둔 채 영상을 여러 번 나눠 찍었다면 [RecorderSync](https://github.com/dizy64/recordersync)로 각 클립에 맞는 녹음 구간을 찾을 수 있습니다. 이때 카메라에 녹음된 소리가 기준이 됩니다. TubeArchive는 소리를 교체한 클립을 한 편으로 합칩니다.

**1. 녹음 구간을 찾습니다.** 두 도구를 설치한 뒤, 원본 영상은 `videos/`에, 녹음 파일은 `recordings/`에 넣고 두 폴더가 있는 곳에서 실행하세요.

```bash
recordersync analyze ./videos --audio-dir ./recordings --report analysis.json
```

**2. 소리를 교체하고 순서를 확인합니다.** 합칠 클립마다 일치하는 녹음 구간을 찾았고 추천 방식이 `replace`라면 아래 명령을 실행하세요. RecorderSync가 `analysis.json`을 읽어 클립별 MP4를 새 폴더 `synced/`에 저장합니다.

```bash
recordersync process ./videos --analysis-report analysis.json \
  --mode replace --output-dir ./synced
tubearchive --dry-run --sort name -o Trip.mp4 ./synced
```

**3. 완성본을 만듭니다.** 실행 계획에서 클립이 빠지지 않았는지, 파일명 순서가 맞는지 확인하세요. 원본이 중복으로 들어가지 않도록 `synced/`만 지정해 `Trip.mp4`를 만듭니다.

```bash
tubearchive --sort name -o Trip.mp4 ./synced
```

일부 구간만 일치하거나 카메라 소리도 남기려면 [처리 방식 선택](docs/cli.md#recordersync-처리-방식-선택)을 참고하세요. 이미 `master.wav`와 `master.recordersync.json`이 있다면 [원본 영상에 마스터 오디오를 입히는 방법](docs/audio-master.md)을 따르세요.

## 자주 쓰는 기능

| 하고 싶은 일 | 사용 방법 |
| --- | --- |
| 중복 영상 찾기 | [`--check-duplicates`](docs/cli.md#중복-영상-확인과-제외)로 후보를 먼저 확인합니다. |
| 별도 녹음 맞추기 | [`--external-audio`](docs/cli.md#오디오-처리)로 외부 녹음 파일을 지정합니다. 여러 클립에 걸친 긴 녹음 하나는 `--external-audio-scope long`을 함께 지정하면 촬영 시각으로 맞춥니다. |
| 중단한 작업 이어가기 | [같은 명령을 다시 실행](docs/cli.md#resume-재시작)하면 재사용 조건을 충족하는 변환본은 그대로 씁니다. 변환 도중 멈춘 클립은 처음부터 다시 처리합니다. |
| 자주 쓰는 옵션 저장하기 | `tubearchive --init-config`로 설정 파일을 생성한 뒤 [프리셋](docs/cli.md#cli-프리셋)을 등록해 둡니다. |
| YouTube에 올리기 | [인증 설정](docs/cli.md#youtube-업로드)을 마치고 공개 범위를 확인한 뒤 `--upload-only`로 완성본을 올립니다. |

## 더 알아보기

- [터미널 대시보드](docs/tui.md)에서 실행 화면, 단축키, 작업 취소 방법, 외부 오디오 선택 기능을 확인하세요.
- [CLI 사용 가이드](docs/cli.md)에서 코덱, 색 보정, 분할, 업로드, 문제 해결 방법을 찾아보세요. 전체 옵션 목록은 `tubearchive --help`로 확인할 수 있습니다.
- [개발 및 테스트](docs/cli.md#개발) · [모듈 구조](docs/architecture.md) · [기본 설정 예시](tubearchive/default_config.toml)

## 라이선스

MIT
