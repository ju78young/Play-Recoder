"""Play-Recoder Broadcast OS (v3.0.0 목표) 애플리케이션 패키지.

Phase 2 기준으로 ``app.core`` 의 Core 4대 모듈(StateManager, EventBus,
OutputOwnership, ResourceManager)만 구현되어 있으며, 나머지 하위 패키지는
이후 단계에서 기존 ``server.py`` 의 책임을 옮겨올 골격이다.

기존 실행 진입점은 ``server.py`` 그대로이며, ``app.bootstrap`` →
``app.application`` 을 통해 Core 를 비침습적으로 조립한다.
"""

__all__ = ["application", "bootstrap", "core"]
