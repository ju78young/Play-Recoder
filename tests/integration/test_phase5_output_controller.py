"""통합 시험 — Phase 5 Output Controller ↔ MediaPipeline ↔ PlayoutEngine ↔ /api/os/status."""
import json
import threading
import urllib.request
from http.server import ThreadingHTTPServer

import server
from app.application import BroadcastApplication
from app.bootstrap import reset_application
from app.core.state_manager import State
from app.media import FFmpegBackend, MediaPipeline, NullDecoderFactory
from app.output import (
    DeckLinkAdapter,
    DeviceManager,
    EVENT_OUTPUT_SDI_STARTED,
    EVENT_OUTPUT_SDI_STOPPED,
    NullDeckLinkAdapter,
    SDIController,
    SimulatedDeckLinkAdapter,
)
from app.playback.playout_engine import (
    EVENT_PLAYOUT_OUTPUT_FAILED,
    EVENT_PLAYOUT_OUTPUT_STARTED,
    NullPlayoutAdapter,
)

DUO2 = [
    {"name": "DeckLink Duo 2 (1)", "input": True, "output": True, "numbered": True},
    {"name": "DeckLink Duo 2 (2)", "input": True, "output": True, "numbered": True},
    {"name": "DeckLink Duo 2 (3)", "input": True, "output": True, "numbered": True},
    {"name": "DeckLink Duo 2 (4)", "input": True, "output": True, "numbered": True},
]
ITEMS = [
    {"path": "/v/a.mp4", "name": "a.mp4", "duration": 4.0, "item_policy": "hold"},
    {"path": "/v/b.mp4", "name": "b.mp4", "duration": 4.0,
     "item_policy": "auto_next"},
    {"path": "/v/c.mp4", "name": "c.mp4", "duration": 4.0, "item_policy": "news_cue"},
]


def _good_media(**kwargs):
    return MediaPipeline(
        decoder_factory=kwargs.pop("decoder_factory", NullDecoderFactory()),
        backend=kwargs.pop("backend", FFmpegBackend(which=lambda n: True)),
        **kwargs)


def _attach_sim_controller(app, devices=None, adapter=None):
    dm = DeviceManager(event_bus=app.event_bus,
                       devices=DUO2 if devices is None else devices)
    ad = adapter if adapter is not None else SimulatedDeckLinkAdapter(
        event_bus=app.event_bus)
    ctrl = SDIController(event_bus=app.event_bus,
                         output_ownership=app.output_ownership,
                         device_manager=dm, adapter=ad)
    assert app.set_output_controller(ctrl) is True
    return ctrl, dm, ad


def _events(app, name):
    return [e for e in app.event_bus.history(limit=300) if e["event"] == name]


