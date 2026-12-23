"""Broadcast OS State Manager — 중앙 방송 상태 관리자 (Phase 2).

핵심 불변 원칙 — 7단계 단방향 제어 흐름
---------------------------------------
UI·API 는 Playout Engine·Audio/Video Pipeline·Output Controller·SDI 를 직접
호출하지 않는다. 모든 명령은 반드시 아래의 단방향 흐름으로만 내려간다::

    사용자 명령
        ↓
    State Manager
        ↓
    명령 유효성 확인
        ↓
    Playout Engine
        ↓
    Audio / Video Pipeline
        ↓
    Output Controller
        ↓
    SDI

즉 State Manager 가 명령 유효성(요청 ID·세대 번호·상태 전이·자원/권한)을 먼저
검증한 뒤에만 하위 엔진(``executor`` 콜백)에 명령을 넘긴다. 하위 엔진은
State Manager 를 거치지 않고 상태를 바꾸지 않는다.

상태와 전이
-----------
기본 8개 상태: ``IDLE``, ``PREPARING``, ``PREVIEW_READY``, ``ON_AIR``,
``PAUSED``, ``HOLD``, ``STOPPING``, ``ERROR``.
``ALLOWED_TRANSITIONS`` 표에 없는 전이는 거부된다(동일 상태 유지는 전이가 아님).

버튼 클릭만으로 ``ON_AIR`` 로 바뀌지 않는다
--------------------------------------------
``TAKE``·``PLAY``·``RESUME`` 등 ``ON_AIR`` 를 대상으로 하는 명령은 버튼(요청)
만으로 상태를 바꾸지 않는다. 실행 콜백(```executor````)이 성공해도, 실제 출력
확인 콜백(```confirm_output````)이 통과한 경우에만 ``ON_AIR`` 로 전이한다.
확인 콜백이 없거나 거짓/예외를 내면 ``ON_AIR`` 전이는 차단되고 이전 상태가
유지된다(fail-closed).

마찬가지로 ``STOP`` 은 ``STOPPING`` 에서 끝나지 않는다. 오디오·영상 출력 정리까지
``confirm_output`` 이 확인해 주어야 ``IDLE`` 로 완료된다.

명령 파이프라인 8단계
--------------------
1. 수신(receive) — 명령 페이로드 정규화, request_id 생성
2. ID/세대 확인(validate_id_generation) — 중복 request_id·낡은 세대 무시
3. 상태 검증(validate_state) — 상태 전이 표·상태별 허용 명령 검사
4. 자원/권한 확인(check_resources) — source 허용 목록·자원 가드 콜백
5. 기존 작업 정리(cleanup_existing) — 이전 작업 정리 콜백
6. 새 작업 실행(execute_command) — 하위 엔진(Playout 등) 실행 콜백
7. 실제 출력 확인(confirm_output) — ON_AIR/정지 완료 시 필수 확인
8. 이벤트 발행(publish_event) — STATE_CHANGED / 결과 이벤트(단조 시각)

명령 페이로드(스키마): ``command``, ``source``, ``item_id``,
``request_id``, ``generation``(별칭 ``epoch``).
이벤트 페이로드(스키마): ``event``, ``engine``, ``state``, ``item_id``,
``timestamp``(``time.monotonic()`` 단조 시계, 월클락 금지; 표시용 ``iso_time`` 별도).
"""
from __future__ import annotations

import threading
import time
import uuid
from collections import OrderedDict, deque
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum

from .event_bus import (
    EVENT_COMMAND_COMPLETED,
    EVENT_COMMAND_FAILED,
    EVENT_COMMAND_IGNORED,
    EVENT_COMMAND_RECEIVED,
    EVENT_COMMAND_REJECTED,
    EVENT_STATE_CHANGED,
    EventBus,
)


class State(str, Enum):
    """방송 상태 8종."""

    IDLE = "IDLE"
    PREPARING = "PREPARING"
    PREVIEW_READY = "PREVIEW_READY"
    ON_AIR = "ON_AIR"
    PAUSED = "PAUSED"
    HOLD = "HOLD"
    STOPPING = "STOPPING"
    ERROR = "ERROR"


