"""v2.3.9: E-VCR(Auto-News) 연동 — 클립 목록·evcr-playlist/1.0 불러오기·빈 슬롯·우클릭 메뉴.

- GET /api/clips (CORS 허용, 읽기 전용) / 별도 읽기 전용 포트(ClipsHandler)
- evcr-playlist/1.0: 지정 클립 자동 연결(id→path→name), 빈 슬롯 보존, 클립 없음(missing)
- Auto-News 서버 훅 프록시(오프라인·미인증에도 안내 JSON)
- 빈 슬롯을 서버 재생 엔진에서도 자리만 지키고 재생 대상에서 뺌
- 플레이리스트 저장·불러오기에서 빈 슬롯·E-VCR 속성 보존
- 플레이리스트 우클릭 메뉴(등록/교체·비우기·복제·이동·제목/메모·파일 위치 등)
"""
import json
import threading
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

import server


from frontend_bundle import frontend_source
def _index_html():
    return frontend_source(Path(server.BASE))


def _fake_probe(path):
    p = Path(path)
    if not p.exists():
        return None
    return {"path": str(p), "name": p.name, "duration": 5.0, "codec": "h264",
            "codec_label": "H.264", "width": 1920, "height": 1080,
            "field_order": "", "fps": "30000/1001", "audio": "pcm_s16le",
            "audio_tracks": [], "size": p.stat().st_size}


@pytest.fixture
def clip_env(monkeypatch, tmp_path):
    """임시 클립 폴더·업로드·플레이리스트 폴더로 서버 전역 경로를 바꾼다."""
    lib = tmp_path / "lib"
    uploads = tmp_path / "uploads"
    playlists = tmp_path / "playlists"
    legacy = tmp_path / "legacy_playlists"
    recordings = tmp_path / "recordings"
    for d in (lib, uploads, playlists, legacy, recordings):
        d.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(server, "UPLOAD_DIR", uploads)
    monkeypatch.setattr(server, "APP_DATA", tmp_path)
    monkeypatch.setattr(server, "PLAYLIST_DIR", playlists)
    monkeypatch.setattr(server, "LEGACY_PLAYLIST_DIR", legacy)
    monkeypatch.setattr(server, "probe", _fake_probe)
    server._CLIP_PROBE_CACHE.clear()
    return {"lib": lib, "uploads": uploads, "playlists": playlists,
            "recordings": recordings, "root": tmp_path}


def test_clip_entry_and_id_stable(tmp_path, monkeypatch):
    monkeypatch.setattr(server, "probe", _fake_probe)
    server._CLIP_PROBE_CACHE.clear()
    f = tmp_path / "1225_기상특보_VTR.mp4"
    f.write_bytes(b"0" * 32)
    e1 = server.clip_entry(f)
    e2 = server.clip_entry(f)
    assert set(e1) >= {"id", "name", "path", "duration_s", "size"}
    assert e1["id"] == e2["id"] and e1["id"].startswith("cl_")
    assert e1["name"] == "1225_기상특보_VTR"
    assert e1["path"] == str(f) and e1["size"] == 32 and e1["duration_s"] == 5.0
    other = tmp_path / "다른클립.mp4"
    other.write_bytes(b"1")
    assert server.clip_entry(other)["id"] != e1["id"]


def test_list_clips_folder_uploads_and_saved_playlists(clip_env):
    (clip_env["lib"] / "a.mp4").write_bytes(b"a")
    (clip_env["lib"] / "b.mxf").write_bytes(b"b")
    (clip_env["lib"] / "메모.txt").write_text("not a clip", encoding="utf-8")
    (clip_env["uploads"] / "c.mov").write_bytes(b"c")
    (clip_env["recordings"] / "rec.mp4").write_bytes(b"r")
    saved = clip_env["root"] / "saved_on_d_drive.mp4"
    saved.write_bytes(b"s")
    (clip_env["playlists"] / "뉴스.json").write_text(json.dumps({
        "name": "뉴스", "items": [{"path": str(saved)}, {"path": str(clip_env["lib"] / "a.mp4")}]},
        ensure_ascii=False), encoding="utf-8")
    settings = {"clip_library_dirs": [str(clip_env["lib"])]}
    clips = server.list_clips(settings=settings)
    names = [c["name"] for c in clips]
    assert names == sorted(names, key=str.casefold)
    assert {"a", "b", "c", "rec", "saved_on_d_drive"} <= set(names)
    assert "메모" not in names
    # 같은 경로는 한 번만 (폴더 + 저장 목록 중복 제거)
    assert sum(1 for c in clips if c["name"] == "a") == 1
    # clip_library_dirs 문자열(; 구분)도 받는다
    clips2 = server.list_clips(settings={"clip_library_dirs": str(clip_env["lib"])})
    assert sum(1 for c in clips2 if c["name"] == "a") == 1


