"""Broadcast OS Core 패키지.

Phase 2 구현된 4대 모듈:
- :class:`StateManager` — 중앙 상태·명령 파이프라인
- :class:`EventBus` — 엔진 간 이벤트·이력 링버퍼
- :class:`OutputOwnership` — PGM/PVW/REC/STREAM 출력 소유권
- :class:`ResourceManager` — 자원 감시·가드·논리 예약

Phase 3 추가:
- :class:`Scheduler` — 단조 시계 기반 방송 예약(큐시트 자동 진행)

실경로 잠금:
- :class:`HardwareLockManager` — 실장비 자원 배타 잠금·임대(server.py 실경로가 쓴다)

참고: 이 패키지의 나머지 모듈(state_manager·event_bus·output_ownership·resource_manager·
 scheduler)은 BroadcastApplication 이 조립해 ``/api/os/status`` 관찰과 시험에만 쓰인다.
 실제 송출·녹화·재생 경로는 ``server.py`` 가 담당한다(v2.4.2 #19: 빈 Phase 6 골격
 recovery_manager.py 삭제).
"""
from .event_bus import EventBus
from .hardware_lock import HardwareLockManager
from .output_ownership import OutputOwnership, OutputChannel
from .resource_manager import ResourceManager, ResourceThresholds
from .scheduler import Scheduler, ScheduledTask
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
    "Scheduler",
    "ScheduledTask",
    "HardwareLockManager",
]
