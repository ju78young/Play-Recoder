"""Playout Engine — 단일 재생 엔진 오케스트레이터 (Phase 3).

역할
----
:class:`~app.core.state_manager.StateManager`, :class:`~app.core.event_bus.EventBus`,
:class:`~app.core.output_ownership.OutputOwnership`,
:class:`~app.core.scheduler.Scheduler`, :class:`PlaylistManager`,
:class:`CueManager`, :class:`TransitionManager`, :class:`TimelineTracker` 를 한
곳에서 조율하는 **단일 재생 엔진**이다.

- 뉴스 모드도 별도 엔진으로 만들지 않는다. 뉴스 큐시트는 플레이리스트 데이터 +
  항목 정책(``news_cue``/``hold``/``auto_next``/``loop``)이며, 같은
  :class:`PlayoutEngine` 위에서 :class:`TransitionManager` 와
  :class:`Scheduler` 가 해석한다.
- 명령은 반드시 ``StateManager.submit()`` 을 거친다(7단계 단방향 제어 흐름).
  ``ON_AIR`` 전이는 ``confirm_output`` 이 실제 출력 어댑터의 상태를 확인한
  경우에만 일어난다(fail-closed).
- 실제 디코더·출력(ffmpeg/DeckLink)은 ``adapter`` 에 위임한다. 이 저장소의
  기존 ``ProgramPlayer`` 는 ``legacy_call`` 로 연결되며, 그 결과(메시지·상태)를
  한 글자도 바꾸지 않고 반환한다.
- ``legacy_call`` 경로는 다음 순서로 안전하게 동작한다.
    1. 기존 ``ProgramPlayer`` 실제 상태를 읽어 StateManager 상태를 맞춘다(비침습).
    2. 상태표상 명령을 받을 수 없으면 기존 동작을 그대로 실행하고 폴백한다.
    3. 받을 수 있으면 ``StateManager.submit()`` → ``executor`` 가 기존 메서드를
       실행 → ``confirm_output`` 이 어댑터의 실제 상태(재생 중/정지됨)와 PGM 출력
       소유권을 확인한다.
"""
from __future__ import annotations

import threading
import time
from collections import deque

from ..core.event_bus import EventBus
from ..core.output_ownership import OutputChannel, OutputOwnership
from ..core.scheduler import Scheduler
from ..core.state_manager import (
    ALLOWED_TRANSITIONS,
    COMMAND_TARGETS,
    State,
    StateManager,
)
from .cue_manager import CueManager
from .playlist import PlaylistManager
from .timeline import TimelineTracker
from .transition import TransitionManager

EVENT_PLAYOUT_STARTED = "PLAYOUT_STARTED"
EVENT_PLAYOUT_TRANSITION_APPLIED = "PLAYOUT_TRANSITION_APPLIED"
EVENT_PLAYOUT_LEGACY_FALLBACK = "PLAYOUT_LEGACY_FALLBACK"
EVENT_PLAYOUT_MEDIA_PREPARED = "PLAYOUT_MEDIA_PREPARED"
EVENT_PLAYOUT_MEDIA_FAILED = "PLAYOUT_MEDIA_FAILED"
EVENT_PLAYOUT_OUTPUT_STARTED = "PLAYOUT_OUTPUT_STARTED"
EVENT_PLAYOUT_OUTPUT_FAILED = "PLAYOUT_OUTPUT_FAILED"

PHASE4_MEDIA = "phase4-media"
PHASE5_OUTPUT = "phase5-output"

HARDWARE_REQUIRED_NOTE = (
    "실제 SDI/DeckLink·FFmpeg 출력 프레임·오디오 싱크는 HARDWARE_REQUIRED"
)


class NullPlayoutAdapter:
    """하드웨어·FFmpeg 없이 논리 상태만 흉내 내는 기본 어댑터(시험·조립용).

    ``active_sessions`` 로 중복 재생 여부를 셈할 수 있다(항상 0 또는 1이어야 한다).
    """

    name = "null"

    def __init__(self):
        self.lock = threading.RLock()
        self.mode = "stop"          # stop / play / pause / standby / end-hold
        self.current = -1
        self.active_sessions = 0
        self.play_starts = 0
        self.take_calls = 0
        self.cue_calls = 0
        self.stop_calls = 0
        self.pvw_index = -1
        self.pvw_ready = False
        self.position = 0.0
        self.duration = 0.0
        self.item_name = ""
        self.history = deque(maxlen=256)

    def _log(self, action, **fields):
        self.history.append({"action": action, "timestamp": time.monotonic(),
                             **fields})

    def load(self, items, current=None):
        with self.lock:
            self._log("load", count=len(items or []))
            return True, "loaded"

    def cue(self, index):
        with self.lock:
            self.cue_calls += 1
            self.pvw_index = int(index)
            self.pvw_ready = True
            self._log("cue", index=int(index))
            return True, "cued"

    def take(self, index=None):
        with self.lock:
            self.take_calls += 1
            idx = self.pvw_index if index is None else int(index)
            self.current = idx
            self.mode = "play"
            self.active_sessions = 1
            self.play_starts += 1
            self.pvw_index = -1
            self.pvw_ready = False
            self._log("take", index=idx)
            return True, "taken"

    def play(self, index=None, item=None, position=0.0):
        with self.lock:
            idx = self.current if index is None else int(index)
            if idx is None or idx < 0:
                return False, "재생할 항목이 없습니다."
            self.current = idx
            self.mode = "play"
            self.active_sessions = 1      # 이전 세션을 대체 → 중복 재생 없음
            self.play_starts += 1
            self._log("play", index=idx)
            return True, "playing"

    def pause(self):
        with self.lock:
            if self.mode != "play":
                return False, "재생 중이 아닙니다."
            self.mode = "pause"
            self._log("pause")
            return True, "paused"

    def stop(self):
        with self.lock:
            self.stop_calls += 1
            self.mode = "stop"
            self.active_sessions = 0
            self.position = 0.0
            self._log("stop")
            return True, "stopped"

    def standby(self, index):
        with self.lock:
            self.current = int(index)
            self.mode = "standby"
            self.active_sessions = 0
            self.position = 0.0
            self._log("standby", index=int(index))
            return True, "standby"

    def hold(self):
        with self.lock:
            self.mode = "end-hold"
            self.active_sessions = 0
            self._log("hold")
            return True, "hold"

    def can_execute(self, command, context=None):
        if command == "PAUSE":
            return self.mode == "play"
        return True

    def confirm_on_air(self):
        with self.lock:
            return self.mode == "play" and self.active_sessions == 1

    def confirm_stopped(self):
        with self.lock:
            return self.mode == "stop" and self.active_sessions == 0

    def status(self):
        with self.lock:
            return {
                "mode": self.mode,
                "current": self.current,
                "item": self.item_name,
                "position": self.position,
                "duration": self.duration,
                "live": False,
                "pvw_index": self.pvw_index,
                "pvw_ready": self.pvw_ready,
                "pvw_pending": False,
                "pvw_error": "",
                "loop": "off",
            }


