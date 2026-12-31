"""통합 시험 — Phase 3 Playout 모듈화·명령 라우팅·뉴스 정책·v2.2.8 호환."""
import json
import threading
import urllib.request
from http.server import ThreadingHTTPServer

import server
from app.application import BroadcastApplication
from app.bootstrap import reset_application
from app.core.scheduler import Scheduler
from app.core.state_manager import State, StateManager
from app.playback.cue_manager import CueManager
from app.playback.playlist import PlaylistManager
from app.playback.playout_engine import NullPlayoutAdapter, PlayoutEngine
from app.playback.timeline import TimelineTracker
from app.playback.transition import TransitionManager

ITEMS = [
    {"path": "/v/a.mp4", "name": "a.mp4", "duration": 4.0, "item_policy": "hold"},
    {"path": "/v/b.mp4", "name": "b.mp4", "duration": 4.0,
     "item_policy": "auto_next"},
    {"path": "/v/c.mp4", "name": "c.mp4", "duration": 4.0, "item_policy": "news_cue"},
]


def _make_app():
    adapter = NullPlayoutAdapter()
    app = BroadcastApplication(playout_adapter=adapter)
    return app, app.playout_engine, adapter


def _assert_single_ownership(app):
    owners = app.output_ownership.owners()
    for ch in ("pgm_video", "pgm_audio"):
        owner = owners[ch]
        assert owner is None or owner["consumer_id"] == "playout"
    if app.state_manager.state is State.ON_AIR:
        assert owners["pgm_video"]["consumer_id"] == "playout"
        assert owners["pgm_audio"]["consumer_id"] == "playout"
    return owners


def test_hundred_mode_and_policy_transitions_no_conflict_or_duplicate_playback():
    """모드/정책 전환 100회 — 상태 충돌·중복 재생 없음 검증."""
    app, eng, adapter = _make_app()
    sm = app.state_manager
    own = app.output_ownership
    eng.load_items(ITEMS)
    eng.set_loop_mode("all")
    cycle = ["LOAD", "READY", "PLAY", "PAUSE", "PLAY", "TAKE",
             "HOLD", "READY", "PLAY", "STOP"]
    policies = ["hold", "auto_next", "news_cue", "loop"]

    total_commands = 0
    for round_no in range(10):
        eng.set_item_policy(round_no % 3, policies[round_no % len(policies)])
        for step, cmd in enumerate(cycle):
            result = eng.submit_command(cmd)
            total_commands += 1
            assert result["routed"] is True, (round_no, step, cmd, result)
            assert result["fallback"] is False, (round_no, step, cmd)
            assert sm.state is not State.ERROR, (round_no, step, cmd)
            # 중복 재생 없음: 활성 재생 세션은 항상 0 또는 1
            assert adapter.active_sessions in (0, 1)
            # PGM 소유자는 언제나 단일(playout) 이거나 없음
            owners = _assert_single_ownership(app)
            if sm.state is State.ON_AIR:
                assert adapter.mode == "play" and adapter.active_sessions == 1
            # 가끔 낡은 비동기 결과를 흘려도 폐기되어야 한다
            if step % 5 == 0:
                stale = eng.mark_cue_ready(999, token=-12345)
                assert stale["ok"] is False
            # 매 명령마다 세대가 증가한다
            assert sm.generation >= total_commands
    assert total_commands == 100
    assert sm.state is State.IDLE
    assert own.owner("pgm_video") is None and own.owner("pgm_audio") is None
    assert adapter.active_sessions == 0
    assert eng._counters["routed"] == 100
    assert eng._counters["commands"] == 100
    hist = sm.snapshot()["history"]
    assert hist and all(r["to"] != "ERROR" for r in hist)
    assert len(hist) <= 64
    # 낡은 결과 폐기 카운터가 실제로 올라갔다
    assert eng._counters["stale_results_ignored"] >= 10


