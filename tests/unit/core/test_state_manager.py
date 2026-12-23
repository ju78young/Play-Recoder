"""StateManager 단위 시험 — 상태 전이·세대·출력 확인·8단계 파이프라인."""
import threading
import time

from app.core.event_bus import EventBus
from app.core.state_manager import (
    ALLOWED_TRANSITIONS,
    COMMAND_TARGETS,
    PIPELINE_STEPS,
    SAME_STATE_COMMANDS,
    Command,
    State,
    StateManager,
)


def _reach_preview_ready(sm):
    r1 = sm.submit({"command": "LOAD", "request_id": "load-1",
                    "item_id": "clip_001"})
    assert r1["ok"] is True
    r2 = sm.submit({"command": "READY", "request_id": "ready-1"})
    assert r2["ok"] is True
    assert sm.state is State.PREVIEW_READY


def test_initial_state_and_snapshot():
    bus = EventBus()
    sm = StateManager(bus)
    snap = sm.snapshot()
    assert snap["state"] == "IDLE"
    assert snap["previous_state"] is None
    assert snap["generation"] == 0
    assert snap["epoch"] == 0
    assert snap["counters"]["accepted"] == 0
    assert snap["transition_count"] == 0
    assert snap["history"] == []
    assert "LOAD" in snap["allowed_commands"]
    assert "TAKE" not in snap["allowed_commands"]
    for key in ("state", "generation", "active_request_id", "item_id",
                "last_error", "updated_at", "updated_iso", "last_result"):
        assert key in snap


def test_transition_table_validation():
    assert StateManager.can_transition(State.IDLE, State.PREPARING) is True
    assert StateManager.can_transition(State.PREPARING, State.PREVIEW_READY) is True
    assert StateManager.can_transition(State.PREVIEW_READY, State.ON_AIR) is True
    assert StateManager.can_transition(State.ON_AIR, State.PAUSED) is True
    assert StateManager.can_transition(State.PAUSED, State.ON_AIR) is True
    assert StateManager.can_transition(State.STOPPING, State.IDLE) is True
    assert StateManager.can_transition(State.ERROR, State.IDLE) is True
    # 동일 상태는 전이 없음으로 허용
    assert StateManager.can_transition(State.ON_AIR, State.ON_AIR) is True
    # 금지 전이
    assert StateManager.can_transition(State.IDLE, State.ON_AIR) is False
    assert StateManager.can_transition(State.IDLE, State.PREVIEW_READY) is False
    assert StateManager.can_transition(State.PREPARING, State.ON_AIR) is False
    assert StateManager.can_transition(State.STOPPING, State.ON_AIR) is False
    assert StateManager.can_transition(State.ERROR, State.ON_AIR) is False
    # 표가 8개 상태를 모두 명시한다
    assert set(ALLOWED_TRANSITIONS) == set(State)
    assert set(COMMAND_TARGETS.values()) <= set(State)


def test_idle_rejects_take_as_invalid_state_transition():
    bus = EventBus()
    executed = []
    sm = StateManager(bus, executor=lambda ctx: executed.append(ctx["command_name"]) or True,
                      confirm_output=lambda ctx: True)
    r = sm.submit({"command": "TAKE", "request_id": "take-1", "item_id": "clip_001"})
    assert r["ok"] is False
    assert r["status"] == "rejected"
    assert r["reason"] == "invalid_state_transition"
    assert r["from_state"] == "IDLE"
    assert r["to_state"] == "ON_AIR"
    assert sm.state is State.IDLE
    assert executed == []
    assert sm.generation == 0
    rejected = bus.history(event="COMMAND_REJECTED")
    assert rejected and rejected[-1]["reason"] == "invalid_state_transition"