class PlayoutEngine:
    """단일 Playout 엔진 — Core·재생 모듈을 한 흐름으로 조율한다."""

    def __init__(self, event_bus=None, state_manager=None, output_ownership=None,
                 scheduler=None, playlist=None, cue_manager=None,
                 transition=None, timeline=None, adapter=None,
                 install_callbacks=True, consumer_id="playout",
                 history_limit=64, media_pipeline=None, output_controller=None):
        if state_manager is None:
            state_manager = StateManager(event_bus)
        if event_bus is None:
            event_bus = state_manager.event_bus
        self.event_bus = event_bus
        self.state_manager = state_manager
        self.output_ownership = (output_ownership if output_ownership is not None
                                 else OutputOwnership(event_bus=self.event_bus))
        self.playlist = (playlist if playlist is not None
                         else PlaylistManager(event_bus=self.event_bus))
        if transition is None:
            transition = TransitionManager(self.event_bus, playlist=self.playlist)
        else:
            transition.set_playlist(self.playlist)
        self.transition = transition
        self.adapter = adapter if adapter is not None else NullPlayoutAdapter()
        if cue_manager is None:
            cue_manager = CueManager(self.event_bus, adapter=self.adapter)
        elif getattr(cue_manager, "adapter", None) is None:
            cue_manager.adapter = self.adapter
        self.cue_manager = cue_manager
        self.timeline = (timeline if timeline is not None
                         else TimelineTracker(self.event_bus))
        if scheduler is None:
            scheduler = Scheduler(self.event_bus, self.state_manager)
        elif scheduler.state_manager is None:
            scheduler.set_state_manager(self.state_manager)
        self.scheduler = scheduler
        self.consumer_id = str(consumer_id or "playout")
        self.media_pipeline = media_pipeline
        self.output_controller = output_controller
        self.lock = threading.RLock()
        self._manual_hold = False
        self._loop_mode = "off"
        self._last_transition = None
        self._last_command = None
        self._legacy_history = deque(maxlen=max(1, int(history_limit)))
        # 실행 중 임시 상태(lock 아래에서만 접근)
        self._active_legacy = None
        self._active_legacy_result = None
        self._active_ownership_ok = True
        self._active_media_ok = True
        self._active_media_reason = ""
        self._active_output_ok = True
        self._active_output_reason = ""
        self._syncing = False
        self._counters = {
            "commands": 0,
            "routed": 0,
            "fallback": 0,
            "internal": 0,
            "transitions_applied": 0,
            "play_starts": 0,
            "stale_results_ignored": 0,
            "media_prepared": 0,
            "media_failed": 0,
            "media_hardware_required": 0,
            "media_confirm_failed": 0,
            "output_started": 0,
            "output_failed": 0,
            "output_confirm_failed": 0,
        }
        if install_callbacks:
            self.install_state_callbacks()

    # ---- 설정 -----------------------------------------------------------
    def install_state_callbacks(self):
        """StateManager 의 executor/confirm_output 를 이 엔진에 연결한다."""
        self.state_manager.configure(executor=self._execute,
                                     confirm_output=self._confirm_output)

    def set_adapter(self, adapter):
        """실제 재생 어댑터(ProgramPlayer 등)를 교체한다. 같은 인스턴스면 무시."""
        if adapter is None or adapter is self.adapter:
            return False
        with self.lock:
            self.adapter = adapter
            self.cue_manager.adapter = adapter
            return True

    def set_media_pipeline(self, pipeline):
        """Phase 4 미디어 파이프라인 어댑터를 연결한다(같은 인스턴스면 무시).

        ``None`` 으로 끊으면 Phase 3 동작(미디어 관문 없음)으로 돌아간다.
        연결하면 PLAY/TAKE/RESUME 실행 때 준비·시작을 요청하고,
        ``confirm_output`` 이 파이프라인의 실제 출력 확인을 함께 본다(fail-closed).
        """
        with self.lock:
            if pipeline is self.media_pipeline:
                return False
            self.media_pipeline = pipeline
            self._active_media_ok = True
            self._active_media_reason = ""
            return True

    def set_output_controller(self, controller):
        """Phase 5 Output Controller(SDIController)를 연결한다(같은 인스턴스면 무시).

        연결하면 PLAY/TAKE/RESUME 실행 뒤 PGM SDI 출력을 시작하고,
        ``confirm_output`` 이 ``MediaPipeline.confirm_output()`` 다음에
        ``OutputController.confirm_output()`` 을 확인한다(fail-closed).
        ``None`` 으로 끊으면 Phase 4 동작으로 돌아간다.
        """
        with self.lock:
            if controller is self.output_controller:
                return False
            self.output_controller = controller
            self._active_output_ok = True
            self._active_output_reason = ""
            return True

    def set_loop_mode(self, mode):
        mode = str(mode or "off").lower()
        if mode not in ("off", "all", "one"):
            return False
        with self.lock:
            self._loop_mode = mode
            return True

    def set_manual_hold(self, on):
        with self.lock:
            self._manual_hold = bool(on)
            return self._manual_hold

    # ---- 재생 목록(뉴스 큐시트 포함) ------------------------------------
    def load_items(self, items, current=None):
        with self.lock:
            n = self.playlist.load(items, current=current)
            if callable(getattr(self.adapter, "load", None)):
                try:
                    self.adapter.load(self.playlist.items, current=current)
                except Exception:
                    pass
            return n

    def set_item_policy(self, index, policy):
        ok = self.playlist.set_policy(index, policy)
        if ok:
            self._publish(EVENT_PLAYOUT_TRANSITION_APPLIED, "policy",
                          {"action": "policy_changed", "index": int(index),
                           "policy": self.playlist.policy(index)})
        return ok

    def mark_cue_ready(self, index, token=None):
        """비동기 PVW 준비 완료(낡은 토큰은 폐기). PREPARING 이면 PREVIEW_READY 로."""
        with self.lock:
            res = self.cue_manager.mark_ready(index, token=token)
            if not res.get("ok") and res.get("reason") == "stale_cue":
                self._counters["stale_results_ignored"] += 1
            if res.get("ok") and self.state_manager.state is State.PREPARING:
                item = self.playlist.get(res.get("index"))
                self.state_manager.submit({
                    "command": "READY", "source": "playback",
                    "item_id": (item or {}).get("id", ""),
                })
            return res

    def cue_next(self, index=None):
        """다음 항목(또는 index)을 PVW 에 큐잉한다. PGM 상태는 건드리지 않는다."""
        with self.lock:
            if index is None:
                index = self._next_cue_index()
            res = self.cue_manager.cue(
                index, current_pgm=self.playlist.current,
                pgm_playing=self._is_playing(), call_adapter=True)
            if res.get("ok") and res.get("status") == "pending":
                # 어댑터가 동기 준비를 끝낸 경우(테스트·Null) 바로 준비 완료 처리
                if self._adapter_is_synchronous():
                    self.cue_manager.mark_ready(index, token=res.get("token"))
            return res

    # ---- 명령 제출 ------------------------------------------------------
    def submit_command(self, command, *, source="ui", item_id="",
                       request_id=None, generation=None, legacy_call=None,
                       allow_fallback=True):
        """명령을 StateManager 경로로 제출한다.

        ``legacy_call`` 이 있으면 기존 ``ProgramPlayer`` 메서드를 어댑터로
        실행하고, 그 결과 ``(ok, message)`` 를 한 글자도 바꾸지 않고
        ``result["legacy"]`` 로 돌려준다.
        """
        name = str(command or "").strip().upper()
        with self.lock:
            self._counters["commands"] += 1
            if legacy_call is not None:
                result = self._submit_with_legacy(
                    name, legacy_call, source=source, item_id=item_id,
                    request_id=request_id, generation=generation,
                    allow_fallback=allow_fallback)
            else:
                result = self._submit_internal(
                    name, source=source, item_id=item_id,
                    request_id=request_id, generation=generation)
            result["state"] = self.state_manager.state.value
            result["generation"] = self.state_manager.generation
            self._last_command = {
                "command": name,
                "routed": bool(result.get("routed")),
                "fallback": bool(result.get("fallback")),
                "legacy": result.get("legacy"),
                "state": self.state_manager.state.value,
                "generation": self.state_manager.generation,
                "timestamp": time.monotonic(),
            }
            self._legacy_history.append(dict(self._last_command))
            return result

    def _submit_internal(self, name, *, source, item_id, request_id, generation):
        raw = {"command": name, "source": source or "ui", "item_id": item_id or ""}
        if request_id:
            raw["request_id"] = request_id
        if generation is not None:
            raw["generation"] = generation
        self._active_legacy = None
        self._active_legacy_result = None
        self._active_ownership_ok = True
        self._active_media_ok = True
        self._active_media_reason = ""
        self._active_output_ok = True
        self._active_output_reason = ""
        self._counters["internal"] += 1
        try:
            sm_res = self.state_manager.submit(raw)
        except Exception as exc:
            sm_res = {"ok": False, "status": "failed", "reason": f"submit_error: {exc}"}
        if sm_res.get("ok"):
            self._counters["routed"] += 1
        return {
            "routed": bool(sm_res.get("ok")),
            "fallback": False,
            "command": name,
            "legacy": None,
            "sm": sm_res,
            "result": sm_res,
            "state": self.state_manager.state.value,
            "generation": self.state_manager.generation,
        }

    def _submit_with_legacy(self, name, legacy_call, *, source, item_id,
                            request_id, generation, allow_fallback):
        sm = self.state_manager
        # 1) 기존 플레이어의 실제 상태에 맞춰 StateManager 상태를 비침습 동기화
        self._reconcile_from_adapter()
        target = COMMAND_TARGETS.get(name)
        pre_ok = False
        if target is not None:
            pre_ok = (name in sm.allowed_commands(sm.state)
                      and sm.can_transition(sm.state, target))
        if not pre_ok:
            ok, msg = self._call_legacy(legacy_call)
            self._observe_legacy(name, ok, msg)
            self._counters["fallback"] += 1
            self._publish_legacy_fallback(name, "state_not_routable")
            return self._legacy_response(
                name, ok, msg, routed=False, fallback=True,
                reason="state_not_routable", sm_result=None)
        # 2) NON-ON_AIR·STOP 명령은 실행 전 실제 상태를 미리 확인해
        #    기존 동작이 실패할 명령으로 StateManager 상태를 옮기지 않는다.
        if name not in ("PLAY", "TAKE", "RESUME", "STOP") \
                and not self._precheck_legacy(name):
            ok, msg = self._call_legacy(legacy_call)
            self._observe_legacy(name, ok, msg)
            self._counters["fallback"] += 1
            self._publish_legacy_fallback(name, "precheck_failed")
            return self._legacy_response(
                name, ok, msg, routed=False, fallback=True,
                reason="precheck_failed", sm_result=None)
        # 3) StateManager 8단계 파이프라인 (executor → legacy_call)
        raw = {"command": name, "source": source or "ui",
               "item_id": item_id or ""}
        if request_id:
            raw["request_id"] = request_id
        if generation is not None:
            raw["generation"] = generation
        self._active_legacy = legacy_call
        self._active_legacy_result = None
        self._active_ownership_ok = True
        self._active_media_ok = True
        self._active_media_reason = ""
        self._active_output_ok = True
        self._active_output_reason = ""
        sm_res = None
        try:
            sm_res = sm.submit(raw)
        except Exception as exc:
            sm_res = {"ok": False, "status": "failed",
                      "reason": f"submit_error: {exc}"}
        finally:
            legacy_res = self._active_legacy_result
            self._active_legacy = None
            self._active_legacy_result = None
        if legacy_res is None:
            # SM 검증 단계에서 거부·무시됨 → 기존 동작 그대로 실행(동작 보존)
            ok, msg = self._call_legacy(legacy_call)
            self._observe_legacy(name, ok, msg)
            self._counters["fallback"] += 1
            self._publish_legacy_fallback(
                name, str(sm_res.get("reason") or "rejected"))
            return self._legacy_response(
                name, ok, msg, routed=False, fallback=True,
                reason=str(sm_res.get("reason") or "rejected"),
                sm_result=sm_res)
        ok, msg = legacy_res
        self._observe_legacy(name, ok, msg)
        routed = bool(sm_res.get("ok"))
        if routed:
            self._counters["routed"] += 1
        if (not routed) or (not ok):
            # ON_AIR 확인 실패·정지 확인 실패·기존 명령 실패 → 실제 상태에 재정렬
            self._reconcile_from_adapter()
        return self._legacy_response(
            name, ok, msg, routed=routed, fallback=False,
            reason=str(sm_res.get("reason") or ""), sm_result=sm_res)

    @staticmethod
    def _legacy_response(name, ok, msg, *, routed, fallback, reason, sm_result):
        return {
            "routed": bool(routed),
            "fallback": bool(fallback),
            "reason": reason,
            "command": name,
            "legacy": {"ok": bool(ok), "message": msg},
            "sm": sm_result,
        }

    # ---- StateManager 콜백 ----------------------------------------------
    def _execute(self, context):
        if self._syncing:
            return True
        cmd = context.get("command_name") or ""
        if self._active_legacy is not None:
            ok, msg = self._call_legacy(self._active_legacy)
            self._active_legacy_result = (ok, msg)
            self._active_ownership_ok = True
            if ok:
                if cmd in ("PLAY", "TAKE", "RESUME"):
                    self._observe_legacy(cmd, ok, msg)
                    self._ensure_pgm_ownership(context)
                    self._media_begin(context)
                    self._output_start(context)
                elif cmd == "PAUSE":
                    self._media_pause()
                    self.timeline.pause()
                elif cmd == "STOP":
                    self._output_stop(context)
                    self._media_stop(context)
                    self._release_pgm_ownership(reason="stop")
                    self.timeline.stop()
                elif cmd in ("READY", "PVW_READY", "PVW", "CUE", "HOLD"):
                    self._observe_legacy(cmd, ok, msg)
                else:
                    self._observe_legacy(cmd, ok, msg)
                return True
            # 기존 동작 실패: ON_AIR·STOP 은 confirm_output 이 실제 결과로 차단하고,
            # 그 밖의 명령은 submit 뒤 실제 어댑터 상태로 다시 정렬(reconcile)한다.
            return True
        return self._execute_internal(context)

    def _confirm_output(self, context):
        target = context.get("target_state")
        if self._syncing:
            if target is State.ON_AIR:
                return (bool(self._confirm_adapter("confirm_on_air")),
                        "output_not_confirmed")
            return True
        legacy = self._active_legacy_result
        if target is State.ON_AIR:
            if legacy is not None and not legacy[0]:
                return False, legacy[1] or "output_not_confirmed"
            if not self._active_media_ok:
                self._counters["media_confirm_failed"] += 1
                return False, self._active_media_reason or "media_output_unconfirmed"
            if not self._active_output_ok:
                self._counters["output_confirm_failed"] += 1
                return False, self._active_output_reason or "output_unconfirmed"
            if not self._active_ownership_ok:
                return False, "pgm_ownership_unavailable"
            ok = bool(self._confirm_adapter("confirm_on_air"))
            if not ok:
                return False, "output_not_confirmed"
            mok, mreason = self._media_confirm_on_air()
            if not mok:
                self._counters["media_confirm_failed"] += 1
                # 실제 출력이 확인되지 않았으므로 미디어 세션·SDI 출력·PGM 소유권을 회수한다
                self._media_stop(context)
                self._output_stop(context)
                self._release_pgm_ownership(reason="confirm_failed")
                self._active_ownership_ok = False
                reason = mreason or "media_output_unconfirmed"
                self._publish(EVENT_PLAYOUT_MEDIA_FAILED,
                              self.state_manager.state.value,
                              {"command": context.get("command_name", ""),
                               "reason": reason})
                return False, reason
            # 단방향 흐름: MediaPipeline.confirm_output() 통과 → OutputController.confirm_output()
            ook, oreason = self._output_confirm_on_air()
            if not ook:
                self._counters["output_confirm_failed"] += 1
                self._media_stop(context)
                self._output_stop(context)
                self._release_pgm_ownership(reason="confirm_failed")
                self._active_ownership_ok = False
                reason = oreason or "output_unconfirmed"
                self._publish(EVENT_PLAYOUT_OUTPUT_FAILED,
                              self.state_manager.state.value,
                              {"command": context.get("command_name", ""),
                               "reason": reason})
                return False, reason
            self._publish(EVENT_PLAYOUT_STARTED, self.state_manager.state.value,
                          {"command": context.get("command_name", ""),
                           "item_id": context.get("item_id", ""),
                           "generation": context.get("generation")})
            return True
        if context.get("mode") == "stop_complete":
            if legacy is not None and not legacy[0]:
                return False, legacy[1] or "stop_not_confirmed"
            ok = bool(self._confirm_adapter("confirm_stopped"))
            if not ok:
                return False, "stop_not_confirmed"
            mok, mreason = self._media_confirm_stopped()
            if not mok:
                return False, mreason or "media_stop_not_confirmed"
            ook, oreason = self._output_confirm_stopped()
            if not ook:
                return False, oreason or "output_stop_not_confirmed"
            return True
        return True

    # ---- Phase 4 미디어 파이프라인 관문 ---------------------------------
    @staticmethod
    def _as_media_result(res):
        if res is None:
            return True, ""
        if isinstance(res, dict):
            ok = bool(res.get("ok", True))
            reason = str(res.get("reason") or res.get("message") or "")
            return ok, reason
        if isinstance(res, tuple):
            ok = bool(res[0]) if res else False
            reason = str(res[1]) if len(res) > 1 and res[1] else ""
            return ok, reason
        return bool(res), ""

    def _media_begin(self, context):
        """PLAY/TAKE/RESUME 실행 뒤 미디어 파이프라인에 준비·시작을 요청한다.

        실패하면 PGM 소유권을 회수하고 ``_active_media_ok=False`` 로 남겨
        ``confirm_output`` 이 ``ON_AIR`` 전이를 차단한다(fail-closed).
        """
        self._active_media_ok = True
        self._active_media_reason = ""
        mp = self.media_pipeline
        if mp is None:
            return True
        cmd = str((context or {}).get("command_name") or "")
        try:
            state = getattr(mp, "state", None)
            if cmd == "RESUME" or (state == "paused"
                                   and cmd in ("PLAY", "RESUME")):
                fn = getattr(mp, "resume", None)
                ok, reason = (self._as_media_result(fn())
                              if callable(fn) else (True, ""))
            else:
                item = None
                idx = self.playlist.current
                if isinstance(idx, int) and 0 <= idx < len(self.playlist):
                    item = self.playlist.get(idx)
                fn = getattr(mp, "begin", None)
                if callable(fn):
                    res = fn(item, generation=context.get("generation"),
                             item_id=str(context.get("item_id") or ""),
                             owner=self.consumer_id)
                else:
                    pfn = getattr(mp, "prepare", None)
                    if callable(pfn):
                        ok0, reason0 = self._as_media_result(pfn(item))
                        if not ok0:
                            res = (False, reason0)
                        else:
                            sfn = getattr(mp, "start", None)
                            res = (sfn(owner=self.consumer_id)
                                   if callable(sfn) else (True, ""))
                    else:
                        res = (True, "")
                ok, reason = self._as_media_result(res)
        except Exception as exc:
            ok, reason = False, f"media_error: {type(exc).__name__}: {exc}"
        if ok:
            self._counters["media_prepared"] += 1
            self._publish(EVENT_PLAYOUT_MEDIA_PREPARED,
                          self.state_manager.state.value,
                          {"command": cmd,
                           "item_id": str(context.get("item_id") or ""),
                           "generation": context.get("generation")})
            return True
        self._active_media_ok = False
        self._active_media_reason = reason or "media_prepare_failed"
        self._counters["media_failed"] += 1
        if "hardware" in self._active_media_reason.lower():
            self._counters["media_hardware_required"] += 1
        self._release_pgm_ownership(reason="media_failed")
        self._active_ownership_ok = False
        self._publish(EVENT_PLAYOUT_MEDIA_FAILED,
                      self.state_manager.state.value,
                      {"command": cmd, "reason": self._active_media_reason,
                       "item_id": str(context.get("item_id") or "")})
        return False

    def _media_pause(self):
        mp = self.media_pipeline
        if mp is None:
            return True
        fn = getattr(mp, "pause", None)
        if not callable(fn):
            return True
        try:
            ok, _reason = self._as_media_result(fn())
        except Exception:
            return False
        return ok

    def _media_stop(self, context=None):
        mp = self.media_pipeline
        if mp is None:
            return True
        fn = getattr(mp, "stop", None)
        if not callable(fn):
            return True
        try:
            try:
                res = fn(owner=self.consumer_id, reason="stop")
            except TypeError:
                res = fn()
        except Exception:
            return False
        ok, _reason = self._as_media_result(res)
        return ok

    def _media_confirm_on_air(self):
        mp = self.media_pipeline
        if mp is None:
            return True, ""
        fn = getattr(mp, "confirm_output", None)
        if not callable(fn):
            return True, ""
        try:
            ok, reason = self._as_media_result(fn())
        except Exception as exc:
            return False, f"media_confirm_error: {exc}"
        return ok, (reason or ("" if ok else "media_output_unconfirmed"))

    def _media_confirm_stopped(self):
        mp = self.media_pipeline
        if mp is None:
            return True, ""
        fn = getattr(mp, "confirm_stopped", None)
        if not callable(fn):
            return True, ""
        try:
            return self._as_media_result(fn())
        except Exception as exc:
            return False, f"media_confirm_error: {exc}"

    def _media_snapshot(self):
        mp = self.media_pipeline
        if mp is None:
            return None
        for name in ("snapshot", "status"):
            fn = getattr(mp, name, None)
            if callable(fn):
                try:
                    data = fn()
                    return dict(data) if isinstance(data, dict) else None
                except Exception as exc:
                    return {"error": str(exc)}
        return None

    # ---- Phase 5 SDI Output Controller 관문 -------------------------------
    def _output_start(self, context):
        """``MediaPipeline.begin()`` 뒤 ``OutputController.start_pgm()`` 을 요청한다.

        OutputController 가 연결되지 않았으면 Phase 4 동작 그대로다.
        실패하면 미디어 세션·PGM 소유권을 회수하고 ``_active_output_ok=False`` 로
        남겨 ``confirm_output`` 이 ``ON_AIR`` 전이를 차단한다(fail-closed).
        """
        self._active_output_ok = True
        self._active_output_reason = ""
        oc = self.output_controller
        if oc is None:
            return True
        if self.media_pipeline is not None and not self._active_media_ok:
            self._active_output_ok = False
            self._active_output_reason = (self._active_media_reason
                                           or "media_output_not_ready")
            return False
        cmd = str((context or {}).get("command_name") or "")
        try:
            fn = getattr(oc, "start_pgm", None) or getattr(oc, "start", None)
            if not callable(fn):
                return True
            res = fn(item_id=str((context or {}).get("item_id") or ""),
                     generation=(context or {}).get("generation"),
                     request_id=str((context or {}).get("request_id") or ""),
                     owner=self.consumer_id)
            ok, reason = self._as_media_result(res)
        except Exception as exc:
            ok, reason = False, f"output_error: {type(exc).__name__}: {exc}"
        if ok:
            self._counters["output_started"] += 1
            self._publish(EVENT_PLAYOUT_OUTPUT_STARTED,
                          self.state_manager.state.value,
                          {"command": cmd,
                           "item_id": str((context or {}).get("item_id") or ""),
                           "generation": (context or {}).get("generation")})
            return True
        self._active_output_ok = False
        self._active_output_reason = reason or "output_start_failed"
        self._counters["output_failed"] += 1
        self._media_stop(context)
        self._output_stop(context)
        self._release_pgm_ownership(reason="output_failed")
        self._active_ownership_ok = False
        self._publish(EVENT_PLAYOUT_OUTPUT_FAILED,
                      self.state_manager.state.value,
                      {"command": cmd, "reason": self._active_output_reason,
                       "item_id": str((context or {}).get("item_id") or "")})
        return False

    def _output_stop(self, context=None):
        oc = self.output_controller
        if oc is None:
            return True
        fn = getattr(oc, "stop_pgm", None) or getattr(oc, "stop", None)
        if not callable(fn):
            return True
        try:
            res = fn(reason="stop", owner=self.consumer_id)
        except TypeError:
            try:
                res = fn()
            except Exception:
                return False
        except Exception:
            return False
        ok, _reason = self._as_media_result(res)
        return ok

    def _output_confirm_on_air(self):
        oc = self.output_controller
        if oc is None:
            return True, ""
        fn = getattr(oc, "confirm_output", None)
        if not callable(fn):
            return True, ""
        try:
            ok, reason = self._as_media_result(fn())
        except Exception as exc:
            return False, f"output_confirm_error: {exc}"
        return ok, (reason or ("" if ok else "output_unconfirmed"))

    def _output_confirm_stopped(self):
        oc = self.output_controller
        if oc is None:
            return True, ""
        fn = getattr(oc, "confirm_stopped", None)
        if not callable(fn):
            return True, ""
        try:
            return self._as_media_result(fn())
        except Exception as exc:
            return False, f"output_confirm_error: {exc}"

    def _output_snapshot(self):
        oc = self.output_controller
        if oc is None:
            return None
        for name in ("snapshot", "status"):
            fn = getattr(oc, name, None)
            if callable(fn):
                try:
                    data = fn()
                    return dict(data) if isinstance(data, dict) else None
                except Exception as exc:
                    return {"error": str(exc)}
        return None

    def _execute_internal(self, context):
        cmd = context.get("command_name") or ""
        item_id = context.get("item_id") or ""
        if cmd in ("LOAD", "PREPARE"):
            return True
        if cmd in ("READY", "PVW_READY", "PVW", "CUE"):
            idx = self._index_from_item_id(item_id)
            if idx is None:
                idx = self._next_cue_index()
            if idx is None:
                return False, "PVW에 세울 항목이 없습니다."
            res = self.cue_manager.cue(
                idx, current_pgm=self.playlist.current,
                pgm_playing=self._is_playing(), call_adapter=True)
            if not res.get("ok"):
                return False, res.get("reason") or "cue_failed"
            if res.get("status") == "pending":
                self.cue_manager.mark_ready(idx, token=res.get("token"))
            return True
        if cmd == "TAKE":
            res = self.cue_manager.take(call_adapter=True)
            if not res.get("ok"):
                return False, res.get("reason") or "take_failed"
            idx = res.get("index")
            self.playlist.current = idx
            self.timeline.begin(idx, self.playlist.get(idx), playing=True)
            self._ensure_pgm_ownership(context)
            self._media_begin(context)
            self._output_start(context)
            self._counters["play_starts"] += 1
            self._recue_after_pgm(idx)
            return True
        if cmd in ("PLAY", "RESUME"):
            idx = self._index_from_item_id(item_id)
            if idx is None:
                idx = self.playlist.current
            if idx is None or idx < 0:
                idx = self.playlist.first_playable()
            if idx is None or idx < 0:
                return False, "재생할 항목이 없습니다."
            ok, msg = self._adapter_call("play", idx, self.playlist.get(idx))
            if not ok:
                return False, msg or "play_failed"
            self.playlist.current = idx
            if self.timeline.index == idx and self.timeline.playing:
                pass                       # 이미 재생 중 — 위치 유지
            elif self.timeline.index == idx and self.timeline.paused:
                self.timeline.resume()     # 일시정지에서 재개 — 위치 유지
            else:
                self.timeline.begin(idx, self.playlist.get(idx), playing=True)
            self._ensure_pgm_ownership(context)
            self._media_begin(context)
            self._output_start(context)
            self._counters["play_starts"] += 1
            self._recue_after_pgm(idx)
            return True
        if cmd == "PAUSE":
            ok, msg = self._adapter_call("pause")
            if ok:
                self._media_pause()
                self.timeline.pause()
            return ok, msg
        if cmd == "HOLD":
            if callable(getattr(self.adapter, "hold", None)):
                ok, msg = self._adapter_call("hold")
            else:
                ok, msg = True, ""
            if ok:
                self._media_pause()
                self.timeline.pause()
            return ok, msg
        if cmd == "STOP":
            ok, msg = self._adapter_call("stop")
            if ok:
                self._output_stop(context)
                self._media_stop(context)
                self._release_pgm_ownership(reason="stop")
                self.timeline.stop()
            return ok, msg
        if cmd in ("RESET", "ERROR", "FAULT"):
            return True
        return False, "unsupported_command"

    # ---- 항목 끝 전환(뉴스 큐시트 정책 포함) ----------------------------
    def on_item_end(self, *, loop_mode=None, manual_hold=None, apply=True,
                    next_index=None):
        """현재 항목이 끝났을 때 전환 정책을 판정하고(기본) 적용한다."""
        with self.lock:
            idx = self.playlist.current
            lm = self._loop_mode if loop_mode is None else loop_mode
            mh = self._manual_hold if manual_hold is None else manual_hold
            decision = self.transition.decide(
                current_index=idx, loop_mode=lm, manual_hold=mh,
                pvw_index=self.cue_manager.pvw_index,
                pvw_ready=self.cue_manager.pvw_ready,
                next_index=next_index)
            self._last_transition = decision
            applied = None
            if apply:
                applied = self._apply_transition(decision)
                self._counters["transitions_applied"] += 1
            return {"decision": decision.to_dict(), "applied": applied}

    def _apply_transition(self, decision):
        action = decision.action
        nxt = decision.next_index
        if action == "loop_same":
            idx = decision.current_index
            ok, msg = self._adapter_call("play", idx, self.playlist.get(idx))
            if ok:
                self.timeline.begin(idx, self.playlist.get(idx), playing=True)
                tr_ctx = {"command_name": "PLAY", "item_id": str(idx)}
                self._media_begin(tr_ctx)
                self._output_start(tr_ctx)
                self._counters["play_starts"] += 1
                self._recue_after_pgm(idx)
            result = {"ok": ok, "message": msg, "action": action, "index": idx}
        elif action == "auto_next":
            if decision.swap_from_pvw:
                res = self.cue_manager.take(call_adapter=True)
                if res.get("ok"):
                    idx = res.get("index")
                    self.playlist.current = idx
                    self.timeline.begin(idx, self.playlist.get(idx), playing=True)
                    tr_ctx = {"command_name": "TAKE", "item_id": str(idx)}
                    self._media_begin(tr_ctx)
                    self._output_start(tr_ctx)
                    self._counters["play_starts"] += 1
                    self._recue_after_pgm(idx)
                    result = {"ok": True, "action": action, "index": idx,
                              "via": "pvw"}
                else:
                    ok, msg = self._adapter_call(
                        "play", nxt, self.playlist.get(nxt))
                    if ok:
                        self.playlist.current = nxt
                        self.timeline.begin(nxt, self.playlist.get(nxt),
                                            playing=True)
                        tr_ctx = {"command_name": "PLAY", "item_id": str(nxt)}
                        self._media_begin(tr_ctx)
                        self._output_start(tr_ctx)
                        self._counters["play_starts"] += 1
                        self._recue_after_pgm(nxt)
                    result = {"ok": ok, "message": msg, "action": action,
                              "index": nxt, "via": "direct"}
            else:
                ok, msg = self._adapter_call("play", nxt,
                                             self.playlist.get(nxt))
                if ok:
                    self.playlist.current = nxt
                    self.timeline.begin(nxt, self.playlist.get(nxt),
                                        playing=True)
                    tr_ctx = {"command_name": "PLAY", "item_id": str(nxt)}
                    self._media_begin(tr_ctx)
                    self._output_start(tr_ctx)
                    self._counters["play_starts"] += 1
                    self._recue_after_pgm(nxt)
                result = {"ok": ok, "message": msg, "action": action,
                          "index": nxt, "via": "direct"}
        elif action == "standby_next":
            if decision.swap_from_pvw:
                # PVW 슬롯을 PGM 으로 올리되 재생은 시작하지 않고 첫 화면 대기
                self.cue_manager.take(call_adapter=True)
            ok, msg = self._adapter_call("standby", nxt)
            if ok:
                self.playlist.current = nxt
                self.timeline.begin(nxt, self.playlist.get(nxt),
                                    playing=False)
                self._recue_after_pgm(nxt)
            result = {"ok": ok, "message": msg, "action": action, "index": nxt}
        elif action == "hold_wait":
            ok, msg = (self._adapter_call("hold")
                       if callable(getattr(self.adapter, "hold", None))
                       else (True, ""))
            self._media_pause()
            self.timeline.pause()
            result = {"ok": ok, "message": msg, "action": action,
                      "index": decision.current_index,
                      "pending": nxt}
        elif action == "news_standby":
            # 뉴스 큐시트: 다음 항목을 PVW 에만 큐잉. PGM 재생·소유권은 그대로.
            res = self.cue_manager.cue(
                nxt, current_pgm=decision.current_index,
                pgm_playing=self._is_playing(), call_adapter=True)
            if res.get("ok") and res.get("status") == "pending":
                self.cue_manager.mark_ready(nxt, token=res.get("token"))
            result = {"ok": bool(res.get("ok")), "action": action,
                      "pvw_index": nxt, "reason": res.get("reason", ""),
                      "pgm_untouched": True}
        else:  # end_hold
            ok, msg = (self._adapter_call("hold")
                       if callable(getattr(self.adapter, "hold", None))
                       else (True, ""))
            self._media_pause()
            self.timeline.pause()
            result = {"ok": ok, "message": msg, "action": action,
                      "index": decision.current_index}
        self._publish(EVENT_PLAYOUT_TRANSITION_APPLIED, action,
                      {"decision": decision.to_dict(), "applied": result})
        return result

    # ---- 상태 정렬·관찰(기존 ProgramPlayer 파사드) -----------------------
    def _adapter_actual_state(self):
        fn = getattr(self.adapter, "status", None)
        if not callable(fn):
            return None
        try:
            st = fn()
        except Exception:
            return None
        if not isinstance(st, dict):
            return None
        mode = str(st.get("mode") or "")
        if mode == "play":
            return State.ON_AIR
        if mode == "pause":
            return State.PAUSED
        if mode == "end-hold":
            return State.HOLD
        if mode == "standby":
            return State.PREVIEW_READY
        if mode == "stop":
            return State.PREVIEW_READY if st.get("pvw_ready") else State.IDLE
        return None

    @staticmethod
    def _plan_state_path(start, target):
        if start is target:
            return []
        queue = deque([(start, [])])
        seen = {start}
        while queue:
            st, path = queue.popleft()
            allowed = set(StateManager.allowed_commands(st))
            for cmd, tgt in COMMAND_TARGETS.items():
                if tgt is st or cmd not in allowed:
                    continue
                if tgt not in ALLOWED_TRANSITIONS.get(st, frozenset()):
                    continue
                if tgt is target:
                    return path + [cmd]
                if tgt not in seen:
                    seen.add(tgt)
                    queue.append((tgt, path + [cmd]))
        return None

    def _reconcile_from_adapter(self):
        """기존 플레이어의 실제 상태를 StateManager 상태로 비침습 동기화(시험 보조)."""
        actual = self._adapter_actual_state()
        if actual is None:
            return False
        sm = self.state_manager
        if sm.state is actual:
            return True
        path = self._plan_state_path(sm.state, actual)
        if not path:
            return False
        self._syncing = True
        try:
            for cmd in path:
                res = sm.submit({"command": cmd, "source": "playback_sync"})
                if not res.get("ok") and sm.state is not actual:
                    return False
            return sm.state is actual
        finally:
            self._syncing = False

    def _observe_legacy(self, command, ok, msg):
        """기존 ProgramPlayer 실행 뒤 읽기 전용으로 큐/타임라인/목록을 비춘다."""
        if not ok:
            return
        fn = getattr(self.adapter, "status", None)
        if not callable(fn):
            return
        try:
            st = fn()
        except Exception:
            return
        if not isinstance(st, dict):
            return
        try:
            self.cue_manager.sync_from_status(
                pvw_index=st.get("pvw_index"),
                pvw_ready=st.get("pvw_ready"),
                pvw_pending=st.get("pvw_pending"),
                pvw_error=st.get("pvw_error", ""))
            self.timeline.sync_from_status(st)
            cur = st.get("current")
            if isinstance(cur, int) and 0 <= cur < len(self.playlist):
                self.playlist.current = cur
        except Exception:
            pass

    # ---- 어댑터 도우미 --------------------------------------------------
    def _call_legacy(self, legacy_call):
        try:
            result = legacy_call()
        except Exception as exc:
            return False, f"프로그램 명령 실패: {exc}"
        if isinstance(result, tuple) and len(result) >= 2:
            return bool(result[0]), result[1]
        return bool(result), ""

    def _precheck_legacy(self, command):
        fn = getattr(self.adapter, "can_execute", None)
        if callable(fn):
            try:
                return bool(fn(command))
            except Exception:
                return True
        return True

    def _adapter_call(self, method, *args, **kwargs):
        fn = getattr(self.adapter, method, None)
        if not callable(fn):
            return False, f"adapter_missing_{method}"
        try:
            res = fn(*args, **kwargs)
        except Exception as exc:
            return False, f"adapter_error: {exc}"
        if isinstance(res, tuple) and len(res) >= 2:
            return bool(res[0]), res[1]
        return bool(res), ""

    def _confirm_adapter(self, method):
        fn = getattr(self.adapter, method, None)
        if callable(fn):
            try:
                return bool(fn())
            except Exception:
                return False
        # confirm 메서드가 없는 최소 어댑터는 mode 속성으로 판단
        mode = getattr(self.adapter, "mode", None)
        if method == "confirm_on_air":
            return mode == "play"
        if method == "confirm_stopped":
            return mode == "stop"
        return False

    def _adapter_is_synchronous(self):
        fn = getattr(self.adapter, "is_synchronous", None)
        if callable(fn):
            try:
                return bool(fn())
            except Exception:
                return False
        return isinstance(self.adapter, NullPlayoutAdapter)

    def _ensure_pgm_ownership(self, context):
        item_id = str(context.get("item_id") or "")
        request_id = str(context.get("request_id") or "")
        generation = context.get("generation")
        res_v = self.output_ownership.acquire(
            OutputChannel.PGM_VIDEO, self.consumer_id, engine="playout",
            item_id=item_id, request_id=request_id, generation=generation)
        res_a = self.output_ownership.acquire(
            OutputChannel.PGM_AUDIO, self.consumer_id, engine="playout",
            item_id=item_id, request_id=request_id, generation=generation)
        ok = bool(res_v.get("ok") and res_a.get("ok"))
        self._active_ownership_ok = ok
        return ok

    def _release_pgm_ownership(self, reason="released"):
        self.output_ownership.release(OutputChannel.PGM_VIDEO,
                                      self.consumer_id, reason=reason)
        self.output_ownership.release(OutputChannel.PGM_AUDIO,
                                      self.consumer_id, reason=reason)

    # ---- 내부 조회 ------------------------------------------------------
    def _recue_after_pgm(self, pgm_index):
        """PGM 이 새 항목으로 올라간 뒤 PVW 에 다음 항목을 다시 큐잉한다.

        PVW 는 PGM 과 같은 항목을 세우지 않는다(``_next_cue_index`` 는 다음
        항목만 고른다). 준비 중 예약은 새 토큰으로 이전 결과를 무효화한다.
        """
        nxt = self.playlist.wrap_next(pgm_index, self._loop_mode)
        if nxt is None or nxt == pgm_index:
            if self.cue_manager.pvw_index == pgm_index:
                self.cue_manager.clear(reason="promoted_to_pgm")
            return None
        if self.cue_manager.pvw_index == pgm_index:
            self.cue_manager.clear(reason="promoted_to_pgm")
        res = self.cue_manager.cue(
            nxt, current_pgm=pgm_index,
            pgm_playing=self._is_playing(), call_adapter=True)
        if res.get("ok") and res.get("status") == "pending" \
                and self._adapter_is_synchronous():
            self.cue_manager.mark_ready(nxt, token=res.get("token"))
        return res

    def _is_playing(self):
        fn = getattr(self.adapter, "confirm_on_air", None)
        if callable(fn):
            try:
                return bool(fn())
            except Exception:
                return False
        return getattr(self.adapter, "mode", None) == "play"

    def _next_cue_index(self):
        cur = self.playlist.current
        if cur < 0:
            return self.playlist.first_playable()
        return self.playlist.wrap_next(cur, self._loop_mode)

    def _index_from_item_id(self, item_id):
        if not item_id:
            return None
        for i, it in enumerate(self.playlist.items):
            if str(it.get("id") or "") == str(item_id) \
                    or str(it.get("path") or "") == str(item_id):
                return i
        try:
            idx = int(item_id)
        except (TypeError, ValueError):
            return None
        return idx if 0 <= idx < len(self.playlist) else None

    # ---- 스냅샷 ---------------------------------------------------------
    def snapshot(self, include_items=True, event_limit=None):
        with self.lock:
            owners = self.output_ownership.owners()
            pgm_owner = {ch: (owners.get(ch) or {}).get("consumer_id")
                         for ch in ("pgm_video", "pgm_audio")}
            pvw_owner = {ch: (owners.get(ch) or {}).get("consumer_id")
                         for ch in ("pvw_video", "pvw_audio")}
            sched = self.scheduler.snapshot(history_limit=0)
            return {
                "engine": "single",
                "phase": "phase3-playout",
                "phase4": PHASE4_MEDIA,
                "phase5": PHASE5_OUTPUT,
                "adapter": getattr(self.adapter, "name",
                                   type(self.adapter).__name__),
                "consumer_id": self.consumer_id,
                "state": self.state_manager.state.value,
                "generation": self.state_manager.generation,
                "playlist": self.playlist.snapshot(include_items=include_items),
                "cue": self.cue_manager.snapshot(),
                "transition": (self._last_transition.to_dict()
                               if self._last_transition is not None else None),
                "timeline": self.timeline.snapshot(),
                "loop_mode": self._loop_mode,
                "manual_hold": bool(self._manual_hold),
                "ownership": {"pgm": pgm_owner, "pvw": pvw_owner},
                "scheduler": {
                    "pending_count": sched.get("pending_count", 0),
                    "next_due": sched.get("next_due"),
                    "thread_running": sched.get("thread_running", False),
                },
                "last_command": (dict(self._last_command)
                                 if self._last_command else None),
                "counters": dict(self._counters),
                "media": self._media_snapshot(),
                "output": self._output_snapshot(),
                "hardware": HARDWARE_REQUIRED_NOTE,
            }

    def summary(self):
        """``/api/os/status`` 용 경량 요약."""
        return self.snapshot(include_items=False)

    def history(self, limit=20):
        with self.lock:
            items = [dict(h) for h in self._legacy_history]
        return items[-int(limit):] if limit else []

    # ---- 이벤트 ---------------------------------------------------------
    def _publish(self, event, state, fields=None):
        if self.event_bus is None:
            return None
        data = dict(fields or {})
        item_id = str(data.pop("item_id", "") or "")
        return self.event_bus.publish(
            event, engine="playback", state=state, item_id=item_id, **data)

    def _publish_legacy_fallback(self, command, reason):
        self._publish(EVENT_PLAYOUT_LEGACY_FALLBACK, "fallback",
                      {"command": command, "reason": reason})


__all__ = [
    "PlayoutEngine",
    "NullPlayoutAdapter",
    "EVENT_PLAYOUT_STARTED",
    "EVENT_PLAYOUT_TRANSITION_APPLIED",
    "EVENT_PLAYOUT_LEGACY_FALLBACK",
    "EVENT_PLAYOUT_MEDIA_PREPARED",
    "EVENT_PLAYOUT_MEDIA_FAILED",
    "EVENT_PLAYOUT_OUTPUT_STARTED",
    "EVENT_PLAYOUT_OUTPUT_FAILED",
    "PHASE4_MEDIA",
    "PHASE5_OUTPUT",
    "HARDWARE_REQUIRED_NOTE",
]
