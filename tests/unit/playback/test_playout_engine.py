"""PlayoutEngine 단위 시험 — 단일 엔진 조율·출력 확인·소유권·정책 전환·타임라인."""
from app.application import BroadcastApplication
from app.core.event_bus import EventBus
from app.core.output_ownership import OutputChannel, OutputOwnership
from app.core.scheduler import Scheduler
from app.core.state_manager import State, StateManager
from app.playback.cue_manager import CueManager
from app.playback.playlist import PlaylistManager
from app.playback.playout_engine import (
    EVENT_PLAYOUT_LEGACY_FALLBACK,
    EVENT_PLAYOUT_STARTED,
    EVENT_PLAYOUT_TRANSITION_APPLIED,
    NullPlayoutAdapter,
    PlayoutEngine,
)
from app.playback.timeline import TimelineTracker
from app.playback.transition import TransitionManager


ITEMS = [
    {"path": "/v/a.mp4", "name": "a.mp4", "duration": 4.0, "item_policy": "hold"},
    {"path": "/v/b.mp4", "name": "b.mp4", "duration": 4.0,
     "item_policy": "auto_next"},
    {"path": "/v/c.mp4", "name": "c.mp4", "duration": 4.0, "item_policy": "hold"},
]


class FakeClock:
    def __init__(self, t=50.0):
        self.t = float(t)

    def __call__(self):
        return self.t

    def advance(self, delta):
        self.t += float(delta)
        return self.t


def make_engine(adapter=None, clock=None, kind="playlist"):
    bus = EventBus()
    sm = StateManager(bus)
    own = OutputOwnership(bus)
    pl = PlaylistManager(kind=kind, event_bus=bus)
    adapter = adapter if adapter is not None else NullPlayoutAdapter()
    sched = Scheduler(bus, sm, clock=clock)
    cm = CueManager(bus, adapter=adapter)
    tr = TransitionManager(bus, playlist=pl)
    tl = TimelineTracker(bus, clock=clock)
    eng = PlayoutEngine(event_bus=bus, state_manager=sm, output_ownership=own,
                        scheduler=sched, playlist=pl, cue_manager=cm,
                        transition=tr, timeline=tl, adapter=adapter)
    return eng, bus, sm, own, adapter


def test_assembly_shares_bus_and_installs_state_callbacks():
    eng, bus, sm, own, adapter = make_engine()
    assert sm.event_bus is bus
    assert own.event_bus is bus
    assert eng.scheduler.event_bus is bus
    assert eng.playlist.event_bus is bus
    assert eng.cue_manager.event_bus is bus
    assert eng.timeline.event_bus is bus
    snap = eng.snapshot()
    for key in ("engine", "phase", "adapter", "consumer_id", "state",
                "generation", "playlist", "cue", "transition", "timeline",
                "loop_mode", "manual_hold", "ownership", "scheduler",
                "last_command", "counters", "hardware"):
        assert key in snap
    assert snap["engine"] == "single"
    assert snap["phase"] == "phase3-playout"
    # 상태 명령이 StateManager 파이프라인으로 실행된다
    r = eng.submit_command("LOAD")
    assert r["routed"] is True and sm.state is State.PREPARING


