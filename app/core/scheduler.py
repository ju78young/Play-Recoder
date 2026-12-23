"""Broadcast OS Scheduler — Phase 3.

역할
----
방송 예약 작업(정해진 시각의 ``TAKE``/``PLAY``, 뉴스 큐시트 자동 진행 등)을
단조 시계(``time.monotonic()``) 기준으로 보관하고, 실행 시각이 되면
:class:`~app.core.state_manager.StateManager` 에 명령을 제출한다.

설계 규칙
---------
1. Scheduler 는 Playout Engine·Output Controller·SDI 를 직접 호출하지 않는다.
   명령은 반드시 ``StateManager.submit()`` 을 거쳐 상태 전이·자원 검증을
   통과해야 한다(7단계 단방향 제어 흐름).
2. 모든 예약에는 ``request_id`` 와 ``generation``(세대 토큰)이 붙는다.
   실행 직전 ``StateManager.is_current(generation=...)`` 로 낡은 예약을 확인해,
   이미 상태 세대가 바뀐 예약은 폐기한다(``stale_generation``).
3. 시각 계산은 ``time.monotonic()`` 만 쓴다. 월클락은 표시용으로도 여기서는
   쓰지 않는다(순서·지연 계산 금지).
4. 예약 취소(``cancel``)·일시정지(``pause``)·재개(``resume``)·전체 초기화
   (``reset``)를 지원하고, 콜백 예외는 격리해 다른 예약·발행자에게 전파하지
   않는다.
5. 스레드는 만들지 않는다. 주기 실행은 호출자(또는 시험)가 :meth:`tick` 을
   부르거나 :meth:`start` 로 선택적 감시 스레드를 켠다. 기본은 스레드 없음.

명령 페이로드(스키마): 위 :mod:`app.core.state_manager` 와 동일하게
``command``, ``source``, ``item_id``, ``request_id``, ``generation`` 을 넘긴다.
이벤트 페이로드는 EventBus 규칙(``event``, ``engine``, ``state``, ``item_id``,
``timestamp``)을 따른다.
"""
from __future__ import annotations

import threading
import time
import uuid
from collections import OrderedDict, deque

from .event_bus import EventBus

# Scheduler 이벤트 이름
EVENT_TASK_SCHEDULED = "SCHEDULER_TASK_SCHEDULED"
EVENT_TASK_FIRED = "SCHEDULER_TASK_FIRED"
EVENT_TASK_SKIPPED = "SCHEDULER_TASK_SKIPPED"
EVENT_TASK_CANCELLED = "SCHEDULER_TASK_CANCELLED"
EVENT_TASK_PAUSED = "SCHEDULER_TASK_PAUSED"
EVENT_TASK_RESUMED = "SCHEDULER_TASK_RESUMED"
EVENT_TASK_FAILED = "SCHEDULER_TASK_FAILED"
EVENT_TASK_COMPLETED = "SCHEDULER_TASK_COMPLETED"

_MAX_HISTORY = 64


class ScheduledTask:
    """예약 작업 한 건의 상태."""

    __slots__ = (
        "task_id", "command", "callback", "payload", "due_at", "interval",
        "generation", "request_id", "auto_request_id", "source", "metadata",
        "seq", "epoch", "paused", "cancelled", "paused_at", "remaining",
        "created_at", "fired_count", "last_fired_at", "last_result",
        "last_error",
    )

    def __init__(self, *, task_id, command, callback, payload, due_at,
                 interval, generation, request_id, auto_request_id, source,
                 metadata, seq, epoch, created_at):
        self.task_id = task_id
        self.command = command
        self.callback = callback
        self.payload = payload
        self.due_at = float(due_at)
        self.interval = interval
        self.generation = generation
        self.request_id = request_id
        self.auto_request_id = auto_request_id
        self.source = source
        self.metadata = dict(metadata or {})
        self.seq = seq
        self.epoch = epoch
        self.paused = False
        self.cancelled = False
        self.paused_at = None
        self.remaining = None
        self.created_at = float(created_at)
        self.fired_count = 0
        self.last_fired_at = None
        self.last_result = None
        self.last_error = ""

    @property
    def item_id(self):
        if self.command:
            return str(self.command.get("item_id") or "")
        return str(self.metadata.get("item_id") or "")

    def snapshot(self):
        return {
            "task_id": self.task_id,
            "command": dict(self.command) if self.command else None,
            "has_callback": self.callback is not None,
            "payload": dict(self.payload),
            "due_at": self.due_at,
            "interval": self.interval,
            "generation": self.generation,
            "request_id": self.request_id,
            "source": self.source,
            "metadata": dict(self.metadata),
            "seq": self.seq,
            "epoch": self.epoch,
            "paused": self.paused,
            "cancelled": self.cancelled,
            "remaining": self.remaining,
            "item_id": self.item_id,
            "created_at": self.created_at,
            "fired_count": self.fired_count,
            "last_fired_at": self.last_fired_at,
            "last_result": self.last_result,
            "last_error": self.last_error,
        }


