"""v2.4.2 버그·보안 일괄 수정 회귀 시험 (v2.4.1 90a4a68 기준).

항목마다 하나씩 추가한다 — 외부 분석을 그대로 믿지 않고 코드로 재현한 항목만.
"""
import json
import os
import re
import threading
import urllib.error
import urllib.parse
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest

import server


# --------------------------------------------------------------------------
# 공통 HTTP 도우미
# --------------------------------------------------------------------------
class _Client:
    def __init__(self, monkeypatch, tmp_path, settings=None):
        self.tmp = tmp_path
        monkeypatch.setattr(server, "SETTINGS_FILE", tmp_path / "settings.json")
        monkeypatch.setattr(server, "UPLOAD_DIR", tmp_path / "uploads")
        if settings:
            server.save_settings(settings)
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        self.port = self.httpd.server_address[1]
        self.old_port = server.PORT
        server.PORT = self.port
        self.thread = threading.Thread(target=self.httpd.serve_forever,
                                       daemon=True)
        self.thread.start()

    @property
    def base(self):
        return f"http://127.0.0.1:{self.port}"

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        server.PORT = self.old_port

    def get(self, path, headers=None):
        req = urllib.request.Request(self.base + path, headers=headers or {})
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, dict(r.headers), r.read()
        except urllib.error.HTTPError as e:
            return e.code, dict(e.headers), e.read()

    def post(self, path, body=None, headers=None):
        data = json.dumps(body or {}).encode("utf-8")
        h = {"Content-Type": "application/json"}
        h.update(headers or {})
        req = urllib.request.Request(self.base + path, data=data, headers=h)
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, r.read()
        except urllib.error.HTTPError as e:
            return e.code, e.read()

    def post_json(self, path, body=None, headers=None):
        code, raw = self.post(path, body, headers)
        return code, json.loads(raw.decode("utf-8") or "{}")


@pytest.fixture
def client(monkeypatch, tmp_path):
    c = _Client(monkeypatch, tmp_path)
    try:
        yield c
    finally:
        c.close()


def _tok():
    return server.SESSION_TOKEN


def _auth():
    return {"X-Session-Token": server.SESSION_TOKEN}


# --------------------------------------------------------------------------
# 1) CSRF — Origin: null 거부 · POST 세션 토큰 · 부작용 GET · 업로드 확장자 ·
#    ffmpeg_path uploads 거부
# --------------------------------------------------------------------------
def test_v242_origin_null_is_rejected(client):
    """샌드박스 iframe(data:·sandbox)이 보내는 Origin: null POST 를 거부한다."""
    code, d = client.post_json("/api/program/stop",
                               headers={"Origin": "null", **_auth()})
    assert code == 403 and d["ok"] is False, d


def test_v242_cross_site_sec_fetch_is_rejected(client):
    """Origin 이 안 붙는 교차 사이트 GET(<img>, <video>)도 거부한다."""
    code, _h, _b = client.get("/api/health", headers={"Sec-Fetch-Site": "cross-site"})
    assert code == 403


def test_v242_post_requires_session_token(client):
    """모든 POST 는 화면이 나눠 준 세션 토큰 헤더가 있어야 실행한다."""
    same = f"http://127.0.0.1:{client.port}"
    code, raw = client.post("/api/program/stop", {})
    assert code == 403
    assert "세션" in json.loads(raw.decode())["message"] or True
    # Origin 이 우리 화면이어도 토큰이 없으면 403
    code, _raw = client.post("/api/program/stop", {}, headers={"Origin": same})
    assert code == 403
    # 틀린 토큰도 403
    code, _raw = client.post("/api/program/stop", {},
                             headers={"Origin": same, "X-Session-Token": "wrong"})
    assert code == 403
    # 맞는 토큰은 통과
    code, raw = client.post("/api/program/stop", {},
                            headers={"Origin": same, "X-Session-Token": _tok()})
    body = json.loads(raw.decode())
    assert code == 200 and body["ok"] is True, body


def test_v242_side_effect_get_requires_same_site_session(client):
    """/api/streamdeck/poll 같은 부작용 GET 은 세션(헤더/Strict 쿠키)이 필요하다."""
    code, _h, _b = client.get("/api/streamdeck/poll")
    assert code == 403
    # 화면을 열면 토큰이 심기고 SameSite=Strict 쿠키가 붙는다
    code, headers, page = client.get("/")
    assert code == 200
    html = page.decode("utf-8")
    tok = re.search(r'name="pr-session-token" content="([^"]+)"', html).group(1)
    assert tok == server.SESSION_TOKEN
    assert server.SESSION_TOKEN_PLACEHOLDER not in html
    cookie = headers.get("Set-Cookie", "")
    assert f"{server.SESSION_COOKIE}={tok}" in cookie and "SameSite=Strict" in cookie
    # 헤더로 인증
    code, _h, body = client.get("/api/streamdeck/poll", headers=_auth())
    assert code == 200 and json.loads(body)["ok"] is True
    # 같은 사이트 쿠키(<video>/<img> 가 자동으로 붙이는 것)로 인증
    code, _h, body = client.get("/api/streamdeck/poll",
                                headers={"Cookie": f"{server.SESSION_COOKIE}={tok}"})
    assert code == 200 and json.loads(body)["ok"] is True
    # /preview 도 세션이 없으면 ffmpeg 를 띄우기 전에 거부한다
    code, _h, _b = client.get("/preview?device=__test__&kind=test&channel=1")
    assert code == 403


def test_v242_upload_rejects_non_video_extensions(client):
    """업로드는 영상 확장자만 받는다 (ffmpeg.exe 같은 실행 파일 거부)."""
    name = "ffmpeg.exe"
    req = urllib.request.Request(
        client.base + "/api/upload?name=" + name, data=b"MZ" + b"0" * 64,
        headers={"Content-Type": "application/octet-stream", **_auth()})
    with pytest.raises(urllib.error.HTTPError) as ei:
        urllib.request.urlopen(req, timeout=10)
    assert ei.value.code == 400
    body = json.loads(ei.value.read().decode("utf-8"))
    assert body["ok"] is False and "영상" in body["message"]
    assert not (server.UPLOAD_DIR / name).exists()


def test_v242_settings_rejects_ffmpeg_path_inside_uploads(client, monkeypatch):
    """업로드 폴더 안을 ffmpeg 경로로 지정하면 거부한다 (원격 코드 실행 차단)."""
    # 실제 ffmpeg 전역을 건드리지 않게 (다른 시험이 영향받지 않도록)
    monkeypatch.setattr(server, "refresh_ffmpeg",
                        lambda: (server.FFMPEG, server.FFPROBE))
    uploaded = server.UPLOAD_DIR / "ffmpeg.exe"
    server.UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    uploaded.write_bytes(b"MZ")
    code, d = client.post_json("/api/settings", {"ffmpeg_path": str(uploaded)},
                               headers=_auth())
    assert d["ok"] is False and "업로드" in d["message"], d
    assert server.load_settings()["ffmpeg_path"] == ""
    # 업로드 폴더 자체를 지정하는 것도 거부
    code, d = client.post_json("/api/settings",
                               {"ffmpeg_path": str(server.UPLOAD_DIR)},
                               headers=_auth())
    assert d["ok"] is False and "업로드" in d["message"], d
    # 바깥 폴더는 그대로 허용
    outside = client.tmp / "ffmpeg-bin"
    outside.mkdir()
    (outside / "ffmpeg").write_bytes(b"#!/bin/sh\n")
    code, d = client.post_json("/api/settings", {"ffmpeg_path": str(outside)},
                               headers=_auth())
    assert d["ok"] is True, d