def test_pvw_cue_then_take_switches_ownership_without_pvw_invading_pgm():
    """PVW 큐잉 → TAKE 소유권 전환: PGM 단일 소유, PVW 는 PGM 미침범."""
    app, eng, adapter = _make_app()
    sm = app.state_manager
    own = app.output_ownership
    eng.load_items(ITEMS)

    assert eng.submit_command("LOAD")["routed"]
    assert eng.submit_command("READY")["routed"]
    # READY → PVW 에 0번 준비, 아직 PGM 소유자 없음
    assert eng.cue_manager.pvw_index == 0 and eng.cue_manager.pvw_ready
    assert own.owner("pgm_video") is None

    res = eng.submit_command("TAKE")
    assert res["routed"] and sm.state is State.ON_AIR
    assert eng.playlist.current == 0 and adapter.current == 0
    assert adapter.take_calls == 1 and adapter.active_sessions == 1
    owners = _assert_single_ownership(app)
    assert owners["pgm_video"]["consumer_id"] == "playout"
    assert owners["pgm_audio"]["consumer_id"] == "playout"
    assert owners["pvw_video"] is None and owners["pvw_audio"] is None
    # TAKE 뒤 PVW 에는 다음 항목(1)이 다시 준비된다
    assert eng.cue_manager.pvw_index == 1 and eng.cue_manager.pvw_ready
    assert eng.cue_manager.pgm_slot != "A" or eng.cue_manager.pvw_slot == "B"

    # PVW(미리보기)가 PGM 소유권을 요청하면 차단된다
    blocked = own.acquire("pgm_video", "preview", engine="pvw")
    assert blocked["ok"] is False
    assert blocked["reason"] == "pvw_cannot_change_pgm"
    blocked_audio = own.acquire("pgm_audio", "preview_engine", engine="preview")
    assert blocked_audio["ok"] is False
    assert own.owners()["pgm_video"]["consumer_id"] == "playout"
    assert own.owners()["pgm_audio"]["consumer_id"] == "playout"
    # PVW 채널은 독립적으로 쓰이며 PGM 소유자에 영향 없음
    assert own.acquire("pvw_video", "preview", engine="pvw")["ok"]
    assert own.acquire("pvw_audio", "preview", engine="pvw")["ok"]
    assert own.owners()["pgm_video"]["consumer_id"] == "playout"
    assert own.owners()["pgm_audio"]["consumer_id"] == "playout"
    # PGM 이 재생 중인 항목을 PVW 에 다시 세우지 못한다
    same = eng.cue_manager.cue(0, current_pgm=0, pgm_playing=True,
                               call_adapter=False)
    assert same["ok"] is False and same["reason"] == "same_as_pgm"
    # PVW 큐잉은 PGM 재생 상태를 바꾸지 않는다
    before = (adapter.mode, adapter.current, eng.playlist.current)
    assert eng.cue_next()["ok"] is True
    assert (adapter.mode, adapter.current, eng.playlist.current) == before
    assert own.owners()["pgm_video"]["consumer_id"] == "playout"

    # 두 번째 TAKE → 1번 항목, 소유자는 여전히 단일(playout)
    res = eng.submit_command("TAKE")
    assert res["routed"] and sm.state is State.ON_AIR
    assert eng.playlist.current == 1 and adapter.take_calls == 2
    assert adapter.active_sessions == 1
    assert _assert_single_ownership(app)["pgm_video"]["consumer_id"] == "playout"
    # 전환 기록에도 소유권 이탈·중복 없음
    transitions = [t for t in own.recent_transitions(limit=100)
                   if t["ok"] and t["channel"] == "pgm_video"]
    assert transitions and all(t["consumer_id"] == "playout"
                               for t in transitions)


