# RecorderSync v1 테스트 데이터

`audio-master-manifest-v1.json`은 RecorderSync 개발 빌드에서 합성 영상 2개와 합성 WAV로 생성한 6초 길이의 manifest다. 실제 사용자 미디어는 포함하지 않는다. 파일의 SHA-256은 `58fdd238ff8cd3cc12f439d0350f484bd1c16bc0538d08bb9724cb0b2872ddaa`다.

파서 테스트는 JSON만 읽고, PCM 검증 테스트는 합성 WAV 바이트와 ffprobe 대역을 사용한다. RecorderSync를 설치할 필요가 없다.