def test_full_flow_to_on_air_with_confirm():
    bus = EventBus()
    order = []
    confirms = []
    sm = StateManager(
        bus,
        cleanup=lambda ctx: order.append("cleanup") or True,
        executor=lambda ctx: order.append("exec:" + ctx["command_name"]) or True,
        confirm_output=lambda ctx: confirms.append(ctx) or True,
    )
    r1 = sm.submit({"command": "LOAD", "source": "ui", "item_id": "clip_001",
                    "request_id": "r1"})
    assert r1["ok"] is True and r1["status"] == "accepted"
    assert r1["state"] == "PREPARING"
    assert r1["generation"] == 1
    assert r1["steps"] == list(PIPELINE_STEPS)

    r2 = sm.submit({"command": "READY", "source": "ui", "request_id": "r2"})
    assert r2["ok"] is True and r2["state"] == "PREVIEW_READY"
    assert r2["generation"] == 2

    r3 = sm.submit({"command": "TAKE", "source": "ui", "item_id": "clip_001",
                    "request_id": "r3"})
    assert r3["ok"] is True and r3["state"] == "ON_AIR"
    assert r3["generation"] == 3
    assert r3["steps"] == list(PIPELINE_STEPS)
    assert sm.state is State.ON_AIR
    # 확인 콜백은 목표 상태 ON_AIR 로 호출된다
    assert len(confirms) == 1
    ctx = confirms[0]
    assert ctx["target_state"] is State.ON_AIR
    assert ctx["item_id"] == "clip_001"
    assert ctx["request_id"] == "r3"
    assert ctx["previous_state"] is State.PREVIEW_READY
    # 기존 작업 정리 → 새 작업 실행 순서
    assert order[:4] == ["cleanup", "exec:LOAD", "cleanup", "exec:READY"]
    assert order[-2:] == ["cleanup", "exec:TAKE"]

    changed = bus.history(event="STATE_CHANGED")
    assert [e["state"] for e in changed] == ["PREPARING", "PREVIEW_READY", "ON_AIR"]
    for ev in changed:
        assert "event" in ev and "engine" in ev and "item_id" in ev
        assert ev["engine"] == "core"
        assert isinstance(ev["timestamp"], float)


def test_take_without_confirm_callback_is_blocked():
    bus = EventBus()
    executed = []
    sm = StateManager(bus, executor=lambda ctx: executed.append(ctx["command_name"]) or True)
    _reach_preview_ready(sm)
    r = sm.submit({"command": "TAKE", "request_id": "take-1", "item_id": "clip_001"})
    assert r["ok"] is False
    assert r["status"] == "failed"
    assert r["reason"] == "output_not_confirmed"
    assert r["unconfirmed_state"] == "ON_AIR"
    # 실행 콜백은 불렸지만 상태는 ON_AIR 로 바뀌지 않는다
    assert executed.count("TAKE") == 1
    assert sm.state is State.PREVIEW_READY
    assert sm.snapshot()["last_error"] == "output_not_confirmed"
    assert bus.history(event="COMMAND_FAILED")[-1]["reason"] == "output_not_confirmed"
    assert all(e["state"] != "ON_AIR" for e in bus.history(event="STATE_CHANGED"))


def test_take_with_confirm_false_is_blocked():
    bus = EventBus()
    replies = {"ok": False}
    calls = []

    def confirm(ctx):
        calls.append(ctx["target_state"])
        return replies["ok"]

    sm = StateManager(bus, confirm_output=confirm)
    _reach_preview_ready(sm)
    r = sm.submit({"command": "TAKE", "request_id": "take-1"})
    assert r["ok"] is False
    assert r["reason"] == "output_not_confirmed"
    assert sm.state is State.PREVIEW_READY
    assert calls == [State.ON_AIR]
    # 콜백이 사유를 주면 그 사유를 그대로 전달한다
    replies["ok"] = (False, "sdi_no_signal")
    r2 = sm.submit({"command": "TAKE", "request_id": "take-2"})
    assert r2["ok"] is False
    assert r2["reason"] == "sdi_no_signal"
    assert sm.state is State.PREVIEW_READY
    # 통과 시에만 ON_AIR
    replies["ok"] = {"ok": True}
    r3 = sm.submit({"command": "TAKE", "request_id": "take-3"})
    assert r3["ok"] is True
    assert sm.state is State.ON_AIR


def test_confirm_callback_exception_is_blocked():
    sm = StateManager(confirm_output=lambda ctx: (_ for _ in ()).throw(RuntimeError("nope")))
    _reach_preview_ready(sm)
    r = sm.submit({"command": "TAKE", "request_id": "take-err"})
    assert r["ok"] is False
    assert r["reason"].startswith("confirm_error")
    assert sm.state is State.PREVIEW_READY


