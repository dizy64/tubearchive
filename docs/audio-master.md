# RecorderSync 마스터 오디오와 원본 영상 합치기

카메라 영상에 최종 믹스를 입히면서 **원본 영상의 해상도와 코덱을 그대로 유지**하려면 이 방법을 사용하세요. TubeArchive는 호환되는 영상 스트림을 복사하고 오디오만 AAC로 인코딩합니다. CLI에서만 실행할 수 있습니다.

- **클립별 MP4를 만들었다면** [일반 병합 예제](../README.md#recordersync와-함께-쓰기)를 따르세요. 일반 병합에서는 해상도와 코덱이 바뀔 수 있습니다.
- **최종 WAV와 매니페스트가 있다면** 아래 2단계부터 시작하세요. 이 경우 RecorderSync가 설치되어 있지 않아도 됩니다.
- **녹음 파일만 있다면** `recordersync master --help`로 명령 지원 여부를 확인하세요. 공개 버전 0.5.0에는 `analyze`와 `process`만 있습니다. 같은 버전 번호를 쓰는 개발 빌드도 있으므로 실제 도움말에서 확인하세요.

## 1. RecorderSync에서 마스터 만들기

`master`를 지원하는 빌드에서만 실행하세요. 카메라 소리가 담긴 원본 클립을 `videos/`에 촬영 순서대로 `01.mp4`, `02.mp4`, `03.mp4`처럼 준비하고, 녹음 파일을 `recordings/take.wav`에 둡니다. 두 폴더의 상위 디렉터리에 다음 내용을 `profile.json`으로 저장하세요.

```json
{
  "schema_version": 1,
  "sample_rate": 48000,
  "sources": [
    {"id": "main", "path": "recordings/take.wav", "role": "main"}
  ],
  "master": {"target_lufs": -18, "maximum_true_peak_dbtp": -2.8}
}
```

녹음 경로는 `profile.json`이 있는 폴더를 기준으로 합니다. 이 예제에서는 RecorderSync가 카메라 소리와 녹음을 비교해 각 클립에 맞는 구간을 찾아냅니다. 음량과 최대 피크는 예시로 지정한 값입니다.

```bash
recordersync master ./videos --mix-profile profile.json --output master.wav
```

`master.wav`에는 모든 클립에 맞춘 최종 오디오가, `master.recordersync.json`에는 영상 순서와 길이, 파일을 대조할 정보가 들어 있습니다. 두 파일을 한 쌍으로 보관하세요. `analyze`의 분석 리포트나 `process`의 처리 리포트로는 이 매니페스트를 대신할 수 없습니다.

## 2. TubeArchive에서 원본 영상과 결합하기

마스터를 만들 때 쓴 **원본 영상**과 WAV, 매니페스트를 함께 지정하세요. 매니페스트에 기록된 순서대로 영상이 이어지며, 원본의 오디오 트랙은 최종 믹스로 교체됩니다.

```bash
tubearchive ./videos --audio-master master.wav \
  --audio-master-manifest master.recordersync.json --output final.mp4
```

먼저 경로와 옵션만 점검하려면 위 명령 끝에 `--dry-run`을 붙이세요. 파일 내용과 길이, 영상 복사 가능 여부는 실제 병합할 때 검사합니다. 입력 영상이 빠지거나 다른 영상이 섞였을 때, 또는 코덱·해상도 등이 서로 맞지 않을 때는 처리를 중단합니다.

## 3. 결과 확인하기

`final.mp4`와 `final.audio-master.json`이 모두 생성됐는지 확인하세요. 보고서의 `status`가 `success`이고 `audio_compliance_validated`와 `video_copied`가 모두 `true`이면 오디오 검증과 영상 복사를 마친 것입니다. 실패해도 보고서가 남을 수 있습니다. 다시 실행할 때는 기존 MP4나 보고서와 겹치지 않는 새 출력 이름을 사용하세요.

## 설정과 옵션 제한

상대 경로는 명령을 실행한 디렉터리를 기준으로 해석합니다. 절대 경로, 공백과 한글을 포함한 파일명도 사용할 수 있습니다.

마스터 WAV와 매니페스트 경로는 `TUBEARCHIVE_AUDIO_MASTER`, `TUBEARCHIVE_AUDIO_MASTER_MANIFEST` 환경변수 또는 아래 설정으로 전달할 수 있다. 기본 설정 파일은 없어도 된다. CLI와 TUI는 `--config`로 지정한 파일이 없거나 설정 파일의 문법·인코딩이 잘못된 경우 실행을 중단한다. 설정 파일에서만 지정한 마스터를 놓치고 일반 처리를 실행하는 일을 막기 위해서다. 각 경로의 우선순위는 CLI > 환경변수 > config이며 서로 다른 출처에서 한쪽씩 지정해도 최종 쌍을 검증한다.

```toml
[general]
audio_master = "/path/master.wav"
audio_master_manifest = "/path/master.recordersync.json"
```

master는 RecorderSync에서 처리된 하나의 최종 타임라인이다. 이 모드에서는 일반 CLI의 암시적 기본값인 normalize=true와 fade=0.5를 각각 false와 0으로 바꾼다. CLI/env/config에서 normalize=true나 양수 fade를 명시하면 충돌 오류로 종료한다. 명시적인 normalize=false, `--no-fade`, `--fade-duration 0`은 허용한다. `--no-auto-lut`과 `--no-auto-wb`도 기존 우선순위에 따라 유효한 env/config 자동 필터를 비활성화할 수 있다. 새 master 옵션을 사용하지 않으면 기존 CLI 기본값은 유지한다.

| 허용 | 상충 |
| --- | --- |
| `--output`, `--output-dir`, `--config`, `--dry-run`, `--verbose` | 모든 `--external-audio*`, `--sync-audio-clap`, `--camera-audio-volume`, loudnorm, denoise, BGM, 무음 제거·감지 |
| `--subtitle`, 자막 model/format/lang 옵션을 통한 sidecar 생성 | subtitle burn, stabilize, timelapse, LUT/WB, video denoise, watermark, template, fade |
| catalog/search/device/status/stats/project 조회 및 JSON/CSV 조회 형식 | upload·예약·인증, 원본 archive move/delete, backup, hook, notification, watch, split, 정렬·재배열·filter 변경, project 변경 |

명시된 외부 오디오 옵션은 값이 기존 기본값과 같아도 상충한다. 예를 들어 `--external-audio-scope single`과 `--external-audio-offset 0`도 거부한다. 축약 옵션과 `--option=value` 형식에도 같은 규칙을 적용한다.

env/config의 활성 오디오·영상 처리나 외부 작업 설정도 검사한다. 잘못된 master 경로 및 상충 설정의 타입·수치·bool 값을 조용히 무시하지 않는다. 오류 메시지는 값이나 credential 대신 해당 옵션·설정 이름을 표시한다. master 옵션 오류는 일반 pipeline, 사용자 hook, notifier, 업로드를 실행하기 전에 exit 2로 종료한다. 처리 단계 실패에서도 사용자 hook을 실행하지 않는다.

독립 조회 옵션은 master 인자 검증 후 조회 결과만 출력한다. 이 경우 master 렌더는 실행하지 않는다. 일반 처리 경로의 DB 기록, 원본 아카이브, 원격 백업, hook, notification은 master 입력을 처리하는 데 사용하지 않는다.

## 독립 manifest 및 PCM 검증 API

TubeArchive는 RecorderSync 패키지나 JSON Schema 런타임 없이 manifest v1을 읽는다. 지원 계약은 `schema_version=1`이며 `recordersync_version`은 숫자 세 부분의 릴리스 버전 형식만 검증한다. producer 릴리스 버전을 특정 값으로 고정하지 않는다.

```python
from pathlib import Path

from tubearchive.domain.models.audio_master import load_audio_master_manifest
from tubearchive.infra.ffmpeg.audio_master import verify_audio_master

manifest = load_audio_master_manifest(Path("master.recordersync.json"))
verified = verify_audio_master(Path("master.wav"), manifest)
print(verified.pcm_info.sample_count, verified.pcm_info.duration)
```

`parse_audio_master_manifest(payload)`는 파일 I/O 없이 frozen typed 모델을 반환한다. 모든 nested object의 필수·알 수 없는 필드, 중복 JSON key, bool/float를 정수로 전달하는 경우, NaN/Infinity, 수치 범위, UTC timestamp, SHA-256 형식, 참조와 clip 순서를 검증한다. source별 타임라인은 같은 영상에 같은 sample duration을 사용하고 빈틈없이 output sample_count까지 이어져야 한다. output duration은 exact sample count와 반 sample 이내로 일치해야 한다. `video_inputs`는 manifest의 연결 순서를 보존한다. 실패는 JSON 필드 경로를 포함한 `AudioMasterValidationError(ValueError)`다.

manifest는 16 MiB 이하의 일반 파일만 허용한다. WAV와 경로를 바꿔 입력해도 대형 파일을 JSON으로 통째로 읽지 않는다. 원본 profile 및 녹음이 없어도 읽을 수 있다. 해당 digest는 생성 이력의 형식·참조만 확인하며 원본 파일과 실제 일치한다고 주장하지 않는다. manifest의 basename과 mtime도 이력이며, 사용자 경로가 실제 파일을 지정한다. 파일명이나 전송 mtime가 달라져도 실제 PCM SHA-256과 size가 같으면 허용한다. basename의 경로 구분자·NUL·개행·`.`·`..`는 거부하고 이를 이용해 파일을 자동 탐색하지 않는다.

`verify_audio_master`는 실제 SHA-256과 size를 먼저 확인하고, 일치할 때만 ffprobe를 실행한다. WAV의 RIFF/RF64 little-endian fmt/data/ds64와 ffprobe의 `pcm_f32le`, `flt`, 48000 Hz, 2 channels, exact sample count를 교차 검증한다. RF64 여부도 실제 header와 일치해야 한다. `RIFX`나 불완전한 header, 명시적인 비-stereo layout은 거부한다.

classic IEEE-float WAVEFORMATEX는 `format_tag=3`, channels=2, sample_rate=48000, byte_rate=384000, block_align=8, bits_per_sample=32를 실제 fmt chunk에서 확인한 경우에만 stereo로 해석한다. 이 경우 일부 ffprobe 버전이 channel_layout을 생략해도 container 규칙으로 확인할 수 있다. WAVE_FORMAT_EXTENSIBLE은 float subtype, valid_bits=32, 명시적 stereo channel mask=3까지 요구한다. 임의의 missing/unknown layout을 stereo로 바꾸는 폴백이 아니다. [Microsoft WAVEFORMATEX 정의](https://learn.microsoft.com/en-us/windows/win32/api/mmreg/ns-mmreg-waveformatex)

`fingerprint_file(path)`는 streaming SHA와 size/mtime/ctime/device/inode를 기록한다. `assert_file_unchanged(path, fingerprint)`는 같은 실행의 렌더 전후에 사용할 파일 변경 guard이며 암호학적 재해시를 대신하지 않는다. `VerifiedAudioMaster`는 실제 path, typed manifest, fingerprint, pcm_info를 제공한다. 이 API 자체는 PCM이나 원본 파일을 수정하지 않으며 영상 mux·AAC encode도 실행하지 않는다.

v1 PCM container 검증은 최대 128개 WAV chunk를 지원한다. 과도한 빈 metadata chunk, 여러 data chunk, RF64 확장 data table은 일반 WAV 파서로 추정 처리하지 않고 명시적 unsupported 오류로 종료한다. 대용량 PCM data chunk는 통째로 메모리에 읽지 않고 seek하며 fingerprint는 streaming으로 계산한다.

## 로컬 영상 stream-copy mux

```bash
uv run tubearchive ./videos --audio-master master.wav \
  --audio-master-manifest master.recordersync.json --output final.mp4
```

여러 positional 영상이나 디렉터리를 받을 수 있지만 연결 순서는 manifest의 video input 순서다. 직접 지정한 파일은 지원하지 않는 확장자라도 조용히 제외하지 않고 오류로 처리한다. 영상 탐색과 복사는 로컬 미디어 컨테이너로 제한하며 외부 재생목록은 열지 않는다. 입력 영상의 SHA-256과 size가 정확히 대응해야 하며 이름과 전송 mtime는 순서 결정에 사용하지 않는다. 같은 fingerprint에 여러 파일이 대응하거나 영상이 누락·추가되면 실패한다. 각 입력의 첫 video stream만 선택하고 기존 audio와 추가 video stream, 챕터는 버린다. 첫 stream이 attached picture이면 지원하지 않는다.

v1은 MP4에 복사 가능한 H.264, HEVC, AV1의 명시적 codec tag를 지원한다. codec/profile/level, 해상도, pixel format, time base, frame rate, aspect ratio, field order, extradata hash, 색상·display metadata가 일치해야 한다. 필수 정보 누락, nonzero start timestamp 또는 비호환 입력은 영상 encoder로 폴백하지 않고 실패한다. 여러 영상은 먼저 video-only MP4로 복사 정규화한 뒤 private ASCII 이름의 `ffconcat` 목록을 `safe=1`, `auto_convert=0`으로 연결한다. 각 클립의 길이는 누적 시각을 마이크로초 단위로 반올림한 뒤 인접한 두 시각의 차이로 기록해 29.97fps 등의 시간 오차 누적을 방지한다. 복사·연결뿐 아니라 첫 AAC 및 재보정 mux도 원래 codec tag와 video track timescale을 명시하여 보존한다. 각 복사와 최종 mux의 영상 패킷 SHA-256을 검사한다.

실제 영상 총 길이와 PCM 길이, 각 clip의 시작 시각과 길이를 manifest와 비교한 차이는 exact rational 계산으로 100ms 이하만 허용한다. 완성 후보의 video/audio 각각과 계획 길이의 차이뿐 아니라 실제 video와 audio 사이의 직접 차이도 100ms 이하여야 한다. 99ms와 100ms는 허용하고 101ms는 실패한다. 영상 길이의 가장 가까운 48 kHz sample 수를 목표로 PCM을 `apad,atrim`한 뒤 AAC 320k/48 kHz/stereo로 인코딩한다. `-c:v copy`, 명시적인 video/audio map 및 앞부분에 인덱스를 배치한 MP4를 사용하며 loudnorm, fade, limiter 등 추가 DSP는 실행하지 않는다. 아래 TP 검증에 필요한 경우에만 원본 PCM에 전역 감쇠하여 한 번 추가 인코딩한다. 짧은 입력에서는 실제 AAC bitrate가 요청값 320000과 다를 수 있으므로 보고서에 둘을 구분한다.

작업 전 공간 검사는 copy 중첩·AAC payload·faststart의 보수적 임시 사용량에 1.1배 여유를 요구한다. 영상 조립 뒤와 첫 후보 삭제 뒤의 재보정 전에는 이미 사용 중인 video-only 공간을 이중 계상하지 않고 앞으로 추가될 AAC 후보와 faststart 공간의 1.1배를 free와 비교한다. subprocess 출력과 실행 시간에는 상한이 있으며 모든 staging은 출력 디렉터리의 전용 임시 디렉터리에 둔다. 성공할 때만 no-replace hardlink로 최종 MP4와 선택적 sidecar를 공개하고 JSON marker를 마지막으로 공개하며, staging 정리가 성공해야 공개 transaction을 확정한다. 실패·인터럽트나 정리 오류가 발생하면 이번 실행이 공개한 파일의 식별 정보와 현재 상태가 일치하는지 확인한 뒤 회수한다. staging은 열린 부모/자식 directory fd와 선언한 생성 파일의 완료 identity를 추적하므로 부모 경로가 rename·symlink 교체돼도 원래 파일만 정리한다.

최종 파일과 실패 보고서는 작성이 끝난 파일의 식별 정보·크기·수정 시각을 다시 확인하고, 연결이 끝날 때까지 그 파일을 열어 둔다. macOS는 `/.vol`의 볼륨·파일 번호, Linux는 `/proc/self/fd`의 열린 파일을 참조하고 출력 폴더는 처음 연 디스크립터로 지정한다. 이 참조나 하드 링크를 지원하지 않는 파일시스템에서는 저장을 중단한다. 연결 전후로 같은 이름의 파일이 바뀌어도 교체된 파일을 회수 대상으로 등록하지 않는다. concat 목록도 열린 staging fd에서 배타 생성한 파일 fd로만 작성하므로 경로 교체로 외부 텍스트를 덮어쓰지 않는다. 외부가 추가하거나 교체한 staging 파일은 보존하고 정리 실패를 명시한다. 실행 중 PCM, manifest, 영상의 size/mtime/ctime/device/inode가 달라지면 실패한다.

음량 측정과 자막 생성 전후에는 후보 파일과 작업 폴더의 상태 변경 시각도 확인한다. 파일시스템의 시각 정밀도보다 빠른 교체와 복원은 감지하지 못할 수 있다. 작업 중에는 다른 프로그램이 출력 폴더의 산출물이나 전용 임시 폴더를 수정하지 않도록 한다. 파일 상태를 확인하는 연산과 삭제하는 연산이 분리되어 있어 그 사이에 같은 이름을 교체하는 동시 쓰기까지 보호하지는 못한다.

`final.mp4`의 보고서는 `final.audio-master.json`이다. 최종 MP4·보고서·요청한 자막 경로 중 하나라도 이미 존재하면 이전 산출물을 그대로 보존하고 실패한다. mux 또는 검증 실패 시 새 실패 보고서만 남길 수 있다. 부모 identity 변경이나 정리 실패 때문에 요청 경로에 실패 보고서를 안전하게 공개할 수 없으면 외부 경로에 쓰지 않고 non-zero exit와 stderr의 구체적 이유를 남긴다. 최종 공개된 MP4와 보고서의 `status=success`, `audio_compliance_validated=true` 조합만 decoded true-peak 정책까지 통과했다는 뜻이다.

master의 catalog/project/status/stats 조회는 SQLite `mode=ro`와 `query_only`로 기존 DB만 읽는다. DB가 없거나 조회에 필요한 테이블이나 열이 없으면 생성·마이그레이션하지 않고 실패한다. 조회 없는 master 렌더는 DB 디렉터리도 만들지 않는다. 자막은 설치된 Whisper와 공식 registry checksum에 일치하는 기존 로컬 checkpoint만 허용하며, checkpoint 절대 경로로 load해 자동 다운로드를 실행하지 않는다. SRT/VTT sidecar만 생성하고 영상에 burn하지 않는다. 기존 일반 pipeline의 postprocess, persistence, hook, upload, archive, backup, notification 경로는 호출하지 않는다.

FFmpeg에는 작업 디렉터리 안에서 배타 생성한 파일의 열린 디스크립터만 출력으로 전달한다. macOS에서 `+faststart`가 같은 디스크립터를 다시 열면 읽기와 쓰기가 위치를 공유해 영상 데이터가 손상될 수 있다. 최종 MP4는 `-moov_size`로 앞쪽에 인덱스 공간을 예약한다. 남은 공간은 MP4의 빈 영역으로 유지되며 인덱스가 예약 공간을 초과하면 출력을 중단한다. TubeArchive가 직접 실행하는 FFmpeg와 ffprobe에는 `FFREPORT`를 전달하지 않는다. Whisper가 내부에서 실행하는 FFmpeg는 환경변수를 상속해 기존 파일에 로그를 덮어쓸 수 있다. master 자막을 요청할 때는 먼저 `unset FFREPORT`로 설정을 해제해야 한다.

## AAC 재디코드와 최대 한 번의 보정

각 AAC 후보는 다시 probe하여 AAC/48000/stereo, 양의 실제 bitrate, video/audio duration을 검사하고 영상 패킷 SHA-256이 복사 전과 같은지 확인한다. 이어서 실제 AAC 전체를 디코드하여 LUFS, LRA, sample peak 및 true peak를 측정한다. 첫 decoded true peak가 `-1.5 dBTP` 이하면 즉시 통과한다. 초과한 경우 양의 감쇠량은 `ceil_to_0.1dB(measured_tp - (-1.5) + 0.1)`이며, `Decimal(str(measured_tp))`로 계산하여 binary float 올림 오차를 피한다. 예를 들어 `-1.49/-1.4 dBTP`는 `0.2 dB`, `-0.5 dBTP`는 `1.1 dB` 감쇠다.

보정은 첫 AAC를 다시 압축하지 않고 원본 PCM을 다시 읽어 `volume=-감쇠량dB:precision=double`로 적용한다. 두 번째 후보도 동일한 probe/hash/전체 디코드 검증을 거친다. 총 AAC encode는 최대 두 번이며, 두 번째도 상한을 넘거나 어느 시도에서든 probe·측정·parse가 실패하면 non-zero exit와 안전하게 공개 가능한 실패 보고서를 남기고 최종 MP4를 공개하지 않는다. 일반 loudnorm의 graceful skip은 이 경로에서 사용하지 않는다. 감쇠 때문에 최종 LUFS가 producer 목표보다 낮아지는 것은 TP 안전성 확보의 의도된 결과이며 다시 증폭하거나 producer LUFS tolerance로 거부하지 않는다.

정밀 TP 측정은 렌더 DSP와 분리된 analysis branch에서만 65536배 double 확대와 9,600 sample(200ms) 무음 flush를 사용한다. 마지막 불완전 프레임을 채우고 리샘플러의 지연 샘플까지 다음 100ms 프레임에서 측정한다. 원본 branch의 EBU summary에서 LUFS/LRA/sample peak를 읽고, peak branch의 `lavfi.r128.true_peak` 선형 metadata 최대값을 streaming으로 집계한다. metadata의 소수 세 자리 반올림 오차에 대비해 `20*log10((raw_max+0.0005)/65536)`을 TP 보수적 상한으로 사용하며 binary float 변환도 상한을 낮추지 않는 방향으로 처리한다. 선형 진폭 오차 여유는 `0.0005/65536`(약 `7.63e-9`)이다. 전체 metadata 로그는 메모리에 누적하지 않는다. missing, nonfinite, 중복·불완전 frame/summary 및 zero peak는 조용히 통과시키지 않는다. 이 분석용 gain과 tail flush는 최종 PCM/AAC를 바꾸지 않는다.

독립 측정은 48 kHz sample 누계·연속 PTS·metadata 마지막 프레임을 실제 AAC stream duration과 대조하며, native AAC-LC의 마지막 1024-sample frame에서 남을 수 있는 최대 1023 sample padding 외의 부족·초과·로그 누락은 실패한다.

매우 작은 신호나 너무 짧은 신호에서는 TP가 유한해도 유효한 integrated loudness가 없을 수 있다. 원본 EBU summary의 integrated threshold를 별도로 확인하여 유효한 gated block이 없는 기본값 조합(`I=-70.0`, integrated `Threshold=0.0`)은 측정 실패로 거부한다. LRA threshold를 integrated threshold 대신 사용하지 않는다. `-70 LUFS`라는 수치 자체를 금지하지는 않으며 실제 integrated gate가 있는 반올림 경계값은 허용한다. 이 실패를 임의 gain이나 ungated 대체 측정으로 우회하지 않는다.

보고서의 `correction_gain_db`는 실제 적용 gain이므로 감쇠 시 음수(예: `-1.4`)이고, `attenuation_db`는 양의 감쇠량(예: `1.4`)이다. `encode_attempts`는 0–2, `attempts`는 각 시도의 번호·상태·gain·metrics를 담는다. `first_metrics`는 첫 성공 측정, `final_metrics`는 마지막 시도의 측정이며 아직 측정하지 못했으면 `null`이다. 각 metrics에는 `lufs`, `lra_lu`, `sample_peak_dbfs`, `true_peak_dbtp`, `codec`, `sample_rate`, `channels`, `channel_layout`, exact rational 문자열 `duration`, 실제 `bitrate_bps`를 기록한다. preflight 실패도 `video_copied=false`, `encode_attempts=0`, 빈 `attempts`, gain/attenuation=0 및 null metrics 필드를 보존한다. `video_copied=true`만으로 전체 성공을 판정하지 말고 최종 status와 audio compliance도 함께 확인한다.

다음은 한 번 보정한 성공 보고서의 일부 필드 예시다. 실제 보고서에는 입력 fingerprint, 첫/최종 metrics와 각 시도 이력도 포함한다.

```json
{
  "status": "success",
  "audio_compliance_validated": true,
  "video_copied": true,
  "encode_attempts": 2,
  "correction_gain_db": -1.4,
  "attenuation_db": 1.4,
  "true_peak_limit_dbtp": -1.5
}
```

## 검증과 로컬 패키징

자동 FFmpeg/ffprobe 테스트는 mock/stub 단위 테스트만 실행한다. 실제 QA는 pytest 밖의 별도 임시 디렉터리에서 두 CLI를 구동하여 정상 흐름, 잘못된 profile, stale manifest, 기존 출력 충돌, 101ms 길이 불일치 및 한 번의 TP 보정을 확인한다. 결과의 전체·시작·경계·끝 디코딩, video packet SHA-256, 입력 SHA-256/size/mtime 불변과 임시 파일/프로세스 정리 기록을 남긴다.

`uv build`로 wheel과 sdist를 로컬 생성한다. RecorderSync 패키지에 직접 의존하지 않으며 두 도구의 연결은 JSON manifest v1과 PCM 파일뿐이다. 태그, push, PR, 업로드 및 원본 미디어 변경은 로컬 검증·빌드에 포함하지 않는다.