def test_news_cue_sheet_item_policies_on_single_playout_engine():
    """뉴스 큐시트 항목별 정책(hold/auto_next/news_cue)이 단일 엔진 위에서 동작."""
    bus = None
    app, eng, adapter = _make_app()
    bus = app.event_bus
    sm = app.state_manager
    own = app.output_ownership
    eng.playlist.kind = "news_cue"
    eng.load_items([
        {"path": "/news/1.mp4", "name": "뉴스1", "duration": 5,
         "item_policy": "hold"},
        {"path": "/news/2.mp4", "name": "뉴스2", "duration": 5,
         "item_policy": "auto_next"},
        {"path": "/news/3.mp4", "name": "뉴스3", "duration": 5,
         "item_policy": "news_cue"},
        {"path": "/news/4.mp4", "name": "뉴스4", "duration": 5,
         "item_policy": "auto_next"},
    ])
    assert eng.playlist.policy(0) == "hold"
    assert eng.playlist.policy(1) == "auto_next"
    assert eng.playlist.policy(2) == "news_cue"
    # 뉴스 전용 별도 엔진/상태관리자가 없다 — 단일 PlayoutEngine·StateManager
    assert eng.state_manager is sm
    assert eng.scheduler.state_manager is sm
    for cmd in ("LOAD", "READY", "PLAY"):
        assert eng.submit_command(cmd)["routed"] is True
    assert sm.state is State.ON_AIR
    assert eng.playlist.current == 0 and adapter.mode == "play"

    # 1) hold: 항목이 끝나면 다음 첫 화면 대기(운영자 ▶ 재생 대기)
    out = eng.on_item_end()
    assert out["decision"]["policy"] == "hold"
    assert out["decision"]["action"] == "standby_next"
    assert out["decision"]["needs_operator"] is True
    assert adapter.mode == "standby"             # 자동 재생 아님
    assert eng.playlist.current == 1
    assert own.owners()["pgm_video"]["consumer_id"] == "playout"
    assert eng.submit_command("PLAY")["routed"] is True   # 운영자 재생
    assert adapter.mode == "play" and eng.playlist.current == 1

    # 2) auto_next: 항목이 끝나면 PVW 에 준비된 다음을 자동으로 이어 재생
    take_before = adapter.take_calls
    out = eng.on_item_end()
    assert out["decision"]["policy"] == "auto_next"
    assert out["decision"]["action"] == "auto_next"
    assert out["decision"]["needs_operator"] is False
    assert out["decision"]["swap_from_pvw"] is True
    assert adapter.take_calls == take_before + 1  # TAKE 경로로 즉시 전환
    assert adapter.mode == "play" and adapter.active_sessions == 1
    assert eng.playlist.current == 2

    # 3) news_cue: 자동 송출 없이 PVW 에만 다음을 큐잉, PGM 은 그대로
    pgm_before = (adapter.mode, adapter.current, eng.playlist.current)
    take_before = adapter.take_calls
    out = eng.on_item_end()
    assert out["decision"]["policy"] == "news_cue"
    assert out["decision"]["action"] == "news_standby"
    assert out["decision"]["needs_operator"] is True
    assert out["applied"]["pgm_untouched"] is True
    assert (adapter.mode, adapter.current, eng.playlist.current) == pgm_before
    assert adapter.take_calls == take_before       # 자동 TAKE 없음
    assert eng.cue_manager.pvw_index == 3 and eng.cue_manager.pvw_ready
    assert own.owners()["pgm_video"]["consumer_id"] == "playout"
    # 운영자 TAKE → 같은 단일 엔진 경로로 3번이 PGM 에 올라간다
    res = eng.submit_command("TAKE")
    assert res["routed"] and sm.state is State.ON_AIR
    assert eng.playlist.current == 3 and adapter.current == 3
    assert adapter.active_sessions == 1
    assert own.owners()["pgm_video"]["consumer_id"] == "playout"
    assert own.owners()["pgm_audio"]["consumer_id"] == "playout"

    # 모든 이벤트가 하나의 공유 버스(단일 엔진)에 engine 이름과 함께 쌓인다
    engines = {e["engine"] for e in bus.history()}
    assert "core" in engines and "playback" in engines
    assert "COMMAND_COMPLETED" in {e["event"] for e in bus.history()}
    assert "OUTPUT_OWNER_CHANGED" in {e["event"] for e in bus.history()}
    snap = eng.snapshot()
    assert snap["engine"] == "single"
    assert snap["playlist"]["kind"] == "news_cue"
    assert snap["transition"]["action"] == "news_standby"


