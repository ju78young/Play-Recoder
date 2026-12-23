"""Scheduler 단위 시험 — 단조 시계·세대 토큰·취소/일시정지·콜백 예외 격리."""
import threading

from app.core.event_bus import EventBus
from app.core.scheduler import (
    EVENT_TASK_CANCELLED,
    EVENT_TASK_COMPLETED,
    EVENT_TASK_FAILED,
    EVENT_TASK_FIRED,
    EVENT_TASK_PAUSED,
    EVENT_TASK_RESUMED,
    EVENT_TASK_SCHEDULED,
    EVENT_TASK_SKIPPED,
    Scheduler,
)
from app.core.state_manager import State, StateManager


class FakeClock:
    def __init__(self, t=100.0):
        self.t = float(t)

    def __call__(self):
        return self.t

    def advance(self, delta):
        self.t += float(delta)
        return self.t


def test_schedule_and_tick_submits_command_to_state_manager():
    clock = FakeClock()
    bus = EventBus()
    sm = StateManager(bus, executor=lambda ctx: True,
                      confirm_output=lambda ctx: True)
    assert sm.submit({"command": "LOAD", "request_id": "l1",
                      "item_id": "clip_001"})["ok"]
    assert sm.submit({"command": "READY", "request_id": "r1"})["ok"]
    assert sm.state is State.PREVIEW_READY

    sched = Scheduler(bus, sm, clock=clock)
    tid = sched.schedule({"command": "PLAY", "item_id": "clip_001"}, delay=1.5)
    task = sched.get(tid)
    assert task["generation"] == sm.generation
    assert task["request_id"]
    assert task["item_id"] == "clip_001"
    assert sched.get(tid)["command"]["command"] == "PLAY"

    # 실행 시각 전에는 아무 일도 없다
    assert sched.tick() == []
    assert sm.state is State.PREVIEW_READY
    assert sched.snapshot()["pending_count"] == 1

    clock.advance(1.5)
    results = sched.tick()
    assert len(results) == 1
    assert results[0]["fired"] is True and results[0]["ok"] is True
    assert sm.state is State.ON_AIR
    last = sm.snapshot()["last_result"]
    assert last["command"] == "PLAY"
    assert last["request_id"] == task["request_id"]
    snap = sched.snapshot()
    assert snap["pending_count"] == 0
    assert snap["counters"]["scheduled"] == 1
    assert snap["counters"]["fired"] == 1
    assert snap["counters"]["completed"] == 1
    # 이벤트는 단조 시각과 규칙 필드를 갖춘다
    events = bus.history()
    fired = [e for e in events if e["event"] == EVENT_TASK_FIRED]
    assert fired and fired[-1]["engine"] == "scheduler"
    assert fired[-1]["timestamp"] <= clock.t
    assert any(e["event"] == EVENT_TASK_SCHEDULED for e in events)
    assert any(e["event"] == EVENT_TASK_COMPLETED for e in events)


def test_stale_generation_task_is_skipped_and_not_executed():
    clock = FakeClock()
    bus = EventBus()
    executed = []
    sm = StateManager(bus, executor=lambda ctx: True,
                      confirm_output=lambda ctx: True)
    sm.submit({"command": "LOAD", "request_id": "l1"})
    sm.submit({"command": "READY", "request_id": "r1"})
    gen_at_schedule = sm.generation

    sched = Scheduler(bus, sm, clock=clock)
    tid = sched.schedule({"command": "PLAY"}, delay=5)
    assert sched.get(tid)["generation"] == gen_at_schedule

    # 그 사이 다른 명령이 세대를 올리면 예약은 낡은 결과로 폐기된다
    res = sm.submit({"command": "READY", "request_id": "r2"})
    assert res["ok"] and sm.generation == gen_at_schedule + 1

    clock.advance(5)
    results = sched.tick()
    assert len(results) == 1
    assert results[0]["fired"] is False and results[0]["skipped"] is True
    assert results[0]["reason"] == "stale_generation"
    assert sm.state is State.PREVIEW_READY
    assert sched.snapshot()["pending_count"] == 0
    assert sched.snapshot()["counters"]["skipped"] == 1
    assert any(e["event"] == EVENT_TASK_SKIPPED for e in bus.history())
    # 실행 콜백이 불리지 않았음을 세대 변화로도 확인(세대 안 올라감)
    assert sm.generation == gen_at_schedule + 1


def test_cancel_cancel_all_and_epoch_invalidation():
    clock = FakeClock()
    sched = Scheduler(clock=clock)
    calls = []
    t1 = sched.schedule(callback=lambda task: calls.append("t1"), delay=1)
    t2 = sched.schedule(callback=lambda task: calls.append("t2"), delay=2)
    assert sched.cancel(t1) is True
    assert sched.cancel(t1) is False
    assert sched.cancel("nope") is False
    clock.advance(1)
    assert sched.tick() == []                 # t2 는 아직 시각 전(102)
    clock.advance(1)
    assert [r["task_id"] for r in sched.tick()] == [t2]
    assert calls == ["t2"]
    assert sched.snapshot()["counters"]["cancelled"] == 1

    t3 = sched.schedule(callback=lambda task: calls.append("t3"), delay=5)
    gen = sched.generation
    assert sched.cancel_all() == 1
    assert sched.generation == gen + 1
    assert sched.snapshot()["pending_count"] == 0
    clock.advance(10)
    assert sched.tick() == []
    assert "t3" not in calls
    assert sched.get(t3) is None
    assert any(e["event"] == EVENT_TASK_CANCELLED for e in sched.event_bus.history())