def test_evcr_import_assigned_empty_missing(clip_env):
    (clip_env["lib"] / "1225_기상특보_VTR.mp4").write_bytes(b"a")
    (clip_env["lib"] / "1225_수도권_눈_VTR.mp4").write_bytes(b"b")
    (clip_env["lib"] / "1225_경제_동향_VTR.mp4").write_bytes(b"c")
    clips = server.list_clips(settings={"clip_library_dirs": [str(clip_env["lib"])]})
    by_name = {c["name"]: c for c in clips}
    payload = {
        "format": "evcr-playlist/1.0", "date": "2026-12-25", "news_id": "news1",
        "news_name": "정오 종합뉴스", "title": "정오 종합뉴스",
        "summary": {"total": 5, "assigned": 3, "empty": 2},
        "items": [
            # 1) id 로 매칭
            {"order": 1, "title": "기상특보", "slot_status": "assigned",
             "evcr_clip": {"id": by_name["1225_기상특보_VTR"]["id"], "name": "x", "path": ""}},
            # 2) 빈 슬롯 (evcr_clip null)
            {"order": 2, "title": "수도권 눈", "slot_status": "empty", "evcr_clip": None,
             "title_match_key": "수도권_눈"},
            # 3) path 로 매칭
            {"order": 3, "title": "경제 동향", "slot_status": "assigned",
             "evcr_clip": {"id": "", "name": "다른이름",
                           "path": str(clip_env["lib"] / "1225_경제_동향_VTR.mp4")}},
            # 4) slot_status=assigned 인데 evcr_clip 이 없으면 빈 슬롯으로 둔다
            {"order": 4, "title": "현장 연결", "slot_status": "assigned", "evcr_clip": None},
            # 5) 지정한 클립이 디스크에 없음 → missing (빈 슬롯처럼 교체 가능)
            {"order": 5, "title": "스포츠 하이라이트", "slot_status": "assigned",
             "evcr_clip": {"id": "", "name": "없는_클립_VTR", "path": "D:\\VTR\\없는_클립_VTR.mxf"}},
        ],
    }
    res = server.evcr_import_items(payload, clips=clips, source="file")
    assert res["ok"] and res["format"] == "evcr-playlist/1.0"
    assert res["summary"] == {"total": 5, "assigned": 3, "matched": 2, "missing": 1, "empty": 2}
    files = res["files"]
    assert len(files) == 5
    assert files[0]["slot_status"] == "assigned" and files[0]["empty"] is False
    assert files[0]["path"].endswith("1225_기상특보_VTR.mp4") and files[0]["title"] == "기상특보"
    assert files[0]["evcr_order"] == 1 and files[0]["duration"] == 5.0
    # 빈 슬롯: 버리지 않고 제목·순서를 유지한 채 클립 미지정으로
    assert files[1]["slot_status"] == "empty" and files[1]["empty"] is True
    assert files[1]["path"] == "" and files[1]["title"] == "수도권 눈" and files[1]["name"] == "수도권 눈"
    assert files[1]["evcr_clip"] is None and files[1]["evcr_order"] == 2
    assert files[1]["suggest_clip"]["name"] == "1225_수도권_눈_VTR"   # 추천만 하고 자동 배정 안 함
    assert files[2]["slot_status"] == "assigned" and files[2]["path"].endswith("1225_경제_동향_VTR.mp4")
    assert files[3]["slot_status"] == "empty" and files[3]["empty"] is True
    assert files[4]["slot_status"] == "missing" and files[4]["empty"] is True
    assert files[4]["path"] == "" and files[4]["evcr_requested"]["name"] == "없는_클립_VTR"
    assert "찾지 못했습니다" in files[4]["evcr_missing_reason"]