def test_v228_program_status_and_os_status_http_compatibility():
    old_port = server.PORT
    old_app = server._BROADCAST_OS
    old_err = server._BROADCAST_OS_ERROR
    server._BROADCAST_OS = None
    server._BROADCAST_OS_ERROR = ""
    reset_application()
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
    port = httpd.server_address[1]
    server.PORT = port
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    baseline_program_keys = {
        "mode", "play_mode", "ffmpeg", "current", "item", "path", "position",
        "duration", "remain", "next", "loop", "standard", "standard_label",
        "onair", "onair_hardware", "preview_only", "alert", "frames_out",
        "dropped", "preview_clients", "latency", "preview", "output",
        "outputs", "monitor", "total_items", "pgm_engine", "pvw_engine",
        "pgm_index", "pvw_index", "pgm_item", "pvw_item", "pvw_path",
        "pvw_ready", "pvw_pending", "pvw_error", "pvw_live", "live", "tally",
        "pgm_peak", "pgm_peak_db", "rec_peak_db", "manual_hold",
        "hold_pending", "hold_pending_name", "engine", "epoch",
    }
    try:
        with urllib.request.urlopen(
                f"http://127.0.0.1:{port}/api/program/status", timeout=5) as r:
            assert r.status == 200
            prog = json.loads(r.read().decode("utf-8"))
        assert baseline_program_keys <= set(prog)
        assert prog["mode"] in ("stop", "standby", "play", "pause", "end-hold")
        assert isinstance(prog["epoch"], int)
        assert isinstance(prog["outputs"], dict)
        assert {"pgm", "pvw"} <= set(prog["outputs"])
        assert {"frame_process_ms", "frame_process_avg_ms",
                "frame_process_max_ms", "samples", "output_wait_ms",
                "output_latency_ms"} <= set(prog["latency"])
        assert prog["engine"] == "single"

        # 기존 POST /api/program/stop 응답 형식(ok·message·program) 유지
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/program/stop", data=b"{}",
            headers={"Content-Type": "application/json",
                     "X-Session-Token": server.SESSION_TOKEN,
                     "Origin": f"http://127.0.0.1:{port}"})
        with urllib.request.urlopen(req, timeout=5) as r:
            assert r.status == 200
            stop_res = json.loads(r.read().decode("utf-8"))
        assert stop_res["ok"] is True
        assert isinstance(stop_res["message"], str) and stop_res["message"]
        assert baseline_program_keys <= set(stop_res["program"])
        assert stop_res["program"]["mode"] == "stop"

        # /api/os/status 는 Phase 2 키를 유지하고 playout/scheduler 요약을 더한다
        with urllib.request.urlopen(
                f"http://127.0.0.1:{port}/api/os/status", timeout=5) as r:
            os_body = json.loads(r.read().decode("utf-8"))
        assert os_body["ok"] is True
        assert os_body["phase"] == "phase2-core"      # Phase 2 시험 호환 값 유지
        assert os_body["phase3"] == "phase3-playout"
        assert set(os_body["ownership"]["owners"]) == {
            "pgm_video", "pgm_audio", "pvw_video", "pvw_audio"}
        for key in ("state", "generation", "counters", "history",
                    "allowed_commands"):
            assert key in os_body["state"]
        assert os_body["playout"]["engine"] == "single"
        assert os_body["playout"]["adapter"] == "ProgramPlayer"
        assert "pending_count" in os_body["scheduler"]
        assert "next_due" in os_body["scheduler"]
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=3)
        server.PORT = old_port
        server._BROADCAST_OS = old_app
        server._BROADCAST_OS_ERROR = old_err
        reset_application()
        try:
            server.PROGRAM.stop_clock()
        except Exception:
            pass


class FakeProgramPlayer:
    """server._program_command 라우팅 확인용 최소 ProgramPlayer 대역."""

    def __init__(self):
        self.lock = threading.RLock()
        self.mode = "stop"
        self.items = [{"id": "a", "path": "/fake/a.mp4", "name": "a.mp4",
                       "duration": 5}]
        self.current = 0
        self.position = 0.0
        self.std = {"num": 30000, "den": 1001}
        self.pvw_index = 0
        self.pvw_ready = True
        self.pvw_pending = False
        self.pvw_error = ""
        self.loop = "off"
        self.play_calls = 0
        self.pause_calls = 0
        self.take_calls = 0
        self.stop_calls = 0

    def current_item(self):
        with self.lock:
            if 0 <= self.current < len(self.items):
                return self.items[self.current]
            return None

    def item_frames(self, item):
        return int(round(float(item.get("duration") or 1) * 30000 / 1001))

    def play(self):
        with self.lock:
            self.play_calls += 1
            self.mode = "play"
            return True, f"재생: {self.items[self.current]['name']}"

    def pause(self):
        with self.lock:
            self.pause_calls += 1
            if self.mode != "play":
                return False, "재생 중이 아닙니다."
            self.mode = "pause"
            return True, "일시정지: a.mp4 (소리는 무음)"

    def take(self):
        with self.lock:
            self.take_calls += 1
            self.mode = "play"
            return True, "TAKE: 1번 a.mp4을 PGM으로 올렸습니다."

    def stop(self):
        with self.lock:
            self.stop_calls += 1
            self.mode = "stop"
            return True, "정지했습니다 (PGM 블랙 + 무음 · PVW 스탠바이 유지)."


