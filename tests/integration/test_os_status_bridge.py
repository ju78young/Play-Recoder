"""통합 시험 — Broadcast OS Core 조립과 GET /api/os/status 비침습 브리지."""
import json
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

import server
from app.application import BroadcastApplication
from app.bootstrap import (
    create_application,
    get_application,
    init_application,
    is_initialized,
    reset_application,
)


def test_bootstrap_singleton_and_lifecycle():
    reset_application()
    assert is_initialized() is False
    a = init_application(app_version="2.2.8")
    b = init_application(app_version="9.9.9")
    assert a is b  # 같은 인스턴스 유지
    assert get_application() is a
    assert is_initialized() is True
    assert a.app_version == "2.2.8"
    reset_application()
    assert is_initialized() is False
    c = init_application(app_version="3.0.0")
    assert c is not a
    reset_application()


def test_application_status_snapshot_shape():
    app = create_application(app_version="2.2.8")
    assert isinstance(app, BroadcastApplication)
    snap = app.status_snapshot(sample_resources=False, event_limit=5)
    for key in ("app", "version", "phase", "state", "ownership",
                "resources", "events"):
        assert key in snap
    assert snap["app"] == "play-recoder-broadcast-os"
    assert snap["version"] == "2.2.8"
    assert snap["phase"] == "phase2-core"
    assert snap["state"]["state"] == "IDLE"
    assert snap["state"]["generation"] == 0
    for ch in ("pgm_video", "pgm_audio", "pvw_video", "pvw_audio"):
        assert ch in snap["ownership"]["owners"]
    assert snap["events"] == []


def test_core_modules_share_one_event_bus():
    app = create_application()
    assert app.state_manager.event_bus is app.event_bus
    assert app.output_ownership.event_bus is app.event_bus
    assert app.resource_manager.event_bus is app.event_bus

    app.output_ownership.acquire("pgm_video", "playout", engine="playout",
                                 item_id="clip_001")
    app.resource_manager.poll()
    events = app.event_bus.history()
    assert any(e["event"] == "OUTPUT_OWNER_CHANGED" for e in events)
    snap = app.status_snapshot(sample_resources=False, event_limit=50)
    assert any(e["event"] == "OUTPUT_OWNER_CHANGED" for e in snap["events"])
    assert snap["ownership"]["pgm_video"]["consumer_id"] == "playout"


def test_server_bridge_function_read_only():
    old_app = server._BROADCAST_OS
    old_err = server._BROADCAST_OS_ERROR
    try:
        server._BROADCAST_OS = None
        server._BROADCAST_OS_ERROR = ""
        body = server.broadcast_os_status()
        assert body["ok"] is True
        assert body["app"] == "play-recoder-broadcast-os"
        assert body["version"] == server.APP_VERSION
        assert body["state"]["state"] == "IDLE"
        assert body["state"]["generation"] == 0
        assert "ownership" in body and "resources" in body and "events" in body
        # 읽기 전용: 호출해도 기존 PROGRAM 상태·동작을 바꾸지 않는다
        assert server.PROGRAM is not None
        # 브리지 인스턴스는 싱글턴으로 재사용된다
        app = server.broadcast_os()
        assert app is not None
        assert server.broadcast_os() is app
        app2 = init_application()
        assert app2 is app
    finally:
        server._BROADCAST_OS = old_app
        server._BROADCAST_OS_ERROR = old_err
        reset_application()


def test_http_os_status_endpoint_and_existing_health():
    old_port = server.PORT
    old_app = server._BROADCAST_OS
    old_err = server._BROADCAST_OS_ERROR
    server._BROADCAST_OS = None
    server._BROADCAST_OS_ERROR = ""
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
    port = httpd.server_address[1]
    server.PORT = port  # Host 검증(_origin_ok)이 이 포트를 허용하도록
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        with urllib.request.urlopen(
                f"http://127.0.0.1:{port}/api/os/status", timeout=5) as resp:
            assert resp.status == 200
            raw = resp.read().decode("utf-8")
            ctype = resp.headers.get("Content-Type", "")
        body = json.loads(raw)
        assert "application/json" in ctype
        assert body["ok"] is True
        assert body["app"] == "play-recoder-broadcast-os"
        assert body["phase"] == "phase2-core"
        assert body["state"]["state"] == "IDLE"
        assert set(body["ownership"]["owners"]) == {
            "pgm_video", "pgm_audio", "pvw_video", "pvw_audio"}
        assert "resources" in body and "events" in body

        # 기존 /api/health 응답 형식은 그대로 유지된다
        with urllib.request.urlopen(
                f"http://127.0.0.1:{port}/api/health", timeout=5) as resp2:
            health = json.loads(resp2.read().decode("utf-8"))
        assert health["ok"] is True
        assert health["app"] == "play-recoder"
        assert health["version"] == server.APP_VERSION
        for key in ("pid", "busy", "busy_reason"):
            assert key in health

        # 알 수 없는 경로는 여전히 404 JSON
        try:
            urllib.request.urlopen(
                f"http://127.0.0.1:{port}/api/os/does-not-exist", timeout=5)
        except urllib.error.HTTPError as exc:
            assert exc.code == 404
            err = json.loads(exc.read().decode("utf-8"))
            assert err["error"] == "not found"
        else:
            raise AssertionError("404 expected")
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=3)
        server.PORT = old_port
        server._BROADCAST_OS = old_app
        server._BROADCAST_OS_ERROR = old_err
        reset_application()