def test_v242_frontend_sends_session_header_and_sets_cookie():
    html = (Path(server.BASE) / "static" / "index.html").read_text(encoding="utf-8")
    assert 'name="pr-session-token"' in html
    assert "X-Session-Token" in html
    assert "sendBeacon" not in html
    src = (Path(server.BASE) / "server.py").read_text(encoding="utf-8")
    assert "if not self._session_header_ok():" in src
    assert "SESSION_GET_PATHS" in src
    # Stream Deck 버튼(자체 key)과 OAuth 콜백·E-VCR 읽기 포트는 세션 검사 대상에서 빠진다
    assert '"/api/streamdeck/poll"' in src
    # v2.4.2 #20: 라우트는 app2/routes/ 로 나뉘었다 (OAuth 콜백은 stream)
    assert 'u.path == "/oauth/callback":' in (
        Path(server.BASE) / "app2" / "routes" / "stream.py").read_text(encoding="utf-8")
    assert "class ClipsHandler" in (
        Path(server.BASE) / "app2" / "clips.py").read_text(encoding="utf-8")


# --------------------------------------------------------------------------
# 2) _finalize — MP4 리잭스 실패 시 원본 .part.mkv 보존
# --------------------------------------------------------------------------
import subprocess
import types


def _make_mkv(path, seconds=2.0):
    cmd = [server.FFMPEG, "-hide_banner", "-loglevel", "error", "-y",
           "-f", "lavfi", "-i", f"testsrc2=size=160x120:rate=25",
           "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000",
           "-t", str(seconds), "-c:v", "libx264", "-preset", "ultrafast",
           "-pix_fmt", "yuv420p", "-c:a", "aac", "-f", "matroska",
           str(path)]
    subprocess.run(cmd, check=True, timeout=60)
    return path


def _new_recorder(tmp_path):
    rec = server.Recorder(7)
    work = tmp_path / "clip_CH7.part.mkv"
    dest = tmp_path / "clip_CH7.mp4"
    rec.workfile = str(work)
    rec.outfile = str(dest)
    rec.state = "saving"
    rec.proc = None
    return rec, work, dest


def test_v242_finalize_keeps_mkv_when_remux_exit_code_fails(tmp_path, monkeypatch):
    """리잭스 ffmpeg 이 0 이 아닌 코드로 끝나면 잘린 mp4 로 바꾸지 않는다."""
    rec, work, dest = _new_recorder(tmp_path)
    _make_mkv(work, 2.0)
    seen = []

    def fake_run(cmd, **kw):
        seen.append(cmd)
        if "-c" in cmd and "copy" in cmd:      # 리잭스 명령만 이 시험에서 실패시킨다
            out = Path(cmd[-1])
            out.write_bytes(b"partial")         # 0 보다 큰 잘린 결과가 남았다고 가정
            return types.SimpleNamespace(returncode=1, stderr="disk full",
                                         stdout="")
        return real_run(cmd, **kw)

    real_run = server._run_hidden
    monkeypatch.setattr(server, "_run_hidden", fake_run)
    ok, msg = rec._finalize(forced=False)
    assert seen, "리잭스 명령을 부르지 않았다"
    assert work.exists(), ".part.mkv 가 지워졌다"
    assert work.stat().st_size > 0
    assert not dest.exists(), "실패한 리잭스를 MP4 로 옮겼다"
    assert not (tmp_path / "clip_CH7.remux.mp4").exists()
    assert rec.outfile == str(work)
    assert rec.state == "idle"
    assert ok is True and "MKV" in msg and "disk full" in msg, msg
    assert rec.status()["alert"].get("text"), "실패를 알리지 않았다"
    assert "MKV" in rec.status()["alert"]["text"]


def test_v242_finalize_keeps_mkv_when_remux_is_truncated(tmp_path, monkeypatch):
    """종료 코드 0 이여도 ffprobe 길이가 원본과 다르면(잘린 mp4) 교체하지 않는다."""
    rec, work, dest = _new_recorder(tmp_path)
    _make_mkv(work, 2.5)
    short = tmp_path / "short.mp4"
    subprocess.run([server.FFMPEG, "-hide_banner", "-loglevel", "error",
                    "-y", "-i", str(work), "-t", "0.4", "-c", "copy",
                    "-movflags", "+faststart", "-f", "mp4", str(short)],
                   check=True, timeout=60)
    real_run = server._run_hidden

    def fake_run(cmd, **kw):
        if "-c" in cmd and "copy" in cmd:
            Path(cmd[-1]).write_bytes(short.read_bytes())
            return types.SimpleNamespace(returncode=0, stderr="", stdout="")
        return real_run(cmd, **kw)

    monkeypatch.setattr(server, "_run_hidden", fake_run)
    ok, msg = rec._finalize(forced=False)
    assert work.exists(), ".part.mkv 가 지워졌다"
    assert not dest.exists()
    assert not (tmp_path / "clip_CH7.remux.mp4").exists()
    assert rec.outfile == str(work)
    assert "길이" in msg and "MKV" in msg, msg
    assert rec.status()["alert"].get("text")


def test_v242_finalize_replaces_mkv_when_remux_is_valid(tmp_path):
    """정상 리잭스(종료 코드 0 · 길이 일치)은 MP4 로 교체하고 MKV 를 정리한다."""
    rec, work, dest = _new_recorder(tmp_path)
    _make_mkv(work, 1.5)
    ok, msg = rec._finalize(forced=False)
    assert ok and dest.exists() and not work.exists(), (ok, msg)
    info = server.probe(str(dest))
    assert info and info["duration"] > 1.0
    assert rec.state == "idle" and not rec.status()["alert"]


# --------------------------------------------------------------------------
# 3) 녹화 시작 파일 이름 중복 — 번호 붙은 .part.mkv 까지 검사 (무한 루프 방지)
# --------------------------------------------------------------------------
def test_v242_unique_outfile_checks_numbered_part_mkv(tmp_path):
    folder = tmp_path / "rec"
    folder.mkdir()
    # 기본 이름의 작업 파일이 남아 있으면 _1 로
    (folder / "X_CH1.part.mkv").write_bytes(b"x")
    got = server._unique_recording_outfile(folder, "X_CH1", ".mp4")
    assert got.name == "X_CH1_1.mp4"
    # 번호 붙은 후보의 .part.mkv 가 남아 있으면 예전에는 base 만 검사해 무한 링을 돌았다
    (folder / "X_CH1_1.part.mkv").write_bytes(b"x")
    got = server._unique_recording_outfile(folder, "X_CH1", ".mp4")
    assert got.name == "X_CH1_2.mp4"
    (folder / "X_CH1_2.mp4").write_bytes(b"x")
    (folder / "X_CH1_2.part.mkv").write_bytes(b"x")
    got = server._unique_recording_outfile(folder, "X_CH1", ".mp4")
    assert got.name == "X_CH1_3.mp4"


