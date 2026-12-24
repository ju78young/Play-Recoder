# v2.3.4 안정화 체크리스트

기준 버전 v2.3.3, 목표 v2.3.4. 기능 추가보다 출력 독립성·상태 일관성·
장애 복구를 우선한 단계적 개선이다. 전체 재작성은 하지 않았다.

## 구조

```
Broadcast State Manager (broadcast_state + COMMAND_GATE)
├── Playback Engine (ProgramPlayer)
├── PGM Output Engine (pgm_output_start/stop)
├── PVW Output Engine (pvw_output_start/stop)
├── Audio (단일 소유자: pgm / preview / none)
├── DeckLink Device Manager (장치 목록 캐시 + 출력 상태 검증)
├── Passthrough Engine (passthrough_output_start/stop)
├── Recording Engine (기존 유지)
└── Event / Logging Manager (기존 유지)
```

## 자동 테스트로 확인한 것

- [x] PGM 종료 시 PVW·패스스루 유지
- [x] PVW/패스스루 종료 시 PGM 유지
- [x] 스탠바이 ON은 PGM만 시작, PVW·패스스루 기존 상태 유지
- [x] 스탠바이 OFF는 PGM만 비활성화, 미리보기 피드 유지
- [x] 출력 비활성화(disable)와 블랙 송출(black) 구분
- [x] 중앙 명령 게이트 직렬화·세대 번호
- [x] 방송 상태 필드 독립성 (playback/standby/pgm/pvw/passthrough/audio/decklink)
- [x] 오디오 단일 소유자, 재생 중이 아니면 무음
- [x] DeckLink 프로세스 실행과 실제 프레임 흐름 구분
- [x] 패스스루 워치독 재연결
- [x] 단축키 가드 (입력 칸·버튼·링크·반복·수정 키·숨은 창)
- [x] 프런트 중복 명령 방지·낡은 응답 폐기·스탠바이 연속 클릭 방지

신규 테스트: `tests/test_v234_stability.py`

## 실제 DeckLink 장비 테스트 (미실행 — 통과 아님)

이 작업 환경에는 DeckLink 장비가 없어 아래는 **실행하지 않았다**.

- [ ] PGM SDI 실제 출력
- [ ] 스탠바이 첫 프레임 실제 출력
- [ ] PGM 종료 후 PVW SDI 유지
- [ ] 패스스루 독립 동작 (하이퍼덱 입력 그대로)
- [ ] 출력 중 장치 분리 및 재연결 복구
- [ ] 실제 영상·오디오 동기화 (립싱크)
- [ ] 2시간 연속 송출
- [ ] Windows 설치본 실기 실행
- [ ] macOS 설치본 실기 실행

## 남은 위험

- 실제 SDI 신호·프레임 흐름은 장비에서만 확인 가능하다. 상태의
  `frames_flowing`은 ffmpeg에 프레임을 쓴 기준이며 SDI 신호 자체의
  보장은 아니다.
- 패스스루는 프레임 수를 세지 않아 프로세스 생존으로만 건강을 본다.
- 명령 게이트는 직렬화 방식이라 느린 명령(디코더 열기)이 뒤 명령을
  기다리게 한다. 순서 보장을 위한 의도된 동작이다.