def test_server_program_commands_route_through_broadcast_os_and_preserve_results():
    old_program = server.PROGRAM
    old_app = server._BROADCAST_OS
    old_err = server._BROADCAST_OS_ERROR
    fake = FakeProgramPlayer()
    server.PROGRAM = fake
    app = BroadcastApplication()
    server._BROADCAST_OS = app
    server._BROADCAST_OS_ERROR = ""
    try:
        engine = app.playout_engine
        sm = app.state_manager
        own = app.output_ownership

        # PVW 준비 완료(실제 모드 stop + pvw_ready) → PLAY 가 정식 경로로 라우팅
        ok, msg = server._program_command("play", fake.play)
        assert ok is True and msg == "재생: a.mp4"
        assert fake.play_calls == 1                 # 정확히 한 번 실행
        assert sm.state is State.ON_AIR
        assert engine.adapter.name == "ProgramPlayer"
        assert own.owners()["pgm_video"]["consumer_id"] == "playout"
        assert own.owners()["pgm_audio"]["consumer_id"] == "playout"
        assert engine._last_command["routed"] is True

        # PAUSE → PAUSED 로 라우팅
        ok, msg = server._program_command("pause", fake.pause)
        assert ok is True and msg == "일시정지: a.mp4 (소리는 무음)"
        assert fake.pause_calls == 1
        assert sm.state is State.PAUSED

        # PLAY(재개) → PAUSED → ON_AIR
        ok, msg = server._program_command("play", fake.play)
        assert ok is True and msg == "재생: a.mp4"
        assert fake.play_calls == 2 and sm.state is State.ON_AIR
        assert own.owners()["pgm_video"]["consumer_id"] == "playout"

        # TAKE → ON_AIR 유지(같은 상태 명령 허용)
        ok, msg = server._program_command("take", fake.take)
        assert ok is True and msg == "TAKE: 1번 a.mp4을 PGM으로 올렸습니다."
        assert fake.take_calls == 1 and sm.state is State.ON_AIR

        # STOP → 출력 정리 확인 후 IDLE, PGM 소유권 해제
        ok, msg = server._program_command(
            "stop", fake.stop)
        assert ok is True and msg == "정지했습니다 (PGM 블랙 + 무음 · PVW 스탠바이 유지)."
        assert fake.stop_calls == 1
        assert sm.state is State.IDLE
        assert own.owner("pgm_video") is None and own.owner("pgm_audio") is None

        # 상태가 맞지 않으면 기존 동작을 그대로 실행하는 폴백(동작 100% 보존)
        app2 = BroadcastApplication()
        server._BROADCAST_OS = app2
        fake.mode = "stop"
        fake.pvw_ready = False
        before_calls = fake.play_calls
        ok, msg = server._program_command("play", fake.play)
        assert ok is True and msg == "재생: a.mp4"
        assert fake.play_calls == before_calls + 1
        assert app2.state_manager.state is State.IDLE
        fb = [e for e in app2.event_bus.history()
              if e["event"] == "PLAYOUT_LEGACY_FALLBACK"]
        assert fb and fb[-1]["command"] == "PLAY"

        # 정식 경로에서 기존 명령이 실패하면 결과(문구)를 한 글자도 바꾸지 않는다
        app3 = BroadcastApplication()
        server._BROADCAST_OS = app3
        fake.mode = "play"                          # 실제 재생 중 → ON_AIR 로 정렬됨
        ok, msg = server._program_command(
            "play", lambda: (False, "기존 오류 문구 그대로"))
        assert ok is False and msg == "기존 오류 문구 그대로"
        assert app3.state_manager.state is State.ON_AIR
        assert app3.playout_engine._counters["fallback"] == 0
    finally:
        server.PROGRAM = old_program
        server._BROADCAST_OS = old_app
        server._BROADCAST_OS_ERROR = old_err
        reset_application()