def test_phase5_full_flow_media_then_output_confirm_single_direction():
    """명령 → StateManager → PlayoutEngine → MediaPipeline → OutputController → confirm."""
    media = _good_media()
    app = BroadcastApplication(playout_adapter=NullPlayoutAdapter(),
                               media_pipeline=media)
    ctrl, dm, ad = _attach_sim_controller(app)
    eng = app.playout_engine
    sm = app.state_manager
    own = app.output_ownership
    assert eng.media_pipeline is media
    assert eng.output_controller is ctrl
    eng.load_items(ITEMS)

    snap = app.status_snapshot(sample_resources=False, event_limit=5)
    # 기존 phase/phase3/phase4 호환 유지 + phase5 읽기 전용 노출
    assert snap["phase"] == "phase2-core"
    assert snap["phase3"] == "phase3-playout"
    assert snap["phase4"] == "phase4-media"
    assert snap["phase5"] == "phase5-output"
    assert snap["output"]["phase"] == "phase5-output"
    assert snap["output"]["attached"] is True
    assert snap["preview"]["phase"] == "phase5-output"
    assert snap["playout"]["phase5"] == "phase5-output"
    assert snap["playout"]["output"]["name"] == "SDIController"
    assert snap["output"]["name"] == "SDIController"

    assert eng.submit_command("LOAD")["routed"] is True
    assert sm.state is State.PREPARING
    assert eng.submit_command("READY")["routed"] is True
    assert sm.state is State.PREVIEW_READY
    assert ctrl.snapshot()["active"] is False

    # confirm_output 호출 순서: MediaPipeline.confirm_output() → OutputController.confirm_output()
    order = []
    orig_media_confirm = media.confirm_output

    def media_confirm():
        order.append("media")
        return orig_media_confirm()

    orig_ctrl_confirm = ctrl.confirm_output

    def ctrl_confirm(context=None):
        order.append("output")
        return orig_ctrl_confirm(context)

    media.confirm_output = media_confirm
    ctrl.confirm_output = ctrl_confirm

    res = eng.submit_command("PLAY")
    assert res["routed"] is True and res["fallback"] is False
    assert res["sm"]["ok"] is True
    assert res["sm"]["steps"] == ["receive", "validate_id_generation",
                                  "validate_state", "check_resources",
                                  "cleanup_existing", "execute_command",
                                  "confirm_output", "publish_event"]
    assert sm.state is State.ON_AIR
    assert order == ["media", "output"]            # 단방향 순서 고정
    assert media.state == "playing"

    # OutputOwnership PGM 소유자 1명 ↔ 컨트롤러 활성 싱크 1:1
    owners = own.owners()
    assert owners["pgm_video"]["consumer_id"] == "playout"
    assert owners["pgm_audio"]["consumer_id"] == "playout"
    osnap = ctrl.snapshot()
    assert osnap["active"] is True
    assert osnap["pgm"]["consumer_id"] == "playout"
    assert osnap["pgm"]["device"] == "DeckLink Duo 2 (1)"
    assert osnap["pairing"]["paired"] is True
    assert osnap["adapter"]["active_roles"] == ["pgm_out"]
    assert eng._counters["output_started"] == 1
    assert eng._counters["output_failed"] == 0
    assert _events(app, EVENT_OUTPUT_SDI_STARTED)
    assert _events(app, EVENT_PLAYOUT_OUTPUT_STARTED)

    # PAUSE: PGM 출력은 유지(정지 화면), 미디어는 일시정지 → 확인은 미디어가 막는다
    res = eng.submit_command("PAUSE")
    assert res["routed"] is True
    assert sm.state is State.PAUSED
    assert media.state == "paused"
    assert ctrl.confirm_output()[0] is True
    assert media.confirm_output() == (False, "media_not_playing")

    # PLAY(재개): 미디어 resume + 출력 컨트롤러는 같은 소유자로 유지(재시작 없음)
    res = eng.submit_command("PLAY")
    assert res["routed"] is True and sm.state is State.ON_AIR
    assert media.state == "playing"
    assert ctrl.snapshot()["pgm"]["device"] == "DeckLink Duo 2 (1)"

    # STOP: 출력 정지 + 소유권 해제 확인까지 통과해야 IDLE
    res = eng.submit_command("STOP")
    assert res["routed"] is True and res["sm"]["ok"] is True
    assert sm.state is State.IDLE
    assert ctrl.snapshot()["active"] is False
    assert ctrl.confirm_stopped() == (True, "")
    assert media.state == "stopped"
    assert media.confirm_stopped() == (True, "")
    owners = own.owners()
    assert owners["pgm_video"] is None and owners["pgm_audio"] is None
    assert ad.confirm_output("pgm_out") == (False, "output_not_started")
    assert _events(app, EVENT_OUTPUT_SDI_STOPPED)
    assert not _events(app, EVENT_PLAYOUT_OUTPUT_FAILED)
    json.dumps(app.status_snapshot(sample_resources=False, event_limit=5))


def test_phase5_output_hardware_required_blocks_on_air_fail_closed():
    media = _good_media()
    app = BroadcastApplication(playout_adapter=NullPlayoutAdapter(),
                               media_pipeline=media)
    ctrl, dm, ad = _attach_sim_controller(
        app, devices=[], adapter=NullDeckLinkAdapter(event_bus=app.event_bus))
    eng = app.playout_engine
    sm = app.state_manager
    own = app.output_ownership
    eng.load_items(ITEMS)
    assert eng.submit_command("LOAD")["routed"] is True
    assert eng.submit_command("READY")["routed"] is True
    assert sm.state is State.PREVIEW_READY

    res = eng.submit_command("PLAY")
    assert res["routed"] is False
    assert res["sm"]["ok"] is False
    assert "HARDWARE_REQUIRED" in res["sm"]["reason"]
    assert sm.state is State.PREVIEW_READY            # ON_AIR 차단
    # 미디어 세션·SDI 출력·PGM 소유권 모두 회수(fail-closed)
    assert media.state == "stopped"
    assert media.confirm_stopped() == (True, "")
    assert ctrl.snapshot()["active"] is False
    assert own.owner("pgm_video") is None and own.owner("pgm_audio") is None
    assert eng._counters["output_failed"] == 1
    assert eng._counters["output_confirm_failed"] == 1
    assert _events(app, EVENT_PLAYOUT_OUTPUT_FAILED)
    snap = app.status_snapshot(sample_resources=False, event_limit=5)
    assert snap["output"]["hardware_required"] is True
    assert snap["output"]["hardware_verified"] is False
    assert snap["output"]["attached"] is True
    assert "HARDWARE_REQUIRED" in snap["output"]["hardware_note"]


def test_phase5_output_confirm_failure_blocks_on_air_and_cleans_up():
    media = _good_media()
    app = BroadcastApplication(playout_adapter=NullPlayoutAdapter(),
                               media_pipeline=media)
    ctrl, dm, ad = _attach_sim_controller(app)
    eng = app.playout_engine
    sm = app.state_manager
    own = app.output_ownership
    # 어댑터가 시작은 했지만 확인 단계에서 죽은 상황
    ad.confirm_output = lambda role="pgm_out": (False, "output_not_alive")
    eng.load_items(ITEMS)
    eng.submit_command("LOAD")
    eng.submit_command("READY")
    res = eng.submit_command("PLAY")
    assert res["routed"] is False
    assert res["sm"]["ok"] is False
    assert res["sm"]["reason"] == "output_not_alive"
    assert sm.state is State.PREVIEW_READY
    assert media.state == "stopped"
    assert ctrl.snapshot()["active"] is False
    assert own.owner("pgm_video") is None and own.owner("pgm_audio") is None
    assert eng._counters["output_confirm_failed"] == 1
    failed = _events(app, EVENT_PLAYOUT_OUTPUT_FAILED)
    assert failed and failed[-1]["reason"] == "output_not_alive"