def test_stale_generation_is_ignored_without_execution():
    bus = EventBus()
    executed = []
    sm = StateManager(bus, executor=lambda ctx: executed.append(ctx["request_id"]) or True)
    r1 = sm.submit({"command": "LOAD", "request_id": "r1"})
    assert r1["ok"] and r1["generation"] == 1
    # 현재 세대(1)보다 낡은 0 세대 명령
    r_old = sm.submit({"command": "READY", "request_id": "r-old", "generation": 0})
    assert r_old["ok"] is False
    assert r_old["status"] == "ignored_stale"
    assert r_old["reason"] == "stale_generation"
    assert sm.state is State.PREPARING
    assert sm.generation == 1
    assert executed == ["r1"]
    assert sm.snapshot()["counters"]["ignored_stale"] == 1
    assert bus.history(event="COMMAND_IGNORED")[-1]["reason"] == "stale_generation"

    # epoch 별칭도 같은 규칙
    r_epoch = sm.submit({"command": "READY", "request_id": "r-epoch", "epoch": 0})
    assert r_epoch["status"] == "ignored_stale"

    # 현재 세대(1)와 같은 값은 접수되어 세대가 2로 오른다
    r_cur = sm.submit({"command": "READY", "request_id": "r2", "generation": 1})
    assert r_cur["ok"] is True
    assert r_cur["generation"] == 2
    assert sm.state is State.PREVIEW_READY


def test_future_generation_is_rejected():
    sm = StateManager()
    r = sm.submit({"command": "LOAD", "request_id": "r1", "generation": 5})
    assert r["ok"] is False
    assert r["status"] == "rejected"
    assert r["reason"] == "generation_ahead"
    assert sm.state is State.IDLE
    assert sm.generation == 0


def test_duplicate_request_id_is_ignored():
    bus = EventBus()
    executed = []
    sm = StateManager(bus, executor=lambda ctx: executed.append(ctx["command_name"]) or True)
    r1 = sm.submit({"command": "LOAD", "request_id": "same-id"})
    assert r1["ok"] and r1["generation"] == 1
    r2 = sm.submit({"command": "READY", "request_id": "same-id"})
    assert r2["ok"] is False
    assert r2["status"] == "ignored_duplicate"
    assert r2["reason"] == "duplicate_request_id"
    assert sm.state is State.PREPARING
    assert sm.generation == 1
    assert executed == ["LOAD"]
    assert sm.snapshot()["counters"]["ignored_duplicate"] == 1
    assert bus.history(event="COMMAND_IGNORED")[-1]["reason"] == "duplicate_request_id"


def test_missing_request_id_is_generated_and_snapshot_tracks_it():
    sm = StateManager()
    r = sm.submit({"command": "LOAD"})
    assert r["ok"] is True
    assert isinstance(r["request_id"], str) and len(r["request_id"]) >= 8
    snap = sm.snapshot()
    assert snap["active_request_id"] == r["request_id"]
    assert snap["last_result"]["request_id"] == r["request_id"]


def test_unknown_command_and_invalid_command_dict():
    bus = EventBus()
    sm = StateManager(bus)
    r = sm.submit({"command": "FLY_TO_MOON", "request_id": "x1"})
    assert r["ok"] is False
    assert r["reason"] == "unknown_command"
    assert sm.state is State.IDLE
    r2 = sm.submit({"request_id": "x2"})
    assert r2["ok"] is False
    assert r2["reason"] == "invalid_command"
    r3 = sm.submit(12345)
    assert r3["ok"] is False and r3["reason"] == "invalid_command"


def test_command_dataclass_input():
    sm = StateManager()
    r = sm.submit(Command(command="load", source="playlist", item_id="clip_9",
                          request_id="dc-1"))
    assert r["ok"] is True
    assert r["state"] == "PREPARING"
    assert r["command"] == "LOAD"
    assert sm.snapshot()["item_id"] == "clip_9"


def test_resource_check_denied_and_exception():
    bus = EventBus()
    executed = []
    sm = StateManager(bus, executor=lambda ctx: executed.append(ctx["command_name"]) or True,
                      resource_check=lambda ctx: (False, "disk_low"))
    r = sm.submit({"command": "LOAD", "request_id": "r1"})
    assert r["ok"] is False
    assert r["status"] == "rejected"
    assert r["reason"] == "disk_low"
    assert sm.state is State.IDLE
    assert sm.generation == 0
    assert executed == []

    sm.configure(resource_check=lambda ctx: (_ for _ in ()).throw(RuntimeError("guard boom")))
    r2 = sm.submit({"command": "LOAD", "request_id": "r2"})
    assert r2["ok"] is False
    assert r2["reason"].startswith("resource_check_error")
    assert sm.state is State.IDLE
    assert executed == []


