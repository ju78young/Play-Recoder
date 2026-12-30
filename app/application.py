"""Broadcast OS 서비스 조립 컨테이너.

Phase 2 에서 Core 4대 모듈을 조립했고, Phase 3 에서 단일 재생 엔진
(:class:`PlayoutEngine`) 과 :class:`Scheduler`, 재생 모듈(Playlist·Cue·Transition·
Timeline)을 추가로 조립한다. Phase 4 에서는 미디어 파이프라인 어댑터
(:class:`~app.media.pipeline.MediaPipeline`)를 조립해 영상·오디오 준비/상태/
드리프트 계측을 ``confirm_output`` 까지 연결한다.

- 기존 ``server.py`` 의 API·설정·플레이리스트 형식은 이 컨테이너가 만들지 않고
  그대로 보존한다.
- ``phase`` 값은 Phase 2 통합 시험과의 호환을 위해 ``"phase2-core"`` 를 유지하고,
  Phase 3 범위는 ``phase3``·``playout.phase``, Phase 4 범위는
  ``phase4``(``"phase4-media"``)·``media`` 필드로 알린다.
- ``state``·``ownership``·``resources``·``events`` 키는 Phase 2 와 동일하다.
- ``media`` 는 읽기 전용 스냅샷이다. ``attached`` 가 참인 경우에만 PlayoutEngine
  이 미디어 파이프라인을 ``confirm_output`` 관문으로 사용한다(명시적으로
  ``media_pipeline=`` 을 넘긴 경우). 기본 조립에서는 상태 노출만 한다.
"""
from __future__ import annotations

from .core.event_bus import EventBus
from .core.hardware_lock import HardwareLockManager
from .core.output_ownership import OutputOwnership
from .core.resource_manager import ResourceManager
from .core.scheduler import Scheduler
from .core.state_manager import StateManager
from .media.pipeline import PHASE4_PHASE, MediaPipeline
from .output import (
    PHASE5_PHASE,
    DeviceManager,
    SDIController,
)
from .playback.cue_manager import CueManager
from .playback.playlist import PlaylistManager
from .playback.playout_engine import PlayoutEngine
from .playback.timeline import TimelineTracker
from .playback.transition import TransitionManager
from .preview import PreviewManager

APP_NAME = "play-recoder-broadcast-os"
CORE_PHASE = "phase2-core"
PLAYOUT_PHASE = "phase3-playout"
MEDIA_PHASE = PHASE4_PHASE
OUTPUT_PHASE = PHASE5_PHASE