def test_full_internal_flow_with_ownership_and_timeline():
    clock = FakeClock()
    eng, bus, sm, own, adapter = make_engine(clock=clock)
    assert eng.load_items(ITEMS) == 3

    r = eng.submit_command("LOAD")
    assert r["routed"] and sm.state is State.PREPARING
    r = eng.submit_command("READY")
    assert r["routed"] and sm.state is State.PREVIEW_READY
    assert eng.cue_manager.pvw_index == 0 and eng.cue_manager.pvw_ready is True
    assert own.owner("pgm_video") is None

    r = eng.submit_command("PLAY")
    assert r["routed"] and sm.state is State.ON_AIR
    assert eng.playlist.current == 0
    assert adapter.mode == "play" and adapter.active_sessions == 1
    # PGM 영상·오디오 단일 소유자 = playout
    owners = own.owners()
    assert owners["pgm_video"]["consumer_id"] == "playout"
    assert owners["pgm_audio"]["consumer_id"] == "playout"
    assert owners["pvw_video"] is None and owners["pvw_audio"] is None
    # PGM 이 올라간 뒤 PVW 에는 다음 항목이 준비된다(같은 화면 동시 출력 금지)
    assert eng.cue_manager.pvw_index == 1 and eng.cue_manager.pvw_ready is True
    # 타임라인: 단조 시계 경과로 위치가 늘어난다
    assert eng.timeline.playing is True
    clock.advance(1.0)
    snap = eng.timeline.snapshot()
    assert 0.9 <= snap["position"] <= 1.1
    assert 2.9 <= snap["remain"] <= 3.1
    assert 4.0 <= snap["duration"] <= 4.05

    r = eng.submit_command("PAUSE")
    assert r["routed"] and sm.state is State.PAUSED
    assert adapter.mode == "pause" and eng.timeline.paused is True
    assert own.owners()["pgm_video"]["consumer_id"] == "playout"
    paused_pos = eng.timeline.snapshot()["position"]
    clock.advance(5.0)
    assert eng.timeline.snapshot()["position"] == paused_pos  # 멈춘 동안 위치 유지

    r = eng.submit_command("PLAY")           # 재개
    assert r["routed"] and sm.state is State.ON_AIR
    assert adapter.mode == "play" and eng.timeline.playing is True
    clock.advance(1.0)
    assert eng.timeline.snapshot()["position"] > paused_pos

    # TAKE: PVW 에 준비된 1번 항목이 PGM 으로 올라가고 소유자는 그대로 1명
    r = eng.submit_command("TAKE")
    assert r["routed"] and sm.state is State.ON_AIR
    assert eng.playlist.current == 1 and adapter.take_calls == 1
    assert own.owners()["pgm_video"]["consumer_id"] == "playout"
    assert own.owners()["pgm_audio"]["consumer_id"] == "playout"
    assert adapter.active_sessions == 1
    assert eng._counters["play_starts"] >= 3

    r = eng.submit_command("STOP")
    assert r["routed"] and sm.state is State.IDLE
    assert adapter.mode == "stop" and adapter.active_sessions == 0
    assert own.owners()["pgm_video"] is None and own.owners()["pgm_audio"] is None
    assert eng.timeline.snapshot()["state"] == "stopped"
    events = [e["event"] for e in bus.history()]
    assert "STATE_CHANGED" in events
    assert "OUTPUT_OWNER_CHANGED" in events
    assert EVENT_PLAYOUT_STARTED in events


def test_on_air_requires_actual_output_confirmation():
    class NoConfirmAdapter(NullPlayoutAdapter):
        def confirm_on_air(self):
            return False

    eng, bus, sm, own, adapter = make_engine(adapter=NoConfirmAdapter())
    eng.load_items(ITEMS)
    assert eng.submit_command("LOAD")["routed"]
    assert eng.submit_command("READY")["routed"]
    r = eng.submit_command("PLAY")
    assert r["routed"] is False
    assert r["sm"]["reason"] == "output_not_confirmed"
    assert sm.state is State.PREVIEW_READY       # 상태 유지(fail-closed)
    # 확인 콜백 실패 이벤트가 남는다
    events = [e["event"] for e in bus.history()]
    assert "COMMAND_FAILED" in events


def test_pgm_ownership_blocks_on_air_if_other_owner_exists():
    eng, bus, sm, own, adapter = make_engine()
    eng.load_items(ITEMS)
    assert eng.submit_command("LOAD")["routed"]
    assert eng.submit_command("READY")["routed"]
    # 다른 소비자가 PGM 영상을 이미 소유
    assert own.acquire("pgm_video", "other_engine", engine="other")["ok"]
    r = eng.submit_command("PLAY")
    assert r["routed"] is False
    assert r["sm"]["reason"] == "pgm_ownership_unavailable"
    assert sm.state is State.PREVIEW_READY
    assert own.owners()["pgm_video"]["consumer_id"] == "other_engine"
    # 기존 소유자 해제 후에는 정상 송출
    assert own.release("pgm_video", "other_engine")["ok"]
    r = eng.submit_command("PLAY")
    assert r["routed"] is True and sm.state is State.ON_AIR
    assert own.owners()["pgm_video"]["consumer_id"] == "playout"