def test_allowed_sources_permission():
    bus = EventBus()
    sm = StateManager(bus, allowed_sources=["ui", "playlist"])
    r_ok = sm.submit({"command": "LOAD", "source": "ui", "request_id": "r1"})
    assert r_ok["ok"] is True
    r_bad = sm.submit({"command": "READY", "source": "streamdeck", "request_id": "r2"})
    assert r_bad["ok"] is False
    assert r_bad["reason"] == "source_not_allowed"
    assert sm.state is State.PREPARING


def test_cleanup_failure_transitions_to_error():
    sm = StateManager(cleanup=lambda ctx: (False, "decoder_stuck"))
    r = sm.submit({"command": "LOAD", "request_id": "r1"})
    assert r["ok"] is False
    assert r["reason"] == "decoder_stuck"
    assert sm.state is State.ERROR
    assert sm.snapshot()["last_error"] == "decoder_stuck"


def test_executor_failure_transitions_to_error_and_reset_recovers():
    def executor(ctx):
        if ctx["command_name"] == "LOAD":
            return (False, "ffmpeg_missing")
        return True

    sm = StateManager(executor=executor)
    r = sm.submit({"command": "LOAD", "request_id": "r1"})
    assert r["ok"] is False
    assert r["status"] == "failed"
    assert r["reason"] == "ffmpeg_missing"
    assert sm.state is State.ERROR
    # ERROR → IDLE (RESET)
    r_reset = sm.submit({"command": "RESET", "request_id": "r2"})
    assert r_reset["ok"] is True
    assert sm.state is State.IDLE


def test_executor_exception_fails_to_error():
    sm = StateManager(executor=lambda ctx: (_ for _ in ()).throw(ValueError("bad arg")))
    r = sm.submit({"command": "LOAD", "request_id": "r1"})
    assert r["ok"] is False
    assert r["reason"].startswith("executor_error")
    assert sm.state is State.ERROR


def test_stop_requires_output_cleanup_confirmation():
    bus = EventBus()
    mode = {"value": True}
    confirm_targets = []

    def confirm(ctx):
        confirm_targets.append((ctx["target_state"], ctx.get("mode")))
        return mode["value"]

    sm = StateManager(bus, confirm_output=confirm)
    _reach_preview_ready(sm)
    assert sm.submit({"command": "TAKE", "request_id": "take-1"})["ok"] is True
    assert sm.state is State.ON_AIR
    confirm_targets.clear()

    # 정지 완료 확인 실패 → STOPPING 에 남는다
    mode["value"] = False
    r_stop = sm.submit({"command": "STOP", "request_id": "stop-1"})
    assert r_stop["ok"] is False
    assert r_stop["reason"] == "stop_not_confirmed"
    assert sm.state is State.STOPPING
    assert confirm_targets[-1] == (State.IDLE, "stop_complete")
    assert bus.history(event="STATE_CHANGED")[-1]["state"] == "STOPPING"

    # 정지 재시도(STOPPING 에서 STOP 허용) → 확인 통과 시 IDLE 완료
    mode["value"] = True
    r_stop2 = sm.submit({"command": "STOP", "request_id": "stop-2"})
    assert r_stop2["ok"] is True
    assert sm.state is State.IDLE
    assert [e["state"] for e in bus.history(event="STATE_CHANGED")][-3:] == [
        "ON_AIR", "STOPPING", "IDLE"]


def test_stop_from_on_air_completes_when_confirmed():
    sm = StateManager(confirm_output=lambda ctx: True)
    _reach_preview_ready(sm)
    assert sm.submit({"command": "TAKE", "request_id": "t"})["ok"] is True
    r = sm.submit({"command": "STOP", "request_id": "s"})
    assert r["ok"] is True
    assert sm.state is State.IDLE
    assert r["steps"][-2:] == ["confirm_output", "publish_event"]


def test_pause_and_resume_require_confirm_for_on_air():
    replies = {"ok": True}
    sm = StateManager(confirm_output=lambda ctx: replies["ok"])
    _reach_preview_ready(sm)
    assert sm.submit({"command": "TAKE", "request_id": "t"})["ok"] is True
    r_pause = sm.submit({"command": "PAUSE", "request_id": "p"})
    assert r_pause["ok"] is True
    assert sm.state is State.PAUSED
    # RESUME 은 ON_AIR 대상 → 확인 실패 시 PAUSED 유지
    replies["ok"] = False
    r_resume = sm.submit({"command": "RESUME", "request_id": "res1"})
    assert r_resume["ok"] is False
    assert r_resume["reason"] == "output_not_confirmed"
    assert sm.state is State.PAUSED
    replies["ok"] = True
    r_resume2 = sm.submit({"command": "RESUME", "request_id": "res2"})
    assert r_resume2["ok"] is True
    assert sm.state is State.ON_AIR


