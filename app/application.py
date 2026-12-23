"""Broadcast OS 서비스 조립 컨테이너.

Phase 2 에서는 Core 4대 모듈을 하나의 인스턴스로 조립하고, 읽기 전용
``status_snapshot()`` 을 제공한다. 기존 ``server.py`` 의 API·설정·플레이리스트
형식은 이 컨테이너가 만들지 않고 그대로 보존한다.
"""
from __future__ import annotations

from .core.event_bus import EventBus
from .core.output_ownership import OutputOwnership
from .core.resource_manager import ResourceManager
from .core.state_manager import StateManager

APP_NAME = "play-recoder-broadcast-os"
CORE_PHASE = "phase2-core"


class BroadcastApplication:
    """Phase 2 Core 조립체.

    모든 하위 모듈은 같은 :class:`EventBus` 를 공유해 엔진 간 상태·소유권·자원
    이벤트가 한 곳(링버퍼 이력)에 쌓이도록 한다.
    """

    def __init__(self, app_version="2.2.8", *, event_bus=None, state_manager=None,
                 output_ownership=None, resource_manager=None, disk_path=None):
        self.app_version = str(app_version)
        self.event_bus = event_bus if event_bus is not None else EventBus()
        self.state_manager = state_manager if state_manager is not None else StateManager(
            event_bus=self.event_bus)
        self.output_ownership = (output_ownership if output_ownership is not None
                                 else OutputOwnership(event_bus=self.event_bus))
        self.resource_manager = (resource_manager if resource_manager is not None
                                 else ResourceManager(event_bus=self.event_bus,
                                                      disk_path=disk_path))

    def status_snapshot(self, event_limit=20, sample_resources=True, max_age=2.0):
        """읽기 전용 상태 스냅샷 (GET /api/os/status 응답 본문).

        - ``state``: StateManager 상태 스냅샷
        - ``ownership``: OutputOwnership 소유권 스냅샷
        - ``resources``: ResourceManager 자원 요약(+경고)
        - ``events``: EventBus 최근 이벤트(단조 시각 포함)
        """
        if sample_resources:
            try:
                resources = self.resource_manager.poll(max_age=max_age)
            except Exception as exc:  # 자원 샘플링 실패가 상태 조회를 막지 않는다
                resources = {"error": str(exc), "warnings": []}
        else:
            resources = self.resource_manager.snapshot()
        return {
            "app": APP_NAME,
            "version": self.app_version,
            "phase": CORE_PHASE,
            "state": self.state_manager.snapshot(),
            "ownership": self.output_ownership.snapshot(),
            "resources": resources,
            "events": self.event_bus.history(limit=event_limit),
        }

    def shutdown(self):
        """Phase 2 Core 는 별도 스레드·프로세스를 갖지 않으므로 정리할 것이 없다."""
        return None
