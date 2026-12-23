"""Broadcast OS Recovery Manager — Phase 6 예정 골격 (이번 단계 구현 없음).

예정 인터페이스(주석 전용)
--------------------------
- ``RecoveryManager(event_bus, state_manager, output_ownership,
  resource_manager)``: 장치 단절(DeckLink/SDI·HyperDeck·XDCAM), FFmpeg 프로세스
  종료, 저장 공간 부족, 업데이트 중 방송 보호 같은 장애 상황에서 복구 정책을
  수행한다.
- 장치가 끊겨도 다른 엔진의 상태를 임의로 변경하지 않는다. 복구 명령 역시
  StateManager 를 통해 유효성을 검증받고, 출력 소유권 변경은 Output
  Ownership 의 7단계 규칙을 따른다.
- 복구 시도·성공·실패는 EventBus 에 단조 시각과 함께 기록한다.
- 하드웨어(SDI 실기)가 필요한 복구 검증은 HARDWARE_REQUIRED 로 분리한다.

이 파일은 Phase 6 에서 구현한다. 지금은 모듈 docstring 외의 코드가 없다.
"""