def test_pause_and_resume_preserve_remaining_time():
    clock = FakeClock(100.0)
    sched = Scheduler(clock=clock)
    calls = []
    tid = sched.schedule(callback=lambda task: calls.append(clock.t), delay=10)
    clock.advance(4)
    assert sched.pause(tid) == 1
    assert sched.get(tid)["paused"] is True
    assert 5.9 <= sched.get(tid)["remaining"] <= 6.1
    clock.advance(100)                       # 일시정지 중에는 시간이 흘러도 안 됨
    assert sched.tick() == []
    assert calls == []
    assert sched.resume(tid) == 1
    due = sched.get(tid)["due_at"]
    assert 209.9 <= due <= 210.1             # now(204) + 남은 6초
    clock.advance(5)
    assert sched.tick() == []
    clock.advance(1)
    out = sched.tick()
    assert out and out[0]["fired"] is True
    assert len(calls) == 1
    hist = sched.event_bus.history()
    assert any(e["event"] == EVENT_TASK_PAUSED for e in hist)
    assert any(e["event"] == EVENT_TASK_RESUMED for e in hist)
    assert sched.snapshot()["counters"]["paused"] == 1
    assert sched.snapshot()["counters"]["resumed"] == 1


def test_callback_exception_is_isolated_and_other_tasks_still_fire():
    clock = FakeClock()
    sched = Scheduler(clock=clock)
    done = []

    def boom(task):
        raise RuntimeError("callback 실패")

    def ok(task):
        done.append("ok")

    sched.schedule(callback=boom, delay=0)
    sched.schedule(callback=ok, delay=0)
    sched.schedule(callback=lambda task: done.append("ok2"), delay=0)
    results = sched.tick()
    assert len(results) == 3
    assert results[0]["ok"] is False
    assert "callback_error" in results[0]["reason"]
    assert results[1]["ok"] is True and results[2]["ok"] is True
    assert done == ["ok", "ok2"]
    snap = sched.snapshot()
    assert snap["counters"]["failed"] == 1
    assert snap["counters"]["fired"] == 2
    assert snap["pending_count"] == 0
    failed = [e for e in sched.event_bus.history()
              if e["event"] == EVENT_TASK_FAILED]
    assert failed and "callback_error" in failed[-1]["reason"]


def test_interval_task_repeats_with_fresh_request_id_and_can_be_cancelled():
    clock = FakeClock(10.0)
    sched = Scheduler(clock=clock)
    seen = []
    tid = sched.schedule(callback=lambda task: seen.append(task.request_id),
                         delay=1, interval=2)
    first_rid = sched.get(tid)["request_id"]
    clock.advance(1)
    sched.tick()
    assert len(seen) == 1 and seen[0] == first_rid
    assert sched.snapshot()["pending_count"] == 1
    assert sched.get(tid)["fired_count"] == 1
    assert sched.get(tid)["due_at"] == 13.0   # now(11) + 2
    assert sched.get(tid)["request_id"] != first_rid

    clock.advance(2)
    sched.tick()
    assert len(seen) == 2
    assert sched.cancel(tid) is True
    clock.advance(10)
    assert sched.tick() == []
    assert len(seen) == 2
    assert sched.snapshot()["counters"]["fired"] == 2


def test_schedule_validation_and_snapshot_shape():
    sched = Scheduler()
    for bad in (lambda: sched.schedule(),
                lambda: sched.schedule(callback="not-callable"),
                lambda: sched.schedule({"command": "PLAY"}, interval=0),
                lambda: sched.schedule({"command": "PLAY"}, interval=-1)):
        try:
            bad()
        except (ValueError, TypeError):
            pass
        else:
            raise AssertionError("잘못된 예약 인자가 통과했다")
    tid = sched.schedule_at(1000.0, {"command": "TAKE", "item_id": "x"})
    snap = sched.snapshot()
    for key in ("generation", "pending", "pending_count", "next_due",
                "counters", "history", "thread_running",
                "state_manager_attached", "timestamp"):
        assert key in snap
    assert snap["next_due"] == 1000.0
    assert snap["pending"][0]["task_id"] == tid
    task_keys = {"task_id", "command", "due_at", "generation", "request_id",
                 "source", "paused", "cancelled", "fired_count", "item_id"}
    assert task_keys <= set(snap["pending"][0])
    # snapshot 은 JSON 직렬화 가능해야 한다
    import json
    json.dumps(snap)


def test_optional_watcher_thread_runs_and_stops():
    sched = Scheduler()
    ev = threading.Event()
    sched.schedule(callback=lambda task: ev.set(), delay=0)
    assert sched.start(poll_interval=0.005) is True
    assert ev.wait(timeout=3.0), "감시 스레드가 예약을 실행하지 않았다"
    assert sched.stop() is True
    assert sched.snapshot()["thread_running"] is False
