# TubeArchive 모듈과 처리 흐름

구현 위치를 찾을 때 필요한 절만 참고한다. 동작과 기본값은 현재 소스·테스트·CLI 도움말로 대조한다. 실행 예시와 옵션은 [CLI 사용 가이드](cli.md), 변경 시 지킬 계약은 [개발 지침](../CLAUDE.md)을 따른다.

[데스크톱 앱 설계](desktop.md)는 세 OS에서 기존 엔진을 재사용하기 위한 검토 내용을 담고 있다. 앱은 아직 제공하지 않는다.

## 패키지 구조
- `tubearchive/app/`: CLI 진입점·오케스트레이션·조회성 커맨드
  - `app/cli/main.py`: 기존 `cli.py` 역할(파서/검증/파이프라인/업로드 라우팅)
  - `app/cli/pipeline/`: 파이프라인 패키지. `__init__.py`(run_pipeline 오케스트레이션 + 전 심볼 re-export), `transcode.py`(트랜스코딩/스킵판정), `postprocess.py`(BGM/loudnorm/썸네일/자막/타임랩스/품질), `persistence.py`(merge_job DB 저장/프로젝트 연결), `archive.py`(아카이브/백업), `io_utils.py`(ffprobe 길이·오디오 확인/임시·출력 경로), `single_file.py`(단일 파일 업로드). 외부 import 경로는 `tubearchive.app.cli.pipeline.<name>`로 불변(패키지 `__init__`이 모든 심볼 re-export)
  - `app/queries/`: `catalog/project/stats/migrate` 조회·관리 커맨드
  - `app/tui/`: Textual 기반 TUI 대시보드 (app.py/bridge.py/models.py/screens/widgets)
- `tubearchive/domain/`: 순수 비즈니스 로직/도메인 모델
  - `domain/media/`: 스캔/정렬/트랜스코딩/병합/분할/아카이브/감지/백업/훅/품질/자막
  - `domain/models/`: `VideoFile`, `VideoMetadata`, Job 모델
  - `domain/services/`: 도메인 서비스 계층 (여러 media 모듈을 조합하는 오케스트레이션)
    - `external_audio.py`: 긴 외부 녹음 ↔ 클립 매핑 서비스. 단일 파일은 촬영 시각, WAV 폴더는 BEXT 시각으로 위치를 정한다. `analyze_long_external_audio()`, `analyze_long_external_audio_from_dir()`, `apply_clip_adjustments()`, `analyze_long_audio_segments()`(TUI 사전 분석 진입점). app/cli·infra 비의존
- `tubearchive/infra/`: 외부 시스템 연동
  - `infra/ffmpeg/`: 필터/실행기/프로파일/썸네일
  - `infra/db/`: schema/repository/resume
  - `infra/youtube/`: auth/uploader/playlist
  - `infra/notification/`: notifier/providers/events
- `tubearchive/shared/`: 공통 유틸리티(progress/validators/summary/temp)

### 파이프라인 흐름 (app/cli/pipeline/__init__.py:run_pipeline)
```text
_scan_inputs()  ← 스캔, 필터링, 정렬, 선택적 중복 제외
  → _prepare_video_assembly()  ← 시퀀스 그룹핑, 템플릿, 페이드, 긴 외부 녹음 구간 분석
  → TranscodeOptions 생성 (LUT 옵션 포함)
  → _can_skip_transcoding()  ← PROFILE_SDR 정합 여부 판정 + metadata_cache 생성
      ├─ [스킵 가능] _run_skip_transcoding()  ← stream-copy concat 직행 (ffprobe N회)
      └─ [스킵 불가] Transcoder.transcode_video() (순차 또는 병렬, auto-lut + lut3d)
           → [select_external_audio_candidate()]  ← --external-audio-dir 지정 시 후보 자동 선택
           → [calculate_clap_sync_offset()/calculate_clap_sync_drift()]  ← 외부 오디오 clap sync/drift
           → [SilenceAnalyzer.analyze()]  ← 무음 구간 분석 (--trim-silence 시)
           → [VidstabAnalyzer.transform_filter()]  ← 영상 안정화 1st pass (--stabilize 시)
  → _merge_videos()  ← Merger.merge() 후 완료 훅과 알림
  → [_apply_post_merge_loudnorm()]  ← EBU R128 loudnorm 2-pass, -c:v copy (--normalize-audio 시)
  → [_apply_bgm_mixing()]  ← BGM 믹싱 (--bgm 옵션 시)
  → [자막과 화질 리포트]
  → save_merge_job_to_db()
  → [_link_merge_job_to_project()]  ← 프로젝트 연결 (--project 옵션 시)
  → _generate_additional_outputs()  ← 선택한 썸네일, 분할본, 타임랩스
  → [_run_backup()] → _record_merged_jobs() → [_cleanup_temp()] → _archive_originals()
  → _print_summary() → 결과 경로 반환
  → [upload_pipeline_output()]  ← CLI·TUI에서 업로드 요청 시 실행
```

### 핵심 컴포넌트