# 허용된 상태 전이 테이블 (동일 상태 유지는 전이로 보지 않는다)
ALLOWED_TRANSITIONS = {
    State.IDLE: frozenset({State.PREPARING, State.ERROR}),
    State.PREPARING: frozenset({State.PREVIEW_READY, State.IDLE,
                                State.STOPPING, State.ERROR}),
    State.PREVIEW_READY: frozenset({State.PREPARING, State.ON_AIR,
                                    State.IDLE, State.STOPPING, State.ERROR}),
    State.ON_AIR: frozenset({State.PAUSED, State.HOLD, State.PREVIEW_READY,
                             State.STOPPING, State.ERROR}),
    State.PAUSED: frozenset({State.ON_AIR, State.STOPPING, State.ERROR}),
    State.HOLD: frozenset({State.PREVIEW_READY, State.ON_AIR,
                           State.STOPPING, State.IDLE, State.ERROR}),
    State.STOPPING: frozenset({State.IDLE, State.ERROR}),
    State.ERROR: frozenset({State.IDLE, State.PREPARING}),
}

# 명령 이름 → 목표 상태
COMMAND_TARGETS = {
    "LOAD": State.PREPARING,
    "PREPARE": State.PREPARING,
    "READY": State.PREVIEW_READY,
    "PVW_READY": State.PREVIEW_READY,
    "PVW": State.PREVIEW_READY,
    "CUE": State.PREVIEW_READY,
    "TAKE": State.ON_AIR,
    "PLAY": State.ON_AIR,
    "RESUME": State.ON_AIR,
    "PAUSE": State.PAUSED,
    "HOLD": State.HOLD,
    "STOP": State.STOPPING,
    "RESET": State.IDLE,
    "ERROR": State.ERROR,
    "FAULT": State.ERROR,
}

# 상태가 바뀌지 않아도 허용하는 명령(예: ON_AIR 중 다음 항목 TAKE 전환)
SAME_STATE_COMMANDS = {
    State.IDLE: frozenset({"RESET"}),
    State.PREPARING: frozenset({"LOAD", "PREPARE"}),
    State.PREVIEW_READY: frozenset({"READY", "PVW_READY", "PVW", "CUE"}),
    State.ON_AIR: frozenset({"TAKE", "PLAY", "RESUME"}),
    State.PAUSED: frozenset(),
    State.HOLD: frozenset({"HOLD"}),
    State.STOPPING: frozenset({"STOP"}),
    State.ERROR: frozenset({"ERROR", "FAULT"}),
}

PIPELINE_STEPS = (
    "receive",
    "validate_id_generation",
    "validate_state",
    "check_resources",
    "cleanup_existing",
    "execute_command",
    "confirm_output",
    "publish_event",
)

# 실제 출력 확인이 반드시 필요한 목표 상태
CONFIRM_REQUIRED_STATES = frozenset({State.ON_AIR})

_MAX_SEEN_REQUESTS = 1024
_MAX_HISTORY = 64


@dataclass(frozen=True)
class Command:
    """명령 페이로드. ``epoch`` 는 ``generation`` 의 별칭이다."""

    command: str
    source: str = ""
    item_id: str = ""
    request_id: str = ""
    generation: int | None = None

    def to_dict(self):
        return {
            "command": self.command,
            "source": self.source,
            "item_id": self.item_id,
            "request_id": self.request_id,
            "generation": self.generation,
            "epoch": self.generation,
        }


def _iso_now():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def _as_bool_reason(result, default_reason="failed"):
    """콜백 결과(bool/tuple/dict/None)를 (ok, reason) 로 정규화.

    ``None`` 은 실패로 본다(확인 콜백의 fail-closed).
    """
    if result is None:
        return False, default_reason
    if isinstance(result, dict):
        ok = bool(result.get("ok", False))
        reason = result.get("reason") or result.get("message") or ""
        return ok, str(reason)
    if isinstance(result, tuple):
        ok = bool(result[0]) if result else False
        reason = str(result[1]) if len(result) > 1 and result[1] else ""
        return ok, reason
    return bool(result), ""


