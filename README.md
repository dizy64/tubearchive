<p align="center">
  <img src="assets/readme/tubearchive-logo.svg" width="480" alt="TubeArchive">
</p>

<p align="center">
  <strong>한국어</strong> · <a href="README.en.md">English</a>
</p>

# TubeArchive

**Mac에서 여러 기기로 찍은 영상을 하나의 4K MP4로 합칩니다.** iPhone의 세로 영상은 흐린 배경 위에 배치하고, GoPro·DJI가 나눠 저장한 연속 촬영분은 묶어서 이어 붙입니다. 기본 변환 규격은 HEVC 10비트, 29.97fps입니다.

터미널 대시보드에서 파일과 옵션을 고르거나 명령 한 줄로 같은 작업을 반복할 수 있습니다. 아래는 여행 영상 세 개를 한 편으로 만드는 예입니다.

[설치](#설치) · [첫 병합](#첫-병합) · [명령줄 사용법](#명령줄-사용법) · [상세 가이드](docs/cli.md) · [CI](https://github.com/dizy64/tubearchive/actions/workflows/ci.yml)

![Pipeline에서 Trip 폴더의 클립 세 개를 펼치고 출력 디렉토리를 ~/Movies로 지정한 화면. Dry Run이 켜져 있습니다.](assets/readme/tui-pipeline.png)

## 설치

### 요구사항

macOS 12 이상, Python 3.14 이상, uv, VideoToolbox를 지원하는 FFmpeg 6 이상과 ffprobe가 필요합니다. 아래 명령은 Homebrew와 Git이 설치된 Mac에서 실행하세요. ExifTool은 카메라 모델을 식별하는 데 사용합니다.

```bash
brew install uv ffmpeg exiftool
uv python install 3.14
git clone https://github.com/dizy64/tubearchive.git
cd tubearchive
uv tool install . --python 3.14
uv tool update-shell
```

터미널을 새로 열고 `tubearchive --version`으로 설치를 확인하세요. 전역 설치 없이 사용하려면 저장소에서 `uv run tubearchive`로 시작하세요.

## 첫 병합

원본을 `~/Videos/Trip/`에 모아 두었다고 가정합니다. 실제 촬영 폴더로 경로를 바꾸세요. 폴더를 여는 것만으로는 변환이 시작되지 않습니다.

```bash
tubearchive tui ~/Videos/Trip/
```

1. **입력을 확인합니다.** 왼쪽 **선택된 파일/폴더**에 `Trip`이 이미 있습니다. 폴더 하나를 선택했으므로 하단에 `준비됨 (1개)`라고 표시됩니다. 파일을 직접 고를 때는 트리에서 선택하고 **추가**를 누르세요.
2. **저장할 곳을 정합니다.** 오른쪽 **General → 출력 디렉토리**에 `~/Movies`를 입력합니다. 결과는 `~/Movies/Trip.mp4`입니다. 같은 이름의 파일이 있다면 새 폴더를 지정하세요.
3. **순서를 확인합니다.** **Dry Run**을 켜고 **실행**을 누릅니다. [실행 계획](assets/readme/tui-plan.png)에서 클립 세 개의 순서와 `Output` 경로를 확인하세요. 이 단계에서는 MP4가 생성되지 않습니다.
4. **병합합니다.** **다시 실행**을 눌러 옵션으로 돌아가 **Dry Run**을 끄고 **실행**을 누릅니다. [변환 진행률](assets/readme/tui-progress.png)이 100%에 도달한 뒤 **병합 완료**와 출력 경로까지 확인하세요.

![세 파일 병합이 완료된 화면. 상단에 Trip.mp4 경로가, 하단에 각 클립의 시작 시각이 표시됩니다.](assets/readme/tui-complete.png)

예제의 세 클립은 각각 6초입니다. 하단 로그의 `0:00`, `0:06`, `0:12`는 완성본에서 각 클립이 시작하는 시각입니다. 기본 설정에서는 원본을 그대로 두며 YouTube 업로드는 선택 사항입니다.

## 명령줄 사용법

기본 순서는 macOS의 **파일 생성 시각**을 따릅니다. 다른 디스크에서 복사한 뒤 순서가 달라졌다면 `01_ferry.mp4`처럼 번호를 붙이고 `--sort name`으로 정렬하세요.

먼저 실행 계획을 확인합니다.

```bash
tubearchive --dry-run --sort name -o ~/Movies/Trip-by-name.mp4 ~/Videos/Trip/
```

순서와 저장 경로가 맞으면 같은 정렬 기준으로 병합합니다. `--progress rich`는 파일별 속도와 남은 시간을 표시합니다.

```bash
tubearchive --progress rich --sort name -o ~/Movies/Trip-by-name.mp4 ~/Videos/Trip/
```

## 자주 쓰는 기능

| 하고 싶은 일 | 사용 방법 |
| --- | --- |
| 중복 영상 찾기 | [`--check-duplicates`](docs/cli.md#중복-영상-확인과-제외)로 후보를 먼저 확인합니다. |
| 별도 녹음 맞추기 | [`--external-audio`](docs/cli.md#오디오-처리)로 녹음을 지정합니다. 여러 클립에 걸친 녹음 한 개에는 `--external-audio-scope long`을 함께 사용합니다. |
| 중단한 작업 이어가기 | [같은 명령을 다시 실행](docs/cli.md#resume-재시작)하면 조건이 맞는 완료 클립을 재사용합니다. 변환 도중 멈춘 클립은 처음부터 처리합니다. |
| 자주 쓰는 옵션 저장하기 | `tubearchive --init-config`로 설정 파일을 만들고 [프리셋](docs/cli.md#cli-프리셋)을 정의합니다. |
| YouTube에 올리기 | [인증 설정](docs/cli.md#youtube-업로드) 후 `--upload-only`에 완성본을 지정하고 공개 범위를 확인합니다. |

## 더 알아보기

- [터미널 대시보드](docs/tui.md)에서 실행 화면, 단축키, 취소 방법과 외부 오디오 선택을 확인하세요.
- [CLI 사용 가이드](docs/cli.md)에서 코덱, 색 보정, 분할, 업로드와 문제 해결 방법을 찾아보세요. 전체 옵션은 `tubearchive --help`로 확인할 수 있습니다.
- [RecorderSync PCM master](docs/audio-master.md)로 완성된 오디오를 영상 재인코딩 없이 결합할 수 있습니다.
- [개발 및 테스트](docs/cli.md#개발) · [모듈 구조](docs/architecture.md) · [기본 설정 예시](tubearchive/default_config.toml)

## 라이선스

MIT