class BroadcastApplication:
    """Broadcast OS Core + Phase 3 Playout 조립체.

    모든 하위 모듈은 같은 :class:`EventBus` 를 공유해 엔진 간 상태·소유권·자원·
    재생 이벤트가 한 곳(링버퍼 이력)에 쌓이도록 한다.
    """

    def __init__(self, app_version="2.4.0", *, event_bus=None, state_manager=None,
                 output_ownership=None, resource_manager=None, disk_path=None,
                 scheduler=None, playlist=None, cue_manager=None,
                 transition_manager=None, timeline=None, playout_engine=None,
                 playout_adapter=None, media_pipeline=None,
                 device_manager=None, output_controller=None,
                 preview_manager=None, hardware_locks=None):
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
                media_pipeline=media_pipeline,
                output_controller=output_controller,
            ))
        if media_pipeline is not None and \
                self.playout_engine.media_pipeline is not media_pipeline:
            try:
                self.playout_engine.set_media_pipeline(media_pipeline)
            except Exception:
                pass
        self.media_pipeline = (media_pipeline if media_pipeline is not None
                               else MediaPipeline())
        self.device_manager = (device_manager if device_manager is not None
                               else DeviceManager(event_bus=self.event_bus))
        # v2.4.1: 실장비 자원 잠금·임대 관리자 (server.py 실경로가 공유)
        self.hardware_locks = (hardware_locks if hardware_locks is not None
                               else HardwareLockManager(
                                   event_bus=self.event_bus,
                                   resource_manager=self.resource_manager,
                                   output_ownership=self.output_ownership,
                                   device_manager=self.device_manager))
        explicit_output = output_controller is not None
        if output_controller is None:
            # 기본 조립: 상태 노출용(PlayoutEngine 관문 아님) — 서버 동작 보존
            output_controller = SDIController(
                event_bus=self.event_bus,
                output_ownership=self.output_ownership,
                device_manager=self.device_manager,
            )
        self.output_controller = output_controller
        if explicit_output and \
                getattr(self.playout_engine, "output_controller", None) is not output_controller:
            try:
                self.playout_engine.set_output_controller(output_controller)
            except Exception:
                pass
        self.preview_manager = (
            preview_manager if preview_manager is not None
            else PreviewManager(event_bus=self.event_bus,
                                output_ownership=self.output_ownership))

    def set_playout_adapter(self, adapter):
        """실제 재생 어댑터(기존 ``ProgramPlayer`` 등)를 PlayoutEngine 에 연결."""
        return self.playout_engine.set_adapter(adapter)

    def set_media_pipeline(self, pipeline):
        """Phase 4 미디어 파이프라인을 교체하고 PlayoutEngine 관문으로 연결.

        ``None`` 으로 끊으면 미디어 관문 없이 Phase 3 동작으로 돌아간다.
        """
        with_lock = getattr(self.playout_engine, "set_media_pipeline", None)
        if callable(with_lock):
            with_lock(pipeline)
        if pipeline is not None:
            self.media_pipeline = pipeline
        return pipeline is self.media_pipeline

    def set_output_controller(self, controller):
        """Phase 5 Output Controller(SDIController)를 PlayoutEngine 관문으로 연결.

        ``None`` 으로 끊으면 Phase 4 동작으로 돌아간다.
        """
        fn = getattr(self.playout_engine, "set_output_controller", None)
        if callable(fn):
            fn(controller)
        if controller is not None:
            self.output_controller = controller
        return (controller is self.output_controller and
                getattr(self.playout_engine, "output_controller", None) is controller)

    def _media_snapshot(self):
        mp = getattr(self, "media_pipeline", None)
        if mp is None:
            return None
        data = None
        for name in ("snapshot", "status"):
            fn = getattr(mp, name, None)
            if callable(fn):
                try:
                    data = fn()
                except Exception as exc:
                    data = {"error": str(exc)}
                break
        if not isinstance(data, dict):
            data = {"state": "unavailable"}
        else:
            data = dict(data)
        engine_mp = getattr(self.playout_engine, "media_pipeline", None)
        data["attached"] = bool(mp is not None and engine_mp is mp)
        data["phase"] = MEDIA_PHASE
        return data

    def _output_snapshot(self):
        oc = getattr(self, "output_controller", None)
        if oc is None:
            return None
        data = None
        for name in ("snapshot", "status"):
            fn = getattr(oc, name, None)
            if callable(fn):
                try:
                    data = fn()
                except Exception as exc:
                    data = {"error": str(exc)}
                break
        if not isinstance(data, dict):
            data = {"state": "unavailable"}
        else:
            data = dict(data)
        engine_oc = getattr(self.playout_engine, "output_controller", None)
        data["attached"] = bool(oc is not None and engine_oc is oc)
        data["phase"] = OUTPUT_PHASE
        return data

    def _preview_snapshot(self):
        pm = getattr(self, "preview_manager", None)
        if pm is None:
            return None
        data = None
        for name in ("snapshot", "status"):
            fn = getattr(pm, name, None)
            if callable(fn):
                try:
                    data = fn()
                except Exception as exc:
                    data = {"error": str(exc)}
                break
        if not isinstance(data, dict):
            data = {"state": "unavailable"}
        else:
            data = dict(data)
        data["phase"] = OUTPUT_PHASE
        return data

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
        try:
            media = self._media_snapshot()
        except Exception as exc:
            media = {"error": str(exc), "phase": MEDIA_PHASE}
        try:
            output = self._output_snapshot()
        except Exception as exc:
            output = {"error": str(exc), "phase": OUTPUT_PHASE}
        try:
            preview = self._preview_snapshot()
        except Exception as exc:
            preview = {"error": str(exc), "phase": OUTPUT_PHASE}
        return {
            "app": APP_NAME,
            "version": self.app_version,
            "phase": CORE_PHASE,
            "phase3": PLAYOUT_PHASE,
            "phase4": MEDIA_PHASE,
            "phase5": OUTPUT_PHASE,
            "state": self.state_manager.snapshot(),
            "ownership": self.output_ownership.snapshot(),
            "locks": self.hardware_locks.snapshot(),
            "device_registry": self.device_manager.registry(),
            "resources": resources,
            "playout": playout,
            "scheduler": scheduler,
            "media": media,
            "output": output,
            "preview": preview,
            "events": self.event_bus.history(limit=event_limit),
        }

    def shutdown(self):
        """스케줄러 감시 스레드가 켜져 있으면 멈춘다(기본은 스레드 없음)."""
        try:
            self.scheduler.stop()
        except Exception:
            pass
        return None
