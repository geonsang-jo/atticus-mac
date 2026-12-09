# Cohere Transcribe 2 음성 연결 구현 계획

**목표:** 선택된 출력 기기의 마이크로 상시 호출하고 확정한 한국어 명령을 기존 어댑터에 전달한다.

**구조:** Swift가 오디오 캡처·대기/요청 상태·취소를 소유한다. 영속 Python worker는 고정한 MLX 모델의 파일/PCM 전사만 담당한다. Aside 어댑터는 고정 프레임과 기존 player 사후 조건으로 실행을 확인한다.

## 독립 작업

- [x] `assistant/cohere_worker.py`, `scripts/setup-cohere.sh`, 의존성 고정 파일: 프로토콜·잘못된 PCM·모델 오류·EOF 가짜 모델 테스트부터 작성하고 구현한다. 같은 프로세스에서 실제 모델과 합성 PCM으로 ready와 두 번 이상의 요청을 확인한다.
- [x] `Atticus.swift`, `tests/test_cohere_native.py`: worker 시작/응답 기한·취소·식별자, 4초 rolling 호출 버퍼, 확정 전용 요청 경로를 fixture로 검증한다. `DEVELOPER_DIR=/Applications/Xcode.app/Contents/Developer swiftc -typecheck Atticus.swift`를 통과한다.
- [x] `assistant/media.py`, `assistant/media_script.js`, 미디어 테스트: 여러 출력/상태 메시지의 재현 테스트를 먼저 추가하고 단일 프레임만 수락한다. 중복·오류·식별자 불일치 거부를 유지한다.
- [x] `ui/settings.html`, `README.md`: Nano 선택과 준비 상태·설치 방법을 표시한다. 기존 장치 선택·언어 설정을 유지한다.

## 통합 검증

1. 가짜 fixture와 실제 모델 테스트의 의미를 분리해서 기록한다. `./check --all`을 실행한다. 실제 브라우저 조작은 Aside MCP만 사용한다.
2. 기존 인증서로 새 임시 앱을 서명·검증하고 설치한다. 기존 앱 복사본을 만들지 않으며 임시 앱은 정리한다. 설정의 호출어·장치 선택을 보존하고 `speechModel=cohere`만 선택한다.
3. 설치 앱 서명·기동·worker 준비·실제 선택 마이크를 확인한다. 사용자 발화 1회로 호출→명령→실행→대기를 확인한다. 미확인 항목은 완료로 표시하지 않는다.