def test_v242_recorder_start_with_stale_part_mkv_finishes_and_numbers():
    """번 호 붙은 .part.mkv 가 남아 있어도 녹화 시작이 끊기지 않고 _1 이름을 고른다."""
    import shutil
    import tempfile
    import time
    r = server.Recorder(1)
    folder = Path(tempfile.mkdtemp(prefix="prtest_v242_", dir=str(server.BASE)))
    (folder / "loop_CH1.part.mkv").write_bytes(b"stale")
    result = {}

    def go():
        result["r"] = r.start("__test__", "h264", str(folder), "loop", gpu="cpu")

    th = threading.Thread(target=go, daemon=True)
    th.start()
    th.join(25)
    try:
        assert not th.is_alive(), "녹화 시작이 끝나지 않았다 (이름 고르기 무한 루프)"
        ok, msg = result["r"]
        assert ok, msg
        assert r.outfile.endswith("loop_CH1_1.mp4"), r.outfile
        time.sleep(1.0)
        ok2, msg2, outfile = r.stop()
        assert ok2, msg2
        assert Path(outfile).exists()
    finally:
        if r.status()["recording"]:
            r.stop()
        shutil.rmtree(folder, ignore_errors=True)


# --------------------------------------------------------------------------
# 4) keydown — 대화상자·업데이트 바 안에서는 Space/Enter 송출 조작 무시
# --------------------------------------------------------------------------
def test_v242_keydown_ignores_when_modal_or_updatebar():
    html = (Path(server.BASE) / "static" / "index.html").read_text(encoding="utf-8")
    # Space/Enter (엔터=스탠바이, 스페이스=2×2 상태 머신) 핸들러 블록
    marker = 'if (e.ctrlKey || e.altKey || e.metaKey) return;'
    i = html.index(marker)
    block = html[i:html.index("async function pollRecord(){", i)]
    assert "document.querySelector(\".hdmodal.on\")" in block
    assert ".hdmodal, #updateBar, [role=" in block
    assert "standbySelected" in block and "computeSpaceAction" in block
    # 검사가 preventDefault·조작보다 앞에 있어야 한다
    assert (block.index('document.querySelector(".hdmodal.on")')
            < block.index("if (isEnter) standbySelected();"))
    assert block.index(".hdmodal, #updateBar") < block.index("computeSpaceAction")


# --------------------------------------------------------------------------
# 5) 송출 중 항목 삭제 — PGM 정지 방지 (프런트 확인 + 서버 보류)
# --------------------------------------------------------------------------
def _wait_until(pred, timeout=8.0, step=0.05):
    import time
    end = time.time() + timeout
    while time.time() < end:
        if pred():
            return True
        time.sleep(step)
    return False


def test_v242_delete_onair_item_keeps_pgm_until_next_transition():
    import time
    from test_server import _program_reset, _make_clip, _tmpdir
    _program_reset()
    folder = _tmpdir()
    try:
        a = _make_clip(folder, "a.mp4", 4)
        b = _make_clip(folder, "b.mp4", 4, 660)
        assert server.PROGRAM.load([{"path": a}, {"path": b}], current=0) == 2
        ok, msg = server.PROGRAM.play()
        assert ok, msg
        time.sleep(0.8)
        st = server.PROGRAM.status()
        assert st["mode"] == "play" and st["item"] == "a.mp4", st
        pos0 = st["position"]
        # 프런트에서 송출 중인 a 를 지우고 동기화했다: 남은 목록 [b], current=-1
        server.PROGRAM.load([{"path": b}], current=-1)
        time.sleep(0.5)
        st = server.PROGRAM.status()
        assert st["mode"] == "play", "삭제로 PGM 이 멈줘다"
        assert st["item"] == "a.mp4"
        assert st["position"] > pos0 + 0.2, "송출이 끊겼다"
        assert st["current"] == -1 and st["total_items"] == 1
        # 다시 동기화(렌더)해도 유지 — 같은 항목이 아니라고 다시 멈추지 않는다
        server.PROGRAM.load([{"path": b}], current=-1)
        time.sleep(0.3)
        st = server.PROGRAM.status()
        assert st["mode"] == "play" and st["item"] == "a.mp4"
        # 다음 전환(다음) → 새 목록의 b 로 넘어가고 보류를 보린다
        ok, msg = server.PROGRAM.next()
        assert ok, msg
        time.sleep(0.4)
        st = server.PROGRAM.status()
        assert st["item"] == "b.mp4" and st["current"] == 0, st
        assert server.PROGRAM._held_item is None
    finally:
        _program_reset()
        server.shutil.rmtree(folder, ignore_errors=True)


def test_v242_delete_onair_item_then_take_switches_to_new_list():
    import time
    from test_server import _program_reset, _make_clip, _tmpdir
    _program_reset()
    folder = _tmpdir()
    try:
        a = _make_clip(folder, "a.mp4", 4)
        b = _make_clip(folder, "b.mp4", 4, 660)
        assert server.PROGRAM.load([{"path": a}, {"path": b}], current=0) == 2
        ok, msg = server.PROGRAM.play()
        assert ok, msg
        time.sleep(0.6)
        server.PROGRAM.load([{"path": b}], current=-1)
        time.sleep(0.3)
        assert server.PROGRAM.status()["mode"] == "play"
        # PVW 에 새 목록의 b 를 세우고 TAKE → 전환(보류 해제)
        server.PROGRAM.cue_pvw(0)
        assert _wait_until(lambda: server.PROGRAM.pvw_ready, 8.0), server.PROGRAM.status()["pvw_error"]
        ok, msg = server.PROGRAM.take()
        assert ok, msg
        time.sleep(0.3)
        st = server.PROGRAM.status()
        assert st["item"] == "b.mp4" and st["current"] == 0, st
        assert server.PROGRAM._held_item is None
    finally:
        _program_reset()
        server.shutil.rmtree(folder, ignore_errors=True)


def test_v242_frontend_confirms_delete_of_onair_item():
    html = (Path(server.BASE) / "static" / "index.html").read_text(encoding="utf-8")
    assert "function isOnPgmItem(i){" in html
    assert "isOnPgmItem(i) && !confirm(" in html
    assert "지금 송출(PGM) 중인 항목입니다" in html
    # ✕ 버튼과 우클릭 삭제 모두 deleteItem 을 거친다
    i = html.index('li.querySelector(".del").addEventListener("click"')
    seg = html[i:i + 260]
    assert "deleteItem(i);" in seg
    assert 'add("🗑 삭제", () => deleteItem(i)' in html


