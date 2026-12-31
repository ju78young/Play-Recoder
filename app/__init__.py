"""Play-Recoder Broadcast OS 애플리케이션 패키지.

- ``app.core``: StateManager·EventBus·OutputOwnership·ResourceManager 와
  실경로 잠금(HardwareLockManager)
- ``app.playback``: 단일 재생 엔진(PlayoutEngine·Playlist·Cue·Timeline)
- ``app.output.device_manager``: 실경로가 쓰는 DeckLink 포트 역할 상수

v2.4.3: 관찰·시험 전용이던 Phase 4 미디어 파이프라인·Phase 5 출력/미리보기·
Scheduler·TransitionManager 를 삭제했다.

기존 실행 진입점은 ``server.py`` 그대로이며, ``app.bootstrap`` →
``app.application`` 을 통해 Core 를 비침습적으로 조립한다.
"""

__all__ = ["application", "bootstrap", "core"]
