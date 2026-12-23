"""Broadcast OS 서비스 조립 컨테이너.

Phase 2 에서 Core 4대 모듈을 조립했고, Phase 3 에서 단일 재생 엔진
(:class:`PlayoutEngine`) 과 :class:`Scheduler`, 재생 모듈(Playlist·Cue·Transition·
Timeline)을 추가로 조립한다. 기존 ``server.py`` 의 API·설정·플레이리스트 형식은
이 컨테이너가 만들지 않고 그대로 보존한다.

- ``phase`` 값은 Phase 2 통합 시험과의 호환을 위해 ``"phase2-core"`` 를 유지하고,
  Phase 3 범위는 ``phase3``·``playout.phase`` 필드로 알린다.
- ``state``·``ownership``·``resources``·``events`` 키는 Phase 2 와 동일하다.
"""
from __future__ import annotations

from .core.event_bus import EventBus
from .core.output_ownership import OutputOwnership
from .core.resource_manager import ResourceManager
from .core.scheduler import Scheduler
from .core.state_manager import StateManager
from .playback.cue_manager import CueManager
from .playback.playlist import PlaylistManager
from .playback.playout_engine import PlayoutEngine
from .playback.timeline import TimelineTracker
from .playback.transition import TransitionManager

APP_NAME = "play-recoder-broadcast-os"
CORE_PHASE = "phase2-core"
PLAYOUT_PHASE = "phase3-playout"


class BroadcastApplication:
    """Broadcast OS Core + Phase 3 Playout 조립체.

    모든 하위 모듈은 같은 :class:`EventBus` 를 공유해 엔진 간 상태·소유권·자원·
    재생 이벤트가 한 곳(링버퍼 이력)에 쌓이도록 한다.
    """

    def __init__(self, app_version="2.2.8", *, event_bus=None, state_manager=None,
                 output_ownership=None, resource_manager=None, disk_path=None,
                 scheduler=None, playlist=None, cue_manager=None,
                 transition_manager=None, timeline=None, playout_engine=None,
                 playout_adapter=None):
        self.app_version = str(app_version)
        self.event_bus = event_bus if event_bus is not None else EventBus()
        self.state_manager = state_manager if state_manager is not None else StateManager(
            event_bus=self.event_bus)
        self.output_ownership = (output_ownership if output_ownership is not None
                                 else OutputOwnership(event_bus=self.event_bus))
        self.resource_manager = (resource_manager if resource_manager is not None
                                 else ResourceManager(event_bus=self.event_bus,
                                                      disk_path=disk_path))
        self.scheduler = (scheduler if scheduler is not None
                          else Scheduler(self.event_bus, self.state_manager))
        self.playlist = (playlist if playlist is not None
                         else PlaylistManager(event_bus=self.event_bus))
        self.cue_manager = (cue_manager if cue_manager is not None
                            else CueManager(self.event_bus,
                                            adapter=playout_adapter))
        self.transition_manager = (
            transition_manager if transition_manager is not None
            else TransitionManager(self.event_bus, playlist=self.playlist))
        self.timeline = (timeline if timeline is not None
                         else TimelineTracker(self.event_bus))
        self.playout_engine = (
            playout_engine if playout_engine is not None
            else PlayoutEngine(
                event_bus=self.event_bus,
                state_manager=self.state_manager,
                output_ownership=self.output_ownership,
                scheduler=self.scheduler,
                playlist=self.playlist,
                cue_manager=self.cue_manager,
                transition=self.transition_manager,
                timeline=self.timeline,
                adapter=playout_adapter,
            ))

    def set_playout_adapter(self, adapter):
        """실제 재생 어댑터(기존 ``ProgramPlayer`` 등)를 PlayoutEngine 에 연결."""
        return self.playout_engine.set_adapter(adapter)

    def status_snapshot(self, event_limit=20, sample_resources=True, max_age=2.0):
        """읽기 전용 상태 스냅샷 (GET /api/os/status 응답 본문).

        - ``state``: StateManager 상태 스냅샷
        - ``ownership``: OutputOwnership 소유권 스냅샷
        - ``resources``: ResourceManager 자원 요약(+경고)
        - ``events``: EventBus 최근 이벤트(단조 시각 포함)
        - ``playout``: Phase 3 단일 재생 엔진 요약(목록·큐·전환·타임라인)
        - ``scheduler``: Phase 3 예약 스케줄러 요약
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
        try:
            scheduler = self.scheduler.snapshot(history_limit=5)
        except Exception as exc:
            scheduler = {"error": str(exc)}
        return {
            "app": APP_NAME,
            "version": self.app_version,
            "phase": CORE_PHASE,
            "phase3": PLAYOUT_PHASE,
            "state": self.state_manager.snapshot(),
            "ownership": self.output_ownership.snapshot(),
            "resources": resources,
            "playout": playout,
            "scheduler": scheduler,
            "events": self.event_bus.history(limit=event_limit),
        }

    def shutdown(self):
        """스케줄러 감시 스레드가 켜져 있으면 멈춘다(기본은 스레드 없음)."""
        try:
            self.scheduler.stop()
        except Exception:
            pass
        return None