def test_hold_and_take_next():
    sm = StateManager(confirm_output=lambda ctx: True)
    _reach_preview_ready(sm)
    assert sm.submit({"command": "TAKE", "request_id": "t1"})["ok"] is True
    r_hold = sm.submit({"command": "HOLD", "request_id": "h1"})
    assert r_hold["ok"] is True and sm.state is State.HOLD
    r_take = sm.submit({"command": "TAKE", "request_id": "t2"})
    assert r_take["ok"] is True and sm.state is State.ON_AIR


def test_is_current_discards_stale_async_results():
    sm = StateManager()
    r1 = sm.submit({"command": "LOAD", "request_id": "r1"})
    gen1 = r1["generation"]
    assert sm.is_current("r1", gen1) is True
    assert sm.is_current("r1", gen1 - 1) is False
    assert sm.is_current("other", gen1) is False
    r2 = sm.submit({"command": "READY", "request_id": "r2"})
    gen2 = r2["generation"]
    # 새 세대가 시작되면 이전 요청의 늦은 결과는 폐기
    assert sm.is_current("r1", gen1) is False
    assert sm.is_current("r2", gen2) is True
    assert sm.is_current(generation=gen2) is True
    assert sm.is_current(generation=gen1) is False


def test_fail_method_transitions_to_error_and_reset():
    bus = EventBus()
    sm = StateManager(bus)
    assert sm.submit({"command": "LOAD", "request_id": "r1"})["ok"] is True
    snap = sm.fail("sdi_device_lost")
    assert snap["state"] == "ERROR"
    assert snap["last_error"] == "sdi_device_lost"
    assert bus.history(event="COMMAND_FAILED")[-1]["reason"] == "sdi_device_lost"
    # ERROR 에서 RESET → IDLE
    r = sm.submit({"command": "RESET", "request_id": "r2"})
    assert r["ok"] is True and sm.state is State.IDLE


def test_same_state_commands_and_allowed_commands_table():
    allowed_idle = StateManager.allowed_commands(State.IDLE)
    assert "LOAD" in allowed_idle and "PREPARE" in allowed_idle
    assert "TAKE" not in allowed_idle and "STOP" not in allowed_idle
    allowed_air = StateManager.allowed_commands(State.ON_AIR)
    for cmd in ("TAKE", "PLAY", "RESUME", "PAUSE", "HOLD", "STOP", "ERROR"):
        assert cmd in allowed_air
    assert "LOAD" not in allowed_air  # 송출 중 새 로딩으로 끊지 않는다
    assert set(SAME_STATE_COMMANDS) == set(State)
    # 전체 상태 맵 조회
    table = StateManager.allowed_commands()
    assert set(table) == {s.value for s in State}


def test_thread_safety_concurrent_commands():
    executed = []
    sm = StateManager(executor=lambda ctx: executed.append(ctx["request_id"]) or True)
    results = []
    lock = threading.Lock()
    barrier = threading.Barrier(8)

    def worker(i):
        barrier.wait()
        r = sm.submit({"command": "LOAD", "request_id": f"req-{i}",
                       "item_id": f"clip-{i}"})
        with lock:
            results.append(r)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert len(results) == 8
    assert all(r["ok"] for r in results)
    assert sm.state is State.PREPARING
    gens = sorted(r["generation"] for r in results)
    assert gens == list(range(1, 9))
    assert sm.generation == 8
    assert sm.snapshot()["counters"]["accepted"] == 8
    assert len(executed) == 8


def test_configure_validates_callbacks():
    sm = StateManager()
    try:
        sm.configure(executor="not-callable")
    except TypeError:
        pass
    else:
        raise AssertionError("TypeError expected")
    sm.configure(executor=lambda ctx: True, allowed_sources=["ui"])
    assert sm.submit({"command": "LOAD", "source": "other",
                      "request_id": "r1"})["reason"] == "source_not_allowed"


def test_events_timestamp_is_monotonic_clock():
    bus = EventBus()
    sm = StateManager(bus)
    before = time.monotonic()
    sm.submit({"command": "LOAD", "request_id": "r1"})
    sm.submit({"command": "READY", "request_id": "r2"})
    after = time.monotonic()
    for ev in bus.history():
        assert before <= ev["timestamp"] <= after
    stamps = [e["timestamp"] for e in bus.history(event="STATE_CHANGED")]
    assert stamps == sorted(stamps)