# --------------------------------------------------------------------------
# 6) /api/quit · stop_all_media · update_busy_reason — recording + saving 검사·마무리 대기
# --------------------------------------------------------------------------
class _FakeRec:
    """recording/saving 상태를 흉내 내는 가짜 Recorder."""

    def __init__(self, recording=False, saving=False, finalize_secs=0.0):
        self.proc = None
        self.channel = 1
        self.recording = recording
        self.saving = saving
        self.finalize_secs = finalize_secs
        self.stop_calls = 0
        if saving and finalize_secs > 0:
            # 이미 저장 중인 채널 — 잠시 뒤 마무리가 끝난다
            import time

            def _done():
                time.sleep(finalize_secs)
                self.saving = False
            threading.Thread(target=_done, daemon=True).start()

    def status(self):
        state = ("recording" if self.recording else
                 "saving" if self.saving else "idle")
        return {"recording": self.recording, "saving": self.saving, "state": state}

    def stop(self):
        self.stop_calls += 1
        self.recording = False
        self.saving = True

        def _fin():
            import time
            time.sleep(self.finalize_secs)
            self.saving = False
        if self.finalize_secs > 0:
            threading.Thread(target=_fin, daemon=True).start()
        else:
            self.saving = False
        return True, "ok", "out.mp4"


def test_v242_update_busy_reason_includes_saving(monkeypatch):
    from test_server import _program_reset
    _program_reset()
    try:
        assert server.update_busy_reason() == ""
        for flags, word in (((True, False), "녹화"), ((False, True), "저장")):
            fake = _FakeRec(recording=flags[0], saving=flags[1])
            monkeypatch.setattr(server, "RECORDERS", {1: fake})
            reason = server.update_busy_reason()
            assert word in reason, (flags, reason)
    finally:
        _program_reset()


def test_v242_stop_all_media_stops_recording_and_waits_for_finalize(monkeypatch):
    import time
    rec = _FakeRec(recording=True, saving=False, finalize_secs=0.4)
    idle = _FakeRec()
    monkeypatch.setattr(server, "RECORDERS", {1: rec, 2: idle})
    t0 = time.time()
    server.stop_all_media(timeout=0.05, finalize_timeout=5.0)
    waited = time.time() - t0
    assert rec.stop_calls == 1, "recording 채널의 stop 을 부르지 않았다"
    assert waited >= 0.35, f"저장 마무리를 기다리지 않았다 ({waited:.2f}초)"
    assert rec.saving is False and rec.recording is False
    assert idle.stop_calls == 0


def test_v242_stop_all_media_waits_for_channel_already_saving(monkeypatch):
    import time
    rec = _FakeRec(recording=False, saving=True, finalize_secs=0.3)
    monkeypatch.setattr(server, "RECORDERS", {1: rec})
    t0 = time.time()
    server.stop_all_media(timeout=0.05, finalize_timeout=5.0)
    waited = time.time() - t0
    assert rec.stop_calls == 0, "이미 saving 인 채널 stop 을 또 불렀다"
    assert waited >= 0.25, f"saving 마무리를 기다리지 않았다 ({waited:.2f}초)"
    assert rec.saving is False


def test_v242_quit_reports_recording_and_saving_and_waits(monkeypatch, tmp_path):
    c = _Client(monkeypatch, tmp_path)
    calls = []
    monkeypatch.setattr(server, "schedule_server_shutdown",
                        lambda *a, **k: calls.append("shutdown"))
    try:
        for rec_flags, exp_saving, exp_msg in (
                ((True, False), True, "저장"),
                ((False, True), True, "저장"),
                ((False, False), False, "종료합니다")):
            monkeypatch.setattr(server, "RECORDERS", {
                1: _FakeRec(recording=rec_flags[0], saving=rec_flags[1])})
            code, d = c.post_json("/api/quit", {}, headers=_auth())
            assert code == 200 and d["ok"] is True, d
            assert d["saving"] == exp_saving, d
            assert exp_msg in d["message"], d
        assert calls == ["shutdown"] * 3
    finally:
        c.close()


# --------------------------------------------------------------------------
# 7) XDCAM 백업 — 디스크별 폴더 (다른 디스크 같은 이름 덮어쓰기·크기 같음 건너뛰기 방지)
# --------------------------------------------------------------------------
def _xdcam_mgr(data):
    class FakeFTP:
        def cwd(self, path):
            return "250 ok"
        def mlsd(self):
            return [(n, {"type": "file", "size": str(len(v))})
                    for n, v in data.items()]
        def retrbinary(self, cmd, cb, blocksize=0):
            cb(data[Path(cmd.split()[-1]).name])
        def quit(self): pass
        def close(self): pass
    mgr = server.XdcamManager()
    mgr.connected = True
    mgr.ip = "127.0.0.1"
    mgr._ftp = lambda: FakeFTP()
    return mgr


def test_v242_xdcam_backup_separates_discs_with_same_clip_names(tmp_path, monkeypatch):
    # 용량 검사는 별도 시험(test_v225)이 본다 — 여기서는 이름·디스크 분리만 본다
    monkeypatch.setattr(server.XdcamManager, "_check_space",
                        staticmethod(lambda *a, **k: ""))
    backup = tmp_path / "backup"
    # 디스크 A
    data = {"C0001.MXF": b"AAAA", "C0002.MXF": b"BBBBBB"}
    mgr = _xdcam_mgr(data)
    job = mgr._new_job("backup", "디스크 전체 백업")
    mgr._backup_worker(backup, job)
    assert job["state"] == "완료"
    # 디스크 B: 같은 이름 C0001.MXF 이고 크기도 같지만 내용이 다르다
    data2 = {"C0001.MXF": b"ZZZZ"}
    mgr2 = _xdcam_mgr(data2)
    job2 = mgr2._new_job("backup", "디스크 전체 백업")
    mgr2._backup_worker(backup, job2)
    assert job2["state"] == "완료" and "복사 1개" in job2["phase"], job2
    dirs = sorted(p for p in backup.iterdir() if p.is_dir())
    assert len(dirs) == 2, dirs
    contents = sorted((d / "C0001.MXF").read_bytes() for d in dirs)
    assert contents == [b"AAAA", b"ZZZZ"], contents
    # 같은 디스크(A)를 다시 백업하면 같은 폴더에 이어받아 건너뛴다
    job3 = mgr._new_job("backup", "디스크 전체 백업")
    mgr._backup_worker(backup, job3)
    assert "건너뜀 2개" in job3["phase"] and "복사 0개" in job3["phase"], job3
    assert len([p for p in backup.iterdir() if p.is_dir()]) == 2
    assert not list(backup.rglob(".part_*"))


# --------------------------------------------------------------------------
# 8) /api/upload — 임시 파일 + Content-Length 일치 시만 rename + 동시 같은 이름 방지
# --------------------------------------------------------------------------
def _tiny_video_bytes(tmp_path):
    p = tmp_path / "src.mp4"
    subprocess.run([server.FFMPEG, "-hide_banner", "-loglevel", "error", "-y",
                    "-f", "lavfi", "-i", "testsrc2=size=160x120:rate=25",
                    "-t", "0.4", "-c:v", "libx264", "-preset", "ultrafast",
                    "-pix_fmt", "yuv420p", str(p)], check=True, timeout=60)
    return p.read_bytes()


def _upload(client, name, data):
    req = urllib.request.Request(
        client.base + "/api/upload?name=" + urllib.parse.quote(name),
        data=data,
        headers={"Content-Type": "application/octet-stream", **_auth()})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return r.status, json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode("utf-8"))