def test_evcr_import_name_match_and_manual(clip_env):
    (clip_env["lib"] / "1225_수동클립.mp4").write_bytes(b"m")
    clips = server.list_clips(settings={"clip_library_dirs": [str(clip_env["lib"])]})
    payload = {"format": "evcr-playlist/1.0", "items": [
        {"order": 1, "title": "수동", "slot_status": "assigned",
         "evcr_clip": {"id": "", "name": "1225_수동클립", "path": "", "manual": True}},
    ]}
    res = server.evcr_import_items(payload, clips=clips)
    assert res["files"][0]["slot_status"] == "assigned"
    assert res["files"][0]["path"].endswith("1225_수동클립.mp4")


def test_evcr_import_rejects_bad_payload():
    with pytest.raises(ValueError):
        server.evcr_import_items(["not", "a", "dict"], clips=[])
    with pytest.raises(ValueError):
        server.evcr_import_items({"format": "evcr-playlist/1.0"}, clips=[])
    with pytest.raises(ValueError):
        server.evcr_import_items({"format": "other/9", "items": []}, clips=[])


def test_evcr_fetch_remote_mock_server(clip_env, monkeypatch):
    (clip_env["lib"] / "a.mp4").write_bytes(b"a")
    monkeypatch.setattr(server, "UPLOAD_DIR", clip_env["uploads"])
    payload = {"format": "evcr-playlist/1.0", "date": "2026-12-25", "news_id": "news1",
               "items": [{"order": 1, "title": "기상특보", "slot_status": "empty", "evcr_clip": None}]}
    seen = {}

    class Fake(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            seen["path"] = self.path
            seen["auth"] = self.headers.get("Authorization")
            if self.path.startswith("/api/hooks/evcr?") and "deny" not in self.path:
                body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            else:
                self.send_response(401)
                self.send_header("Content-Length", "0")
                self.end_headers()

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Fake)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        base = f"127.0.0.1:{port}"          # 스킴 생략 → http:// 자동
        res = server.evcr_fetch_remote(base, "2026-12-25", "news1", token="tok-123")
        assert res["ok"] and res["status"] == "connected"
        assert res["source"] == "autonews" and res["count"] == 1
        assert res["files"][0]["slot_status"] == "empty"
        assert seen["path"] == "/api/hooks/evcr?date=2026-12-25&news=news1"
        assert seen["auth"] == "Bearer tok-123"
        # 토큰 없이는 Auto-News가 401 → 안내만 하고 깨지지 않는다
        res401 = server.evcr_fetch_remote(base, "deny")
        assert res401["ok"] is False and res401["status"] == "unauthorized"
        # 주소 미설정·형식 오류
        assert server.evcr_fetch_remote("")["status"] == "unconfigured"
        assert server.evcr_fetch_remote("ftp://x")["status"] == "invalid"
    finally:
        srv.shutdown()
        srv.server_close()
    # 오프라인 (닫힌 포트) → 예외 없이 안내 JSON
    off = server.evcr_fetch_remote(f"http://127.0.0.1:{port}", timeout=1.0)
    assert off["ok"] is False and off["status"] == "offline" and off["message"]


def test_clips_handler_readonly_and_cors(clip_env, monkeypatch):
    monkeypatch.setattr(server, "list_clips", lambda settings=None: [
        {"id": "cl_1", "name": "a", "path": "/x/a.mp4", "duration_s": 1.0, "size": 1}])
    srv = ThreadingHTTPServer(("127.0.0.1", 0), server.ClipsHandler)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        r = urllib.request.urlopen(f"http://127.0.0.1:{port}/api/clips", timeout=5)
        assert r.headers.get("Access-Control-Allow-Origin") == "*"
        d = json.loads(r.read())
        assert d == {"ok": True, "clips": [{"id": "cl_1", "name": "a", "path": "/x/a.mp4",
                                             "duration_s": 1.0, "size": 1}], "count": 1}
        req = urllib.request.Request(f"http://127.0.0.1:{port}/api/clips", method="OPTIONS")
        r = urllib.request.urlopen(req, timeout=5)
        assert r.status == 204
        assert r.headers.get("Access-Control-Allow-Origin") == "*"
        assert "GET" in r.headers.get("Access-Control-Allow-Methods", "")
        # 읽기 외 요청은 거부한다 (파일 쓰기·설정 변경 없음)
        req = urllib.request.Request(f"http://127.0.0.1:{port}/api/clips", data=b"{}",
                                     headers={"Content-Type": "application/json"})
        with pytest.raises(urllib.error.HTTPError) as e:
            urllib.request.urlopen(req, timeout=5)
        assert e.value.code == 405
        with pytest.raises(urllib.error.HTTPError) as e2:
            urllib.request.urlopen(f"http://127.0.0.1:{port}/api/settings", timeout=5)
        assert e2.value.code == 404
    finally:
        srv.shutdown()
        srv.server_close()