def test_pvw_cannot_invade_pgm_and_pvw_channel_is_independent():
    eng, bus, sm, own, adapter = make_engine()
    eng.load_items(ITEMS)
    eng.submit_command("LOAD")
    eng.submit_command("READY")
    eng.submit_command("PLAY")
    assert sm.state is State.ON_AIR
    # PVW 쪽(미리보기 엔진)이 PGM 소유권을 요청해도 차단된다
    blocked = own.acquire(OutputChannel.PGM_VIDEO, "preview", engine="pvw")
    assert blocked["ok"] is False and blocked["reason"] == "pvw_cannot_change_pgm"
    blocked2 = own.acquire("pgm_audio", "pvw_monitor", engine="pvw")
    assert blocked2["ok"] is False
    assert own.owners()["pgm_video"]["consumer_id"] == "playout"
    # PVW 채널은 PGM 과 독립적으로 획득 가능하고 PGM 을 바꾸지 않는다
    assert own.acquire("pvw_video", "preview", engine="pvw")["ok"]
    assert own.owners()["pgm_video"]["consumer_id"] == "playout"
    # 같은 항목을 PGM·PVW 에 동시에 세우지 않는다
    same = eng.cue_manager.cue(0, current_pgm=0, pgm_playing=True,
                               call_adapter=False)
    assert same["ok"] is False and same["reason"] == "same_as_pgm"
    # cue_next 는 다음 항목만 PVW 에 세우고 PGM 상태를 바꾸지 않는다
    before = (eng.playlist.current, adapter.mode, adapter.current)
    res = eng.cue_next()
    assert res["ok"] is True and res["index"] == 1
    assert (eng.playlist.current, adapter.mode, adapter.current) == before
    assert own.owners()["pgm_video"]["consumer_id"] == "playout"


def test_legacy_routing_preserves_legacy_result_and_state():
    eng, bus, sm, own, adapter = make_engine()
    eng.load_items(ITEMS)
    calls = []

    def legacy_play():
        calls.append("play")
        return adapter.play(0)

    def legacy_pause():
        calls.append("pause")
        return adapter.pause()

    def legacy_stop():
        calls.append("stop")
        return adapter.stop()

    # 1) 상태표상 IDLE 에서 PLAY 는 받을 수 없다 → 기존 동작 그대로 폴백(1회 호출)
    r = eng.submit_command("PLAY", legacy_call=legacy_play)
    assert r["routed"] is False and r["fallback"] is True
    assert r["legacy"] == {"ok": True, "message": "playing"}
    assert calls == ["play"]
    assert sm.state is State.IDLE
    assert adapter.mode == "play"

    # 2) 실제 상태(재생 중)를 비침습 동기화한 뒤 STOP 은 정식 경로로 라우팅
    r = eng.submit_command("STOP", legacy_call=legacy_stop)
    assert r["routed"] is True and r["fallback"] is False
    assert r["legacy"] == {"ok": True, "message": "stopped"}
    assert calls == ["play", "stop"]              # 정확히 한 번씩만 실행
    assert sm.state is State.IDLE
    assert own.owner("pgm_video") is None

    # 3) PVW 준비 완료 상태 → PLAY 라우팅 + 실제 출력 확인 + PGM 소유권
    adapter.mode = "stop"
    adapter.pvw_index = 0
    adapter.pvw_ready = True
    r = eng.submit_command("PLAY", legacy_call=legacy_play)
    assert r["routed"] is True and r["fallback"] is False
    assert r["legacy"] == {"ok": True, "message": "playing"}
    assert calls == ["play", "stop", "play"]
    assert sm.state is State.ON_AIR
    assert own.owners()["pgm_video"]["consumer_id"] == "playout"

    # 4) PAUSE 라우팅
    r = eng.submit_command("PAUSE", legacy_call=legacy_pause)
    assert r["routed"] is True
    assert r["legacy"] == {"ok": True, "message": "paused"}
    assert sm.state is State.PAUSED

    # 5) 기존 명령이 실패하면 결과를 그대로 돌려주고 상태는 실제에 재정렬
    #    (어댑터가 재생 중이라 precheck 를 통과하지만 legacy 가 실패한 경우)
    def failing_pause():
        calls.append("fail-pause")
        return False, "재생 중이 아닙니다."

    adapter.mode = "play"                     # 실제로는 재생 중 — 그러나 legacy 가 실패
    r = eng.submit_command("PAUSE", legacy_call=failing_pause)
    assert r["legacy"] == {"ok": False, "message": "재생 중이 아닙니다."}
    assert calls[-1] == "fail-pause"
    assert sm.state is not State.ERROR
    assert sm.state is State.ON_AIR          # 실제(재생 중) 상태로 되돌아감

    # 6) legacy 예외는 기존 Handler 문구로 변환된다
    def exploding():
        raise RuntimeError("boom")

    r = eng.submit_command("STOP", legacy_call=exploding)
    assert r["legacy"]["ok"] is False
    assert "프로그램 명령 실패: boom" in r["legacy"]["message"]

    # 폴백 이벤트가 기록된다
    fb = [e for e in bus.history()
          if e["event"] == EVENT_PLAYOUT_LEGACY_FALLBACK]
    assert fb and fb[0]["command"] == "PLAY"


