"""Broadcast OS 서비스 조립 컨테이너 (v2.4.3: 관찰 전용 Phase 4·5 모듈 삭제).

- Core 4대 모듈(StateManager·EventBus·OutputOwnership·ResourceManager)과
  실장비 잠금(HardwareLockManager), 단일 재생 엔진(PlayoutEngine·Playout 모듈)을
  조립한다.
- 기존 ``server.py`` 의 API·설정·플레이리스트 형식은 이 컨테이너가 만들지 않고
  그대로 보존한다.
- ``phase`` 값은 Phase 2 통합 시험과의 호환을 위해 ``"phase2-core"`` 를 유지하고,
  Phase 3 범위는 ``phase3``·``playout`` 필드로 알린다.
- v2.4.3: 관찰·시험 전용이던 Phase 4 미디어 파이프라인(app/media)·Phase 5
  출력/미리보기(app/output·app/preview)·Scheduler·TransitionManager 를 삭제했다.
  ``/api/os/status`` 는 Core·실장비 잠금·단일 재생 엔진의 실제 상태만 돌려준다.
"""
from __future__ import annotations

from .core.event_bus import EventBus
from .core.hardware_lock import HardwareLockManager
from .core.output_ownership import OutputOwnership
from .core.resource_manager import ResourceManager
from .core.state_manager import StateManager
from .playback.cue_manager import CueManager
from .playback.playlist import PlaylistManager
from .playback.playout_engine import PlayoutEngine
from .playback.timeline import TimelineTracker

APP_NAME = "play-recoder-broadcast-os"
CORE_PHASE = "phase2-core"
PLAYOUT_PHASE = "phase3-playout"


class BroadcastApplication:
    """Broadcast OS Core + Phase 3 Playout 조립체.

    모든 하위 모듈은 같은 :class:`EventBus` 를 공유해 엔진 간 상태·소유권·자원·
    재생 이벤트가 한 곳(링버퍼 이력)에 쌓이도록 한다.
    """

    def __init__(self, app_version="2.4.4", *, event_bus=None, state_manager=None,
                 output_ownership=None, resource_manager=None, disk_path=None,
                 playlist=None, cue_manager=None, timeline=None, playout_engine=None,
                 playout_adapter=None, scheduler=None, transition_manager=None,
                 hardware_locks=None):
        self.app_version = str(app_version)
        self.event_bus = event_bus if event_bus is not None else EventBus()
        self.state_manager = state_manager if state_manager is not None else StateManager(
            event_bus=self.event_bus)
        self.output_ownership = (output_ownership if output_ownership is not None
                                 else OutputOwnership(event_bus=self.event_bus))
        self.resource_manager = (resource_manager if resource_manager is not None
                                 else ResourceManager(event_bus=self.event_bus,
                                                      disk_path=disk_path))
        self.playlist = (playlist if playlist is not None
                         else PlaylistManager(event_bus=self.event_bus))
        self.cue_manager = (cue_manager if cue_manager is not None
                            else CueManager(self.event_bus,
                                            adapter=playout_adapter))
        self.timeline = (timeline if timeline is not None
                         else TimelineTracker(self.event_bus))
        self.playout_engine = (
            playout_engine if playout_engine is not None
            else PlayoutEngine(
                event_bus=self.event_bus,
                state_manager=self.state_manager,
                output_ownership=self.output_ownership,
                scheduler=scheduler,
                playlist=self.playlist,
                cue_manager=self.cue_manager,
                transition=transition_manager,
                timeline=self.timeline,
                adapter=playout_adapter,
            ))
        # v2.4.1: 실장비 자원 잠금·임대 관리자 (server.py 실경로가 공유)
        self.hardware_locks = (hardware_locks if hardware_locks is not None
                               else HardwareLockManager(
                                   event_bus=self.event_bus,
                                   resource_manager=self.resource_manager,
                                   output_ownership=self.output_ownership))

    def set_playout_adapter(self, adapter):
        """실제 재생 어댑터(기존 ``ProgramPlayer`` 등)를 PlayoutEngine 에 연결."""
        return self.playout_engine.set_adapter(adapter)

    def status_snapshot(self, event_limit=20, sample_resources=True, max_age=2.0):
        """읽기 전용 상태 스냅샷 (GET /api/os/status 응답 본문).

        - ``state``: StateManager 상태 스냅샷
        - ``ownership``: OutputOwnership 소유권 스냅샷
        - ``locks``: HardwareLockManager 실장비 잠금 스냅샷
        - ``resources``: ResourceManager 자원 요약(+경고)
        - ``events``: EventBus 최근 이벤트(단조 시각 포함)
        - ``playout``: 단일 재생 엔진 요약(목록·큐·타임라인)
        """
        if sample_resources:
            try:
                resources = self.resource_manager.poll(max_age=max_age)
            except Exception as exc:  # 자원 샘플링 실패가 상태 조회를 막지 않는다
                resources = {"error": str(exc), "warnings": []}
        else:
            resources = self.resource_manager.snapshot()
        try:
            playout = self.playout_engine.snapshot(include_items=False)
        except Exception as exc:
            playout = {"error": str(exc)}
        return {
            "app": APP_NAME,
            "version": self.app_version,
            "phase": CORE_PHASE,
            "phase3": PLAYOUT_PHASE,
            "state": self.state_manager.snapshot(),
            "ownership": self.output_ownership.snapshot(),
            "locks": self.hardware_locks.snapshot(),
            "resources": resources,
            "playout": playout,
            "events": self.event_bus.history(limit=event_limit),
        }

    def shutdown(self):
        """예약 스케줄러 감시 스레드가 켜져 있으면 멈춘다(기본은 스레드 없음)."""
        scheduler = getattr(self.playout_engine, "scheduler", None)
        stop = getattr(scheduler, "stop", None)
        if callable(stop):
            try:
                stop()
            except Exception:
                pass
        return None