**app/cli/pipeline/** (패키지, + **main.py** re-export): CLI 파이프라인 오케스트레이터 (아래 함수들은 `__init__` 또는 transcode/postprocess/persistence/archive/io_utils/single_file 서브모듈에 분산되어 있으나 패키지 `__init__`이 전부 re-export)
- [중복 영상 확인과 제외](cli.md#중복-영상-확인과-제외)는 필터링·정렬 후 템플릿과 시퀀스 조립 전에 실행한다. `infra/ffmpeg/sampling.py`가 영상 길이의 10%, 30%, 50%, 70%, 90%에서 프레임을 읽는다. `domain/media/fingerprint.py`가 32×32 프레임의 저주파 DCT 계수로 지문을 만들고 평균 색 및 압축 스트림 일치 여부를 비교한다. `app/cli/duplicates.py`는 현재 입력과 이전 병합 이력을 묶어 보고한다.
- `PipelineContext`는 스캔·변환·병합·업로드 상태와 파일별 진행률을 Rich와 TUI에 전달한다. 변환 완료 수와 업로드 전송률은 작업 성공을 보장하지 않는다. 업로드를 요청한 경우 모든 영상 ID를 확인한 뒤 완료로 표시한다.
- `run_pipeline()`이 각 단계의 호출 순서를 관리한다. PCM 마스터, 무음 분석 전용, 단일 파일 직접 업로드는 일반 병합 전에 분기한다.
  - `_run_transcoding()`은 `_VideoAssembly`로 공통 옵션을 만들고 복사, 병렬, 순차 실행 중 하나를 선택한다.
  - `_transcode_single()`이 파일별 옵션과 진행 이벤트를 처리한다. 순차 실행은 변환기를 재사용하고 병렬 실행은 워커별로 연결을 열어 완료 순서와 무관하게 입력 순서로 결과를 돌려준다.
  - `_merge_videos()`는 템플릿을 포함해 병합한다. 별도로 삽입한 템플릿은 이력과 챕터, 원본 백업·보관 대상에서 제외한다. 템플릿 경로가 이미 본편 입력에 포함되어 있으면 본편으로 처리한다.
  - `_apply_post_merge_processing()`은 병합 결과에 loudnorm, BGM, 자막, 화질 리포트 순으로 적용한다.
  - 중복 제외와 원본 백업을 함께 쓰면 각 원본을 백업에 넘기기 직전에 스캔 당시 파일과 대조한다. 확인할 수 없는 원본은 전송하지 않고, 이후 접근이 복구돼도 이번 실행의 지문 저장과 원본 보관을 막는다.
  - `_record_merged_jobs()`는 임시 파일 보존 여부와 관계없이 병합한 변환 작업을 갱신한다. 중복 제외 시 원본이 바뀌었다면 지문을 확정하지 않고 보관 전에 중단한다.
- `TranscodeOptions`: 트랜스코딩 공통 옵션 (denoise, stabilize, fade_map, lut_path, auto_lut, lut_before_hdr, device_luts 등 — `normalize_audio`는 병합 후 loudnorm 적용 여부 제어)
- `TranscodeResult`: 단일 트랜스코딩 결과 (frozen dataclass)
- `ClipInfo`: NamedTuple (name, duration, device, shot_time) — 클립 메타데이터
- `_can_skip_transcoding()`: 모든 입력이 PROFILE_SDR과 정합하면 트랜스코딩 스킵 판정. `tuple[bool, str, dict[Path, VideoMetadata]]` 반환 — skip여부, 이유, metadata_cache
  - 출력 코덱이 HEVC이고 모든 입력이 HEVC 10비트 4:2:0, 29.97fps, 3840×2160, BT.709 SDR, 제한 범위(`color_range=tv`) 등 출력 조건에 맞고 필터와 템플릿이 비활성일 때만 재인코딩을 생략한다. SAR은 모두 `1:1`이거나 모두 미보고 상태여야 하며, 오디오가 있으면 단일 AAC 48kHz 트랙이어야 한다.
  - 전체 범위(`pc`)나 범위를 확인할 수 없는 입력이 하나라도 있으면 모든 클립을 재인코딩한다. FFmpeg는 프레임의 색 범위 정보를 읽고 `scale`의 `out_range=tv`로 화소값을 변환한다. FFmpeg 6.0에서 해상도와 픽셀 포맷이 그대로인 경우 `-color_range tv`만 지정하면 태그만 바뀔 수 있다.
  - 프레임에도 범위 정보가 없으면 FFmpeg가 YUV 입력을 제한 범위로 해석할 수 있어, 태그 없는 전체 범위 영상의 휘도 변환은 보장되지 않는다. 이때 `in_range=pc`를 강제하면 태그 없는 제한 범위 영상까지 다시 변환하므로 입력 범위를 임의로 지정하지 않는다.
  - HEVC 원본은 디코딩 설정(VPS·SPS·PPS)의 해시인 `VideoMetadata.decoder_config`도 모두 같아야 한다. 복사 병합은 첫 클립의 설정만 남기므로 다르면 뒤쪽 화면이 깨지거나 프레임 순서가 바뀐다. 카메라 원본에는 비교할 인코더 이름이 없고, 이름이 같아도 설정이 다를 수 있어 설정 자체를 비교한다. x265가 함께 적는 옵션 기록(SEI)은 화면 해석과 관계없어 제외한다. 어느 원본에서도 설정을 읽을 수 없으면 이 조건 없이 판정한다.
  - 비스킵도 cache 반환 → non-skip 경로에서 ffprobe 재호출 생략
  - 클립 정보는 `probe_concurrently()`로 동시에 읽는다. 필터나 페이드가 켜져 있으면 읽기 전에 판정이 끝나고, 각 클립은 변환 직전에 하나씩 읽는다.
- `_run_skip_transcoding()`은 원본 경로를 DB에 `COMPLETED`로 기록하고 복사 병합을 진행한다. 병합이 중단된 뒤 재인코딩이 필요해지면 이 원본 경로는 변환 결과로 재사용하지 않는다.
- `_apply_post_merge_loudnorm()`: 병합된 영상 전체에 EBU R128 loudnorm 2-pass 적용. AAC 인코딩 전 두 패스의 true peak 목표는 -2.8 dBTP이며 두 번째 패스의 양수 offset만 0으로 제한한다. 이 값은 인코딩 전 목표이며 인코딩 후 피크를 보장하지 않는다. `-c:v copy`로 비디오 stream copy + 오디오만 AAC 재인코딩. 오디오 없음·분석 실패 시 원본 경로 그대로 반환(graceful)
- `_link_merge_job_to_project()`: 병합 결과를 프로젝트에 연결 (없으면 자동 생성, 날짜 범위 갱신)
- `_get_or_create_project_playlist()`: 프로젝트 플레이리스트 자동 생성/재사용
- `_upload_split_files()`: 분할 파일 순차 YouTube 업로드 (챕터 리매핑 + Part N/M 제목)
- `_upload_after_pipeline()`: 업로드 라우터 — split_jobs DB에 분할 파일이 있으면 순차 업로드, 없으면 단일 업로드
- `_apply_bgm_mixing()`: 병합 영상에 BGM 믹싱 (ffprobe 길이 확인 → create_bgm_filter → ffmpeg)
- `_get_media_duration()`: ffprobe로 미디어 길이 조회 헬퍼
- `_has_audio_stream()`: ffprobe로 오디오 스트림 존재 확인 헬퍼
- CLI의 `database_session()`은 기존 초기화 함수를 `infra.db.database_session()`에 전달한다. DB 계층이 정상 종료와 예외 모두에서 연결을 닫는다.
- `truncate_path()`: 긴 경로 말줄임 유틸리티

**domain/media/grouper.py**: 연속 파일 시퀀스 감지 및 그룹핑
- GoPro/DJI 카메라의 분할 파일을 자동 감지하여 하나의 촬영 단위로 묶음
- `group_sequences()`: 파일 목록 → `FileSequenceGroup` 리스트
- `compute_fade_map()`: 그룹 경계 기반 페이드 설정 맵 생성
- 내부 모델: `_GoProEntry` (챕터 순서), `_DjiEntry` (타임스탬프+시퀀스)

**domain/media/splitter.py**: 영상 분할 엔진
- `SplitOptions`: 분할 옵션 (duration 또는 size)
- `VideoSplitter`: FFmpeg segment muxer를 사용한 영상 분할 (재인코딩 없음)
- `parse_duration()`: 시간 문자열 파싱 (`1h`, `30m`, `1h30m15s` → 초)
- `parse_size()`: 크기 문자열 파싱 (`10G`, `500M`, `1.5G` → 바이트)
- `split_video()`: 실제 분할 실행 → 출력 파일 목록 반환
- `probe_duration()`: ffprobe로 분할 파일의 실제 길이(초) 조회 (키프레임 기준 분할이라 요청 시간과 다를 수 있음)
- `probe_bitrate()`: ffprobe로 영상 비트레이트(bps) 조회 (크기 기준 분할 시 segment_time 추정에 사용)

**domain/media/timelapse.py**: 타임랩스 생성 엔진
- `TimelapseGenerator`: 배속 조절 타임랩스 영상 생성 (2x ~ 60x)
- `generate()`: setpts 기반 비디오 배속, atempo 체인 오디오 가속, 해상도 변환
- `TimelapseGenerator.parse_resolution()`: 프리셋(4k/1080p/720p) 또는 WIDTHxHEIGHT 형식 파싱
- `RESOLUTION_PRESETS`: 해상도 프리셋 매핑
- 비디오 코덱: libx264 (호환성 우선), CRF 23, yuv420p
- 오디오: keep_audio=False면 제거(-an), True면 atempo 체인으로 가속 + AAC 128k

**domain/media/transcoder.py**: 트랜스코딩 엔진
- `detect_metadata()` → 프로파일 선택 → FFmpeg 실행
- VideoToolbox 실패 시 지정한 코덱의 소프트웨어 인코더로 한 번 전환한다. drawtext 필터가 없을 때만 워터마크를 한 번 제외하며, 두 조건이 겹쳐도 인코딩은 최대 세 번 시도한다.
- `ResumeManager.find_existing_result()`가 최신 작업에서 원본 복사 기록과 실제 변환 결과를 구분한다. 변환본의 임시 파일명에는 원본·선택된 외부 음원·LUT의 경로와 파일 상태, 클립별 변환 설정을 요약한 SHA-256 해시가 들어간다. 파일 전체를 다시 읽지 않고 inode·크기·수정 시각·상태 변경 시각을 비교하며, 생성 시각도 제공되면 사용한다. 장치 번호는 재연결 시 달라질 수 있어 제외한다. 내용을 덮어쓴 뒤 수정 시각을 복원해도 상태 변경 시각이 다르면 다시 변환한다. 권한만 바뀌어도 다시 변환될 수 있다. 해시가 일치할 때만 ffprobe로 출력 코덱과 필요한 오디오 종료 시각을 확인하고 재사용한다. 단일 파일을 처리해 변환본을 업로드할 때는 경로가 같은 과거 결과를 전송하지 않도록 재사용을 끈다. 생성 시각이 같으면 큰 작업 ID를 우선한다. `prepare_transcode()`가 미완료 작업의 진행률을 0으로 되돌리고 시작 상태와 출력 경로를 함께 갱신한다. 매번 새 파일에 쓰기 때문에 진행률을 시작 시각으로 넘기지 않는다. `--no-resume`은 순차·병렬·복사 경로 모두 이전 작업을 재사용하지 않는다.
- 병합까지 마친 작업은 `transcoding_jobs.temp_file_state`에 `파일 상태 v버전+소스 해시 kept`가 모두 적혀 있고 현재 값과 같을 때만 재사용한다. 임시 파일명의 해시에는 필터 인자만 들어가고 버전은 릴리스할 때만 올라가므로, 필터 구현이 바뀐 것은 패키지 소스 전체의 해시로 구분한다. 버전과 해시는 요청한 효과를 빠짐없이 적용해 변환을 마쳤을 때, `kept`는 `--keep-temp` 실행이 병합을 기록할 때 붙인다. 표시가 없는 행은 이전 버전의 기록을 포함해 다시 변환한다. 병합하지 못한 작업의 재시도에는 앞쪽의 파일 상태만 비교한다. 재사용은 새 작업을 만들지 않으며, 지문 없이 다시 병합하면 새로 변환했을 때처럼 이전 지문을 지운다.
- 이전 실행의 변환본을 쓴 실행은 `_find_incompatible_reuse()`가 클립마다 영상 스트림의 `encoder` 태그(FFmpeg 라이브러리 버전과 인코더 이름)를 비교한다. 복사 병합은 첫 클립의 디코딩 설정만 남기므로 하나라도 다르면 이전 변환본을 모두 다시 변환한다.
- 이번에 변환한 클립 중 일부만 소프트웨어 인코더로 바뀌면 `_unify_encoders()`가 병합 전에 하나로 맞춘다. 먼저 소프트웨어로 바뀐 클립만 하드웨어로 한 번 더 변환한다. 두 변환본은 임시 파일명이 같으므로 앞서 만든 소프트웨어 변환본을 옮겨 두고, 하드웨어가 또 실패하면 다시 변환하지 않고 제자리로 돌려놓는다(`keep_software_result`). 그래도 섞이면 하드웨어로 변환한 클립을 `software_only`로 다시 변환한다. 클립마다 실제로 쓴 인코더를 `TranscodeResult.encoder`에 담아 비교하므로 섞이지 않은 실행에는 추가 조회나 변환이 없다. FFmpeg의 concat은 H.264만 클립마다 디코딩 설정을 넣어 주므로 H.264는 맞추지 않는다. HEVC에 같은 방법(`hevc_mp4toannexb`)을 쓰면 FFmpeg는 읽지만 macOS의 AVFoundation은 디코딩하지 못한다.
- 병합한 변환본의 작업 ID와 파일 경로가 모두 일치할 때만 완료 상태를 병합 완료로 바꾼다. 같은 클립을 여러 프로세스에서 동시에 재개하면 진행률과 상태를 공유할 수 있으므로 한 번에 한 실행만 사용한다.
- 클립 간 상대 음량을 보존하기 위해 병합 후 `_apply_post_merge_loudnorm()`에서 전체 음량을 한 번 조정한다.
- 두 패스 모두 `aresample`로 클립 경계의 빈 구간을 무음으로 채우고 겹치는 샘플을 정리한다. 동적 `loudnorm`이 끝부분의 짧은 블록에도 100ms 간격을 줄 수 있어, 두 번째 패스에서는 `asetpts`로 오디오 시작 시각에 누적 샘플 길이를 더해 각 블록의 시각을 정한다.
- 병합본의 오디오가 영상보다 AAC 한 패킷 이내로 늦게 끝나거나 더 짧으면 `atrim`으로 정규화 결과의 오디오 상한을 영상 종료 시각에 맞춘다. 필터의 시간축에 맞춰 영상 종료 시각에서 파일 시작 시각(`format.start_time`)을 뺀다. 시각을 확인할 수 없거나 이미 한 패킷 넘게 긴 오디오는 이 제한을 적용하지 않는다.
- External Audio: `--external-audio` 또는 `--external-audio-dir` 지정 시 영상 내장 오디오 대신 외부 오디오 입력을 사용
  - `--external-audio-dir`: 디렉토리의 지원 오디오 파일 중 영상 길이/파일 시각 기반 최고 점수 후보 선택
  - `--external-audio-scope=single`: 외부 오디오 파일 1개를 영상 1개에 적용
  - `--external-audio-scope=long`: 긴 외부 녹음 1개에서 클립별 구간을 촬영 시각으로 선택
  - `--external-audio-dir` + `scope=long`: WAV 디렉토리의 BEXT `time_reference`(녹음 시작 UTC)와 클립 creation_time을 비교해 클립별 WAV+오프셋 자동 매핑 (`scan_wav_dir_bext`/`calculate_external_audio_segments_from_wav_dir`). 경계 걸침 시 임시 concat WAV 생성
  - `--external-audio-wav-offset`: BEXT/타임스탬프 기반 매핑에서 WAV 시작 보정(초, 양수=WAV가 클립보다 먼저 시작). 미지정 시 BEXT로 자동 감지
  - `--external-audio-clip-adjust "패턴:초,..."`: 클립별 수동 오프셋 보정 (파일명 부분 매칭)
  - `--external-audio-min-confidence` / `--external-audio-match-window`: clap sync 신뢰도 하한과 후보 파일 시각 매칭 시간창(초)
  - `external_audio_mode=replace`: 외부 오디오를 `1:a:0`으로 매핑하여 내장 오디오 교체
  - `external_audio_mode=mix`: 외부 오디오와 `volume={camera_audio_volume}` 처리한 카메라 오디오를 `amix`로 합성
  - `--sync-audio-clap`은 첫 오디오 트랙의 샘플에서 기준음을 찾는다. 긴 녹음도 BEXT 상관 보정으로 구간을 찾으면 같은 샘플 기준을 쓴다. 촬영 시각이나 BEXT 시각만으로 정한 구간은 시작 지연을 따로 더하지 않는다. 샘플 기준인 경우 `replace`는 카메라 오디오 시작 시각에서 파일 시작 시각(`format.start_time`)을 뺀 값을 더한다. `mix`는 `amix`가 카메라 트랙의 시작 시각을 따르므로 샘플 기준을 유지한다. 두 모드 모두 드리프트 보정 여부와 관계없이 수동 `--external-audio-offset`을 한 번만 더한다.
  - `--external-audio-drift-correction`: 두 기준음의 간격으로 속도를 정하고, 첫 외부 기준음의 시각을 속도 비율로 나눈 뒤 카메라 시각과 비교한다. 속도가 달라지면 첫 기준음 직후까지 같은 `atempo`를 적용해 실제 피크를 확인한다. 예상 위치에서 50ms 이내이고 원본과 같거나 높은 신뢰도일 때만 실측값으로 보정한다. 그 외에는 경고를 남기고 계산값을 쓴다.
  - `scope=long`: pipeline 사전 분석에서 `ExternalAudioSegment` 맵을 만들고, `Transcoder`에는 클립별 구간의 시작 시각, 길이, 매칭 방식을 전달
- 손떨림 보정을 켜면 `VidstabAnalyzer`가 만든 변환 필터를 사용한다. 분석이 실패하면 보정을 생략한다.
- Auto-LUT: `_resolve_auto_lut()` — 기기 모델 부분 문자열 매칭 → 가장 긴 키워드 우선 → LUT 파일 경로 반환
- `register_video()` (public): 스킵 경로(`_run_skip_transcoding`)에서 DB 등록 시 호출

**domain/media/audio_sync.py**: 외부 오디오 자동 싱크
- `extract_mono_pcm_samples()`: FFmpeg로 미디어의 첫 오디오 스트림을 저해상도 mono PCM으로 추출
- `find_transient_candidates()`: 박수/딱 소리 같은 짧고 큰 transient 후보 검출
- `estimate_clap_sync_offset()`: 내장 오디오 기준 피크와 외부 오디오 피크의 시간 차이 계산
- `calculate_clap_sync_offset()`: 실제 미디어 파일 2개에서 샘플 추출 후 offset/confidence 반환
- `estimate_clap_sync_with_drift()` / `calculate_clap_sync_drift()`: 시작/끝 기준음 등 2개 이상 transient로 offset과 `atempo` 비율 산출
- `select_external_audio_candidate()`: 지원 오디오 확장자를 스캔하고 영상 길이/파일 시각 점수로 최적 후보 선택
- `calculate_external_audio_segments_from_timestamps()`: 클립 촬영 시각(creation_time) 차이로 WAV 위치를 계산(오디오 분석 없이). `wav_start_offset_seconds`로 WAV가 먼저/늦게 시작한 경우 보정(`--external-audio-wav-offset`)
- BEXT 타임스탬프 WAV 디렉토리 매핑 (`--external-audio-dir` + `--external-audio-scope long`):
  - `scan_wav_dir_bext()`: WAV 디렉토리에서 BEXT `time_reference`(녹음 시작 UTC)가 있는 파일만 추출해 시작 시각 순 정렬 (ffmpeg concat 결과물 등 BEXT 없는 파일 제외)
  - `calculate_external_audio_segments_from_wav_dir()`: 각 WAV의 BEXT 시작 UTC와 DJI 클립 creation_time(UTC)을 비교해 클립별 WAV+오프셋 결정. 클립이 두 WAV 경계에 걸치면 임시 concat WAV 생성. 카메라/레코더 시계 오차 `_CLOCK_TOLERANCE_SECONDS`(15초) 허용
  - `fine_tune_bext_offset_by_correlation()`: DJI creation_time이 초 단위라 실제 시작과 수 초 오차가 있을 수 있어, raw PCM cross-correlation으로 BEXT 오프셋을 ±range 내에서 정밀화 (confidence 낮으면 원래 오프셋 유지)
- `ExternalAudioSegment`: 긴 외부 녹음 파일 경로, 시작 시점, 클립 길이, confidence, tempo_ratio를 담는 클립별 매칭 결과
- 주의: 음역대/스펙트럼 유사도는 후보 매칭 보조 지표이고, 싱크 확정은 transient 또는 파형 상관 같은 시간축 검증이 필요

**infra/ffmpeg/executor.py**: FFmpeg 명령 실행 및 진행률 추적
- `FFmpegExecutor`: 명령 빌드(`build_*`) 및 실행(`run`, `run_analysis`) 오케스트레이터
- `build_transcode_command()`: 트랜스코딩 명령 빌드
  - 외부 오디오 replace: `-i video [-ss start -t duration] -i external -map 0:v:0 -map 1:a:0`. 양수 오프셋만 외부 입력 앞에 `-itsoffset`으로 지정한다. 음수는 속도 보정 후 `atrim`과 `asetpts`로 영상 시작 전의 소리를 제거하고 시작 시각을 0으로 맞춘다.
  - 외부 오디오 replace: 외부 오디오가 짧아도 영상 길이를 보존하도록 `apad` + `-shortest` 적용
  - 긴 외부 녹음: 외부 오디오 입력 앞에 `-ss {segment_start} -t {clip_duration}`를 적용해 클립별 구간만 사용
  - 외부 오디오 mix: 구간 선택과 속도 보정 후 외부음만 이동한다. 양수는 `adelay`로 모든 채널 앞에 무음을 넣고 음수는 `atrim`과 `asetpts`로 앞부분을 자른 뒤 시작 시각을 0으로 맞춘다. 카메라 오디오가 없으면 replace 경로를 쓴다.
  - 믹싱 길이와 음량: 카메라 음량을 조절한 뒤 `amix`의 자동 정규화를 끄고 두 입력의 가중치를 각각 0.5로 고정한다. 어느 트랙이 먼저 끝나도 남은 트랙의 음량은 바뀌지 않는다. 후속 필터에서 오디오가 짧아져도 마지막 `apad`와 `-shortest`로 영상 길이를 보존한다. 초과 오디오 패킷은 replace와 동일하게 `trim_padded_audio()`로 제거한다.
  - drift correction: 외부 오디오 입력 필터에 `atempo={external_audio_tempo}` 적용
- `build_concat_command()`: concat 병합 명령 빌드
- `build_loudness_analysis_command()`: loudnorm 1st pass 분석 명령 빌드 (`-af -vn`)
- `build_vidstab_detect_command()`: vidstab 1st pass 분석 명령 빌드 (`-vf -an`)
- `build_silence_detection_command()`: 무음 감지 명령 빌드
- `run()`: 진행률 파싱 + 콜백 실행, `run_analysis()`: stderr 반환
- `parse_progress_line()`: FFmpeg stderr에서 time/frame/fps/bitrate 파싱
- `FFmpegError`: 실패 시 stderr 포함 예외

### 외부 오디오 설계 메모

#### Scope 선택
- `single`: 영상 1개 ↔ 외부 오디오 1개. 기존 `--external-audio-dir` 후보 선택도 최종적으로 단일 외부 파일을 선택해 이 경로를 사용한다.
- `long`: 긴 외부 오디오 1개 ↔ 영상 여러 개. pipeline에서 트랜스코딩 전에 모든 메인 영상 클립의 촬영 시각을 읽고, 클립별 `ExternalAudioSegment`를 만들어 순차/병렬 트랜스코딩 공통 옵션에 넣는다.
- TUI의 `AudioBrowserPane`은 `single`/`long`/`dir` 선택을 `OptionsPane` 필드로만 반영한다. 실제 검증과 `ValidatedArgs` 변환은 CLI validator/bridge 경로를 재사용해 CLI와 TUI 동작 차이를 만들지 않는다.

#### long 모드 사전 분석 규칙
- `main_video_files` 기준으로 분석한다. 인트로/아웃트로 템플릿은 외부 녹음 구간 매칭 대상이 아니다.
- 단일 녹음 파일은 `creation_time` 차이로만 위치를 정하므로 카메라 내장 오디오가 없어도 된다. `creation_time`이 없거나 겹치는 클립이 있으면 해당 파일명과 함께 실패시킨다.
- 카메라 소리로 구간을 찾는 일은 다중 대역 비교와 2위 후보 차이로 모호한 결과를 거부하는 RecorderSync에 맡긴다. 여기서 소리 매칭으로 대신하지 않는다.
- `scope=long`에서 `--sync-audio-clap`은 클립별 segment가 이미 산출되므로 각 클립 트랜스코딩 단계에서는 다시 단일 clap offset을 적용하지 않는다.

#### 테스트 기준
- 단위 테스트: 촬영 시각이 없거나 겹칠 때의 실패 안내, 촬영 시각별 위치 계산, `FFmpegExecutor`의 `-ss/-t` 입력 인자, CLI/TUI 옵션 전달을 검증한다.
- E2E 테스트: 촬영 시각이 다른 여러 영상 클립과 긴 외부 WAV를 생성해 최종 병합 영상에서 기준음의 위치를 검증한다.
- 새 보정 알고리즘을 추가할 때는 무음/반복 패턴/짧은 클립/오디오 없는 클립을 최소 단위 테스트로 먼저 고정한다.

**domain/media/analyzers/**

세 분석기는 생성할 때 `FFmpegExecutor`를 받아 트랜스코더와 DB 없이 실행할 수 있다.

- `LoudnormAnalyzer.analyze()`가 병합본의 EBU R128 측정값을 반환한다. AAC 인코딩 전 피크 목표와 분석 오류 시 원본 경로를 반환하는 정책은 호출부에서 정한다.
- `SilenceAnalyzer.analyze()`가 첫 오디오 트랙의 무음 구간을 반환한다. `--detect-silence`는 전체 목록을 출력한다. `--trim-silence`는 무음 뒤에 소리가 다시 나온 프레임을 확인하고, 시작·끝 무음만 발음이 걸친 프레임을 남기도록 자른다. 전체 무음, 오디오 트랙 없음, 외부 오디오 사용 시에는 영상 길이를 유지한다.
- `VidstabAnalyzer.analyze()`는 fileformat 옵션 미지원일 때만 옵션을 제외하고 한 번 재시도한다. `transform_filter()`가 작업마다 별도의 모션 파일을 만들며 인코더 재시도와 필터 준비 오류, 인터럽트까지 수명을 관리한다.

**infra/ffmpeg/parsers.py**

`parse_loudnorm_stats()`는 유한성과 FFmpeg 2차 필터 인자 범위를 확인한다. `parse_silence_segments()`는 지수 표기를 포함한 시간값을 읽고 음수·비유한 값·역순 구간을 거부한다. 기존 `effects` 모듈에서도 두 함수와 결과 타입을 가져올 수 있다. vidstab과 drawtext 지원 여부는 FFmpeg 오류 메시지와 stderr를 함께 보고 판별한다.

**infra/ffmpeg/effects.py**: 필터 생성기
- `create_combined_filter()`: 기본 3840x2160, `--auto-portrait`에서 템플릿까지 모두 세로이면 2160x3840으로 통일 (`stabilize_filter` 파라미터로 안정화 적용)
- 세로 단색 배경과 9:16 출력은 scale → pad → setsar로 원본 전체를 중앙에 맞춘다.
- 세로 기본 블러: split → 배경 축소 → blur (`PORTRAIT_BLUR_RADIUS=20`은 출력 크기 기준, 3840x2160이면 960x540에서 반경 5) → 배경 확대 → overlay foreground
- HDR→SDR: `colorspace=all=bt709:iall=bt2020` (color_transfer가 HLG/PQ인 경우)
- Dip-to-Black: fade in/out 0.5초
- Silence: 무음 구간 감지 및 제거
  - `create_silence_detect_filter()` → `parse_silence_segments()` → `silence_trim_bounds()` → `create_trim_filters()`로 영상과 오디오에 같은 구간을 적용한다. 페이드는 남은 길이를 기준으로 계산한다.
- Loudnorm: EBU R128 타겟 상수 (`LOUDNORM_TARGET_I=-14.0`, `TP=-1.5`, `LRA=11.0`)
  - `create_loudnorm_analysis_filter()` (1st pass) → `parse_loudnorm_stats()` → `create_loudnorm_filter()` (2nd pass)
- `create_audio_filter_chain()`: denoise → audio_trim → fade → loudnorm 순으로 처리한다. 노이즈 제거는 48kHz에서 1,200샘플을 뒤에 채우고 필터 지연만큼 앞을 잘라 원래의 시작 시각과 말끝을 보존한다.
- BGM 믹싱: `create_bgm_filter()` — aloop(무한루프)+atrim / atrim+afade / volume → amix 필터 생성
- Vidstab: 영상 안정화 2-pass (vidstabdetect → vidstabtransform)
  - `StabilizeStrength` (light/medium/heavy), `StabilizeCrop` (crop/expand) 열거형
  - `create_vidstab_detect_filter()` (1st pass) → `create_vidstab_transform_filter()` (2nd pass)
  - `_VIDSTAB_PARAMS`: strength별 shakiness/accuracy/stepsize/smoothing 매핑
- Timelapse: `setpts=PTS/{speed}` 비디오 배속, `atempo` 체인 오디오 가속 (0.5~2.0 범위 자동 분할)
  - `create_timelapse_video_filter()`, `create_timelapse_audio_filter()`
  - 상수: `TIMELAPSE_MIN_SPEED=2`, `TIMELAPSE_MAX_SPEED=60`, `ATEMPO_MAX=2.0`
- LUT 컬러 그레이딩: `create_lut_filter()` — .cube/.3dl 파일 → `lut3d=file=<경로>` 필터
  - `LUT_SUPPORTED_EXTENSIONS = {".cube", ".3dl"}`
  - `_VideoFilterChain` 순서는 손떨림 보정 → 노이즈 제거 → HDR 변환 → 화이트밸런스 → 가로 또는 세로 레이아웃 → LUT → 워터마크 → 페이드다. `--lut-before-hdr`가 켜지면 LUT만 HDR 변환 직전으로 옮긴다.
  - LUT 우선순위: `--lut`(직접 지정) > `--auto-lut`(기기 매칭) > 없음
  - `--lut` + `--auto-lut` 동시 지정 시 `--lut`이 항상 우선

**infra/ffmpeg/thumbnail.py**: 썸네일 추출
- 병합 영상에서 지정 시점(기본: 10%, 33%, 50%) JPEG 썸네일 생성
- `--thumbnail-at`으로 커스텀 시점, `--thumbnail-quality`로 품질 조절

**infra/ffmpeg/profiles.py**: 메타데이터 기반 프로파일
- `PROFILE_SDR`은 BT.709 제한 범위(`tv`)를 사용한다. 재인코딩 생략 판정에서 `p010le`과 `yuv420p10le` 모두 10비트 4:2:0으로 인정한다.
- `PROFILE_HDR_HLG/PQ`: BT.2020 (현재 미사용, SDR 통일)
- `CODEC_PROFILES`의 키가 CLI와 설정에서 허용하는 코덱 목록이다. AV1은 한 프레임으로 VideoToolbox를 점검하고, 지원하지 않으면 SVT-AV1로 시작한다. H.264는 VideoToolbox와 libx264, VP9은 libvpx-vp9을 사용한다. 자막 삽입 시 같은 영상 설정과 오디오 복사를 조합한다.
- HEVC의 VideoToolbox는 `p010le`, libx265 폴백은 `yuv420p10le`로 인코딩한다. 두 경로 모두 `30000/1001`fps, `50Mbps`를 사용한다.

**domain/media/archiver.py**: 원본 파일 아카이브 관리
- `ArchivePolicy`: 아카이브 정책 열거형 (KEEP/MOVE/DELETE)
- `ArchiveStats`: 아카이브 결과 통계 (dataclass)
- `Archiver`: 정책에 따라 원본 파일 이동/삭제, `ArchiveHistoryRepository`를 통해 이력 기록
- 확인 프롬프트는 CLI 계층(`_prompt_archive_delete_confirmation`)에서 처리

**config.py** — TOML 설정과 환경변수

- `AppConfig`와 하위 dataclass가 설정 스키마다. 일반 필드는 타입과 기본값을 선언하고 `_setting()`에 환경변수 이름, 허용 목록, 범위를 지정한다. 예를 들어 `bgm_volume`의 선언 하나로 TOML 타입과 0–1 범위 검사, 환경변수 매핑을 결정한다.
- `load_config()`는 기본 파일이 없으면 빈 설정을 반환한다. TOML 문법 오류는 기본 호출에서 경고하고, CLI와 TUI의 `strict_read=True` 호출에서는 오류로 처리한다. `--config`로 지정한 파일은 필수다.
- `_parse_section()`은 알려진 필드만 읽는다. 일반 모드에서 잘못된 필드는 경고하고 기본값을 유지한다. 필드의 정규화와 허용값 검사는 섹션 경로에 의존하지 않는다. PCM 모드에서 `pcm=True`로 표시한 옵션은 잘못된 입력을 거부한다. `pcm`에 검증 함수를 지정하면 작업자 수, 훅, 감시 경로의 원래 입력도 확인한다.
- `apply_config_to_env()`는 명시적으로 매핑한 값만 주입한다. 적용할 문자열에 널 문자가 있으면 보관 정책 등 다른 값을 변경하기 전에 중단한다. 기존 환경변수는 빈 문자열도 보존하고 `overwrite=True`일 때만 덮어쓴다. 기기별 LUT·화이트밸런스 매핑과 훅 목록은 설정 객체에서 직접 사용한다.
- `ConfigDefaults.bind()`는 설정 필드의 환경변수 이름과 타입, 기본값을 기존 `get_default_*` 호출에 연결한다. `get()`은 호출 시점의 문자열을 변환하고 TOML과 같은 범위·허용값 검사를 거친다. 경로 변환과 작업자 수 검증 등 환경변수에만 필요한 처리는 해당 필드에 지정한다. 업로드에 쓸 재생목록은 환경변수에서 쉼표로 나누고 공백과 빈 항목을 제거한다. 설정을 저장할 때는 TOML의 원래 목록을 유지한다. CLI와 TUI는 같은 검증 경로에서 명시한 옵션을 우선 적용한다.
- `AppConfig.presets`는 이름별 TOML 원문을 보관한다. [CLI 프리셋](cli.md#cli-프리셋)은 `app/cli/presets.py`에서 선택한 항목만 `parse_preset()`으로 검증해 명시적인 CLI 옵션과 합친다. 비활성화한 효과는 `validate_args()`가 환경변수와 구분한다. 프리셋 자체는 환경변수로 내보내지 않는다.
- `generate_default_config()`는 패키지의 [기본 템플릿](../tubearchive/default_config.toml)을 읽는다. `save_config()`는 기존 문서의 주석과 다른 설정을 유지하며 YouTube 공개 범위와 재생목록을 갱신한다.

**app/queries/project.py**: 프로젝트 관리 CLI 커맨드
- `cmd_project_list()`: `--project-list` 진입점 (테이블/JSON 출력)
- `cmd_project_detail()`: `--project-detail` 진입점 (날짜별 그룹핑, 업로드 상태)
- `print_project_list()`: 프로젝트 목록 테이블 렌더링
- `print_project_detail()`: 프로젝트 상세 정보 렌더링 (merge_jobs, 날짜 그룹, 크기/시간 집계)

**app/queries/catalog.py**: 메타데이터 카탈로그/검색 CLI
- `cmd_catalog()`: DB 영상 메타데이터 조회 (기기별 그룹핑, JSON/CSV 출력)
- `cmd_search()`: 날짜/기기/상태 필터 검색
- `STATUS_ICONS`: 작업 상태 아이콘 매핑
- `format_duration()`: 초→분:초 변환

**app/queries/stats.py**: 통계 대시보드 CLI
- `cmd_stats()`: `--stats` CLI 진입점 (DB 집계 → 텍스트 대시보드 출력)
- `fetch_stats()`: 4개 Repository의 `get_stats()` 호출 → `StatsData` 조합
- `render_stats()`: 전체 요약, 트랜스코딩, 병합, 기기별 분포, 아카이브 섹션 렌더링
- `render_bar_chart()`: 기기별 분포 텍스트 막대 차트
- 데이터 모델: `StatsData`, `TranscodingStats`, `MergeStats`, `ArchiveStats`, `DeviceStat` (frozen dataclass)
- `--period` 필터: SQL LIKE 패턴으로 연/월/일 모두 지원

**shared/summary_generator.py**: Summary/챕터 생성
- `generate_chapters()`: 클립 목록 → YouTube 챕터 타임스탬프
- `generate_youtube_description()`: 병합 영상용 YouTube 설명
- `remap_chapters_for_splits()`: 분할 파일별 챕터 리매핑 (경계 걸침 시 양쪽 포함)
- `generate_split_youtube_description()`: 분할 파일 하나의 YouTube 설명 생성
- `_aggregate_clips_for_chapters()`: 연속 시퀀스 그룹을 하나의 챕터로 병합

**domain/media/detector.py**: 영상 메타데이터 감지
- `detect_metadata()`: ffprobe 서브프로세스 → `VideoMetadata` 반환 (해상도/코덱/fps/픽셀포맷/색공간/길이/비트레이트 + 오디오 스트림 정보)
  - 오디오 필드: `audio_codec`, `audio_sample_rate`, `audio_channels` (첫 번째 스트림), `audio_stream_count` (전체 개수)
  - 영상 스트림의 `color_range`를 읽고, 필드가 없으면 `None`으로 유지한다.
  - SAR: `0:1` 또는 미감지 시 `None`으로 정규화
- `probe_concurrently()`: 여러 파일을 최대 8개씩 동시에 조회하고 입력 순서대로 반환한다. 복사 병합 판정과 기기 이름 정렬에서 사용한다. 실패하면 입력 순서로 첫 오류를 전파하고, 실패나 Ctrl-C로 끝날 때 실행 중인 ffprobe·exiftool을 종료한다. exiftool은 파일마다 따로 실행한다. 여러 파일을 한 번에 넘기면 한 파일의 오류가 전체 종료 코드를 바꾸고 30초 제한도 묶음 전체에 걸리기 때문이다.
- exiftool을 통한 GPS 좌표 파싱 (ISO6709 / lat-lon 태그 형식 지원)
- 기기 모델 감지: iPhone/GoPro/DJI는 ffprobe 태그로, Nikon·Canon·Sony 등은 exiftool MakerNote로 추출
- `get_device_model()`: exiftool로 카메라 기기 모델 추출 (exiftool 미설치 시 경고 1회 후 None 반환)
- `get_video_creation_time()`: ffprobe `creation_time` 태그를 UTC-aware datetime으로 파싱 (외부 오디오 타임스탬프 매핑용). naive 파싱 시 UTC로 간주
- `get_audio_bext_start_utc()`: WAV의 BWF BEXT `time_reference`(자정 이후 sample count) + 녹음 로컬 날짜로 녹음 시작 UTC datetime 산출
- `detect_local_timezone_offset()`: DJI 파일명 패턴(`DJI_yyyymmddhhmmss_...`)으로 레코더 로컬 타임존 오프셋(초) 추정 (비-DJI는 None → 호출부에서 시스템 로컬 폴백)

**domain/media/backup.py**: 클라우드 백업 실행
- `BackupExecutor`: `rclone copy` 래퍼 — 실패해도 파이프라인 전체를 중단하지 않음
- `BackupResult`: 백업 결과 (source/remote/success/message, frozen dataclass)

**domain/media/hooks.py**: 후처리 이벤트 훅
- `run_hooks()`: `on_transcode` / `on_merge` / `on_upload` / `on_error` 이벤트를 subprocess로 실행
- `HookContext`: 훅에 전달되는 실행 컨텍스트 (output_path/youtube_id/input_paths/error_message)
- 환경변수로 컨텍스트 전달 (`TUBEARCHIVE_OUTPUT_PATH`, `TUBEARCHIVE_YOUTUBE_ID` 등)

**domain/media/quality.py**: 트랜스코딩 품질 평가
- `QualityReport`: SSIM/PSNR/VMAF 점수 (frozen dataclass)
- `compute_quality_report()`: 원본 ↔ 트랜스코딩 결과 비교 — ffmpeg libvmaf 필터 기반
- 지표별 지원 여부를 확인 후 실패 시 Graceful skip (전체 파이프라인 중단 없음)
- `parse_ssim_output()`, `parse_psnr_output()`, `parse_vmaf_output()`: stderr 파싱 헬퍼

**domain/media/subtitle.py**: Whisper 기반 자막 생성
- `SubtitleGenerator`: openai-whisper로 오디오 전사 → SRT/VTT 자막 파일 생성
- `SubtitleModel`: tiny/base/small/medium/large 열거형
- `SubtitleFormat`: srt/vtt 열거형
- `SubtitleGenerationResult`: 생성 결과 (subtitle_path/detected_language/output_format)
- whisper 미설치 시 `SubtitleGenerationError` 발생

**app/tui/**: Textual 기반 TUI 대시보드
- `app.py`: `TubeArchiveApp` — Textual 앱 진입점, 탭 기반 화면 구성
- `bridge.py`: CLI 파이프라인 ↔ TUI 이벤트 브리지 (비동기 진행률 전달)
- `models.py`: TUI 전용 상태 모델 (`TuiOptionState`)과 옵션 카테고리 정의. 외부 오디오 path/dir/scope/mode/clap/drift/offset/confidence 옵션 포함
- `screens/pipeline.py`: 파이프라인 실행 화면. 파일 브라우저, 외부 오디오 브라우저, 옵션 패널을 조합하고 선택된 오디오 경로를 옵션 상태에 반영
- `screens/youtube.py`: YouTube 업로드 화면
- `screens/history.py`: 작업 이력 조회 화면
- `screens/stats.py`: 통계 대시보드 화면
- `screens/projects.py`: 프로젝트 관리 화면
- `screens/presets.py`: 사전 설정 화면
- `widgets/file_browser.py`: 파일 탐색 위젯
- `widgets/audio_browser.py`: 외부 오디오 파일/후보 폴더 탐색 위젯. 지원 오디오 확장자만 표시하고 단일 파일/긴 녹음/후보 폴더 적용 메시지 발행
- `widgets/option_panels.py`: 옵션 패널 위젯
- `widgets/progress_panel.py`: 진행률 표시 위젯

**app/queries/migrate.py**: DB 마이그레이션 관리
- `cmd_migrate()`: `--export-db` / `--import-db` 진입점
- DB 스키마 버전 간 안전한 마이그레이션 실행

**infra/db/**: SQLite Resume 시스템 + Repository 패턴
- `videos`: 원본 영상 메타데이터와 선택적 `phash`. 중복 제외 실행에서 작업 ID와 임시 경로가 일치하는 병합본의 지문만 상태와 함께 확정한다. 같은 경로를 지문 없이 다시 처리하면 이전 지문은 무효화한다.
- `transcoding_jobs`: 작업 상태 (pending→processing→completed/failed)
- `merge_jobs`: 병합 이력, YouTube 챕터 정보, `youtube_id` 저장
- `split_jobs`: 영상 분할 이력 (merge_job FK, 분할 기준/값, 출력 파일 목록, `youtube_ids` JSON 배열, `error_message`)
- `archive_history`: 원본 파일 아카이브(이동/삭제) 이력
- `backup_history`: rclone 클라우드 백업 이력 (merge_job FK, source/remote/success/message)
- `projects`: 프로젝트 메타데이터 (name UNIQUE, description, date_range, playlist_id)
- `project_merge_jobs`: 프로젝트 ↔ merge_jobs 다대다 관계 (복합 PK, CASCADE DELETE)
- DB 위치: `~/.tubearchive/tubearchive.db` (또는 `TUBEARCHIVE_DB_PATH`)
- Repository 클래스: `VideoRepository`, `TranscodingJobRepository`, `MergeJobRepository`, `SplitJobRepository`, `ArchiveHistoryRepository`, `BackupHistoryRepository`, `ProjectRepository`
- **DB 접근 규칙**: app/cli/main.py에서 직접 SQL을 실행하지 않고 반드시 Repository 메서드를 사용
- DB 연결은 `database_session()` context manager로 자동 정리

**저장소의 조회와 트랜잭션**

일곱 저장소는 `BaseRepository`를 상속한다. 조회는 `get_by_id()`, `get_all()`, `count()`로 통일하고 `create()`는 새 ID, `delete()`는 삭제한 행 수를 반환한다. 각 저장소가 고정된 테이블명과 정렬 순서를 정의하고 `_row_to_entity()`에서 행을 도메인 객체로 변환한다. 원본을 옮긴 뒤에도 `VideoRecord`와 `ArchiveHistory`를 조회할 수 있다. 새 코드는 `video.id`, `video.original_path`처럼 속성으로 접근한다.

기존 `insert()`와 `insert_history()`는 `create()`로, `count_all()`은 `count()`로 호출할 수 있다. 아카이브의 `get_history_by_video()`와 백업의 `get_by_merge_job()`도 각각 `get_by_video_id()`, `get_by_merge_job_id()`로 옮겼다. 기존 메서드 이름과 열 이름 조회는 계속 지원한다. `get_all_history(limit=100)`은 영상의 등록 경로를 함께 조회하며, `get_all()`은 전체 이력을 반환한다.

단일 쓰기는 메서드가 성공하면 확정한다. 여러 쓰기를 묶을 때는 같은 연결로 저장소를 생성하고 `transaction()` 안에서 호출한다. 아래 예에서 병합 기록 연결이나 프로젝트 날짜 갱신이 실패하면 이번에 만든 프로젝트도 취소된다.

```python
with database_session() as conn:
    projects = ProjectRepository(conn)
    with projects.transaction():
        project_id = projects.create(project_name)
        projects.add_merge_job(project_id, merge_job_id)
```

가장 바깥 쓰기는 `BEGIN IMMEDIATE`로 시작한다. 이미 트랜잭션이 열려 있으면 저장점(`SAVEPOINT`)을 사용해 중첩 호출이 바깥 변경을 확정하지 않도록 한다. `database_session()`은 연결을 닫고, `transaction()`은 커밋과 롤백을 담당한다. 대화형 입력이나 인코딩, 업로드 중에는 쓰기 잠금을 유지하지 않는다. 파일 이동과 외부 서비스 동작은 SQLite의 롤백 범위에 포함되지 않는다.

빌드 기록을 초기화할 때 영상과 변환 기록, 병합 기록의 삭제는 함께 처리한다. 병합 기록을 삭제하면 해당 프로젝트에 남은 병합 기록의 날짜 범위도 같은 트랜잭션에서 다시 계산한다. 대화형 목록을 연 뒤 다른 연결에서 DB를 변경하면 새로 시작된 변환 기록을 보호하기 위해 초기화를 중단한다. 이 경우 목록을 다시 열어 선택한다. 삭제 대상이 일부라도 남으면 초기화 전체를 취소한다.

**infra/youtube/**: YouTube 업로드 모듈
- `auth.py`: OAuth 2.0 인증 (토큰 저장/갱신, 브라우저 인증 플로우)
- `uploader.py`: 재개 가능한 업로드 세션에서 청크 또는 단일 요청으로 스트리밍한다. 단일 요청은 파일 크기를 청크 크기로 사용해 재개 시 남은 범위를 전송한다.
- `upload_session.py`: 다음 실행에서 이어 보낼 업로드 세션을 저장한다. 세션 주소는 업로드 권한이 있는 비밀값이므로 로그·예외·repr에 넣지 않는다. 이력 DB는 내보내기와 백업 대상이고 지운 값이 빈 페이지에 남을 수 있어, 토큰 옆 `upload_sessions/`에 업로드마다 0600 파일 하나로 저장한다. 파일 이름은 경로·계정·설정의 해시이며, 파일을 잠가 같은 업로드의 동시 실행을 막는다.
  - `YouTubeUploader.upload()`에 `follow_up`을 전달한 호출자만 이어 보내기를 사용한다. 영상 ID를 받으면 주소 대신 ID를 남기므로, 호출자는 썸네일·재생목록·DB 저장을 마친 뒤 `finish()`를 호출하고 실패해도 `close()`를 호출한다.
  - 파일을 끝까지 읽었는지 함께 기록한다. 이 상태에서 세션이 만료되거나 거부되면 이미 게시됐을 수 있으므로 새로 올리지 않고 사용자에게 확인을 요청한다.
- `playlist.py`: 플레이리스트 관리 (목록 조회, 영상 추가, 플레이리스트 생성)
- 설정 파일: `~/.tubearchive/client_secrets.json`, `~/.tubearchive/youtube_token.json`
- 환경 변수:
  - `TUBEARCHIVE_YOUTUBE_CLIENT_SECRETS`: OAuth 클라이언트 시크릿 경로
  - `TUBEARCHIVE_YOUTUBE_TOKEN`: 토큰 파일 경로
  - `TUBEARCHIVE_YOUTUBE_PLAYLIST`: 기본 플레이리스트 ID (쉼표로 여러 개 지정 가능)
  - `TUBEARCHIVE_UPLOAD_CHUNK_MB`: 기본값 `single` 또는 청크 크기(1 MiB 이상)