class Scheduler:
    """단조 시계 기반 경량 방송 예약 스케줄러."""

    def __init__(self, event_bus=None, state_manager=None, *, clock=None,
                 history_limit=_MAX_HISTORY):
        self.event_bus = event_bus if event_bus is not None else EventBus()
        self.state_manager = state_manager
        self._clock = clock if callable(clock) else time.monotonic
        self._lock = threading.RLock()
        self._tasks = OrderedDict()
        self._seq = 0
        self._generation = 0       # 스케줄러 자체 세대 토큰
        self._history = deque(maxlen=max(1, int(history_limit)))
        self._counters = {
            "scheduled": 0,
            "fired": 0,
            "skipped": 0,
            "failed": 0,
            "cancelled": 0,
            "paused": 0,
            "resumed": 0,
            "completed": 0,
        }
        self._thread = None
        self._thread_stop = None
        self._poll_interval = 0.05

    # ---- 시계·세대 -------------------------------------------------------
    def now(self):
        """현재 단조 시각(주입된 clock 우선)."""
        return float(self._clock())

    @property
    def generation(self):
        with self._lock:
            return self._generation

    def set_state_manager(self, state_manager):
        with self._lock:
            self.state_manager = state_manager

    # ---- 예약 -----------------------------------------------------------
    def schedule(self, command=None, *, due_at=None, delay=None,
                 request_id=None, generation=None, task_id=None,
                 interval=None, callback=None, payload=None, metadata=None,
                 source="scheduler"):
        """예약 작업을 등록하고 ``task_id`` 를 돌려준다.

        ``command`` (dict) 또는 ``callback`` 중 하나 이상 필요.
        ``due_at``(단조 시각)을 주지 않으면 ``now() + delay`` 로 계산한다.
        ``generation`` 을 생략하면 지금 StateManager 세대를 붙인다.
        """
        if command is None and callback is None:
            raise ValueError("command 또는 callback 이 필요합니다.")
        if callback is not None and not callable(callback):
            raise TypeError("callback must be callable")
        if command is not None and not isinstance(command, dict):
            raise TypeError("command must be a dict")
        if command is not None:
            command = {"command": str(command.get("command") or "").upper(),
                       **{k: v for k, v in command.items() if k != "command"}}
        if interval is not None:
            interval = float(interval)
            if interval <= 0:
                raise ValueError("interval must be > 0")
        now = self.now()
        if due_at is None:
            due_at = now + max(0.0, float(delay or 0))
        with self._lock:
            self._seq += 1
            seq = self._seq
            tid = str(task_id or f"sched-{seq}-{uuid.uuid4().hex[:8]}")
            if tid in self._tasks:
                tid = f"{tid}-{seq}"
            auto_rid = not bool(request_id)
            rid = str(request_id or uuid.uuid4().hex)
            gen = generation
            if gen is None and self.state_manager is not None:
                try:
                    gen = self.state_manager.generation
                except Exception:
                    gen = None
            task = ScheduledTask(
                task_id=tid, command=command, callback=callback,
                payload=payload or {}, due_at=due_at, interval=interval,
                generation=gen, request_id=rid, auto_request_id=auto_rid,
                source=str(source or "scheduler"), metadata=metadata,
                seq=seq, epoch=self._generation, created_at=now,
            )
            self._tasks[tid] = task
            self._counters["scheduled"] += 1
            self._record("scheduled", task)
            self._publish(EVENT_TASK_SCHEDULED, "pending", task,
                          request_id=rid, generation=gen)
            return tid

    def schedule_in(self, delay, command=None, **kwargs):
        return self.schedule(command, delay=delay, **kwargs)

    def schedule_at(self, due_at, command=None, **kwargs):
        return self.schedule(command, due_at=due_at, **kwargs)

    def cancel(self, task_id):
        """예약 한 건을 취소한다. 이미 없거나 취소됐으면 False."""
        with self._lock:
            task = self._tasks.get(str(task_id))
            if task is None or task.cancelled:
                return False
            task.cancelled = True
            self._tasks.pop(task.task_id, None)
            self._counters["cancelled"] += 1
            self._record("cancelled", task)
            self._publish(EVENT_TASK_CANCELLED, "cancelled", task,
                          request_id=task.request_id,
                          generation=task.generation)
            return True

    def cancel_all(self):
        """등록된 모든 예약을 취소하고 세대를 올린다(늦게 도착한 예약 무효화)."""
        with self._lock:
            n = 0
            for task in list(self._tasks.values()):
                if not task.cancelled:
                    task.cancelled = True
                    n += 1
                    self._record("cancelled", task)
                    self._publish(EVENT_TASK_CANCELLED, "cancelled", task,
                                  request_id=task.request_id,
                                  generation=task.generation)
            self._tasks.clear()
            self._counters["cancelled"] += n
            self._generation += 1
            return n

    def reset(self):
        """전체 초기화(취소 + 세대 증가). ``cancel_all`` 과 같다."""
        return self.cancel_all()

    def pause(self, task_id=None):
        """예약 하나(task_id) 또는 전체(task_id=None)를 일시정지한다."""
        with self._lock:
            now = self.now()
            targets = ([self._tasks.get(str(task_id))]
                       if task_id is not None else list(self._tasks.values()))
            n = 0
            for task in targets:
                if task is None or task.paused or task.cancelled:
                    continue
                task.paused = True
                task.paused_at = now
                task.remaining = max(0.0, task.due_at - now)
                n += 1
                self._counters["paused"] += 1
                self._record("paused", task)
                self._publish(EVENT_TASK_PAUSED, "paused", task,
                              request_id=task.request_id,
                              generation=task.generation)
            return n

    def resume(self, task_id=None):
        """일시정지한 예약을 남은 시간 뒤로 다시 잡는다."""
        with self._lock:
            now = self.now()
            targets = ([self._tasks.get(str(task_id))]
                       if task_id is not None else list(self._tasks.values()))
            n = 0
            for task in targets:
                if task is None or not task.paused or task.cancelled:
                    continue
                remaining = float(task.remaining or 0.0)
                task.due_at = now + remaining
                task.paused = False
                task.paused_at = None
                task.remaining = None
                n += 1
                self._counters["resumed"] += 1
                self._record("resumed", task)
                self._publish(EVENT_TASK_RESUMED, "pending", task,
                              request_id=task.request_id,
                              generation=task.generation,
                              due_at=task.due_at)
            return n

    # ---- 실행 -----------------------------------------------------------
    def due(self, now=None):
        """지금 실행 시각이 된 예약 목록(스냅샷)을 오래된 순으로 돌려준다."""
        now = self.now() if now is None else float(now)
        with self._lock:
            items = [t for t in self._tasks.values()
                     if not t.paused and not t.cancelled
                     and t.due_at <= now]
            items.sort(key=lambda t: (t.due_at, t.seq))
            return [t.snapshot() for t in items]

    def next_due(self):
        with self._lock:
            times = [t.due_at for t in self._tasks.values()
                     if not t.paused and not t.cancelled]
            return min(times) if times else None

    def tick(self, now=None):
        """실행 시각이 된 예약을 처리하고 결과 목록을 돌려준다.

        - 낡은 세대(StateManager/스케줄러) 예약은 실행하지 않고 건너뛴다.
        - 명령 예약은 ``StateManager.submit`` 으로만 제출한다.
        - 콜백 예외는 격리해 기록·이벤트로 남기고 다음 예약을 계속 처리한다.
        """
        now = self.now() if now is None else float(now)
        results = []
        with self._lock:
            due_tasks = [t for t in self._tasks.values()
                         if not t.paused and not t.cancelled
                         and t.due_at <= now]
            due_tasks.sort(key=lambda t: (t.due_at, t.seq))
            # 잠금 아래에서 상태를 '처리 중'으로 표시하고, 콜백은 잠금 밖에서 부른다
            plans = []
            for task in due_tasks:
                if task.cancelled or task.paused:
                    continue
                if task.epoch != self._generation:
                    plans.append(("skip", task, "scheduler_epoch_changed"))
                    continue
                if not self._generation_current(task):
                    plans.append(("skip", task, "stale_generation"))
                    continue
                # 반복 예약은 다음 실행을 위해 잠시 빼 둔다(실행 중 재등록 방지)
                self._tasks.pop(task.task_id, None)
                plans.append(("run", task, ""))
        for mode, task, reason in plans:
            if mode == "skip":
                with self._lock:
                    self._counters["skipped"] += 1
                    task.last_result = {"skipped": True, "reason": reason}
                    self._tasks.pop(task.task_id, None)
                    self._record("skipped", task, reason=reason)
                    self._publish(EVENT_TASK_SKIPPED, "skipped", task,
                                  request_id=task.request_id,
                                  generation=task.generation, reason=reason)
                results.append({"task_id": task.task_id, "fired": False,
                                "skipped": True, "ok": False, "reason": reason,
                                "result": None})
                continue
            results.append(self._run_task(task, now))
        return results

    # tick 별칭(호출자 편의)
    run_due = tick

    def _generation_current(self, task):
        sm = self.state_manager
        if sm is None or task.generation is None:
            return True
        try:
            return bool(sm.is_current(generation=task.generation))
        except Exception:
            return False

    def _run_task(self, task, now):
        result_obj = None
        ok = True
        error = ""
        actual_now = self.now()
        try:
            if task.command is not None and self.state_manager is not None:
                raw = dict(task.command)
                raw["request_id"] = task.request_id
                if task.generation is not None:
                    raw["generation"] = task.generation
                raw.setdefault("source", task.source)
                result_obj = self.state_manager.submit(raw)
                ok = bool(result_obj.get("ok"))
                if not ok:
                    error = str(result_obj.get("reason") or "command_failed")
            if task.callback is not None:
                try:
                    if result_obj is not None:
                        cb_result = task.callback(task, result_obj)
                    else:
                        cb_result = task.callback(task)
                    if result_obj is None:
                        result_obj = cb_result
                except Exception as exc:  # 콜백 예외 격리
                    ok = False
                    error = f"callback_error: {exc}"
        except Exception as exc:  # 명령 제출 등 내부 예외도 격리
            ok = False
            error = f"schedule_error: {exc}"

        with self._lock:
            task.fired_count += 1
            task.last_fired_at = actual_now
            task.last_error = error
            task.last_result = (dict(result_obj)
                                if isinstance(result_obj, dict)
                                else result_obj)
            if ok:
                self._counters["fired"] += 1
            else:
                self._counters["failed"] += 1
            self._record("fired" if ok else "failed", task, reason=error)
            self._publish(EVENT_TASK_FIRED if ok else EVENT_TASK_FAILED,
                          "fired" if ok else "failed", task,
                          request_id=task.request_id,
                          generation=task.generation,
                          ok=ok, reason=error)
            if task.interval is not None and not task.cancelled \
                    and task.epoch == self._generation:
                # 반복 예약: 다음 실행 예약(새 request_id·최신 세대)
                if task.auto_request_id:
                    task.request_id = uuid.uuid4().hex
                if self.state_manager is not None and task.generation is not None:
                    try:
                        task.generation = self.state_manager.generation
                    except Exception:
                        pass
                task.due_at = actual_now + task.interval
                task.paused = False
                task.remaining = None
                self._tasks[task.task_id] = task
            elif not task.cancelled:
                self._counters["completed"] += 1
                self._publish(EVENT_TASK_COMPLETED, "completed", task,
                              request_id=task.request_id,
                              generation=task.generation, ok=ok)
        return {"task_id": task.task_id, "fired": True, "skipped": False,
                "ok": ok, "reason": error, "result": result_obj}

    # ---- 선택적 감시 스레드 ---------------------------------------------
    def start(self, poll_interval=0.05):
        """선택적 감시 스레드를 켠다(기본은 꺼짐 — 호출자가 tick 을 부른다)."""
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return False
            self._poll_interval = max(0.005, float(poll_interval))
            stop_evt = threading.Event()
            self._thread_stop = stop_evt

            def loop():
                while not stop_evt.is_set():
                    try:
                        self.tick()
                    except Exception:
                        pass
                    stop_evt.wait(self._poll_interval)

            th = threading.Thread(target=loop, name="broadcast-os-scheduler",
                                  daemon=True)
            self._thread = th
            th.start()
            return True

    def stop(self, timeout=2.0):
        """감시 스레드를 멈춘다. 예약 자체는 유지한다."""
        with self._lock:
            th = self._thread
            evt = self._thread_stop
            self._thread = None
            self._thread_stop = None
        if evt is not None:
            evt.set()
        if th is not None and th.is_alive():
            th.join(timeout=float(timeout))
        return th is not None

    # ---- 조회 -----------------------------------------------------------
    def pending(self, now=None):
        """등록된(재개/일시정지 포함) 예약 스냅샷을 마감 순으로 돌려준다."""
        with self._lock:
            tasks = sorted(self._tasks.values(),
                           key=lambda t: (t.paused, t.due_at, t.seq))
            return [t.snapshot() for t in tasks]

    def get(self, task_id):
        with self._lock:
            task = self._tasks.get(str(task_id))
            return task.snapshot() if task is not None else None

    def history(self, limit=None):
        with self._lock:
            items = [dict(h) for h in self._history]
        if limit is not None and limit >= 0:
            items = items[-int(limit):] if limit else []
        return items

    def snapshot(self, history_limit=10):
        with self._lock:
            pending = [t.snapshot() for t in sorted(
                self._tasks.values(), key=lambda t: (t.due_at, t.seq))]
            next_due = self.next_due()
            return {
                "generation": self._generation,
                "pending": pending,
                "pending_count": len(pending),
                "next_due": next_due,
                "counters": dict(self._counters),
                "history": self.history(limit=history_limit),
                "thread_running": bool(self._thread is not None
                                       and self._thread.is_alive()),
                "state_manager_attached": self.state_manager is not None,
                "timestamp": self.now(),
            }

    # ---- 내부 -----------------------------------------------------------
    def _record(self, kind, task, reason=""):
        self._history.append({
            "kind": kind,
            "task_id": task.task_id,
            "command": (task.command.get("command") if task.command else None),
            "item_id": task.item_id,
            "request_id": task.request_id,
            "generation": task.generation,
            "due_at": task.due_at,
            "reason": reason,
            "timestamp": self.now(),
        })

    def _publish(self, event, state, task, **fields):
        if self.event_bus is None:
            return None
        return self.event_bus.publish(
            event, engine="scheduler", state=state,
            item_id=task.item_id, timestamp=self.now(), **fields)


__all__ = [
    "Scheduler",
    "ScheduledTask",
    "EVENT_TASK_SCHEDULED",
    "EVENT_TASK_FIRED",
    "EVENT_TASK_SKIPPED",
    "EVENT_TASK_CANCELLED",
    "EVENT_TASK_PAUSED",
    "EVENT_TASK_RESUMED",
    "EVENT_TASK_FAILED",
    "EVENT_TASK_COMPLETED",
]