def test_item_end_transition_policies_are_applied_by_engine():
    bus = EventBus()
    sm = StateManager(bus)
    own = OutputOwnership(bus)
    pl = PlaylistManager(kind="news_cue", event_bus=bus)
    adapter = NullPlayoutAdapter()
    eng = PlayoutEngine(event_bus=bus, state_manager=sm,
                        output_ownership=own, playlist=pl, adapter=adapter,
                        scheduler=Scheduler(bus, sm))
    eng.load_items([
        {"path": "/n/1.mp4", "duration": 5, "item_policy": "hold"},
        {"path": "/n/2.mp4", "duration": 5, "item_policy": "auto_next"},
        {"path": "/n/3.mp4", "duration": 5, "item_policy": "news_cue"},
        {"path": "/n/4.mp4", "duration": 5, "item_policy": "loop"},
    ])
    for cmd in ("LOAD", "READY", "PLAY"):
        assert eng.submit_command(cmd)["routed"] is True
    assert eng.playlist.current == 0 and adapter.mode == "play"

    # hold: 다음 항목 첫 화면에서 대기(운영자 재생 대기)
    out = eng.on_item_end()
    assert out["decision"]["action"] == "standby_next"
    assert out["applied"]["ok"] is True and adapter.mode == "standby"
    assert eng.playlist.current == 1
    assert sm.submit({"command": "PLAY"})["ok"]       # 운영자 ▶ 재생
    assert adapter.mode == "play" and eng.playlist.current == 1

    # auto_next: PVW 에 준비된 2번을 자동으로 이어 재생
    out = eng.on_item_end()
    assert out["decision"]["action"] == "auto_next"
    assert out["decision"]["swap_from_pvw"] is True
    assert out["applied"]["via"] == "pvw"
    assert adapter.mode == "play" and adapter.active_sessions == 1
    assert eng.playlist.current == 2
    take_before = adapter.take_calls

    # news_cue: PVW 에만 3번을 대기(자동 송출 금지, PGM 변경 없음)
    out = eng.on_item_end()
    assert out["decision"]["action"] == "news_standby"
    assert out["applied"]["pgm_untouched"] is True
    assert eng.playlist.current == 2
    assert adapter.take_calls == take_before
    assert eng.cue_manager.pvw_index == 3 and eng.cue_manager.pvw_ready is True
    # 운영자 TAKE 로 3번을 PGM 에 올린다(같은 단일 엔진 경로)
    r = eng.submit_command("TAKE")
    assert r["routed"] is True
    assert eng.playlist.current == 3
    assert adapter.active_sessions == 1
    assert own.owners()["pgm_video"]["consumer_id"] == "playout"

    # loop 정책: 같은 항목 반복
    out = eng.on_item_end()
    assert out["decision"]["action"] == "loop_same"
    assert eng.playlist.current == 3 and adapter.mode == "play"
    assert any(e["event"] == EVENT_PLAYOUT_TRANSITION_APPLIED
               for e in bus.history())

    # 전체 loop_mode=one 도 같은 항목 반복
    eng.set_item_policy(0, "hold")
    eng.playlist.select(0)
    eng.set_loop_mode("one")
    out = eng.on_item_end()
    assert out["decision"]["action"] == "loop_same"
    # 수동 넘김 ON + hold → 끝 화면 유지
    eng.set_loop_mode("off")
    eng.set_item_policy(0, "hold")
    eng.set_manual_hold(True)
    out = eng.on_item_end()
    assert out["decision"]["action"] == "hold_wait"
    assert eng.timeline.paused is True