def _as_run_result(result):
    """실행·정리 콜백 결과를 (ok, reason) 로 정규화. ``None`` 은 성공."""
    if result is None:
        return True, ""
    if isinstance(result, dict):
        ok = bool(result.get("ok", True))
        reason = result.get("reason") or result.get("message") or ""
        return ok, str(reason)
    if isinstance(result, tuple):
        ok = bool(result[0]) if result else False
        reason = str(result[1]) if len(result) > 1 and result[1] else ""
        return ok, reason
    return bool(result), ""


class StateManager:
    """스레드 안전한 중앙 상태 관리자.

    Parameters
    ----------
    event_bus : EventBus | None
        공유 이벤트 버스. 없으면 자체 버스를 만든다.
    executor : callable(context) -> bool|None
        새 작업을 하위 엔진(Playout Engine 등)에 넘기는 콜백. context 는
        ``command``, ``request_id``, ``generation``, ``previous_state``,
        ``target_state`` 등을 담은 dict.
    confirm_output : callable(context) -> bool | (bool, reason) | dict | None
        실제 출력(또는 정지 완료)을 확인하는 콜백. **없거나 실패하면
        ``ON_AIR`` 전이와 정지 완료가 차단된다.**
    cleanup : callable(context) -> bool|None
        기존 작업 정리 콜백(이전 재생 정지·버퍼 비우기 등).
    resource_check : callable(context) -> bool | (bool, reason) | dict
        자원/권한 확인 콜백(ResourceManager 가드 등).
    allowed_sources : iterable[str] | None
        허용 source 목록. 지정하면 목록 밖의 source 는 거부한다.
    """

    def __init__(self, event_bus=None, *, executor=None, confirm_output=None,
                 cleanup=None, resource_check=None, allowed_sources=None,
                 seen_request_limit=_MAX_SEEN_REQUESTS):
        self.event_bus = event_bus if event_bus is not None else EventBus()
        self._lock = threading.RLock()
        self._state = State.IDLE
        self._previous_state = None
        self._generation = 0
        self._active_request_id = ""
        self._item_id = ""
        self._last_error = ""
        self._last_result = None
        self._transition_count = 0
        self._updated_at = time.monotonic()
        self._updated_iso = _iso_now()
        self._counters = {
            "accepted": 0,
            "rejected": 0,
            "ignored_stale": 0,
            "ignored_duplicate": 0,
            "failed": 0,
            "confirmed": 0,
        }
        self._seen_requests = OrderedDict()
        self._seen_limit = max(1, int(seen_request_limit))
        self._history = deque(maxlen=_MAX_HISTORY)

        self._executor = executor
        self._confirm_output = confirm_output
        self._cleanup = cleanup
        self._resource_check = resource_check
        self._allowed_sources = (None if allowed_sources is None
                                 else frozenset(str(s) for s in allowed_sources))

    # ---- 설정 -----------------------------------------------------------
    def configure(self, **callbacks):
        """콜백을 나중에 등록/교체한다 (executor, confirm_output, cleanup, resource_check, allowed_sources)."""
        with self._lock:
            for name in ("executor", "confirm_output", "cleanup", "resource_check"):
                if name in callbacks:
                    fn = callbacks[name]
                    if fn is not None and not callable(fn):
                        raise TypeError(f"{name} must be callable or None")
                    setattr(self, "_" + name, fn)
            if "allowed_sources" in callbacks:
                src = callbacks["allowed_sources"]
                self._allowed_sources = (None if src is None
                                         else frozenset(str(s) for s in src))

    # ---- 상태 표 조회 ---------------------------------------------------
    @staticmethod
    def can_transition(current, target):
        """``current`` → ``target`` 전이가 허용되는지. 동일 상태는 True(전이 없음)."""
        current = State(current)
        target = State(target)
        if current is target:
            return True
        return target in ALLOWED_TRANSITIONS.get(current, frozenset())

    @staticmethod
    def allowed_commands(state=None):
        """해당 상태에서 허용되는 명령 이름 목록."""
        s = State(state) if state is not None else None
        if s is None:
            out = {}
            for st in State:
                out[st.value] = StateManager.allowed_commands(st)
            return out
        result = []
        same = SAME_STATE_COMMANDS.get(s, frozenset())
        for name, target in COMMAND_TARGETS.items():
            if target is s:
                if name in same:
                    result.append(name)
            elif target in ALLOWED_TRANSITIONS.get(s, frozenset()):
                result.append(name)
        return result

    @property
    def state(self):
        with self._lock:
            return self._state

    @property
    def generation(self):
        with self._lock:
            return self._generation

    # ---- 명령 처리 ------------------------------------------------------
    def submit(self, raw):
        """명령을 8단계 파이프라인으로 처리하고 결과 dict 를 돌려준다.

        ``raw`` 는 :class:`Command` 또는 dict
        (``command``, ``source``, ``item_id``, ``request_id``, ``generation``/``epoch``).
        """
        with self._lock:
            return self._process(raw)

    # 별칭
    def command(self, raw):
        return self.submit(raw)

    def _process(self, raw):
        steps = []

        # 1) 수신 ----------------------------------------------------------
        steps.append("receive")
        parsed = self._parse_command(raw)
        if parsed is None:
            return self._reject("", "", "invalid_command", steps,
                                publish_event=False)
        cmd_name, source, item_id, request_id, gen_in = parsed
        request_id = request_id or uuid.uuid4().hex
        cmd_obj = Command(command=cmd_name, source=source, item_id=item_id,
                          request_id=request_id, generation=gen_in)
        self._publish(
            EVENT_COMMAND_RECEIVED, self._state.value,
            item_id=item_id, request_id=request_id,
            generation=self._generation, command=cmd_name, source=source,
        )

        # 2) ID/세대 확인 ---------------------------------------------------
        steps.append("validate_id_generation")
        if cmd_name not in COMMAND_TARGETS:
            return self._reject(cmd_name, request_id, "unknown_command", steps,
                                item_id=item_id, generation=gen_in)
        if request_id in self._seen_requests:
            self._counters["ignored_duplicate"] += 1
            self._publish(EVENT_COMMAND_IGNORED, self._state.value,
                          item_id=item_id, request_id=request_id,
                          generation=self._generation, command=cmd_name,
                          reason="duplicate_request_id")
            return self._make_result(
                False, "ignored_duplicate", "duplicate_request_id",
                request_id, self._generation, cmd_name, steps, item_id=item_id,
            )
        if gen_in is not None:
            try:
                gen_int = int(gen_in)
            except (TypeError, ValueError):
                return self._reject(cmd_name, request_id, "invalid_generation",
                                    steps, item_id=item_id)
            if gen_int < self._generation:
                self._counters["ignored_stale"] += 1
                self._publish(EVENT_COMMAND_IGNORED, self._state.value,
                              item_id=item_id, request_id=request_id,
                              generation=self._generation, command=cmd_name,
                              reason="stale_generation")
                return self._make_result(
                    False, "ignored_stale", "stale_generation", request_id,
                    self._generation, cmd_name, steps, item_id=item_id,
                )
            if gen_int > self._generation:
                return self._reject(cmd_name, request_id, "generation_ahead",
                                    steps, item_id=item_id, generation=gen_int)
        # 처리한 요청 ID 는 중복 방지를 위해 기억한다(크기 제한)
        self._seen_requests[request_id] = True
        while len(self._seen_requests) > self._seen_limit:
            self._seen_requests.popitem(last=False)

        # 3) 상태 검증 -----------------------------------------------------
        steps.append("validate_state")
        target = COMMAND_TARGETS[cmd_name]
        current = self._state
        if cmd_name not in self.allowed_commands(current):
            return self._reject(cmd_name, request_id, "invalid_state_transition",
                                steps, item_id=item_id, generation=gen_in,
                                from_state=current.value, to_state=target.value)
        if not self.can_transition(current, target):
            return self._reject(cmd_name, request_id, "invalid_state_transition",
                                steps, item_id=item_id, generation=gen_in,
                                from_state=current.value, to_state=target.value)

        # 4) 자원/권한 확인 ------------------------------------------------
        steps.append("check_resources")
        if self._allowed_sources is not None and source not in self._allowed_sources:
            return self._reject(cmd_name, request_id, "source_not_allowed",
                                steps, item_id=item_id, generation=gen_in)
        new_generation = self._generation + 1
        context = {
            "command": cmd_obj,
            "command_name": cmd_name,
            "source": source,
            "item_id": item_id,
            "request_id": request_id,
            "generation": new_generation,
            "previous_state": current,
            "target_state": target,
        }
        if self._resource_check is not None:
            try:
                ok, reason = _as_run_result(self._resource_check(dict(context)))
            except Exception as exc:
                return self._reject(cmd_name, request_id,
                                    f"resource_check_error: {exc}", steps,
                                    item_id=item_id, generation=gen_in)
            if not ok:
                return self._reject(cmd_name, request_id,
                                    reason or "resource_denied", steps,
                                    item_id=item_id, generation=gen_in)

        # 여기부터 접수된 명령: 세대를 올려 이전 비동기 작업 결과를 무효화한다
        self._generation = new_generation
        self._active_request_id = request_id
        if item_id:
            self._item_id = item_id
        self._counters["accepted"] += 1

        # 5) 기존 작업 정리 ------------------------------------------------
        steps.append("cleanup_existing")
        if self._cleanup is not None:
            try:
                ok, reason = _as_run_result(self._cleanup(dict(context)))
            except Exception as exc:
                return self._fail(cmd_name, request_id, f"cleanup_error: {exc}",
                                  steps, item_id=item_id)
            if not ok:
                return self._fail(cmd_name, request_id,
                                  reason or "cleanup_failed", steps,
                                  item_id=item_id)

        # 6) 새 작업 실행 --------------------------------------------------
        steps.append("execute_command")
        if self._executor is not None:
            try:
                result = self._executor(dict(context))
                ok, reason = _as_run_result(result)
            except Exception as exc:
                return self._fail(cmd_name, request_id,
                                  f"executor_error: {exc}", steps,
                                  item_id=item_id)
            if isinstance(result, dict):
                context["execution_detail"] = dict(result)
            if not ok:
                return self._fail(cmd_name, request_id,
                                  reason or "execution_failed", steps,
                                  item_id=item_id)

        # 7) 실제 출력 확인 -------------------------------------------------
        confirm_reason = ""
        if target is State.ON_AIR:
            steps.append("confirm_output")
            ok, confirm_reason = self._run_confirm(context)
            if not ok:
                self._counters["failed"] += 1
                self._last_error = confirm_reason
                self._last_result = self._make_result(
                    False, "failed", confirm_reason, request_id, new_generation,
                    cmd_name, steps, item_id=item_id, extra={"unconfirmed_state": target.value})
                self._publish(EVENT_COMMAND_FAILED, self._state.value,
                              item_id=item_id, request_id=request_id,
                              generation=new_generation, command=cmd_name,
                              reason=confirm_reason, step="confirm_output")
                return dict(self._last_result)
            self._counters["confirmed"] += 1
            self._transition(target, cmd_name, request_id, new_generation,
                             item_id, steps)
        elif target is State.STOPPING:
            # STOP: STOPPING 으로 들어간 뒤, 출력 정리까지 확인되어야 IDLE 로 완료
            self._transition(State.STOPPING, cmd_name, request_id,
                             new_generation, item_id, steps)
            steps.append("confirm_output")
            stop_ctx = dict(context)
            stop_ctx["target_state"] = State.IDLE
            stop_ctx["mode"] = "stop_complete"
            ok, confirm_reason = self._run_confirm(
                stop_ctx, default_reason="stop_not_confirmed")
            if not ok:
                self._counters["failed"] += 1
                self._last_error = confirm_reason or "stop_not_confirmed"
                self._last_result = self._make_result(
                    False, "failed", self._last_error, request_id,
                    new_generation, cmd_name, steps, item_id=item_id,
                    extra={"pending_state": State.STOPPING.value})
                self._publish(EVENT_COMMAND_FAILED, self._state.value,
                              item_id=item_id, request_id=request_id,
                              generation=new_generation, command=cmd_name,
                              reason=self._last_error, step="confirm_output")
                return dict(self._last_result)
            self._counters["confirmed"] += 1
            self._transition(State.IDLE, cmd_name, request_id, new_generation,
                             item_id, steps)
        else:
            # ON_AIR·STOP 이외의 전이는 논리 확인 단계만 거친다(콜백 불필요)
            steps.append("confirm_output")
            if target is not current:
                self._transition(target, cmd_name, request_id, new_generation,
                                 item_id, steps)

        # 8) 이벤트 발행 ----------------------------------------------------
        steps.append("publish_event")
        self._publish(EVENT_COMMAND_COMPLETED, self._state.value,
                      item_id=item_id, request_id=request_id,
                      generation=new_generation, command=cmd_name,
                      source=source)
        self._last_result = self._make_result(
            True, "accepted", "", request_id, new_generation, cmd_name, steps,
            item_id=item_id)
        self._last_result["steps"] = list(steps)
        self._last_result["state"] = self._state.value
        self._last_result["generation"] = self._generation
        self._last_result["request_id"] = request_id
        return dict(self._last_result)

    # ---- 내부 도우미 -----------------------------------------------------
    @staticmethod
    def _parse_command(raw):
        if isinstance(raw, Command):
            name = raw.command
            source = raw.source
            item_id = raw.item_id
            request_id = raw.request_id
            gen = raw.generation
        elif isinstance(raw, dict):
            name = raw.get("command")
            source = raw.get("source", "") or ""
            item_id = raw.get("item_id", "") or ""
            request_id = raw.get("request_id", "") or ""
            gen = raw.get("generation", raw.get("epoch"))
        else:
            return None
        if not isinstance(name, str) or not name.strip():
            return None
        return (name.strip().upper(), str(source), str(item_id),
                str(request_id), gen)

    def _run_confirm(self, context, default_reason="output_not_confirmed"):
        if self._confirm_output is None:
            return False, default_reason
        try:
            result = self._confirm_output(dict(context))
        except Exception as exc:
            return False, f"confirm_error: {exc}"
        ok, reason = _as_bool_reason(result, default_reason)
        if not ok and not reason:
            reason = default_reason
        return ok, reason

    def _transition(self, target, command_name, request_id, generation,
                    item_id, steps):
        prev = self._state
        if target is prev:
            return
        if not self.can_transition(prev, target):
            raise RuntimeError(f"invalid transition {prev.value}->{target.value}")
        self._state = target
        self._previous_state = prev
        self._transition_count += 1
        now = time.monotonic()
        self._updated_at = now
        self._updated_iso = _iso_now()
        record = {
            "from": prev.value,
            "to": target.value,
            "command": command_name,
            "request_id": request_id,
            "generation": generation,
            "item_id": item_id,
            "timestamp": now,
            "step": steps[-1] if steps else "",
        }
        self._history.append(record)
        self._publish(EVENT_STATE_CHANGED, target.value, item_id=item_id,
                      request_id=request_id, generation=generation,
                      command=command_name, previous_state=prev.value,
                      timestamp=now)

    def _publish(self, event, state, **fields):
        if self.event_bus is None:
            return None
        fields.setdefault("engine", "core")
        return self.event_bus.publish(event, engine=fields.pop("engine"),
                                      state=state,
                                      item_id=fields.pop("item_id", ""),
                                      **fields)

    def _make_result(self, ok, status, reason, request_id, generation,
                     command_name, steps, item_id="", extra=None):
        result = {
            "ok": bool(ok),
            "status": status,
            "reason": reason,
            "request_id": request_id,
            "generation": generation,
            "state": self._state.value,
            "command": command_name,
            "item_id": item_id,
            "steps": list(steps),
        }
        if extra:
            result.update(extra)
        return result

    def _reject(self, cmd_name, request_id, reason, steps, item_id="",
                generation=None, from_state=None, to_state=None,
                publish_event=True):
        self._counters["rejected"] += 1
        if to_state or from_state:
            self._last_error = reason
        extra = {}
        if from_state:
            extra["from_state"] = from_state
        if to_state:
            extra["to_state"] = to_state
        result = self._make_result(False, "rejected", reason, request_id,
                                   self._generation, cmd_name, steps,
                                   item_id=item_id, extra=extra)
        self._last_result = dict(result)
        if publish_event:
            self._publish(EVENT_COMMAND_REJECTED, self._state.value,
                          item_id=item_id, request_id=request_id,
                          generation=self._generation, command=cmd_name,
                          reason=reason,
                          step=steps[-1] if steps else "")
        return result

    def _fail(self, cmd_name, request_id, reason, steps, item_id=""):
        """실행/정리 실패 → 가능하면 ERROR 상태로 전이한다."""
        self._counters["failed"] += 1
        self._last_error = reason
        if self._state is not State.ERROR and self.can_transition(
                self._state, State.ERROR):
            self._transition(State.ERROR, cmd_name, request_id,
                             self._generation, item_id, steps)
        self._last_result = self._make_result(
            False, "failed", reason, request_id, self._generation, cmd_name,
            steps, item_id=item_id)
        self._publish(EVENT_COMMAND_FAILED, self._state.value,
                      item_id=item_id, request_id=request_id,
                      generation=self._generation, command=cmd_name,
                      reason=reason, step=steps[-1] if steps else "")
        return dict(self._last_result)

    # ---- 외부 오류·비동기 확인 ------------------------------------------
    def fail(self, reason="fault", item_id=""):
        """외부(장치·엔진) 오류를 ERROR 상태로 반영한다. 전이 불가하면 기록만 한다."""
        with self._lock:
            self._last_error = str(reason)
            steps = ["fail"]
            if self._state is not State.ERROR and self.can_transition(
                    self._state, State.ERROR):
                self._transition(State.ERROR, "FAULT", "", self._generation,
                                 item_id or self._item_id, steps)
            self._counters["failed"] += 1
            self._publish(EVENT_COMMAND_FAILED, self._state.value,
                          item_id=item_id or self._item_id, reason=self._last_error,
                          engine="core", command="FAULT")
            return self.snapshot()

    def is_current(self, request_id=None, generation=None):
        """비동기 작업의 늦은 결과를 받아도 되는지(현재 세대·요청인지) 확인.

        이전 세대의 늦은 작업 결과는 ``False`` 를 받아 폐기한다.
        """
        with self._lock:
            if generation is not None:
                try:
                    if int(generation) != self._generation:
                        return False
                except (TypeError, ValueError):
                    return False
            if request_id is not None and request_id != self._active_request_id:
                return False
            return True

    # ---- 스냅샷 ---------------------------------------------------------
    def snapshot(self):
        with self._lock:
            return {
                "state": self._state.value,
                "previous_state": (self._previous_state.value
                                   if self._previous_state is not None else None),
                "generation": self._generation,
                "epoch": self._generation,
                "active_request_id": self._active_request_id,
                "item_id": self._item_id,
                "last_error": self._last_error,
                "updated_at": self._updated_at,
                "updated_iso": self._updated_iso,
                "transition_count": self._transition_count,
                "counters": dict(self._counters),
                "last_result": (dict(self._last_result)
                                if self._last_result is not None else None),
                "history": [dict(r) for r in self._history],
                "allowed_commands": self.allowed_commands(self._state),
            }


__all__ = [
    "State",
    "StateManager",
    "Command",
    "ALLOWED_TRANSITIONS",
    "COMMAND_TARGETS",
    "SAME_STATE_COMMANDS",
    "PIPELINE_STEPS",
    "CONFIRM_REQUIRED_STATES",
]
