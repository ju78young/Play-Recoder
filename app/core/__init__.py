"""Broadcast OS Core 패키지.

Phase 2 구현된 4대 모듈:
- :class:`StateManager` — 중앙 상태·명령 파이프라인
- :class:`EventBus` — 엔진 간 이벤트·이력 링버퍼
- :class:`OutputOwnership` — PGM/PVW/REC/STREAM 출력 소유권
- :class:`ResourceManager` — 자원 감시·가드·논리 예약

Phase 3 추가:
- :class:`Scheduler` — 단조 시계 기반 방송 예약(큐시트 자동 진행)

Phase 6 예정 골격(주석만): ``recovery_manager.py``.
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