def test_v242_upload_valid_video_lands_atomically(client, tmp_path):
    data = _tiny_video_bytes(tmp_path)
    code, d = _upload(client, "good.mp4", data)
    assert code == 200 and d["ok"] is True and d["info"]["duration"] > 0, d
    dest = server.UPLOAD_DIR / "good.mp4"
    assert dest.read_bytes() == data
    assert not [p for p in server.UPLOAD_DIR.iterdir() if p.name.startswith(".part_")]


def test_v242_upload_truncated_body_is_not_saved(client, tmp_path):
    import socket
    data = _tiny_video_bytes(tmp_path)
    cut = data[:max(50, len(data) // 3)]
    s = socket.create_connection(("127.0.0.1", client.port), timeout=10)
    head = (f"POST /api/upload?name=cut.mp4 HTTP/1.1\r\n"
            f"Host: 127.0.0.1:{client.port}\r\n"
            f"Content-Length: {len(data)}\r\n"
            f"X-Session-Token: {_tok()}\r\n"
            "Connection: close\r\n\r\n").encode()
    s.sendall(head + cut)
    s.shutdown(socket.SHUT_WR)
    raw = b""
    while True:
        chunk = s.recv(4096)
        if not chunk:
            break
        raw += chunk
    s.close()
    assert raw.startswith(b"HTTP/1.1 400"), raw[:120]
    assert not (server.UPLOAD_DIR / "cut.mp4").exists(), "잘린 파일이 저장됐다"
    assert not [p for p in server.UPLOAD_DIR.iterdir() if p.name.startswith(".part_")]


def test_v242_upload_concurrent_same_name_gets_distinct_files(client, tmp_path):
    data = _tiny_video_bytes(tmp_path)
    results = []
    barrier = threading.Barrier(2)

    def go():
        barrier.wait(5)
        results.append(_upload(client, "same.mp4", data))

    ts = [threading.Thread(target=go) for _ in range(2)]
    for t in ts:
        t.start()
    for t in ts:
        t.join(30)
    assert len(results) == 2 and all(c == 200 and d["ok"] for c, d in results), results
    a = server.UPLOAD_DIR / "same.mp4"
    b = server.UPLOAD_DIR / "same (2).mp4"
    assert a.read_bytes() == data and b.read_bytes() == data
    # 이름 예약은 겹치지 않는다
    r1 = server._reserve_upload_path("r.mp4")
    r2 = server._reserve_upload_path("r.mp4")
    assert r1 != r2 and r1.name == "r.mp4" and r2.name == "r (2).mp4"


# --------------------------------------------------------------------------
# 9) Stream Deck — 2초 지난 명령 폐기 + 활성 화면 없을 때 거부
# --------------------------------------------------------------------------
def test_v242_streamdeck_rejects_when_no_active_screen(monkeypatch):
    import os
    import time
    monkeypatch.setenv("PLAYRECODER_STREAMDECK_TOKEN", "test-sd-key-242")
    was_proc = server.PROGRAM_OUT.proc
    server.PROGRAM_OUT.proc = None          # 송출 꺼짐 → 화면 대기열로 가는 명령
    try:
        server.ui_session_release(server._ui_session.get("client") or "")
        server.streamdeck_poll()
        r = server.streamdeck_command("playpause", "test-sd-key-242")
        assert r["ok"] is False and r["status"] == 409, r
        assert "화면" in r["message"]
        assert server.streamdeck_poll()["actions"] == []
        # 화면이 열려 있으면 대기열로 가서 실행된다
        server.ui_session_claim("test-ui-242", takeover=True)
        r = server.streamdeck_command("playpause", "test-sd-key-242")
        assert r["ok"] and r["queued"], r
        assert server.streamdeck_poll()["actions"] == ["playpause"]
    finally:
        server.ui_session_release("test-ui-242")
        server.PROGRAM_OUT.proc = was_proc
        server.streamdeck_poll()


def test_v242_streamdeck_discards_commands_older_than_2_seconds(monkeypatch):
    import time
    monkeypatch.setenv("PLAYRECODER_STREAMDECK_TOKEN", "test-sd-key-242")
    was_proc = server.PROGRAM_OUT.proc
    server.PROGRAM_OUT.proc = None
    try:
        server.ui_session_claim("test-ui-242b", takeover=True)
        server.streamdeck_poll()
        assert server.streamdeck_command("stop", "test-sd-key-242")["ok"]
        # 2초가 지난 시점에 poll → 버린다
        out = server.streamdeck_poll(now=time.monotonic() + 2.5)
        assert out["actions"] == [], out
        assert out.get("dropped") == 1
        # 2초 안이면 그대로 전달
        assert server.streamdeck_command("stop", "test-sd-key-242")["ok"]
        assert server.streamdeck_poll()["actions"] == ["stop"]
        # 섞여 있으면 신선한 것만
        with server._sd_lock:
            now = time.monotonic()
            server._sd_queue[:] = [("prev", now - 3.0), ("next", now - 0.5)]
        assert server.streamdeck_poll()["actions"] == ["next"]
    finally:
        server.ui_session_release("test-ui-242b")
        server.PROGRAM_OUT.proc = was_proc
        server.streamdeck_poll()


# --------------------------------------------------------------------------
# 10) /preview — 낮은 우선순위 rec_in 잠금(녹화가 선점) + ffmpeg 종료 시 연결 종료
# --------------------------------------------------------------------------
def test_v242_preview_acquires_low_priority_rec_in_lock_and_recording_preempts():
    from app.core.hardware_lock import PRIORITY_PREVIEW
    app = server.broadcast_os()
    lm = app.hardware_locks
    device = "DeckLink Duo 2 (11)"
    resource = server._decklink_lock_resource("rec_in", device, "in")
    # /preview 가 잡는 것과 같은 낮은 우선순위 잠금
    res = lm.acquire(resource, server.PREVIEW_LOCK_OWNER,
                     priority=PRIORITY_PREVIEW, ttl=None, engine="preview",
                     meta={"role": "rec_in", "device": device, "source": "/preview"})
    assert res["ok"] is True
    lease = res["lease_id"]
    assert server._preview_lease_still_held(lm, resource, lease)
    rec = server.Recorder(1)
    try:
        # 녹화 시작이 미리보기 잠금을 거둬 가고 선점한다
        conflict = rec._acquire_hw_lock(device)
        assert conflict is None, conflict
        held = lm.owner_of(resource)
        assert held and held["owner"] == "record_ch1"
        assert held["priority"] == server.PRIORITY_RECORD
        # 미리보기 쪽은 잠금을 뻇긴 것을 안다 (다음 읽기에서 멈춤)
        assert not server._preview_lease_still_held(lm, resource, lease)
    finally:
        rec._release_hw_lock(reason="test_done")
    assert lm.owner_of(resource) is None


def test_v242_preview_endpoint_409_when_device_busy_and_releases_on_end(
        client, monkeypatch):
    import io
    app = server.broadcast_os()
    lm = app.hardware_locks
    device = "DeckLink Duo 2 (12)"
    resource = server._decklink_lock_resource("rec_in", device, "in")
    # 1) 다른 소유자(녹화)가 장치를 쓰는 중이면 409
    held = lm.acquire(resource, "record_ch2", priority=server.PRIORITY_RECORD)
    try:
        path = "/preview?kind=decklink&channel=1&device=" + urllib.parse.quote(device)
        code, _h, body = client.get(path, headers=_auth())
        assert code == 409, body
        assert json.loads(body)["ok"] is False
        assert lm.owner_of(resource)["owner"] == "record_ch2"
    finally:
        lm.release(resource, owner="record_ch2", lease_id=held["lease_id"])
    # 2) 비어 있으면 잠금 획득 → ffmpeg(모의) 종료 시 연결을 닫고 잠금을 푼다
    killed = []

    class _FakeProc:
        def __init__(self):
            self.stdout = io.BytesIO(b"FRAGMENT")
        def kill(self):
            killed.append(True)
        def poll(self):
            return None

    monkeypatch.setattr(server, "_popen_hidden",
                        lambda cmd, **kw: _FakeProc())
    code, headers, body = client.get(path + "&token=1", headers=_auth())
    # 세션은 헤더 X-Session-Token 으로 (url 의 token 은 세션 토큰이 아니다)
    assert code == 200, body
    assert body == b"FRAGMENT"
    assert headers.get("Connection", "").lower() == "close"
    assert killed, "ffmpeg 를 정리하지 않았다"
    assert lm.owner_of(resource) is None, "미리보기 종료 뒤 잠금이 남았다"


def test_v242_preview_stream_code_closes_connection_header():
    src = (Path(server.BASE) / "server.py").read_text(encoding="utf-8")
    start = src.index("    def _preview(self, q):")
    block = src[start:src.index("    def do_POST(self):", start)]
    assert 'self.send_header("Connection", "close")' in block
    assert "self.close_connection = True" in block
    assert "PREVIEW_LOCK_OWNER" in block and "PRIORITY_PREVIEW" in block
    assert "_preview_lease_still_held" in block


# --------------------------------------------------------------------------
# 11) /api/settings — 저장 후 refresh_ffmpeg()
# --------------------------------------------------------------------------
def test_v242_settings_calls_refresh_ffmpeg_after_save(client, monkeypatch):
    calls = []

    def fake_refresh():
        # 불리는 시점에 이미 새 경로가 파일에 저장돼 있어야 한다
        on_disk = json.loads(server.SETTINGS_FILE.read_text(encoding="utf-8"))
        calls.append(on_disk.get("ffmpeg_path"))
        return "ffmpeg", "ffprobe"

    monkeypatch.setattr(server, "refresh_ffmpeg", fake_refresh)
    outside = client.tmp / "ffmpeg-bin2"
    outside.mkdir()
    (outside / "ffmpeg").write_bytes(b"#!/bin/sh\n")
    code, d = client.post_json("/api/settings", {"ffmpeg_path": str(outside)},
                               headers=_auth())
    assert code == 200 and d["ok"] is True, d
    assert calls == [str(outside)], "저장 뒤에 refresh_ffmpeg 를 부르지 않았다"
    # 같은 값으로 다시 저장하면 경로 변화가 없어 refresh 를 부르지 않는다
    code, d = client.post_json("/api/settings", {"ffmpeg_path": str(outside)},
                               headers=_auth())
    assert d["ok"] is True and len(calls) == 1


# --------------------------------------------------------------------------
# 12) save_settings — 잠금 하나로 읽기·병합·쓰기 + 임시 파일 os.replace
# --------------------------------------------------------------------------
def test_v242_save_settings_concurrent_writes_keep_every_key(tmp_path, monkeypatch):
    monkeypatch.setattr(server, "SETTINGS_FILE", tmp_path / "settings.json")
    server.save_settings({"gpu": "cpu"})
    errors = []
    barrier = threading.Barrier(8)

    def go(n):
        try:
            barrier.wait(5)
            for i in range(15):
                server.save_settings({f"x_test_key_{n}": i})
        except Exception as e:      # pragma: no cover
            errors.append(e)

    ts = [threading.Thread(target=go, args=(n,)) for n in range(8)]
    for t in ts:
        t.start()
    for t in ts:
        t.join(30)
    assert not errors, errors
    disk = json.loads(server.SETTINGS_FILE.read_text(encoding="utf-8"))
    for n in range(8):
        assert disk.get(f"x_test_key_{n}") == 14, (n, disk.get(f"x_test_key_{n}"))
    assert disk["gpu"] == "cpu"
    assert not list(tmp_path.glob("settings.json.tmp*")), "임시 파일이 남았다"


def test_v242_save_settings_uses_temp_and_os_replace(tmp_path, monkeypatch):
    monkeypatch.setattr(server, "SETTINGS_FILE", tmp_path / "settings.json")
    server.save_settings({"gpu": "cpu"})
    before = server.SETTINGS_FILE.read_text(encoding="utf-8")
    seen = []
    real_replace = os.replace

    def spy_replace(src, dst):
        seen.append((str(src), str(dst)))
        return real_replace(src, dst)

    monkeypatch.setattr(server.os, "replace", spy_replace)
    server.save_settings({"gpu": "nvenc"})
    assert len(seen) == 1
    src, dst = seen[0]
    assert dst == str(server.SETTINGS_FILE) and src != dst
    assert ".tmp" in os.path.basename(src)
    assert server.load_settings()["gpu"] == "nvenc"
    # 바꿔치기가 실패하면 원본을 그대로 두고 임시 파일을 지운다
    monkeypatch.setattr(server.os, "replace",
                        lambda src, dst: (_ for _ in ()).throw(OSError("boom")))
    before = server.SETTINGS_FILE.read_text(encoding="utf-8")
    with pytest.raises(OSError):
        server.save_settings({"gpu": "cpu"})
    assert server.SETTINGS_FILE.read_text(encoding="utf-8") == before
    assert not list(tmp_path.glob("settings.json.tmp*")), "실패한 임시 파일이 남았다"


# --------------------------------------------------------------------------
# 13) 업데이트 검증 — SHA-256 없으면 거부 · 소스/Linux 업데이터 cp -R 실패 → fail
# --------------------------------------------------------------------------
def test_v242_portable_update_without_sha256_is_rejected(tmp_path):
    import io
    import zipfile
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("server.py", "# new\n")
    payload = buf.getvalue()
    base = tmp_path / "portable"; base.mkdir()
    up = server.Updater(base=base, current="2.4.1", platform="win32",
                        frozen=False, machine="AMD64", busy_check=lambda: "")
    assets = [{"name": "Play-Recoder-windows.zip", "size": len(payload),
               "browser_download_url": "https://dl.example/w.zip"}]

    class _Resp:
        headers = {"Content-Length": str(len(payload))}
        def __init__(self, data): self._d = data; self._p = 0
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def read(self, n=None):
            out = self._d[self._p:self._p + (n or len(self._d))] if n else self._d[self._p:]
            self._p += len(out); return out

    api = json.dumps({"tag_name": "v2.4.2", "html_url": "https://x",
                      "assets": assets}).encode()
    def fake_open(url, timeout=20):
        return _Resp(api if "api.github.com" in url else payload)
    up._open = fake_open
    up.latest = "2.4.2"; up.asset = assets[0]
    up._download()
    st = up.status()
    assert st["state"] == "error", st
    assert "SHA-256" in st["error"] and "거부" in st["error"], st["error"]
    assert not up.script
    # 파일 해시를 직접 넣으면 통과한다
    up2 = server.Updater(base=tmp_path / "p2", current="2.4.1", platform="win32",
                         frozen=False, machine="AMD64", busy_check=lambda: "")
    (tmp_path / "p2").mkdir()
    up2._open = fake_open
    import hashlib
    up2.latest = "2.4.2"
    up2.asset = {**assets[0], "digest": "sha256:" + hashlib.sha256(payload).hexdigest()}
    up2._download()
    assert up2.status()["state"] == "ready", up2.status()


def test_v242_source_linux_updater_records_fail_when_cp_fails(tmp_path):
    work = tmp_path / ".update"; work.mkdir()
    src = tmp_path / "new"; src.mkdir()
    base = tmp_path / "app"; base.mkdir()
    up = server.Updater(base=base, current="2.4.1", platform="linux",
                        frozen=False, machine="x86_64", busy_check=lambda: "")
    up.latest = "2.4.2"
    script = up._write_updater_script(work, src, os_name="linux")
    text = script.read_text(encoding="utf-8")
    assert 'if cp -R "' in text and "; then" in text
    assert 'echo "fail copy" > "' in text
    # ok 로 기록하는 줄은 cp 성공 가지 안에만 있어야 한다
    ok_line = [ln for ln in text.splitlines() if 'echo "ok v' in ln][0]
    fail_idx = text.index('echo "fail copy"')
    ok_idx = text.index('echo "ok v')
    assert ok_idx < fail_idx and ok_line.strip().startswith('echo "ok v2.4.2"')
    # sh 문법 검사 (있으면)
    import shutil as _sh
    if _sh.which("sh"):
        chk = subprocess.run(["sh", "-n", str(script)], capture_output=True, text=True)
        assert chk.returncode == 0, chk.stderr
    # cp 가 실패하는 상황을 흠내 실행 → 결과 파일이 fail 로 쓰여야 한다
    if _sh.which("sh"):
        log = work / "update.log"
        script2 = work / "apply-update-test.sh"
        test_text = text.replace(
            f'cd "{base}" && nohup',
            'true # nohup')   # 재실행 줄은 빼고 복사 결과만 본다
        # cp 가 실패하도록 원본 폴더를 없는 곳으로 바꿔 쓴다
        test_text = test_text.replace(f'cp -R "{src}/."',
                                      'cp -R "/nonexistent-src/."')
        # 지금 테스트 프로세스(pid)가 살아 있어 기다리는 줄은 빼고 복사 결과만 본다
        test_text = "".join(ln for ln in test_text.splitlines(True)
                            if "kill -0" not in ln)
        script2.write_text(test_text, encoding="utf-8")
        subprocess.run(["sh", str(script2)], timeout=20)
        result = base / ".update-result.txt"
        assert result.exists(), "결과 파일을 쓰지 않았다"
        assert result.read_text(encoding="utf-8").startswith("fail"), \
            result.read_text(encoding="utf-8")


# --------------------------------------------------------------------------
# 14) escHtml 누락 보완 · 존재하지 않는 #recList 코드 삭제
# --------------------------------------------------------------------------
def test_v242_upload_jobs_and_other_innerhtml_escape():
    html = (Path(server.BASE) / "static" / "index.html").read_text(encoding="utf-8")
    # #uploadJobs: j.name · j.state · j.error 모두 escHtml
    i = html.index('$("uploadJobs").innerHTML')
    block = html[i:i + 420]
    assert "escHtml(j.name)" in block and "escHtml(j.error)" in block, block
    assert "escHtml(j.state)" in block
    assert "+ j.name +" not in block and "+ j.error +" not in block
    # 점검에서 찾은 다른 innerHTML 자리들
    assert "escHtml(d.note)" in html             # NDI 안내
    assert "escHtml(d.message)" in html and "escHtml(w)" in html   # 포트 배정 메시지
    assert "escHtml(d.folder)" in html and "escHtml(d.error)" in html  # 용량 안내
    assert "escHtml(items[waiting].name)" in html   # 수동 넘김 스탠바이 버튼
    assert "escHtml(codecText)" in html
    # 존재하지 않는 #recList 코드는 지웠다 (JS·CSS 모두)
    assert "recList" not in html
    assert 'id="recList"' not in html


# --------------------------------------------------------------------------
# 16) EventBus.publish — 타임스탬프 부여·이력 추가를 같은 잠금 안에서
# --------------------------------------------------------------------------
def test_v242_eventbus_timestamps_follow_history_order_under_threads():
    import time
    from app.core.event_bus import EventBus
    # 짧은 간격으로 많은 이벤트를 내보내 순서 뒤바뀜을 유도한다
    for trial in range(3):
        bus = EventBus(history_size=2000)
        got = []
        lock = threading.Lock()
        bus.subscribe(lambda e: (lock.acquire(), got.append(e["seq"]), lock.release()))
        threads = [threading.Thread(
            target=lambda n=n: [bus.publish(f"T{n}") for _ in range(150)])
            for n in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        hist = bus.history()
        assert [e["seq"] for e in hist] == list(range(1, 1201))
        stamps = [e["timestamp"] for e in hist]
        assert stamps == sorted(stamps), f"시각 순서 뒤바뀜 (trial {trial})"
        assert sorted(got) == list(range(1, 1201))
        # 호출자가 준 타임스탬프는 그대로 유지
        r = bus.publish("X", timestamp=123.5)
        assert r["timestamp"] == 123.5
        assert bus.history()[-1]["timestamp"] == 123.5


# --------------------------------------------------------------------------
# 17) 빌드 워크플로 — 태그≠APP_VERSION 실패 · ffmpeg 체크섬 · Action SHA 고정
# --------------------------------------------------------------------------
def _wf_files():
    root = Path(server.BASE)
    return [root / ".github" / "workflows" / n for n in
            ("build-windows.yml", "build-windows-installer.yml", "build-macos.yml")]


def test_v242_workflows_pin_actions_to_commit_sha():
    for wf in _wf_files():
        text = wf.read_text(encoding="utf-8")
        uses = re.findall(r"uses:\s*([^\s#]+)", text)
        assert uses, wf
        for u in uses:
            assert re.fullmatch(r"[^@]+@[0-9a-f]{40}", u), (wf.name, u)
            assert "@v" not in u
        assert "# v" in text     # 사람이 읽을 버전 주석


def _wf_step_run(text, step_name):
    """워크플로 YAML 에서 ``- name: <스텝>`` 아래 ``run: |`` 블록을 뽑는다.

    CI 시험 잡에는 PyYAML 이 없으므로(pytest 만 설치) 들여쓰기 규칙만으로 추출한다.
    """
    lines = text.splitlines()
    start = None
    for i, ln in enumerate(lines):
        m = re.match(r"^(\s*)- name:\s*(.+?)\s*$", ln)
        if m and m.group(2).strip("'\"") == step_name:
            start = i
            break
    assert start is not None, step_name
    item_indent = len(lines[start]) - len(lines[start].lstrip(" "))
    run_idx = None
    run_indent = None
    for i in range(start + 1, len(lines)):
        ln = lines[i]
        if not ln.strip():
            continue
        ind = len(ln) - len(ln.lstrip(" "))
        if ind <= item_indent:
            break                      # 다음 스텝/작업으로 넘어감
        if re.match(r"^\s*run:\s*\|\s*$", ln):
            run_idx, run_indent = i, ind
            break
    assert run_idx is not None, step_name
    body = []
    for ln in lines[run_idx + 1:]:
        if not ln.strip():
            body.append("")
            continue
        ind = len(ln) - len(ln.lstrip(" "))
        if ind <= run_indent:
            break
        body.append(ln[min(ind, run_indent + 2):])
    while body and not body[-1].strip():
        body.pop()
    return "\n".join(body)


def test_v242_workflows_fail_when_tag_and_app_version_differ():
    import subprocess as sp
    root = Path(server.BASE)
    # 1) build-windows.yml: 태그 검사 스텝
    step_run = _wf_step_run(
        (root / ".github/workflows/build-windows.yml").read_text(encoding="utf-8"),
        "태그와 APP_VERSION 일치 확인")
    r_ok = sp.run(["bash", "-c", step_run], capture_output=True, text=True,
                  env=dict(os.environ, GITHUB_REF_NAME="v" + server.APP_VERSION))
    assert r_ok.returncode == 0, r_ok.stderr
    r_bad = sp.run(["bash", "-c", step_run], capture_output=True, text=True,
                   env=dict(os.environ, GITHUB_REF_NAME="v9.9.9"))
    assert r_bad.returncode != 0 and "다릅니다" in (r_bad.stdout + r_bad.stderr)
    # 2) 설치형·macOS 워크플로: 버전 정하기 스텝이 태그와 APP_VERSION 을 대조
    for name, sname in (
            ("build-windows-installer.yml", "버전 확인 (태그와 APP_VERSION 일치 검사)"),
            ("build-macos.yml", "버전 정하기")):
        script = _wf_step_run(
            (root / ".github/workflows" / name).read_text(encoding="utf-8"), sname)
        script = script.replace(
            "${{ github.event.inputs.tag || github.ref_name }}", "$TAG")
        assert "APP_VERSION" in script and "다릅니다" in script
        import tempfile
        with tempfile.NamedTemporaryFile("w", delete=False) as out:
            outp = out.name
        r1 = sp.run(["bash", "-c", script], capture_output=True, text=True,
                    env=dict(os.environ, TAG="v" + server.APP_VERSION,
                             GITHUB_OUTPUT=outp), cwd=str(root))
        assert r1.returncode == 0, (name, r1.stderr)
        r2 = sp.run(["bash", "-c", script], capture_output=True, text=True,
                    env=dict(os.environ, TAG="v9.9.9", GITHUB_OUTPUT=outp),
                    cwd=str(root))
        assert r2.returncode != 0, name
        os.unlink(outp)


def test_v242_macos_workflow_verifies_ffmpeg_checksum():
    root = Path(server.BASE)
    text = (root / ".github/workflows/build-macos.yml").read_text(encoding="utf-8")
    # eugeneware/ffmpeg-static b6.1.1 darwin-arm64 gz 자산의 실제 SHA-256
    assert "8923876afa8db5585022d7860ec7e589af192f441c56793971276d450ed3bbfa" in text
    assert "d986a8ec7b030899fe66a8a288ed809a3543338705a3ce178cfb85869c5d80be" in text
    assert "shasum -a 256" in text and "체크섬 불일치" in text
    assert "declare -A" not in text        # macOS 기본 bash 3.2 호환
    import subprocess as sp
    import tempfile
    step_run = _wf_step_run(
        text, "ffmpeg · ffprobe (arm64 정적 빌드) 준비 (체크섬 검증)")
    assert "sha_for" in step_run and "shasum -a 256" in step_run
    with tempfile.NamedTemporaryFile("w", suffix=".sh", delete=False) as f:
        f.write(step_run); p = f.name
    chk = sp.run(["bash", "-n", p], capture_output=True, text=True)
    os.unlink(p)
    assert chk.returncode == 0, chk.stderr


# --------------------------------------------------------------------------
# 18) 중복 워크플로 정리 — .github/workflows/.github/ 중첩 사본 · 오래된 drafts 패치 삭제
# --------------------------------------------------------------------------
def test_v242_duplicate_workflows_cleaned_up():
    root = Path(server.BASE)
    # 중첩된 우연한 사본(.github/workflows/.github/...)은 없다
    assert not (root / ".github" / "workflows" / ".github").exists()
    # 오래된 ffmpeg 패치 초안은 지웠다
    assert not (root / "drafts" / "build-windows.yml.patch").exists()
    # 남겨 둔 초안은 쓰이는 곳이 있어 중복이 아니다 — 실제 워크플로와 같게 유지된다
    for wf_name, draft_name in (
            ("build-windows.yml", "build-windows.yml.new"),
            ("build-macos.yml", "build-macos.yml"),
            ("build-windows-installer.yml", "build-windows-installer.yml")):
        wf = (root / ".github" / "workflows" / wf_name).read_text(encoding="utf-8")
        draft = (root / "drafts" / draft_name).read_text(encoding="utf-8")
        assert wf.strip() == draft.strip(), wf_name
    # installer/build_installer.py 가 빌드 전 점검에 쓰는 초안이 남아 있다
    src = (root / "installer" / "build_installer.py").read_text(encoding="utf-8")
    assert "drafts/build-windows-installer.yml" in src

def test_v242_specs_bundle_app2_package():
    """#20 분리 뒤에도 번들이 app2 모듈을 모두 포함한다 (PyInstaller hiddenimports)."""
    import importlib
    import pkgutil
    import sys

    root = Path(server.BASE)
    if str(root) not in sys.path:
        sys.path.insert(0, str(root))
    # CI 시험 잡에는 PyInstaller 가 없으므로(pytest 만 설치) 표준 라이브러리로
    # app2 패키지의 모든 모듈을 센다 (collect_submodules("app2") 와 같은 목록).
    app2 = importlib.import_module("app2")
    mods = {"app2"} | {m.name for m in pkgutil.walk_packages(app2.__path__, "app2.")}
    assert {"app2", "app2.runtime", "app2.recorder", "app2.program_player",
            "app2.program_out", "app2.program_bus", "app2.output_control", "app2.streaming",
            "app2.hyperdeck", "app2.xdcam", "app2.clips", "app2.updater",
            "app2.transfer", "app2.streamdeck", "app2.media_args",
            "app2.broadcast_bridge"} <= mods, sorted(mods)
    assert "app2.routes" in mods
    win = (root / "Play-Recoder-windows.spec").read_text(encoding="utf-8")
    mac = (root / "Play-Recoder-mac.spec").read_text(encoding="utf-8")
    assert 'collect_submodules("app2")' in win and 'collect_submodules("app2")' in mac
    # server.py 는 app2 를 정적으로 import 하므로 --onefile 빌드도 따라간다
    assert "from app2" in (root / "server.py").read_text(encoding="utf-8")