def test_main_handler_clips_cors_and_origin(clip_env, monkeypatch):
    monkeypatch.setattr(server, "list_clips", lambda settings=None: [])
    srv = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
    port = srv.server_address[1]
    monkeypatch.setattr(server, "PORT", port)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        r = urllib.request.urlopen(f"http://127.0.0.1:{port}/api/clips", timeout=5)
        assert r.headers.get("Access-Control-Allow-Origin") == "*"
        assert json.loads(r.read()) == {"ok": True, "clips": [], "count": 0}
        h = json.loads(urllib.request.urlopen(f"http://127.0.0.1:{port}/api/health", timeout=5).read())
        assert h["evcr_clips_port"] == server.EVCR_CLIPS_PORT
    finally:
        srv.shutdown()
        srv.server_close()


def test_program_load_keeps_empty_slots_and_skips_them(clip_env):
    a = clip_env["lib"] / "a.mp4"
    b = clip_env["lib"] / "b.mp4"
    a.write_bytes(b"a")
    b.write_bytes(b"b")
    p = server.ProgramPlayer()
    n = p.load([
        {"path": str(a), "name": "a.mp4"},
        {"path": "", "name": "빈 슬롯", "empty": True, "slot_status": "empty"},
        {"path": str(b), "name": "b.mp4"},
    ], current=0)
    assert n == 3 and len(p.items) == 3          # 빈 슬롯도 자리를 지킨다 (번호 어긋나지 않음)
    assert p.items[1]["empty"] is True and p.items[1]["path"] == ""
    assert p._playable(0) and not p._playable(1) and p._playable(2)
    assert p.next_playable(0) == 2 and p.prev_playable(2) == 0
    assert p.first_playable() == 0
    st = p.status()
    assert st["total_items"] == 3
    # 기존 동작: 경로 없는 보통 항목은 여전히 버린다
    p2 = server.ProgramPlayer()
    assert p2.load([{"path": ""}, {"path": str(a)}]) == 1