def test_scheduler_fires_play_through_engine_on_air():
    clock = FakeClock(500.0)
    eng, bus, sm, own, adapter = make_engine(clock=clock)
    eng.load_items(ITEMS)
    eng.submit_command("LOAD")
    eng.submit_command("READY")
    tid = eng.scheduler.schedule({"command": "PLAY", "item_id": "a.mp4"},
                                 delay=2.0)
    assert eng.scheduler.tick() == []
    clock.advance(2.0)
    results = eng.scheduler.tick()
    assert results and results[0]["ok"] is True
    assert sm.state is State.ON_AIR
    assert adapter.mode == "play"
    assert own.owners()["pgm_video"]["consumer_id"] == "playout"
    assert eng.scheduler.get(tid) is None


def test_mark_cue_ready_stale_ignored_and_async_ready_transitions():
    eng, bus, sm, own, adapter = make_engine()
    eng.load_items(ITEMS)
    eng.submit_command("LOAD")               # PREPARING
    assert sm.state is State.PREPARING
    first = eng.cue_manager.cue(1)           # 토큰 1
    second = eng.cue_manager.cue(2)          # 토큰 2 (1 은 무효)
    stale = eng.mark_cue_ready(1, token=first["token"])
    assert stale["ok"] is False and stale["reason"] == "stale_cue"
    assert eng._counters["stale_results_ignored"] == 1
    ok = eng.mark_cue_ready(2, token=second["token"])
    assert ok["ok"] is True
    # PREPARING 이었으면 준비 완료 통지로 PREVIEW_READY 까지 간다
    assert sm.state is State.PREVIEW_READY
    assert eng.cue_manager.pvw_index == 2 and eng.cue_manager.pvw_ready


def test_snapshot_and_summary_are_json_serializable():
    import json
    eng, bus, sm, own, adapter = make_engine()
    eng.load_items(ITEMS)
    eng.submit_command("LOAD")
    eng.submit_command("READY")
    snap = eng.snapshot()
    json.dumps(snap)                          # 직렬화 가능해야 /api/os/status 에 싣는다
    summary = eng.summary()
    assert "items" not in summary["playlist"]
    assert summary["playlist"]["count"] == 3
    assert eng.history() and eng.history()[-1]["command"] == "READY"


def test_application_assembles_playout_and_status_snapshot():
    app = BroadcastApplication(app_version="2.2.8")
    snap = app.status_snapshot(sample_resources=False, event_limit=5)
    assert snap["phase"] == "phase2-core"     # Phase 2 호환 값 유지
    assert snap["phase3"] == "phase3-playout"
    assert snap["playout"]["engine"] == "single"
    assert "scheduler" in snap and "pending_count" in snap["scheduler"]
    assert snap["events"] == []
    assert app.playout_engine.state_manager is app.state_manager
    assert app.playout_engine.scheduler is app.scheduler
