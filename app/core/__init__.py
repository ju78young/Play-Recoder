"""Broadcast OS Core 패키지.

Core 4대 모듈:
- :class:`StateManager` — 중앙 상태·명령 파이프라인
- :class:`EventBus` — 엔진 간 이벤트·이력 링버퍼
- :class:`OutputOwnership` — PGM/PVW/REC/STREAM 출력 소유권
- :class:`ResourceManager` — 자원 감시·가드·논리 예약

실경로 잠금:
- :class:`HardwareLockManager` — 실장비 자원 배타 잠금·임대(server.py 실경로가 쓴다)

참고: StateManager·EventBus·OutputOwnership·ResourceManager 는 BroadcastApplication 이
조립해 ``/api/os/status`` 관찰과 시험, 그리고 ``/api/program`` 명령을 PlayoutEngine 으로
보내는 경로가 함께 쓴다. 실제 송출·녹화·재생 경로는 ``server.py``/``app2/`` 가 담당한다
(v2.4.3: 관찰 전용 Phase 3 Scheduler·Phase 4 미디어 파이프라인·Phase 5 출력/미리보기
모듈 삭제).
"""
from .event_bus import EventBus
from .hardware_lock import HardwareLockManager
from .output_ownership import OutputOwnership, OutputChannel
from .resource_manager import ResourceManager, ResourceThresholds
from .state_manager import (
    ALLOWED_TRANSITIONS,
    COMMAND_TARGETS,
    State,
    StateManager,
)

__all__ = [
    "EventBus",
    "StateManager",
    "State",
    "ALLOWED_TRANSITIONS",
    "COMMAND_TARGETS",
    "OutputOwnership",
    "OutputChannel",
    "ResourceManager",
    "ResourceThresholds",
    "HardwareLockManager",
]