def test_playlist_api_roundtrip_keeps_empty_slots_and_evcr(clip_env, monkeypatch):
    (clip_env["lib"] / "1225_기상특보_VTR.mp4").write_bytes(b"a")
    monkeypatch.setattr(server, "UPLOAD_DIR", clip_env["uploads"])
    monkeypatch.setattr(server, "load_settings",
                        lambda: {**server.DEFAULT_SETTINGS,
                                 "clip_library_dirs": [str(clip_env["lib"])]})
    srv = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
    port = srv.server_address[1]
    monkeypatch.setattr(server, "PORT", port)
    threading.Thread(target=srv.serve_forever, daemon=True).start()

    def post(path, body):
        req = urllib.request.Request(f"http://127.0.0.1:{port}{path}",
                                     data=json.dumps(body).encode("utf-8"),
                                     headers={"Content-Type": "application/json",
                                              "X-Session-Token": server.SESSION_TOKEN})
        return json.loads(urllib.request.urlopen(req, timeout=10).read())

    try:
        items = [
            {"path": str(clip_env["lib"] / "1225_기상특보_VTR.mp4"), "title": "기상특보",
             "slot_status": "assigned", "evcr_order": 1,
             "evcr_clip": {"id": "x", "name": "1225_기상특보_VTR", "path": "p", "duration_s": 4},
             "stopAfter": True, "trimStart": 0, "trimEnd": None},
            {"path": "", "title": "수도권 눈", "empty": True, "slot_status": "empty",
             "evcr_order": 2, "suggest_clip": {"id": "y", "name": "1225_수도권_눈_VTR", "path": "/q.mp4"}},
            {"path": "", "title": "스포츠", "empty": True, "slot_status": "missing", "evcr_order": 3,
             "evcr_requested": {"name": "없는_클립_VTR", "path": "D:\\VTR\\없는_클립_VTR.mxf"}},
        ]
        r = post("/api/playlist/save", {"name": "evcr_test", "paths": [i["path"] for i in items],
                                         "items": items})
        assert r["ok"]
        d = json.loads(urllib.request.urlopen(
            f"http://127.0.0.1:{port}/api/playlist/load?name=evcr_test", timeout=10).read())
        files = d["files"]
        assert d["missing"] == [] and len(files) == 3
        assert files[0]["title"] == "기상특보" and files[0]["slot_status"] == "assigned"
        assert files[0]["path"].endswith("1225_기상특보_VTR.mp4")
        assert files[1]["empty"] is True and files[1]["slot_status"] == "empty"
        assert files[1]["path"] == "" and files[1]["title"] == "수도권 눈"
        assert files[1]["suggest_clip"]["name"] == "1225_수도권_눈_VTR"
        assert files[2]["slot_status"] == "missing" and files[2]["evcr_requested"]["name"] == "없는_클립_VTR"
        # 옛 경로 목록(paths) 형식도 그대로 읽는다
        (clip_env["playlists"] / "legacy_paths.json").write_text(json.dumps(
            {"name": "legacy_paths", "paths": [str(clip_env["lib"] / "1225_기상특보_VTR.mp4")]}),
            encoding="utf-8")
        old = json.loads(urllib.request.urlopen(
            f"http://127.0.0.1:{port}/api/playlist/load?name=legacy_paths", timeout=10).read())
        assert len(old["files"]) == 1 and old["files"][0]["name"].endswith(".mp4")
    finally:
        srv.shutdown()
        srv.server_close()


def test_evcr_endpoints_import_and_fetch(clip_env, monkeypatch):
    (clip_env["lib"] / "1225_기상특보_VTR.mp4").write_bytes(b"a")
    monkeypatch.setattr(server, "UPLOAD_DIR", clip_env["uploads"])
    monkeypatch.setattr(server, "load_settings",
                        lambda: {**server.DEFAULT_SETTINGS,
                                 "clip_library_dirs": [str(clip_env["lib"])]})
    srv = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
    port = srv.server_address[1]
    monkeypatch.setattr(server, "PORT", port)
    threading.Thread(target=srv.serve_forever, daemon=True).start()

    def post(path, body):
        req = urllib.request.Request(f"http://127.0.0.1:{port}{path}",
                                     data=json.dumps(body).encode("utf-8"),
                                     headers={"Content-Type": "application/json",
                                              "X-Session-Token": server.SESSION_TOKEN})
        return json.loads(urllib.request.urlopen(req, timeout=10).read())

    try:
        payload = {"format": "evcr-playlist/1.0", "date": "2026-12-25", "news_id": "news1",
                   "items": [
                       {"order": 1, "title": "기상특보", "slot_status": "assigned",
                        "evcr_clip": {"name": "1225_기상특보_VTR", "path": ""}},
                       {"order": 2, "title": "빈", "slot_status": "empty", "evcr_clip": None},
                   ]}
        r = post("/api/evcr/import", {"playlist": payload})
        assert r["ok"] and r["count"] == 2 and r["files"][0]["slot_status"] == "assigned"
        assert r["files"][1]["empty"] is True
        r2 = post("/api/evcr/import", payload)        # playlist 래핑 없이 보내도 받는다
        assert r2["ok"] and r2["count"] == 2
        bad = post("/api/evcr/import", {"playlist": {"items": "nope"}})
        assert bad["ok"] is False and "items" in bad["message"]
        # Auto-News 주소가 없으면 안내만
        off = post("/api/evcr/fetch", {"url": "http://127.0.0.1:1", "date": "2026-12-25"})
        assert off["ok"] is False and off["status"] == "offline"
    finally:
        srv.shutdown()
        srv.server_close()