def test_phase5_legacy_playout_path_with_output_controller():
    media = _good_media()
    app = BroadcastApplication(media_pipeline=media)
    ctrl, dm, ad = _attach_sim_controller(app)
    eng = app.playout_engine
    sm = app.state_manager
    legacy_adapter = eng.adapter                     # NullPlayoutAdapter
    eng.load_items(ITEMS)
    eng.cue_next()                                   # 어댑터를 PREVIEW_READY 상태로

    res = eng.submit_command("PLAY", legacy_call=lambda: legacy_adapter.play(0),
                             source="ui")
    assert res["routed"] is True and res["fallback"] is False
    assert res["legacy"] == {"ok": True, "message": "playing"}
    assert sm.state is State.ON_AIR
    assert ctrl.confirm_output() == (True, "")
    assert app.output_ownership.owner("pgm_video")["consumer_id"] == "playout"

    res = eng.submit_command("STOP", legacy_call=legacy_adapter.stop, source="ui")
    assert res["routed"] is True and res["legacy"]["ok"] is True
    assert sm.state is State.IDLE
    assert ctrl.snapshot()["active"] is False
    assert ctrl.confirm_stopped() == (True, "")


def test_phase5_default_application_is_read_only_and_phase3_compat():
    app = BroadcastApplication(playout_adapter=NullPlayoutAdapter())
    eng = app.playout_engine
    assert eng.media_pipeline is None
    assert eng.output_controller is None             # 기본 조립은 관문 없음(동작 보존)
    assert app.output_controller is not None         # 상태 노출용으로만 존재
    snap = app.status_snapshot(sample_resources=False, event_limit=5)
    assert snap["phase"] == "phase2-core"
    assert snap["phase3"] == "phase3-playout"
    assert snap["phase4"] == "phase4-media"
    assert snap["phase5"] == "phase5-output"
    assert snap["output"]["attached"] is False
    assert snap["output"]["phase"] == "phase5-output"
    assert snap["output"]["hardware_required"] is True
    assert snap["output"]["hardware_verified"] is False
    assert snap["preview"]["phase"] == "phase5-output"
    assert snap["preview"]["pgm_untouched"] is True
    assert snap["preview"]["channels"]["pgm"]["queue"]["drop_oldest"] is True
    assert snap["media"]["attached"] is False
    json.dumps(snap)

    # Phase 3 동작 보존: 출력 관문 없이 NullPlayoutAdapter 로 ON_AIR/IDLE
    eng.load_items(ITEMS)
    eng.submit_command("LOAD")
    eng.submit_command("READY")
    assert eng.submit_command("PLAY")["routed"] is True
    assert app.state_manager.state is State.ON_AIR
    assert eng.submit_command("STOP")["routed"] is True
    assert app.state_manager.state is State.IDLE


def test_server_os_status_http_exposes_phase5_read_only():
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
    try:
        with urllib.request.urlopen(
                f"http://127.0.0.1:{port}/api/os/status", timeout=5) as r:
            assert r.status == 200
            body = json.loads(r.read().decode("utf-8"))
        # 기존 Phase 2~4 호환 필드 유지
        assert body["ok"] is True
        assert body["phase"] == "phase2-core"
        assert body["phase3"] == "phase3-playout"
        assert body["phase4"] == "phase4-media"
        assert set(body["ownership"]["owners"]) == {
            "pgm_video", "pgm_audio", "pvw_video", "pvw_audio"}
        # Phase 5 읽기 전용 노출
        assert body["phase5"] == "phase5-output"
        out = body["output"]
        assert out["phase"] == "phase5-output"
        assert out["name"] == "SDIController"
        assert out["attached"] is False
        assert out["hardware_required"] is True
        assert out["hardware_verified"] is False
        assert out["active"] is False
        assert "HARDWARE_REQUIRED" in out["hardware_note"]
        assert body["playout"]["phase5"] == "phase5-output"
        prev = body["preview"]
        assert prev["phase"] == "phase5-output"
        assert prev["name"] == "PreviewManager"
        assert prev["pgm_untouched"] is True
        assert prev["blocking"] is False
        # 같은 조회를 다시 해도 상태·기존 PROGRAM 동작을 바꾸지 않는다
        with urllib.request.urlopen(
                f"http://127.0.0.1:{port}/api/os/status", timeout=5) as r2:
            body2 = json.loads(r2.read().decode("utf-8"))
        assert body2["state"]["state"] == "IDLE"
        assert body2["phase5"] == "phase5-output"
        assert server.PROGRAM is not None
        app = server.broadcast_os()
        assert app is server.broadcast_os()
        assert app.playout_engine.output_controller is None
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