def test_reveal_in_file_manager_commands(tmp_path):
    f = tmp_path / "clip.mp4"
    f.write_bytes(b"a")
    calls = []

    def popen(argv, **kw):
        calls.append(argv)

    ok, msg = server.reveal_in_file_manager(str(f), platform="win32", popen=popen)
    assert ok and calls[-1] == ["explorer", "/select," + str(f)]
    ok, _ = server.reveal_in_file_manager(str(f), platform="darwin", popen=popen)
    assert ok and calls[-1] == ["open", "-R", str(f)]
    ok, _ = server.reveal_in_file_manager(str(f), platform="linux", popen=popen)
    assert ok and calls[-1] == ["xdg-open", str(f.parent)]
    bad, msg = server.reveal_in_file_manager(str(tmp_path / "nope.mp4"), platform="win32", popen=popen)
    assert bad is False and "찾을 수 없" in msg
    bad2, _ = server.reveal_in_file_manager("", platform="win32", popen=popen)
    assert bad2 is False
    # 실패해도 예외를 던지지 않는다
    def boom(argv, **kw):
        raise OSError("no explorer")
    ok3, msg3 = server.reveal_in_file_manager(str(f), platform="win32", popen=boom)
    assert ok3 is False and "열지 못했습니다" in msg3


def test_evcr_clips_lan_port_startup():
    """실제 기동: 별도 읽기 전용 포트(PLAYRECODER_EVCR_PORT)로 /api/clips 가 열린다."""
    import os
    import socket
    import subprocess
    import sys
    import time

    def free_port():
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        p = s.getsockname()[1]
        s.close()
        return p

    port, evcr_port = free_port(), free_port()
    env = dict(os.environ, PLAYLIST_PORT=str(port), PLAYRECODER_EVCR_PORT=str(evcr_port))
    proc = subprocess.Popen([sys.executable, "server.py", "--no-browser", "--no-shortcut"],
                            cwd=str(server.BASE), env=env,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        d = None
        for _ in range(100):
            try:
                r = urllib.request.urlopen(f"http://127.0.0.1:{evcr_port}/api/clips", timeout=2)
                assert r.headers.get("Access-Control-Allow-Origin") == "*"
                d = json.loads(r.read())
                break
            except Exception:
                time.sleep(0.2)
        assert d is not None, "E-VCR 클립 API 포트가 열리지 않았습니다"
        assert d["ok"] is True and d["count"] == len(d["clips"])
    finally:
        proc.terminate()
        try:
            proc.wait(8)
        except Exception:
            proc.kill()


def test_index_html_evcr_ui_and_context_menu():
    html = _index_html()
    for token in ("btnEvcrImport", "btnFillEmpty", "btnEmptyOnly", "fillEmptyCount",
                  "evcrModal", "evcrUrl", "evcrDate", "evcrNews", "evcrToken",
                  "btnEvcrFetch", "evcrFile", "btnEvcrApply",
                  "clipModal", "clipSearch", "clipDirectPath", "btnClipClear",
                  "itemEditModal", "itemEditTitle", "itemEditNote",
                  "/api/evcr/import", "/api/evcr/fetch", "/api/clips", "/api/reveal",
                  "function isEmptySlot(it)", "function slotStatusOf(it)", "function showCtxMenu(",
                  "slot-empty", "slot-missing", "빈 슬롯 · 클립 미지정", "빈 슬롯 · 클립 없음",
                  "빈 슬롯만 보기", "빈 슬롯만 채우기"):
        assert token in html, token
    # 우클릭 메뉴 항목
    for label in ("PVW에 바로 올리기 (Cue)", "이 아이템 스탠바이 (PGM 첫 화면 대기)",
                  "클립 등록 (빈 슬롯 채우기)", "클립 교체", "클립 비우기 (빈 슬롯 유지)",
                  "제목·메모 수정", "파일 위치 열기", "📋 복사", "붙여넣기 (바로 아래)",
                  "복제 (바로 아래)", "다음 순서로 보내기", "위로 이동", "아래로 이동",
                  "맨 위로", "맨 아래로", "스킵 (재생에서 제외)", "삭제"):
        assert label in html, label
    # 빈 슬롯은 재생 대상에서 빠진다
    assert "if (isEmptySlot(it)) return true;" in html
    # 빈 슬롯을 서버 동기화에 함께 올린다
    assert "empty: !!it.empty, slot_status: slotStatusOf(it)" in html
    # 빈 슬롯만 채우기: 하나 채우면 다음 빈 슬롯으로 넘어간다
    assert "function findNextEmptySlot(from)" in html
    assert "openClipPicker(nextEmpty, { chain: true })" in html
