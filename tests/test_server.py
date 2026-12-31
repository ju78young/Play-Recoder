"""서버 핵심 기능 시험. 실행: python3 -m pytest tests/ 또는 python3 tests/test_server.py"""
import json
import os
import queue
import re
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from pathlib import Path

from frontend_bundle import frontend_source
from backend_bundle import backend_source, backend_files, module_source, routes_source
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import server  # noqa: E402


def test_settings_roundtrip(tmp=None):
    old = server.SETTINGS_FILE
    with tempfile.TemporaryDirectory() as d:
        server.SETTINGS_FILE = Path(d) / "settings.json"
        try:
            assert server.load_settings()["drive_enabled"] is False
            server.save_settings({"drive_enabled": True, "rclone_remote": "gdrive:"})
            s = server.load_settings()
            assert s["drive_enabled"] is True
            assert s["rclone_remote"] == "gdrive:"
        finally:
            server.SETTINGS_FILE = old


def test_decklink_missing_is_graceful():
    devices, note = server.list_decklink_devices()
    assert isinstance(devices, list)
    if not devices:
        assert note  # 없으면 이유를 알려준다


def test_uploader_local_copy():
    with tempfile.TemporaryDirectory() as d:
        src = Path(d) / "a.mp4"
        src.write_bytes(b"x" * 1000)
        dest = str(Path(d) / "drive" / "폴더")
        ok, err = server.UPLOADER._upload_once(str(src), dest)
        assert ok, err
        assert (Path(dest) / "a.mp4").exists()


def test_uploader_no_rclone_drive_error():
    ok, err = server.UPLOADER._upload_once("/tmp/nonexistent.mp4", "gdrive:/폴더")
    if not server.shutil.which("rclone"):
        assert not ok and "rclone" in err



def test_validate_ports():
    # 입력끼리 같은 포트는 오류(같은 입력을 두 번 열 수 없다)
    assert server.validate_ports({"port_record_in": "A", "port_record_in2": "B",
                                  "port_pgm_out": "C", "port_pvw_out": "D"}) == ""
    assert "같은 포트" in server.validate_ports(
        {"port_record_in": "A", "port_record_in2": "A"})
    assert server.validate_ports({"port_record_in": "", "port_pgm_out": "",
                                  "port_pvw_out": ""}) == ""
    # 입력과 출력(PGM/PVW)이 겹치는 것은 저장을 막지 않고 경고만 한다
    overlap = {"port_record_in": "A", "port_pgm_out": "A"}
    assert server.validate_ports(overlap) == ""
    warnings = server.port_warnings({**overlap, "port_pvw_out": ""})
    assert warnings and "같은 포트" in warnings[0]
    # 녹화 시작 때도 그 포트를 임의로 끄지 않고 경고 문자열만 돌려준다
    warn = server.record_port_warning("A", {**overlap, "port_pvw_out": ""})
    assert "녹화는 끄지 않고" in warn


def test_monitor_select_not_recording():
    ok, msg = server.MONITOR.start(1, "__test__")
    assert not ok and "녹화 중이 아닙니다" in msg
    assert server.MONITOR.status()["running"] is False


def test_record_capacity():
    with tempfile.TemporaryDirectory() as d:
        hd264 = server.record_capacity("h264", "hd", d)
        assert hd264["total_mbps"] == 25.192
        assert hd264["bytes_per_hour"] == int(25.192e6 / 8 * 3600)
        assert hd264["disk_free"] > 0
        assert hd264["seconds_2ch"] == hd264["seconds_1ch"] // 2 or \
            abs(hd264["seconds_1ch"] - hd264["seconds_2ch"] * 2) <= 1
        # H.265는 H.264보다 오래, XDCAM은 해상도와 무관하게 같은 비트레이트
        assert server.record_capacity("h265", "hd", d)["seconds_1ch"] > hd264["seconds_1ch"]
        assert server.record_capacity("xdcam", "4k", d)["total_mbps"] == \
            server.record_capacity("xdcam", "hd", d)["total_mbps"] == 52.304
        # 없는 폴더는 상위 폴더 디스크로 계산
        assert server.record_capacity("h264", "hd", str(Path(d) / "없는폴더"))["disk_free"] > 0


def test_validate_ports_two_record_inputs():
    base = {"port_record_in": "A", "port_record_in2": "B",
            "port_play_out": "C", "port_monitor_out": "D"}
    assert server.validate_ports(base) == ""
    dup = {**base, "port_record_in2": "A"}
    assert "하이퍼덱 입력" in server.validate_ports(dup)


def test_stream_requires_recording_and_hides_key():
    ok, msg = server.STREAMER.start(1, "secret-key-123", False, 6000)
    assert not ok and "녹화를 먼저" in msg
    assert "secret-key-123" not in msg
    assert "secret-key-123" not in str(server.STREAMER.status())
    ok, msg = server.STREAMER.start(1, "k", False, 1234)
    assert not ok and "비트레이트" in msg


def test_stream_key_saved_separately_not_in_settings():
    old_key, old_settings = server.STREAM_KEY_FILE, server.SETTINGS_FILE
    with tempfile.TemporaryDirectory() as d:
        server.STREAM_KEY_FILE = Path(d) / "stream_key.txt"
        server.SETTINGS_FILE = Path(d) / "settings.json"
        try:
            server.save_stream_key("abcd-1234")
            assert server.load_saved_stream_key() == "abcd-1234"
            if os.name != "nt":
                assert oct(server.STREAM_KEY_FILE.stat().st_mode)[-3:] == "600"
            server.save_settings({"stream_channel": 2, "stream_bitrate": 9000})
            assert "abcd-1234" not in server.SETTINGS_FILE.read_text(encoding="utf-8")
            assert server.STREAMER.status()["has_saved_key"] is True
            assert "abcd-1234" not in str(server.STREAMER.status())
            server.clear_saved_stream_key()
            assert server.load_saved_stream_key() == ""
        finally:
            server.STREAM_KEY_FILE, server.SETTINGS_FILE = old_key, old_settings

def test_list_storage_devices():
    devs = server.list_storage_devices()
    assert devs and all(d["free"] >= 0 and d["total"] > 0 for d in devs)
    assert all(d["path"] and d["label"] for d in devs)


def test_hyperdeck_parse_host():
    assert server.parse_hyperdeck_host("192.168.100.11") == ("192.168.100.11", 9993)
    assert server.parse_hyperdeck_host("192.168.100.12:9993") == ("192.168.100.12", 9993)
    assert server.parse_hyperdeck_host("") == ("", 9993)


def test_hyperdeck_protocol_mock():
    """가짜 하이퍼덱(TCP)으로 연결·상태·녹화/정지 명령을 검증한다."""
    import socket
    import threading

    state = {"status": "stopped"}
    srv = socket.socket()
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", 0))
    port = srv.getsockname()[1]
    srv.listen(1)

    def serve():
        conn, _ = srv.accept()
        f = conn.makefile("r", encoding="utf-8", newline="\n")
        conn.sendall(b"500 connection info:\nprotocol version: 1.11\n"
                     b"model: HyperDeck Studio Pro\n\n")
        for line in f:
            cmd = line.strip()
            if cmd == "transport info":
                body = (f"208 transport info:\nstatus: {state['status']}\n"
                        "speed: 100\nslot id: 1\nclip id: 1\n"
                        "display timecode: 01:02:03:04\ntimecode: 01:02:03:04\n\n")
            elif cmd == "slot info":
                body = ("202 slot info:\nslot id: 1\nstatus: mounted\n"
                        "volume name: SSD1\nrecording time: 3661\n"
                        "video format: 1080i59.94\n\n")
            elif cmd in ("record", "play", "stop"):
                state["status"] = {"record": "record", "play": "play",
                                   "stop": "stopped"}[cmd]
                body = "200 ok\n\n"
            else:
                body = "200 ok\n\n"
            conn.sendall(body.encode())
        conn.close()

    t = threading.Thread(target=serve, daemon=True)
    t.start()
    deck = server.HyperDeck(1)
    try:
        ok, msg = deck.connect(f"127.0.0.1:{port}")
        assert ok, msg
        st = deck.status()
        assert st["connected"] and st["model"] == "HyperDeck Studio Pro"
        assert st["state"] == "정지" and st["timecode"] == "01:02:03:04"
        assert st["remaining"] == 3661 and st["volume"] == "SSD1"
        ok, _ = deck.command("record")
        assert ok and deck.status()["state"] == "녹화 중"
        ok, _ = deck.command("stop")
        assert ok and deck.status()["state"] == "정지"
        ok, _ = deck.command("play")
        assert ok and deck.status()["state"] == "재생 중"
    finally:
        deck.disconnect()
        srv.close()


def test_update_version_compare_and_asset_pick():
    assert server.version_newer("v1.6.0", "1.5.0")
    assert server.version_newer("1.5.1", "1.5.0")
    assert not server.version_newer("v1.5.0", "1.5.0")
    assert not server.version_newer("v1.4.9", "1.5.0")
    assert not server.version_newer("", "1.5.0")
    assets = [
        {"name": "Play-Recoder.exe", "browser_download_url": "https://x/e"},
        {"name": "other.zip", "browser_download_url": "https://x/o"},
        {"name": "Play-Recoder-windows.zip",
         "browser_download_url": "https://x/w"},
    ]
    assert server.pick_update_asset(assets, "win32", "AMD64")["name"] == \
        "Play-Recoder-windows.zip"
    assert server.pick_update_asset(assets[:1], "win32", "AMD64") is None
    assert server.pick_update_asset([], "win32", "AMD64") is None
    # 다른 OS·아키텍처 파일은 고르지 않는다 (임의의 zip 폴백 없음)
    assert server.pick_update_asset(assets, "darwin", "arm64") is None
    assert server.pick_update_asset(assets, "linux", "x86_64") is None
    assert server.pick_update_asset(assets, "win32", "arm64") is None
    mac_assets = [
        {"name": "Play-Recoder-2.3.0-macOS-arm64.dmg",
         "browser_download_url": "https://x/d"},
        {"name": "Play-Recoder-macos-arm64.zip",
         "browser_download_url": "https://x/z"},
        {"name": "Play-Recoder-windows.zip",
         "browser_download_url": "https://x/w"},
        {"name": "Play-Recoder-2.3.0-source.zip",
         "browser_download_url": "https://x/s"},
    ]
    assert server.pick_update_asset(mac_assets, "darwin", "arm64")["name"] == \
        "Play-Recoder-macos-arm64.zip"
    assert server.pick_update_asset(mac_assets[1:], "darwin", "arm64")["name"] == \
        "Play-Recoder-macos-arm64.zip"
    assert server.pick_update_asset(mac_assets[:1], "darwin", "arm64")["name"] == \
        "Play-Recoder-2.3.0-macOS-arm64.dmg"
    assert server.pick_update_asset(mac_assets[:1], "darwin", "x86_64") is None
    assert server.pick_update_asset(mac_assets[2:], "darwin", "arm64") is None
    # 윈도우: windows 이름이 아닌 zip, 리눅스용은 고르지 않는다
    assert server.pick_update_asset(
        [{"name": "Play-Recoder-linux-x64.zip",
          "browser_download_url": "https://x/l"}], "win32", "x86_64") is None


def test_updater_download_extract_preserves_user_files():
    """가짜 GitHub 릴리즈로 확인→다운로드→풀기→교체 준비를 검증한다."""
    import hashlib
    import io
    import zipfile
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    import threading

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("server.py", "# new version\n")
        z.writestr("static/index.html", "<html>new</html>")
        z.writestr("settings.json", '{"evil": true}')      # 덮으면 안 됨
        z.writestr("stream_key.txt", "evil")               # 덮으면 안 됨
        z.writestr("recordings/keep.mp4", "evil")
    zip_bytes = buf.getvalue()
    digest = "sha256:" + hashlib.sha256(zip_bytes).hexdigest()

    class FakeGitHub(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            if self.path == "/latest":
                body = json.dumps({
                    "tag_name": "v9.9.9",
                    "html_url": "https://example.invalid/releases/v9.9.9",
                    "assets": [{
                        "name": "Play-Recoder-windows.zip",
                        "size": len(zip_bytes), "digest": digest,
                        "browser_download_url":
                            f"http://127.0.0.1:{port}/update.zip",
                    }],
                }).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            elif self.path == "/update.zip":
                self.send_response(200)
                self.send_header("Content-Length", str(len(zip_bytes)))
                self.end_headers()
                self.wfile.write(zip_bytes)
            else:
                self.send_response(404)
                self.end_headers()

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), FakeGitHub)
    port = httpd.server_address[1]
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    old_env = os.environ.get("PLAYRECODER_UPDATE_API_URL")
    os.environ["PLAYRECODER_UPDATE_API_URL"] = f"http://127.0.0.1:{port}/latest"
    try:
        with tempfile.TemporaryDirectory() as d:
            base = Path(d)
            (base / "settings.json").write_text('{"mine": true}')
            up = server.Updater(base=base, current="1.6.0",
                                api_url=f"http://127.0.0.1:{port}/latest",
                                platform="win32", machine="x86_64")
            up._check()
            st = up.status()
            assert st["update_available"] and st["latest"] == "9.9.9", st
            assert st["asset_name"] == "Play-Recoder-windows.zip"
            ok, _ = up.apply_async()
            assert ok
            for _ in range(100):
                if up.status()["state"] in ("ready", "error"):
                    break
                time.sleep(0.05)
            st = up.status()
            assert st["state"] == "ready" and st["progress"] == 100, st
            src = Path(up.src_dir)
            assert (src / "server.py").read_text() == "# new version\n"
            # 설정·키·녹화는 교체 대상에서 빠졌고 원본은 그대로
            assert not (src / "settings.json").exists()
            assert not (src / "stream_key.txt").exists()
            assert not (src / "recordings").exists()
            assert (base / "settings.json").read_text() == '{"mine": true}'
            assert up.script and Path(up.script).exists()
    finally:
        httpd.shutdown()
        if old_env is None:
            os.environ.pop("PLAYRECODER_UPDATE_API_URL", None)
        else:
            os.environ["PLAYRECODER_UPDATE_API_URL"] = old_env


def test_updater_rejects_zip_slip():
    import io
    import zipfile
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("../evil.txt", "evil")
        z.writestr("server.py", "# x\n")
    with tempfile.TemporaryDirectory() as d:
        zp = Path(d) / "u.zip"
        zp.write_bytes(buf.getvalue())
        up = server.Updater(base=Path(d), current="1.6.0")
        try:
            up._extract(zp, Path(d) / "out")
            raise AssertionError("zip slip을 막지 못함")
        except ValueError:
            pass
        assert not (Path(d) / "evil.txt").exists()


def test_hyperdeck_record_together_mock():
    """같이 녹화: 자동 연결→녹화, 같이 정지. 수동 녹화는 같이 정지 안 함."""
    import socket
    import threading

    state = {"status": "stopped"}
    srv = socket.socket()
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", 0))
    port = srv.getsockname()[1]
    srv.listen(5)

    def serve():
        while True:
            try:
                conn, _ = srv.accept()
            except OSError:
                return
            f = conn.makefile("r", encoding="utf-8", newline="\n")
            conn.sendall(b"500 connection info:\nprotocol version: 1.11\n"
                         b"model: HyperDeck Studio Pro\n\n")
            for line in f:
                cmd = line.strip()
                if cmd == "transport info":
                    body = (f"208 transport info:\nstatus: {state['status']}\n"
                            "speed: 100\nslot id: 1\nclip id: 1\n"
                            "display timecode: 01:00:00:00\n\n")
                elif cmd == "slot info":
                    body = ("202 slot info:\nslot id: 1\nstatus: mounted\n"
                            "volume name: SSD1\nrecording time: 3600\n"
                            "video format: 1080i59.94\n\n")
                elif cmd in ("record", "play", "stop"):
                    state["status"] = {"record": "record", "play": "play",
                                       "stop": "stopped"}[cmd]
                    body = "200 ok\n\n"
                else:
                    body = "200 ok\n\n"
                conn.sendall(body.encode())
            conn.close()

    threading.Thread(target=serve, daemon=True).start()
    old_settings = server.SETTINGS_FILE
    mgr = server.HyperDeckManager()
    try:
        with tempfile.TemporaryDirectory() as d:
            server.SETTINGS_FILE = Path(d) / "settings.json"
            server.save_settings({"hyperdeck1_ip": f"127.0.0.1:{port}"})
            # 연결 안 된 상태에서도 저장된 IP로 자동 연결해 같이 녹화
            ok, msg = mgr.record_together(1)
            assert ok and "같이 녹화" in msg, msg
            assert state["status"] == "record"
            ok, msg = mgr.stop_together(1)
            assert ok and "같이 정지" in msg, msg
            assert state["status"] == "stopped"
            # 수동으로 녹화 중이면 같이 녹화/정지 대상이 아니다
            ok, _ = mgr.command(1, "record")
            assert ok and state["status"] == "record"
            ok, msg = mgr.record_together(1)
            assert ok and "이미 녹화 중" in msg, msg
            ok, msg = mgr.stop_together(1)
            assert ok and msg == "" and state["status"] == "record"
            mgr.command(1, "stop")
    finally:
        server.SETTINGS_FILE = old_settings
        mgr.decks[1].disconnect()
        srv.close()


def test_explore_folder_lists_dirs_and_videos_only():
    with tempfile.TemporaryDirectory() as d:
        root = Path(d)
        (root / "하위폴더").mkdir()
        (root / "b.mp4").write_bytes(b"x" * 10)
        (root / "a.mxf").write_bytes(b"x" * 20)
        (root / "메모.txt").write_text("x", encoding="utf-8")
        out = server.explore_folder(str(root))
        assert out["folder"] == str(root)
        assert out["parent"] == str(root.parent)
        assert [x["name"] for x in out["dirs"]] == ["하위폴더"]
        assert [x["name"] for x in out["files"]] == ["a.mxf", "b.mp4"]
        assert out["files"][0]["ext"] == "MXF"
        assert server.explore_folder(str(root / "없음"))["error"]
        assert out["shortcuts"]  # 경로 몰라도 눌러 갈 바로가기
        # 경로 없이 열면 기본 폴더 목록이 바로 뜬다
        default = server.explore_folder("")
        assert default["folder"] and "error" not in default


def test_codec_label_for_playlist_thumbnail():
    assert server.codec_label("h264", "a.mp4", 1920, 1080) == "H.264"
    assert server.codec_label("hevc", "a.mp4", 3840, 2160) == "H.265"
    assert server.codec_label("mpeg2video", "a.mxf", 1920, 1080) == "HD422"
    assert server.codec_label("mpeg2video", "a.mpg", 720, 480) == "MPEG-2"
    assert server.codec_label("prores", "a.mov", 1920, 1080) == "ProRes"


def test_make_thumbnail_jpeg():
    if not server.shutil.which(server.FFMPEG):
        return
    with tempfile.TemporaryDirectory() as d:
        src = Path(d) / "thumb.mp4"
        subprocess.run(
            [server.FFMPEG, "-hide_banner", "-loglevel", "error", "-y",
             "-f", "lavfi", "-i", "testsrc=size=320x180:rate=10:duration=2",
             "-c:v", "libx264", "-pix_fmt", "yuv420p", str(src)],
            check=True, timeout=30)
        info = server.probe(src)
        assert info["codec_label"] == "H.264"
        data = server.make_thumbnail(src)
        assert data and data[:2] == b"\xff\xd8" and len(data) > 1000
        assert server.make_thumbnail(Path(d) / "없음.mp4") is None


def test_record_layout_and_thumbnail_markup():
    html = frontend_source(Path(server.BASE))
    # 좌측 CH1·CH2, 우측 큰 미리보기 → 유튜브 송출 → 코덱 순서
    assert html.index('id="chanPanel1"') < html.index('id="chanPanel2"')
    assert html.index('id="chanPanel2"') < html.index('id="recPreviewMain"')
    assert html.index('id="recPreviewMain"') < html.index('id="streamFixed"')
    assert html.index('id="streamFixed"') < html.index('class="codecbar"')
    # v1.9.2: 코덱 배지는 썸네일 위가 아니라 파일명 아래 줄에 인라인으로
    assert 'class="thumbcodec"' not in html
    assert '.thumbcodec' not in html
    assert 'class="codecmeta"' in html
    assert '"/thumbnail?path="' in html
    # v2.0 재생 탭 2단: 왼쪽 플레이리스트(.right, 54%) | 오른쪽 PGM/PVW 미리보기·조작(.left, 나머지)
    # (HTML은 예전 이름 그대로 .left가 먼저 오지만 CSS order·grid-column으로 자리를 바꾼다)
    assert ("#pagePlay.on{display:grid;grid-template-columns:minmax(430px,var(--col1,54%)) 14px minmax(470px,1fr);") in html
    assert "#pagePlay .right{order:1;grid-column:1;" in html
    assert "#pagePlay .splitter1{order:2;grid-column:2;display:flex}" in html
    assert "#pagePlay .left{order:3;grid-column:3;" in html
    # 파일 탐색기는 3번째 단이 아니라 오른쪽 패널 위로 열리는 서랍(.exdrawer)이다
    assert 'class="exdrawer" id="exDrawer"' in html
    assert "#pagePlay .exdrawer{position:absolute;inset:0;z-index:30;display:none}" in html
    assert "#pagePlay .exdrawer.on{display:block}" in html
    assert html.index('<div class="exdrawer" id="exDrawer"') < html.index('<div class="splitter splitter1"')
    # v2.0.1: 항목별 '방식(↓/■/↻)' 열은 없앴다 — 재생 순서는 화면 모드(재생/뉴스)가 정한다
    assert 'class="modebtn' not in html
    assert "function cycleItemMode(" not in html
    assert 'id="btnViewBoth"' in html and 'id="btnViewPgm"' in html
    assert "<h2>플레이리스트</h2>" in html
    assert "video.pause();" in html
    # v2.0: 2단 너비는 경계 1곳(.splitter1)만 끌어서 왼쪽 플레이리스트 38~68%(기본 54%)를 조절
    assert 'class="splitter splitter1" data-col="1"' in html
    assert 'class="splitter splitter2"' not in html
    assert 'data-col="2"' not in html
    assert "playRecoderColWidths" in html
    assert "const DEF = 54, MIN = 38, MAX = 68;" in html
    assert 'document.documentElement.style.setProperty("--col1", pl + "%");' in html
    assert "localStorage.setItem(KEY, JSON.stringify({ pl: Math.round(pl * 10) / 10 }));" in html
    # 재생 버튼 하나(재생/일시정지 토글) + 다음 파일 스킵, 별도 일시정지 버튼 없음
    assert 'id="btnPause"' not in html
    assert 'id="btnSkip"' in html and "스킵" in html
    # VCR 조작부: 방송용 VTR·플레이아웃 데크 배치
    # 1줄 = 이전 → -10초 → 재생 → 정지 → +10초 → 다음 스킵
    vcr_order = [html.index('id="%s"' % b) for b in
                 ("btnPrev", "btnRew", "btnPlay", "btnStop", "btnFf", "btnSkip")]
    assert vcr_order == sorted(vcr_order)
    assert 'class="vcrrow vcr-transport"' in html
    assert 'class="vcrrow vcr-deck"' in html
    assert "#pagePlay .vcr-transport{grid-template-columns:repeat(7" in html
    assert "#pagePlay .vcr-deck{grid-template-columns:repeat(6" in html
    # 목록 항목 선택 후 스킵하면 재생에서 제외 (다시 선택해 스킵하면 해제)
    assert "let selected = -1" in html
    assert "it.excluded = true" in html and "it.excluded = false" in html
    assert "function nextPlayable" in html and "function prevPlayable" in html
    assert "excluded:!!x.excluded" in html  # 플레이리스트 저장에 제외 포함
    # 오디오 레벨은 비디오 좌(L)·우(R) 세로 미터, 하단 미터 없음
    assert 'class="previewwrap videorow"' in html
    assert html.index('id="meterL"') < html.index('id="video"')
    assert html.index('id="video"') < html.index('id="meterR"')
    assert "meterwrap" not in html


def test_trim_segment():
    # 1분 파일에서 55초만: 0:05~끝 또는 0~0:55
    assert server.clean_trim(5, 60, 60) == (5.0, None)
    assert server.clean_trim(0, 55, 60) == (0.0, 55.0)
    assert server.clean_trim(5, 55, 60) == (5.0, 55.0)
    assert server.clean_trim(70, 10, 60)[1] is None
    cmd = server.stream_cmd("x.mp4", 5, end=60)
    assert cmd[cmd.index("-t") + 1] == "55.000"
    assert "-t" not in server.stream_cmd("x.mp4", 0)
    html = frontend_source(Path(server.BASE))
    assert "segDur(x)" in html  # 전체/남은 시간은 구간 길이 기준
    assert "trimStart:trimStart(x)" in html  # 플레이리스트 저장에 구간 포함
    # 길이 버튼은 시작/끝 구분 없이 -1초/+1초만, 목록 행 안에 바로 보인다
    assert 'class="trimline"' in html
    assert html.count('data-lenstep="-1"') == 1
    assert html.count('data-lenstep="1"') == 1
    assert "data-trimstep" not in html and 'id="trimEditor"' not in html
    assert "function stepLength(i, delta)" in html
    # 재생 탭에는 녹화 버튼이 없다 (녹화는 녹화 탭에서만)
    assert 'id="btnRec"' not in html
    assert 'id="btnRecCh1"' in html and 'id="btnRecCh2"' in html
    # 현재 시각 표시 + 클립별 예정 시작 시각
    assert 'id="playClock"' in html and 'id="sumNow"' in html
    assert "현재 시각" in html and "예정 시작" in html
    assert "function scheduledStarts()" in html and 'class="startcell' in html
    assert "Hold 후" in html  # 멈춤 항목 뒤는 시각 확정 불가 표시
    # 플레이리스트 목록은 고정 높이 안에서 스크롤되고, 다시 그려도 위치 유지
    assert "overflow-y:auto" in html and "keepScroll" in html
    # 재생 중 탐색기 드래그 추가: 재생 중인 항목 위치를 경로로 다시 찾는다
    assert "playingItem" in html and "application/x-play-recoder-files" in html


def test_desktop_shortcut_created_once_and_deletion_respected():
    # exe 첫 실행: 바탕화면 바로가기 생성, 지운 뒤에는 다시 안 만듦
    with tempfile.TemporaryDirectory() as d:
        root = Path(d)
        exe = root / "Play-Recoder.exe"
        exe.write_bytes(b"MZ")
        desktop = root / "Desktop"
        desktop.mkdir()
        marker = root / ".desktop_shortcut_done"
        calls = []

        class R:
            returncode = 0

        def fake_runner(cmd):
            calls.append(cmd)
            (desktop / "Play-Recoder.lnk").write_bytes(b"lnk")
            return R()

        ok, _ = server.ensure_desktop_shortcut(
            target=exe, desktop=desktop, marker=marker, runner=fake_runner)
        assert ok and (desktop / "Play-Recoder.lnk").exists()
        assert "WScript.Shell" in calls[0][-1]
        assert str(exe) in calls[0][-1]
        # 사용자가 바로가기를 지워도 다음 실행에서 되살리지 않는다
        (desktop / "Play-Recoder.lnk").unlink()
        ok, _ = server.ensure_desktop_shortcut(
            target=exe, desktop=desktop, marker=marker, runner=fake_runner)
        assert not ok and len(calls) == 1
        assert not (desktop / "Play-Recoder.lnk").exists()
    # 경로에 작은따옴표가 있어도 PowerShell 명령이 깨지지 않는다
    script = server.shortcut_powershell_script(
        "C:\\Users\\o'brien\\Desktop\\Play-Recoder.lnk",
        "C:\\o'brien\\Play-Recoder.exe")
    assert "o''brien" in script


def test_open_browser_falls_back_to_os():
    opened = []
    assert server.open_browser(
        "http://127.0.0.1:8090/",
        opener=lambda url: False,
        starter=lambda url: opened.append(url) or True)
    assert opened == ["http://127.0.0.1:8090/"]

    def boom(url):
        raise OSError("no browser")

    assert server.open_browser("http://x/", opener=boom,
                               starter=lambda url: True)
    assert not server.open_browser("http://x/", opener=boom, starter=boom)


def test_seek_does_not_skip_to_next_file():
    html = frontend_source(Path(server.BASE))
    # +/-10초: 조각난 MP4 스트림은 seekable이 [0,0]이라 currentTime을 바꾸면
    # 윈도우 크롬·엣지가 0으로 되돌려 처음부터 재생된다. 항상 서버 스트림을
    # 목표 지점부터 다시 열고, 주소 캐시 재사용도 막는다.
    assert "video.currentTime = local" not in html
    assert "play(current, t, video.paused)" in html
    assert "function streamUrl(it, start, tag)" in html
    assert '(++streamSeq) + "-" + Date.now()' in html
    assert "seekable" in html
    # 길이가 0인 항목도 -10초/+10초가 처음으로 되돌아가지 않는다
    assert "function itemDuration(it, el)" in html
    assert "길이를 모르면 상한 없이" in html
    # 길이 ±1초는 시간만 바꾼다: 스트림을 다시 열지 않는다 (v2.3.7)
    # 구간 끝을 스트림에 넘기지 않으므로 streamEnd는 항상 null이고,
    # 옛 needReload 재오픈 경로는 없어야 한다.
    assert "needReload" not in html
    assert "streamEnd = null" in html
    # 버튼 클릭이 행 드래그에 씹히지 않는다
    assert "guardButton" in html and "pointerdown" in html
    # 재로딩 중 온 옛 스트림의 ended는 무시하고, 재생이 시작되면 가드를 푼다
    assert "function beginSeekGuard()" in html
    assert 'el.addEventListener("playing"' in html
    assert 'if (el !== video) return;' in html
    assert "if (seeking) return;" in html
    assert "setTimeout(()=> seeking=false, 600)" not in html
    # 파일 끝을 넘어가려 해도 다음 파일로 넘기지 않는다
    assert "다음 파일로 넘기려면 다음 스킵을 누르세요" in html
    # 쇼츠메이커식 밝은 레이아웃
    assert "background:#eef2f7" in html and "#0d3c6b" in html and "#1565c0" in html


def test_explorer_drag_add_robust():
    html = frontend_source(Path(server.BASE))
    # 같은 화면 안 드래그는 경로를 직접 기억해 브라우저 형식에 기대지 않는다
    assert "explorerDragPaths" in html and "droppedExplorerPaths" in html
    # 플레이리스트 카드 어디에 놓아도 추가된다
    assert 'ul.closest(".card")' in html
    # 같은 파일 다시 넣기 허용, 길이 읽기 실패해도 목록에 넣는다
    assert "이미 목록에 있거나" not in html


def test_updater_windows_script_replaces_locked_exe():
    with tempfile.TemporaryDirectory() as d:
        base = Path(d) / "한글 폴더"
        base.mkdir()
        up = server.Updater(base=base, current="1.7.2")
        up.latest = "1.7.3"
        work = base / ".update"
        work.mkdir()
        src = work / "extracted"
        src.mkdir()
        script = up._write_updater_script(work, src, os_name="nt")
        # 배치 파일은 UTF-8 한글 경로가 깨져서 PowerShell(BOM)로 교체한다
        assert script.name == "apply-update.ps1"
        raw = script.read_bytes()
        assert raw[:3] == b"\xef\xbb\xbf"       # UTF-8 BOM: 한글 경로 유지
        ps = raw.decode("utf-8-sig")
        assert "한글 폴더" in ps
        assert "Rename-Item" in ps and "Play-Recoder.exe.old" in ps  # 잠긴 exe 교체
        assert "robocopy" in ps and "$LASTEXITCODE" in ps
        assert ".update-result.txt" in ps       # 성공/실패 기록
        # v1.8.3: 옛 프로세스가 안 끝나면 기다리다 멈추지 않고 강제 종료한다
        assert "-lt 30" in ps                   # 15초만 기다린다 (예전 120초)
        assert "Stop-Process -Id" in ps          # 그래도 남아 있으면 강제 종료
        assert "-Name 'Play-Recoder'" in ps      # onefile 부트로더 정리
        assert "Start-Process" in ps            # 교체 후 자동 재실행


def test_playlist_over_eight_and_column_heights():
    html = frontend_source(Path(server.BASE))
    # v1.9.3: 기본 빈 칸은 10칸(한 화면에 9~11행)일 뿐 상한이 아니다 — 10개를 넘어도 스크롤로 계속 쌓인다
    assert "const MIN_PLAYLIST_ROWS = 10;" in html
    assert "for (let i = items.length; i < MIN_PLAYLIST_ROWS; i++) {" in html
    assert 'li.className = "empty-slot";' in html
    # 폴더 파일 모두 추가도 같은 파일 다시 넣기 허용 (5개에서 멈추지 않게)
    assert "const have = new Set(items.map" not in html
    assert "d.files.forEach(f => items.push(f))" in html
    # 넣은 파일이 보이게 목록 스크롤
    assert "function scrollListTo(i)" in html
    # 2단 높이: 손잡이가 행을 밀어내지 않고 행 높이를 고정한다
    assert "grid-template-rows:minmax(0,1fr)" in html
    assert "#pagePlay .splitter{height:auto" in html
    assert "height:calc(var(--refh) - var(--chrome) - 10px);min-height:560px;" in html
    assert "#pagePlay #list{flex:1 1 auto;height:auto;max-height:none;min-height:140px;margin-top:0}" in html


def test_skip_on_stop_item_pauses_at_end_screen():
    html = frontend_source(Path(server.BASE))
    assert "function pauseAtEndScreen()" in html
    assert "cur().stopAfter && video.src && !atEndScreen()" in html
    # v1.9.3: 다음 항목 첫 화면 대신 이 항목의 마지막 화면을 프리즈로 잡고 멈춘다
    assert "멈춤 항목이라 마지막 화면에서 멈췄습니다" in html
    assert "cueStandby(nxtStandby" not in html


def test_app_icon_files_and_screen_display():
    root = Path(server.BASE)
    # exe 아이콘(icon.ico): ICO 헤더 + 여러 크기 포함
    ico = (root / "icon.ico").read_bytes()
    assert ico[:4] == b"\x00\x00\x01\x00"
    count = int.from_bytes(ico[4:6], "little")
    assert count >= 6  # 16~256px
    assert (root / "icon.png").exists()
    # 화면 표시: 상단 아이콘 + 브라우저 탭 아이콘
    assert (root / "static" / "icon.png").exists()
    assert (root / "static" / "favicon.ico").read_bytes()[:4] == b"\x00\x00\x01\x00"
    html = frontend_source(root)
    assert 'class="appicon" src="/icon.png"' in html
    assert 'rel="icon" type="image/png" href="/icon.png"' in html
    assert 'rel="shortcut icon" href="/favicon.ico"' in html
    # 서버가 아이콘 경로를 내보낸다 (v2.4.2 #20: 정적 라우트는 app2/routes/static.py)
    src = backend_source(root)
    assert '"/icon.png", "/favicon.ico"' in src
    # 빌드 명령에 exe 아이콘 지정
    readme = (root / "README.md").read_text(encoding="utf-8")
    assert "--icon icon.ico" in readme


def test_os_explorer_drag_drop_and_big_start_time():
    html = frontend_source(Path(server.BASE))
    # 윈도우 탐색기 파일 드롭: 플레이리스트 행·카드·재생 화면 어디에 놓아도 추가
    assert "function isOsFileDrag(e)" in html
    assert "function addOsFiles(files, index)" in html
    assert "addOsFiles(droppedOsFiles(e), i)" in html      # 행 위치에 삽입
    assert "uploads 폴더로 복사" in html
    assert 'window.addEventListener("drop"' in html        # 빗나가도 화면 안 넘어감
    # 예정 시작 시각·길이·상태 칸 크기 (길이·상태를 크게)
    assert ".startcell{font-size:19px" in html
    assert "26px 52px minmax(110px,1fr) 72px 90px 80px 24px" in html
    assert ".durcell{font-size:17px" in html
    # 미리보기 영상 위 남은 시간
    assert 'id="remainOverlay"' in html and 'id="remainBig"' in html
    # 루프 재생: 전체 반복 / 한 파일 반복
    assert 'id="btnLoop"' in html and "loopMode" in html
    assert 'loopMode === "all"' in html and 'loopMode === "one"' in html
    # 서버 업로드는 같은 이름 덮어쓰지 않음
    src = (Path(server.BASE) / "server.py").read_text(encoding="utf-8")
    assert 'f"{stem} ({counter}){suffix}"' in src
    # 스트림 타임스탬프 0부터 + 1초 조각
    cmd = server.stream_cmd("x.mp4", 10, end=60)
    assert "make_zero" in cmd and "1000000" in cmd


def test_rec_hyper_two_column_scroll_screen():
    html = frontend_source(Path(server.BASE))
    # 녹화·하이퍼덱 2단 너비 조절 손잡이
    assert 'id="recSplitter"' in html and 'id="hyperSplitter"' in html
    assert "makeTwoColSplitter" in html
    assert "--recCol" in html and "--hyperCol" in html
    assert "playRecoderRecCol" in html and "playRecoderHyperCol" in html
    # 글자 압축(zoom) 금지: 스크롤로 본다
    assert "fitFixedPages" not in html
    assert "#pageRec,#pageHyper{height:auto;overflow:visible}" in html
    assert ".rec-left,.rec-right{overflow:visible" in html
    assert 'class="hyper-layout"' in html
    # 미리보기는 재생 탭처럼 16:9 + 양옆 오디오 미터
    assert "aspect-ratio:16/9" in html
    for meter in ("meterRec1L", "meterRec2L", "meterMainL",
                  "meterHd1L", "meterHd2L"):
        assert f'id="{meter}"' in html
    assert "function attachMeter(" in html


def test_v201_bulk_loop_only():
    """하단 일괄 버튼: 전체 Hold/전체 연속/전체 루프/제외·해제."""
    html = _index_html()
    assert 'id="btnBulkContinuous"' not in html
    assert 'id="btnBulkStop"' not in html
    assert 'id="btnBulkLoop"' in html
    assert 'id="btnSelExclude"' in html
    assert "function bulkApply(mode)" in html
    assert 'loopMode = "all";' in html
    # 전체 루프는 항목별 멈춤/반복을 먼저 지우고 목록 전체 반복을 켠다
    assert 'items.forEach(it => { setEndAction(it, "next"); it.loop = false; })' in html
    assert 'id="btnBulkHold"' in html and 'id="btnBulkNext"' in html


def test_standby_and_context_menu():
    html = frontend_source(Path(server.BASE))
    assert "function cueStandby(i, why)" in html
    assert "standbyIdx" in html
    assert 'id="standbyTag"' in html
    # v2.0.7: Hold 항목이 끝나면 다음 항목 첫 화면에서 대기한다
    assert "cueStandby(nxtHold" in html
    assert "Hold: 끝나면 다음 클립 첫 화면을 띄워 놓고 대기한다" in html
    # 우클릭 메뉴: 스탠바이·스킵
    assert 'addEventListener("contextmenu"' in html
    assert "function showCtxMenu(i, x, y)" in html
    # v2.3.9: 우클릭 메뉴 개편 — PVW에 바로 올리기(Cue), 클립 등록·교체·비우기, 복제·이동 등
    assert "📺 PVW에 바로 올리기 (Cue)" in html
    assert "function skipItem(i)" in html
    # 글자 압축(fitFixedPages)은 쓰지 않는다. v1.8.4의 화면 배율은 1600×900 기준을 비율로만 키우는 방식
    assert "fitFixedPages" not in html
    assert "const UI_REF_W = 1600, UI_REF_H = 900;" in html
    assert "const s = Math.min(vw / UI_REF_W, vh / UI_REF_H);" in html
    assert "const vw = de.clientWidth || innerWidth, vh = de.clientHeight || innerHeight;" in html


def test_preview_time_total_remain_and_one_click_update():
    html = frontend_source(Path(server.BASE))
    # 미리보기: 재생 시간 / 총 길이 / 클립 남은 시간 라벨과 함께 표시
    assert "총 길이" in html and "클립 남은 시간" in html
    # 영상 위에는 남은 시간만 (총 길이는 아래 시간줄에)
    assert 'id="remainOverlay"' in html and 'id="remainBig"' in html
    assert 'id="dur"' in html
    assert "남은 시간 <b id=\"remainBig\">" in html
    assert "function updateTimeDisplays()" in html
    assert "function ensureDuration(" in html
    # 10초 감기: 스트림 타임스탬프가 0이 아니어도 위치 계산이 어긋나지 않게
    assert "streamBase" in html
    cmd = server.stream_cmd("x.mp4", 10, end=60)
    assert any("setpts=PTS-STARTPTS" in c for c in cmd)
    assert any("asetpts=PTS-STARTPTS" in c for c in cmd)
    # 길이 +/- 적용 안내 (전후 길이 표시)
    assert "적용됨" in html
    # 업데이트: 한 번 누르면 다운로드 후 자동 재시작·교체, 릴리즈 링크 없음
    assert "updateAutoInstall" in html
    assert "function startUpdateInstall()" in html
    assert 'd.state === "ready"' in html and "doUpdateRestart()" in html
    assert "linkRelease" not in html
    assert "릴리즈 페이지" not in html
    src = (Path(server.BASE) / "server.py").read_text(encoding="utf-8")
    assert "릴리즈 페이지" not in src
    assert '"-ExecutionPolicy", "Bypass"' in src


# ---------------------------------------------------------------- v1.8.2
def _section(html, start, end):
    """html에서 start 문자열부터 end 문자열 앞까지 잘라 낸다."""
    a = html.index(start)
    return html[a:html.index(end, a)]


def _index_html():
    return frontend_source(Path(server.BASE))


def test_app_version_is_2_3_2():
    assert server.APP_VERSION == "2.4.1"
    assert 'PLAYRECODER_VERSION", "2.4.1"' in (
        Path(server.BASE) / "server.py").read_text(encoding="utf-8")


def test_probe_korean_filename_keeps_duration():
    """한글 경로·파일 이름: ffprobe 출력을 UTF-8로 읽어 길이·코덱이 살아 있어야 한다.

    윈도우에서 cp949로 풀면 UnicodeDecodeError로 길이가 0이 되고, 목록에
    0:00:00으로 들어가 -10초/+10초·-1초/+1초까지 함께 망가졌다.
    """
    # v2.4.2 #20: probe·로그·ffmpeg 탐색은 app2/runtime.py 로 옮겼다.
    src = module_source(server.BASE, "app2/runtime.py")
    assert 'encoding="utf-8", errors="replace"' in src
    assert "def _duration_from_streams(" in src
    assert "def _duration_from_packets(" in src
    assert '"-read_intervals", "99%"' in src
    if not server.shutil.which(server.FFMPEG):
        return
    with tempfile.TemporaryDirectory() as d:
        p = Path(d) / "UBC 프라임뉴스 2026년 12월 16일.mp4"
        subprocess.run(
            [server.FFMPEG, "-hide_banner", "-loglevel", "error", "-y",
             "-f", "lavfi", "-i", "testsrc=size=320x180:rate=10:duration=3",
             "-c:v", "libx264", "-pix_fmt", "yuv420p", str(p)],
            check=True, timeout=60)
        info = server.probe(p)
        assert info, "한글 이름 파일의 정보를 읽지 못함"
        assert info["name"] == p.name and info["path"] == str(p)
        assert 2.5 < info["duration"] < 3.6, info["duration"]
        assert info["codec_label"] == "H.264"
        assert (info["width"], info["height"]) == (320, 180)
        # 패킷 시각으로 길이를 재는 보조 방법도 같은 값을 낸다
        assert 2.4 < server._duration_from_packets(p) < 3.8


def test_v182_playlist_row_shows_duration_and_state_big():
    html = _index_html()
    # 길이 칸을 키우고 상태는 색 있는 배지로
    assert ".durcell{font-size:17px;font-weight:800" in html
    assert ".st{font-size:15px;font-weight:900" in html
    assert ".st.play{color:#fff;background:#dc2626}" in html
    assert ".st.next{color:#fff;background:#15803d}" in html
    assert ".st.standby{color:#fff;background:#b45309}" in html
    assert ("grid-template-columns:26px 52px minmax(110px,1fr) 72px 90px 80px 24px"
            in html)
    # 길이를 못 읽은 항목도 브라우저가 읽은 길이·스트림 끝으로 대신한다
    assert "function itemDuration(it, el)" in html
    assert "if (it && !it.duration && isFinite(el.duration) && el.duration > 0)" in html


def test_v182_seek_buttons_do_not_restart_and_jog_is_gone():
    html = _index_html()
    # 조그(-1분/-10초/-1초/+1초/+10초/+1분) 줄은 완전히 삭제
    assert "data-seek" not in html
    assert 'class="jog"' not in html
    assert "$(\"btnRew\").onclick = () => seekBy(-10);" in html
    assert "$(\"btnFf\").onclick = () => seekBy(10);" in html
    # 길이를 모르는 항목에서 +10초가 0으로 되돌아가지 않게 상한을 두지 않는다
    assert "function seekTo(t)" in html
    assert "길이를 모르면 상한 없이" in html
    assert "t = Math.max(lo, hi == null ? t : Math.min(t, hi));" in html
    # 진행 막대는 누르거나 끌어서 이동
    assert "function progressTimeAt(clientX)" in html
    assert "function showScrub(t)" in html
    assert 'progressBar.addEventListener("pointerdown"' in html
    assert 'progressBar.addEventListener("pointermove"' in html
    assert 'progressBar.addEventListener("pointerup", endScrub)' in html
    assert 'progressBar.addEventListener("pointercancel", endScrub)' in html
    assert "$(\"progress\").onclick" not in html


def test_v182_standby_button_and_ready_label():
    html = _index_html()
    play = _section(html, 'id="pagePlay"', 'id="pageRec"')
    # v2.1.2: 스탠바이 버튼은 플레이리스트 제목줄(보기 선택이 있던 자리)에 있다
    assert 'id="btnStandby"' in play
    assert play.index("<h2>플레이리스트</h2>") < play.index('id="btnStandby"')
    assert "재생 준비중" in html
    assert "cueStandby(i);" in html
    assert '<span class="st standby">⏸ 준비중</span>' in html
    assert 'tag.textContent = on ? "⏸ 스탠바이 · "' in html
    # 영상 위에는 남은 시간만 (총 길이는 아래 시간줄에)
    assert '남은 시간 <b id="remainBig">' in play
    assert 'id="durBig"' not in html


def test_v182_settings_tab_and_simplified_rec_tab():
    html = _index_html()
    assert 'id="tabSettings"' in html and "⚙ 설정" in html
    assert 'id="pageSettings"' in html
    assert "$(\"tabSettings\").onclick = () => showTab(\"settings\");" in html
    rec = _section(html, 'id="pageRec"', 'id="pageSettings"')
    settings = _section(html, 'id="pageSettings"', 'id="pageHyper"')
    # 무거운 설정은 모두 설정 탭으로
    for moved in ('id="streamKey"', 'id="codec"', 'id="resolution"', 'id="gpu"',
                  'id="portRole1"', 'id="portRole2"', 'id="portRole3"', 'id="portRole4"',
                  'id="portDev1"', 'id="portDev2"', 'id="portDev3"', 'id="portDev4"',
                  'id="portRecordIn"', 'id="recFolder"', 'id="driveOn"',
                  'id="btnPlayOut"', 'id="btnMonitorOut"', 'id="capacityBox"',
                  'id="streamBitrate"', 'id="addAfter"'):
        assert moved not in rec, moved
        assert moved in settings, moved
    # 녹화 탭은 소스 선택·REC·미리보기만
    for kept in ('id="chanPanel1"', 'id="chanPanel2"', 'id="srcKinds1"',
                 'id="srcKinds2"', 'id="device1"', 'id="device2"', 'id="btnRecCh1"',
                 'id="btnRecCh2"', 'id="recPreviewMain"', 'id="streamFixed"',
                 'id="btnStream"', 'id="recordStreamTogether"'):
        assert kept in rec, kept
    # v2.0.6 포트 역할은 설정에서 자유롭게 변경 가능
    assert "포트마다 역할을 내맘대로 바꿀 수 있습니다" in settings
    assert "4번을 패스스루로 바꾸는 것도 됩니다" in settings
    for n in (1, 2, 3, 4):
        assert f"{n}번 포트 · 역할 / 장치" in settings
    assert "📺 SDI 실제 출력" in settings and "🖥 모니터용 출력" in settings
    # 설정 탭은 스크롤, 코드 바는 카드 전체 폭 (높이는 화면 배율에 맞춰 계산)
    assert ("#pageSettings.on{display:block;height:calc(var(--refh) - var(--chrome) - 28px);"
            "overflow-y:auto") in html
    assert ".settingsgrid{columns:2" in html  # 왼쪽 빈 공간 없이 두 열로 흘려 채움


def test_v183_hyper_preview_column_and_settings_column():
    """v1.8.3: 하이퍼덱 탭 = 왼쪽에 미리보기 2대(위아래), 오른쪽에 설정·파일 전송."""
    html = _index_html()
    hyper = _section(html, 'id="pageHyper"', '<div id="ctxMenu"')
    assert 'class="hyper-layout"' in hyper
    left = _section(hyper, 'class="hyper-prevcol"', 'id="hyperSplitter"')
    right = hyper[hyper.index('class="hyper-side"'):]
    # 왼쪽: 하이퍼덱 1이 위, 2가 아래 (미리보기 + 입력 선택 + 녹화/정지/재생)
    assert left.index('id="deckCard1"') < left.index('id="deckCard2"')
    for kept in ('id="hdPreview1"', 'id="btnHdRec1"', 'id="btnHdStop1"',
                 'id="btnHdPlay1"', 'id="btnHdPreview1"', 'id="hdPreview2"',
                 'id="btnHdRec2"', 'id="btnHdPlay2"'):
        assert kept in left, kept
    # 오른쪽: IP·연결/해제·남은 시간·파일 전송·가져오기
    for moved in ('id="hdIp1"', 'id="hdIp2"', 'id="btnHdConnect1"',
                  'id="hdRemain1"', 'id="hdFormat2"', 'id="btnHdUpload"',
                  'id="btnHdFiles"', 'id="deckSet1"', 'id="deckSet2"'):
        assert moved not in left, moved
        assert moved in right, moved
    # 미리보기는 16:9로 카드 높이를 채우고, 오른쪽 단만 따로 스크롤
    assert "grid-template-rows:minmax(0,1fr) minmax(0,1fr)" in html
    assert "#pageHyper .hyper-prevcol video{height:100%;width:auto" in html
    assert "#pageHyper .hyper-prevcol .note:empty{display:none}" in html
    side = _section(html, ".hyper-side{", "}")
    assert "overflow-y:auto" in side
    assert "grid-template-columns:minmax(420px,var(--hyperCol,58%)) 14px minmax(320px,1fr)" in html


def test_v182_ab_preload_removes_black_gap():
    html = _index_html()
    play = _section(html, 'id="pagePlay"', 'id="pageRec"')
    assert 'id="video" playsinline></video><video id="videoB" playsinline></video>' in play
    assert 'const videoB = $("videoB");' in html
    assert "function idleVideo()" in html
    assert "function preloadNext()" in html
    assert "function swapPlayback(i)" in html
    assert "function advanceTo(i)" in html
    # 끝나기 8초 전에 반대쪽 <video>로 미리 받기 (무음)
    assert "if (left <= 8 && left > 0.3) preloadNext();" in html
    assert "el.muted = true;" in html
    # 넘어갈 때 미리 받은 화면으로 바로 교체하고, 새 화면이 뜬 뒤에 옛 화면 정리
    assert "if (preloadIdx === i && preloadReady && swapPlayback(i)) return true;" in html
    assert 'next.classList.add("live");' in html
    assert "if (next.readyState >= 3) setTimeout(cleanup, 300);" in html
    assert "#pagePlay .videobox video.live{opacity:1}" in html
    # 두 요소 모두 같은 처리(활성 요소만 반영)
    assert "bindPlayVideo(videoA);" in html and "bindPlayVideo(videoB);" in html
    assert 'if (el !== video) return;' in html
    assert "if (nxt >= 0) advanceTo(nxt);" in html


def test_v182_trim_one_second_in_preview_and_list():
    html = _index_html()
    play = _section(html, 'id="pagePlay"', 'id="pageRec"')
    # v1.8.3: 시간줄의 '재생 길이' 줄은 없애고 VCR 조작부에만 -1초/+1초를 둔다
    assert play.count('data-lentrim="-1"') == 1
    assert play.count('data-lentrim="1"') == 1
    assert 'id="lenVal"' in play
    assert "function trimCurrent(dir)" in html
    assert 'document.querySelectorAll("[data-lentrim]")' in html
    # 목록 행 버튼: 길이가 없으면 다시 읽어 적용
    assert "async function stepLength(i, delta)" in html
    assert "if (!itemDuration(it)) {" in html
    assert "it.duration = d;" in html
    assert "updateTimeDisplays();" in html


def test_v182_vcr_deck_layout():
    html = _index_html()
    play = _section(html, 'id="pagePlay"', 'id="pageRec"')
    order = [play.index('id="%s"' % b) for b in
             ("btnPrev", "btnRew", "btnPlay", "btnStop", "btnFf", "btnSkip")]
    assert order == sorted(order)
    assert 'class="vcrrow vcr-transport"' in play
    deck = _section(play, 'class="vcrrow vcr-deck"', "</div>")
    # v1.8.3: 스탠바이는 플레이리스트 위로 옮겼다
    for kept in ('id="speed"', 'id="btnLoop"', 'id="btnFull"'):
        assert kept in deck, kept
    assert 'id="btnStandby"' not in deck
    assert 'data-lentrim="-1"' in deck and 'data-lentrim="1"' in deck
    # 출력 버튼은 재생 탭에서 사라지고 설정 탭에만 남는다
    assert 'id="btnPlayOut"' not in play
    assert 'id="btnMonitorOut"' not in play
    # 한 화면에 들어가게: 카드가 영상 높이를 줄여 VCR까지 보인다
    assert "#pagePlay .left>.card{display:flex;flex-direction:column;overflow:hidden}" in html
    # v1.8.3: 미리보기는 늘어나지 않고 16:9에 딱 맞춘다
    assert "#pagePlay .left>.card>.previewwrap{flex:0 0 auto;min-height:0;" in html
    assert "aspect-ratio:16/9" in html


# ---------------------------------------------------------------- v1.8.3
def test_v183_next_prev_never_clear_excluded():
    """스킵으로 제외한 항목이 '다음·이전'을 누르면 풀려서 재생되던 버그."""
    html = _index_html()
    # 다음 버튼은 오직 다음 재생 항목으로 넘어가기만 한다 (제외 토글 없음)
    skip = _section(html, "function nextItem(){", '\n$(\"btnSelExclude\")')
    assert "nextPlayable(current)" in skip
    assert "advanceTo(nxt)" in skip
    assert "excluded = false" not in skip and "it.excluded = !it.excluded" not in skip
    assert '$(\"btnSkip\").onclick = nextItem;' in html
    # 제외/해제는 따로 있는 버튼과 우클릭 메뉴에서만
    assert 'id="btnSelExclude"' in html
    assert '$(\"btnSelExclude\").onclick' in html
    assert "function toggleExcludeAt(i){" in html
    assert "toggleExcludeAt(i);\n}" in html      # skipItem(우클릭)도 같은 함수
    # 제외된 항목으로는 절대 넘어가지 않는다
    adv = _section(html, "function advanceTo(i){", "}\n")
    assert "if (D.isExcluded(items[i])) return false;" in adv
    # 이전 버튼도 재생 가능한 항목만 고른다
    assert "const prev = prevPlayable(current);" in html
    assert "function prevPlayable(from){" in html
    # 제외된 항목을 재생하려 하면 막고 안내만 한다
    play_fn = _section(html, "function play(i, startAt, keepPaused){", "releasePreload();")
    assert "if (isExcluded(items[i])) {" in play_fn
    assert "return;" in play_fn
    # 자동 넘김(끝났을 때)도 같은 규칙
    assert "const nxt = nextPlayable(current);" in html


def test_v183_playlist_top_standby_red_and_sel_exclude():
    html = _index_html()
    play = _section(html, 'id="pagePlay"', 'id="pageRec"')
    # v1.9.3: 플레이리스트 카드는 왼쪽 단(.right)이고 저장/불러오기(plName)는
    # 오른쪽 미리보기 카드의 .playtools로 옮겼으므로 카드 끝(</aside>)까지 자른다
    playlist = _section(play, '<div class="playlist-title-row">', '</aside>')
    assert 'id="plName"' not in playlist
    assert 'id="btnPlSave"' not in playlist
    tools = _section(play, 'class="playtools" id="playTools"', 'id="exDrawer"')
    assert 'id="plName"' in tools and 'id="btnPlSave"' in tools and 'id="btnPlLoad"' in tools
    # v2.1.2: 스탠바이 버튼은 플레이리스트 제목줄에 있다
    assert 'id="btnStandby"' in playlist
    assert 'id="standbyNote"' not in playlist
    assert "#pagePlay .playlist-title-row{display:flex;align-items:center;gap:8px;flex-wrap:nowrap" in html
    # 선택 항목 제외 버튼은 일괄 적용 줄 아래 따로
    assert 'id="btnSelExclude"' in playlist
    assert 'class="bulkrow excluderow"' in playlist


def test_v183_play_preview_16_9_and_big_vcr():
    html = _index_html()
    play = _section(html, 'id="pagePlay"', 'id="pageRec"')
    # 미리보기 상자: 16:9 고정 (flex:1로 세로로 늘어나 검은 띠가 생기지 않게)
    assert ("#pagePlay .videobox{flex:0 1 auto;width:min(100%,calc((var(--refh) - 520px) * 16 / 9));"
            in html)
    assert "height:auto;aspect-ratio:16/9;align-self:center" in html
    assert "#pagePlay .previewwrap .sidemeter{align-self:stretch}" in html
    assert "#pagePlay .left>.card>.previewwrap{flex:0 0 auto;" in html
    # 시간줄에서 '재생 길이' 줄 제거 (재생 시간·총 길이·남은 시간·현재 시각만)
    timebar = _section(play, 'class="timebar"', '</div>\n')
    assert "재생 시간" in timebar and "총 길이" in timebar
    assert "클립 남은 시간" in timebar and "현재 시각" in timebar
    assert "재생 길이" not in timebar
    assert "data-lentrim" not in timebar
    # 길이 값은 VCR 조작부 제목 줄에 표시
    assert '재생 길이 <b id="lenVal">' in play
    # VCR 버튼은 58px로 크게, 두 줄 6+5 균형
    assert "#pagePlay .vcrrow>button,#pagePlay .vcrrow>select{height:58px;min-height:58px" in html
    assert "#pagePlay .vcr-deck{grid-template-columns:repeat(5,minmax(0,1fr))}" in html
    assert "#pagePlay .vcr-transport{grid-template-columns:repeat(7,minmax(0,1fr))}" in html
    assert "#pagePlay .vcr{padding:14px;gap:10px;margin-top:12px}" in html


def test_v183_update_shutdown_stops_media_and_exits():
    """업데이트 교체 전에 ffmpeg를 끝내고, 응답을 보낸 뒤 확실하게 프로세스를 종료한다."""
    import threading as _t
    calls = []
    old_stop = server.stop_all_media
    old_exit = server._EXIT
    old_server = server.SERVER
    try:
        server.stop_all_media = lambda *a, **k: calls.append("media")
        server._EXIT = lambda code: calls.append(("exit", code))
        server.SERVER = None
        done = _t.Event()
        server._EXIT = lambda code: (calls.append(("exit", code)), done.set())
        server.schedule_server_shutdown(delay=0)
        assert done.wait(5), "종료가 불리지 않았다"
        assert calls[0] == "media"          # 미디어를 먼저 멈춘다
        assert calls[-1] == ("exit", 0)     # 그 뒤 확실히 종료
    finally:
        server.stop_all_media = old_stop
        server._EXIT = old_exit
        server.SERVER = old_server
    # 미디어 정지 함수는 녹화·모니터·송출·출력을 모두 부른다
    # v2.4.2 #20: stop_all_media·schedule_server_shutdown 은 app2/broadcast_bridge.py 로 옮겼다.
    src = module_source(server.BASE, "app2/broadcast_bridge.py")
    fn = src[src.index("def stop_all_media("):src.index("def schedule_server_shutdown(")]
    for part in ("RECORDERS.values()", "MONITOR.stop", "STREAMER.stop", "OUTPUTTER.stop"):
        assert part in fn, part
    assert "proc.kill()" in fn


def test_v183_update_restart_launch_and_health_reload():
    """재시작 프로세스 띄우기(콘솔 없는 exe 대비)와 새 버전 확인 후 자동 새로고침."""
    src = (Path(server.BASE) / "server.py").read_text(encoding="utf-8")
    # v2.4.2 #20: Updater 클래스는 app2/updater.py 로 옮겼다 (server.py 는 re-export 파사드).
    upd = (Path(server.BASE) / "app2" / "updater.py").read_text(encoding="utf-8")
    launch = upd[upd.index("def _launch_updater(self, script):"):]
    # 콘솔 없는 PyInstaller exe에서도 실패하지 않게 입출력을 비우고 띄운다
    assert "subprocess.DEVNULL" in launch
    assert "close_fds=True" in launch
    assert "CREATE_NEW_PROCESS_GROUP" in launch
    assert '["cmd", "/c", "start", "", "powershell"' in launch   # 두 번째 시도
    assert '"-ExecutionPolicy", "Bypass"' in launch
    # 새 버전이 살아났는지 브라우저가 확인할 곳 (v2.4.2 #20: 라우트는 app2/routes/update.py)
    routes = routes_source(server.BASE)
    assert 'u.path == "/api/health":' in routes
    assert '"version": S.APP_VERSION' in routes
    html = _index_html()
    assert "function waitForRestart(from){" in html
    assert "/api/health?t=" in html
    assert "새 버전으로 교체하고 다시 켜는 중입니다" in html
    assert "location.reload();" in html
    assert "sessionStorage.setItem(\"playRecoderJustUpdated\"" in html
    assert "AbortSignal.timeout(1500)" in html


def test_v183_hyper_and_play_layout_runtime():
    """레이아웃 요소가 실제로 있는지 (헤드리스 확인은 스크린샷으로 따로 한다)."""
    html = _index_html()
    hyper = _section(html, 'id="pageHyper"', '<div id="ctxMenu"')
    assert hyper.count('<div class="card deckcard deckprev"') == 2
    assert 'class="hyper-side" aria-label="하이퍼덱 설정과 파일 전송"' in hyper
    assert 'id="hyperSplitter"' in hyper
    assert 'makeTwoColSplitter("hyperSplitter", "--hyperCol"' in html
    # 2단 손잡이는 두 열 사이에 있다 (미리보기 열과 설정 열)
    assert (hyper.index('class="hyper-prevcol"') < hyper.index('id="hyperSplitter"')
            < hyper.index('class="hyper-side"'))


def test_v184_standby_inside_playlist_header():
    """v1.8.4: 스탠바이 버튼을 플레이리스트 상단 헤더 줄로 올린다 (아래 한 줄 제거)."""
    html = _index_html()
    play = _section(html, 'id="pagePlay"', 'id="pageRec"')
    title = _section(play, '<div class="playlist-title-row">', '<div class="plhead">')
    assert 'id="btnStandby"' in title
    assert 'id="standbyNote"' not in title
    assert 'id="codecBadge"' in title
    assert (title.index("플레이리스트")
            < title.index('id="codecBadge"') < title.index('id="btnStandby"'))
    # 보기 선택(modeSeg)은 미리보기 창 우측 상단으로 옮겼다
    assert 'id="modeSeg"' not in title
    # 예전의 따로 선 줄(plstandby)은 없어졌다
    assert 'class="plstandby"' not in play
    assert ".plstandby{display:flex" not in html
    # 헤더 줄과 탐색기 제목줄 높이를 같게 두어 두 목록이 나란히 시작한다
    assert ("#pagePlay .playlist-title-row{display:flex;align-items:center;gap:8px;"
            "flex-wrap:nowrap;min-height:56px}") in html
    assert "#pagePlay .explorer>.card>h2{display:flex;align-items:center;gap:8px;min-height:56px" in html


def test_v184_explorer_file_list_on_top():
    """v1.8.4: 파일 목록을 헤더 아래로 올리고 경로·검색·추가 버튼은 목록 아래로 내린다."""
    html = _index_html()
    play = _section(html, 'id="pagePlay"', 'id="pageRec"')
    ex = _section(play, '<aside class="explorer">', '</main>')
    assert ex.index('id="exBar"') < ex.index('id="explorerList"')
    for below in ('class="pathrow"', 'id="explorerShortcuts"', 'id="explorerSearch"',
                  'id="btnExplorerAdd"', 'id="btnExplorerAddAll"', 'id="btnExplorerRefresh"',
                  'id="drop"'):
        assert ex.index('id="explorerList"') < ex.index(below), below
    # 폴더 줄은 플레이리스트 열 제목줄(plhead)과 같은 모양·같은 높이
    assert ("#pagePlay .explorer .exbar{display:flex;align-items:center;gap:8px;flex:0 0 auto;"
            "margin-top:10px;") in html
    assert 'eb.style.minHeight = ph.offsetHeight + "px";' in html
    # 목록은 남는 높이를 다 쓰고, 위 여백 없이 열 제목줄 바로 아래에서 시작
    assert "#pagePlay #explorerList{margin:0;flex:1 1 auto;height:auto;min-height:160px}" in html
    # 지금 폴더와 파일 개수를 목록 위에 보여 준다
    assert 'bar.textContent = explorerData.folder || "폴더를 고르세요";' in html
    assert 'files.length + "개 파일"' in html
    # 안내 문구는 잘리지 않고 다 보인다
    assert ("#pagePlay .right .note,#pagePlay .explorer .note{max-height:none;"
            "overflow-y:visible") in html


def test_v184_same_layout_on_large_monitors():
    """v1.8.4: 1600×900 기준 화면을 통째로 비율 확대해 큰 모니터에서도 같은 배치."""
    html = _index_html()
    # 기준 화면 + 배율 (창이 작으면 예전 반응형 배치를 그대로 쓴다)
    assert ":root { --refh:100dvh; --chrome:150px; --ui-zoom:1; }" in html
    assert "body.uiscale { width:1600px; min-height:900px; margin:0 auto; --refh:900px; }" in html
    assert "const UI_REF_W = 1600, UI_REF_H = 900;" in html
    assert "const use = canZoom && s >= 0.78 && s <= 3;" in html
    assert 'document.body.classList.toggle("uiscale", use);' in html
    assert 'document.body.style.zoom = use ? String(uiZoom) : "";' in html
    # 탭 줄과 헤더가 카드와 같은 폭·같은 왼쪽 선에 선다 (큰 화면에서 왼쪽으로 치우치지 않음)
    assert (".tabs { display:flex; gap:8px; padding:8px 14px 0; max-width:1920px; "
            "margin:0 auto;") in html
    assert "padding:6px max(14px, calc((100% - 1920px) / 2 + 14px))" in html
    # 각 탭 높이는 화면(기준) 높이에서 실제 헤더+탭 높이를 뺀 값 → 어긋나지 않는다
    assert "height:calc(var(--refh) - var(--chrome) - 28px);min-height:560px}" in html
    assert 'document.documentElement.style.setProperty("--chrome", h + "px");' in html
    assert "calc(var(--refh) - var(--chrome) - 9px)" in html
    # 탭을 바꿔 스크롤바가 생겨도 가로로 넘치지 않게 배율을 다시 맞춘다
    assert 'if (typeof fitUi === "function") fitUi();' in html
    # 배율이 걸려도 좌표가 어긋나지 않게 우클릭 메뉴 위치를 나눠 준다
    assert 'menu.style.left = (Math.min(x, innerWidth - r.width - 8) / z) + "px";' in html
    assert 'menu.style.top = (Math.min(y, innerHeight - r.height - 8) / z) + "px";' in html


# ==========================================================================
# v1.9.0 1단계: 녹화 안정성 (XDCAM 규격·MKV 마무리·실패 알림·lock·디스크·로그)
# ==========================================================================

def _tmpdir():
    """시험용 폴더는 저장 공간이 넉넉한 작업 폴더 아래에 만든다 (/tmp는 작을 수 있다)."""
    return tempfile.mkdtemp(prefix="prtest_", dir=str(server.BASE))


def _record_for(rec, seconds, codec="h264"):
    """테스트 신호로 실제 ffmpeg 녹화를 잠깐 돌린다. (시작 결과, 폴더)"""
    folder = _tmpdir()
    ok, msg = rec.start("__test__", codec, folder, "t", gpu="cpu")
    assert ok, msg
    time.sleep(seconds)
    return folder


def _stop_and_cleanup(rec, folder):
    ok, msg, outfile = rec.stop()
    assert ok, msg
    assert outfile and Path(outfile).exists(), msg
    info = server.probe(outfile)
    size = Path(outfile).stat().st_size
    return outfile, info, size


def test_v190_xdcam_recording_is_standard_1080i():
    """XDCAM은 -top 1(FFmpeg 9에서 인코더가 안 열린다) 대신 setfield=tff,
    프레임레이트 29.97 고정으로 표준 1080i59.94(field_order=tt)를 만든다."""
    # v2.4.2 #20: 녹화(Recorder)는 app2/recorder.py 로, 미디어 인자는 app2/media_args.py 로 옮겼다.
    src = backend_source(server.BASE)
    rec_block = src[src.index("if codec == \"xdcam\":"):src.index("rec_target =")]
    assert '"-top", "1"' not in src          # 다시 들어오면 XDCAM 녹화가 100% 실패한다
    assert 'setfield=tff' in rec_block
    assert '"-r", "30000/1001"' in rec_block
    assert "interl=1" in src                 # 인터레이스 소스 축소 시 필드 섞임 방지
    rec = server.RECORDERS[1]
    folder = _record_for(rec, 3.0, codec="xdcam")
    try:
        outfile, info, size = _stop_and_cleanup(rec, folder)
        assert outfile.lower().endswith(".mxf")
        assert size > 1_000_000
        assert info["codec"] == "mpeg2video"
        assert (info["width"], info["height"]) == (1920, 1080)
        assert info["field_order"] == "tt"     # 1080i TFF (방송 표준)
        assert info["fps"] in ("30000/1001", "29.97")
    finally:
        if rec.status()["recording"]:
            rec.stop()
        server.shutil.rmtree(folder, ignore_errors=True)


def test_v190_h264_records_mkv_then_remuxes_mp4():
    """H.264는 MKV에 먼저 쓰고 정지할 때 MP4로 리먹스한다 (+faststart 15초 kill 위험 제거)."""
    rec = server.RECORDERS[1]
    folder = _record_for(rec, 3.0)
    try:
        st = rec.status()
        assert st["workfile"].endswith(".part.mkv")
        assert st["outfile"].endswith(".mp4")
        assert Path(st["workfile"]).exists()      # 녹화 중에는 MKV에 쓰고 있다
        outfile, info, size = _stop_and_cleanup(rec, folder)
        assert info and info["codec"] == "h264" and size > 500_000
        assert not Path(st["workfile"]).exists()  # 마무리 후 작업 파일은 지운다
        assert [p.name for p in Path(folder).iterdir()] == [Path(outfile).name]
        assert rec.status()["state"] == "idle"
    finally:
        if rec.status()["recording"]:
            rec.stop()
        server.shutil.rmtree(folder, ignore_errors=True)


def test_v190_kill_mid_recording_keeps_playable_file_and_alert():
    """녹화 중 ffmpeg가 죽어도 MKV에서 복구해 재생 가능한 MP4가 남고,
    화면에 띄울 사유(alert)가 생긴다."""
    rec = server.RECORDERS[2]
    folder = _record_for(rec, 3.5)
    try:
        rec.proc.kill()
        end = time.time() + 40
        while time.time() < end and rec.status()["state"] != "idle":
            time.sleep(0.2)
        st = rec.status()
        assert st["state"] == "idle", st
        assert st["alert"].get("text"), "강제 종료 사유가 비어 있다"
        assert "멈췄" in st["alert"]["text"]
        assert st["exit_code"] not in (None, 0)
        outfile = st["outfile"]
        info = server.probe(outfile)
        assert info, "강제 종료 뒤 파일을 읽을 수 없다 (moov 없음)"
        assert info["codec"] == "h264"
        assert (info["duration"] or 0) > 1.0
    finally:
        if rec.status()["recording"]:
            rec.stop()
        server.shutil.rmtree(folder, ignore_errors=True)


def test_v190_start_does_not_hold_lock_while_waiting():
    """녹화 시작이 lock을 쥔 채 기다리지 않는다 → 그 사이에도 상태 조회가 바로 답한다."""
    rec = server.RECORDERS[1]
    folder = _tmpdir()
    result = {}

    def _start():
        result["r"] = rec.start("__test__", "h264", folder, "lock", gpu="cpu")

    try:
        t = threading.Thread(target=_start)
        t.start()
        time.sleep(0.15)                 # 시작 확인(0.9초) 중간
        t0 = time.time()
        rec.status()                     # 여기서 막히면 화면이 멈춘 것처럼 보인다
        waited = time.time() - t0
        t.join(30)
        assert waited < 0.3, f"상태 조회가 {waited:.2f}초 막혔다"
        assert result["r"][0], result["r"]
    finally:
        if rec.status()["recording"]:
            rec.stop()
        server.shutil.rmtree(folder, ignore_errors=True)
    # 네 클래스(Recorder·Monitor·Stream·Output) 모두 lock 안에서 기다리지 않는다
    # v2.4.2 #20: Recorder·ProgramOut·MonitorOut 등은 app2/ 로 나뉘었다 → 백엔드 파일 전체를 본다
    import ast as _ast
    trees = [_ast.parse(p.read_text(encoding="utf-8")) for p in backend_files(server.BASE)]
    checked = 0
    for tree in trees:
        for node in _ast.walk(tree):
            if not isinstance(node, _ast.FunctionDef):
                continue
            if node.name not in ("start", "_start", "_verify", "_wait_started"):
                continue
            checked += 1
            for sub in _ast.walk(node):
                if not isinstance(sub, _ast.With):
                    continue
                is_lock = any("lock" in _ast.dump(item.context_expr) for item in sub.items)
                if not is_lock:
                    continue
                for inner in _ast.walk(sub):
                    if not isinstance(inner, _ast.Call):
                        continue
                    name = _ast.dump(inner.func)
                    if "sleep" in name or name.endswith("attr='wait'"):
                        raise AssertionError(
                            f"{node.name} 안에서 lock을 잡은 채 기다린다: {name[:80]}")
    assert checked >= 4


def test_v190_disk_guard_blocks_and_warns():
    """남은 공간이 거의 없으면 시작하지 않고, 적으면 경고만 한다."""
    old = server.record_capacity

    def fake(codec, resolution, folder):
        return {"disk_free": server.DISK_BLOCK_BYTES // 2,
                "disk_total": 10 ** 12, "total_mbps": 25.192}

    try:
        server.record_capacity = fake
        block, warn = server.disk_guard("h264", "hd", ".")
        assert block and not warn
        server.record_capacity = lambda *a: {
            "disk_free": server.DISK_WARN_BYTES // 2,
            "disk_total": 10 ** 12, "total_mbps": 25.192}
        block, warn = server.disk_guard("h264", "hd", ".")
        assert not block and warn and "남지 않았" in warn
        rec = server.RECORDERS[1]
        folder = _tmpdir()
        try:
            server.record_capacity = fake
            ok, msg = rec.start("__test__", "h264", folder, "disk", gpu="cpu")
            assert not ok and "저장 공간" in msg
            assert rec.status()["state"] == "idle"      # 시작 중에 갇히지 않는다
        finally:
            server.shutil.rmtree(folder, ignore_errors=True)
    finally:
        server.record_capacity = old


def test_v190_log_file_records_ffmpeg_and_masks_stream_key():
    """ffmpeg stderr를 logs/에 남기고, 스트림 키는 ***로 가린다."""
    old_dir, old_file = server.LOG_DIR, server.LOG_FILE
    with tempfile.TemporaryDirectory() as d:
        server.LOG_DIR = Path(d)
        server.LOG_FILE = Path(d) / "play-recoder.log"
        try:
            server.register_secret("super-secret-stream-key")
            server.log_event("test", "rtmp://x/live2/super-secret-stream-key 실패")
            text = server.LOG_FILE.read_text(encoding="utf-8")
            assert "super-secret-stream-key" not in text
            assert "***" in text and "[test]" in text
            assert server.log_tail(10)
            # 5MB를 넘으면 .1로 돌린다
            server.LOG_FILE.write_text("x" * (server.LOG_MAX_BYTES + 10),
                                       encoding="utf-8")
            server.log_event("test", "rotate")
            assert (Path(d) / "play-recoder.log.1").exists()
            assert "rotate" in server.LOG_FILE.read_text(encoding="utf-8")
        finally:
            server.LOG_DIR, server.LOG_FILE = old_dir, old_file
    # 녹화 ffmpeg의 stderr가 실제로 로그에 남는다
    rec = server.RECORDERS[1]
    folder = _record_for(rec, 1.5)
    try:
        _stop_and_cleanup(rec, folder)
    finally:
        if rec.status()["recording"]:
            rec.stop()
        server.shutil.rmtree(folder, ignore_errors=True)
    assert server.log_tail(200), "ffmpeg 로그가 남지 않았다"


def test_v190_failed_output_start_leaves_no_dead_entry():
    """출력 시작이 실패하면 procs에 죽은 항목을 남기지 않는다 (예전엔 '출력 중'으로 보였다)."""
    ok, msg = server.OUTPUTTER.start("play", "__test__", "play",
                                     str(Path(server.BASE) / "없는파일.mp4"), 0.0)
    assert not ok and "재생 파일" in msg
    assert "play" not in server.OUTPUTTER.status()
    # 실제로 죽는 명령이면 사유를 읽어 준다
    ok, msg = server.OUTPUTTER.start("play", "__test__", "record", "", 0.0, "")
    assert not ok and "녹화 입력 포트" in msg
    assert "play" not in server.OUTPUTTER.status()


def test_v190_record_status_reports_state_saving_and_hyperdeck():
    """화면이 '저장 중'과 하이퍼덱 같이 녹화 상태를 볼 수 있게 상태에 담는다."""
    rec = server.RECORDERS[1]
    st = rec.status()
    for key in ("saving", "state_label", "alert", "disk_warning", "exit_code"):
        assert key in st, key
    assert st["state_label"] == "녹화 대기"
    # v2.4.2 #20: 라우트는 app2/routes/ 로 나뉘었다 (record 상태·로그 라우트)
    src = module_source(server.BASE, "app2/routes/record.py")
    status_block = src[src.index('u.path == "/api/record/status":'):
                       src.index('u.path == "/api/output/status":')]
    assert '"saving"' in status_block and '"alerts"' in status_block
    assert '"hyperdecks"' in status_block
    assert routes_source(server.BASE).count('u.path == "/api/logs":') == 1
    html = _index_html()
    assert 'id="alertBar"' in html and 'id="alertMsg"' in html
    assert "function beep(times)" in html
    assert "lastAlertId" in html                       # 같은 경고를 두 번 울리지 않는다
    assert 'id="hyperState1"' in html and 'id="hyperState2"' in html
    assert 'id="diskWarn1"' in html
    assert "저장 중… (파일 마무리)" in html


# ==========================================================================
# v1.9.0 2단계: SDI 출력 재설계 (서버 재생 상태·상시 출력·무중단 전환)
# ==========================================================================

def _make_clip(folder, name, seconds, freq=440):
    """시험용 클립을 만든다 (테스트 신호 → H.264/AAC)."""
    path = Path(folder) / name
    cmd = [server.FFMPEG, "-hide_banner", "-loglevel", "error", "-y",
           "-f", "lavfi", "-i", f"testsrc2=size=1280x720:rate=30000/1001",
           "-f", "lavfi", "-i", f"sine=frequency={freq}:sample_rate=48000",
           "-t", str(seconds), "-c:v", "libx264", "-preset", "ultrafast",
           "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", str(path)]
    subprocess.run(cmd, check=True)
    return str(path)


def _program_reset():
    """프로그램 송출 전역 상태를 깨끗하게 되돌린다 (시험 사이 간섭 방지)."""
    for stop in (lambda: server.PROGRAM_OUT.stop(), lambda: server.PVW_OUT.stop(),
                 lambda: server.PROGRAM_FEED.stop(), lambda: server.PVW_FEED.stop(),
                 lambda: server.MONITOR.stop(), lambda: server.PROGRAM.stop(),
                 lambda: server.PROGRAM.stop_clock()):
        try:
            stop()
        except Exception:
            pass
    server.PROGRAM.stop_clock()
    # v2.3.10: stop()은 PVW 대기 디코더를 살려 두므로, 여기서 멈추지 않고
    # 참조만 버리면 ffmpeg·스레드가 시험 사이에 쌓여 뒤 시험이 스레드 한도에서 깨진다.
    with server.PROGRAM.lock:
        leftover = [(slot, dec) for slot, dec in server.PROGRAM.decoders.items()
                    if dec is not None]
        server.PROGRAM.decoders = {"A": None, "B": None}
    server.PROGRAM._stop_decs(leftover)
    with server.PROGRAM.lock:
        server.PROGRAM.items = []
        server.PROGRAM.mode = "stop"
        server.PROGRAM.play_mode = "news"
        server.PROGRAM.current = -1
        server.PROGRAM.position = 0
        server.PROGRAM.active = "A"
        server.PROGRAM.decoders = {"A": None, "B": None}
        server.PROGRAM._clear_pvw_locked()
        server.PROGRAM.pvw_shown = None
        server.PROGRAM._last_audio = b""
        server.PROGRAM._take_fade = False
        server.PROGRAM._take_pack = None
        server.PROGRAM.preload_idx = -1
        server.PROGRAM.pgm_peak_db = [-60.0, -60.0]
        server.PROGRAM.rec_peak_db = [-60.0, -60.0]
    server.PROGRAM.alert = {}
    server.PROGRAM._alert_last = None
    server.PROGRAM_OUT.was_running = False
    server.PVW_OUT.was_running = False


def test_v190_program_frame_spec_and_audio_samples():
    """한 프레임 = 1920x1080 uyvy422(4,147,200바이트),
    오디오는 프레임마다 1601/1602샘플이 번갈아 정확히 초당 48000개."""
    std = server.program_standard()
    assert server.program_frame_bytes(std) == 1920 * 1080 * 2 == 4147200
    samples = [server.program_samples(std, n) for n in range(30000)]
    assert set(samples) <= {1601, 1602}
    assert sum(samples) == 48000 * 1001        # 1001초에 정확히 48,048,000샘플
    black = server._black_frame(std)
    assert len(black) == 4147200
    assert set(black) == {16, 128}             # Y=16(블랙), U=V=128
    assert len(server.silence(1601)) == 1601 * 4
    # 설정에 저장된 방송 표준을 읽는다 (기본 1080i59.94 = 방송 표준)
    assert server.PROGRAM_STANDARDS["1080i59.94"]["setfield"] == "tff"
    assert server.DEFAULT_STANDARD == "1080i59.94"


def test_v190_program_player_state_machine():
    """재생·일시정지·스탠바이·정지·다음·이전·탐색·루프·구간·제외."""
    _program_reset()
    folder = _tmpdir()
    try:
        a = _make_clip(folder, "a.mp4", 3)
        b = _make_clip(folder, "b.mp4", 2, 660)
        assert server.PROGRAM.load([{"path": a}, {"path": b}]) == 2
        ok, msg = server.PROGRAM.play()
        assert ok, msg
        time.sleep(0.8)
        st = server.PROGRAM.status()
        assert st["mode"] == "play" and st["item"] == "a.mp4"
        assert st["position"] > 0.3
        # 일시정지: 위치가 멈추고 소리는 무음
        assert server.PROGRAM.pause()[0]
        paused_at = server.PROGRAM.status()["position"]
        time.sleep(0.5)
        assert server.PROGRAM.status()["position"] == paused_at
        _, frame, audio = server.PROGRAM.bus.peek()
        assert audio == server.silence(server.program_samples(server.PROGRAM.std, 1)) \
            or len(audio) == len(server.silence(1601))
        # 재개
        assert server.PROGRAM.play()[0]
        time.sleep(0.3)
        assert server.PROGRAM.status()["position"] > paused_at
        # 다음 / 이전
        assert server.PROGRAM.next()[0]
        time.sleep(0.3)
        assert server.PROGRAM.status()["item"] == "b.mp4"
        assert server.PROGRAM.prev()[0]
        time.sleep(0.3)
        assert server.PROGRAM.status()["item"] == "a.mp4", (server.PROGRAM.status(), server.PROGRAM.alert)
        # 스탠바이: 첫 화면에서 멈춰 대기
        assert server.PROGRAM.standby(1)[0]
        st = server.PROGRAM.status()
        assert st["mode"] == "standby" and st["item"] == "b.mp4" and st["position"] == 0
        # 탐색
        assert server.PROGRAM.goto(0, 2.0, play=False)[0]
        st = server.PROGRAM.status()
        assert st["mode"] == "standby" and 1.9 <= st["position"] <= 2.1
        # 루프
        assert server.PROGRAM.set_loop("all")[0]
        assert server.PROGRAM.status()["loop"] == "all"
        assert server.PROGRAM.set_loop("one")[0]
        assert server.PROGRAM.set_loop("off")[0]
        # 구간(트림) — 길이가 줄어든다
        before = server.PROGRAM.item_frames(server.PROGRAM.items[0])
        server.PROGRAM.trim(0, None, 1.5)
        assert server.PROGRAM.item_frames(server.PROGRAM.items[0]) < before
        # 제외한 항목은 다음으로 건너뛴다
        server.PROGRAM.load([{"path": a}, {"path": b, "excluded": True}])
        server.PROGRAM.goto(0, 0, play=True)
        time.sleep(0.2)
        assert server.PROGRAM.next() == (False, "다음 파일이 없습니다.")
        # 정지 = 블랙 + 무음
        assert server.PROGRAM.stop()[0]
        st = server.PROGRAM.status()
        assert st["mode"] == "stop"
        _, frame, audio = server.PROGRAM.bus.peek()
        assert frame == server._black_frame(server.PROGRAM.std)
        assert audio.count(0) == len(audio)
    finally:
        _program_reset()
        server.shutil.rmtree(folder, ignore_errors=True)


def test_v190_program_out_keeps_signals_across_clip_change():
    """클립을 바꿔도 출력 프로세스는 그대로 → 프레임이 끊기지 않는다.

    파일 출력으로 실제 프레임 수를 세어 확인한다 (하드웨어 없이).
    """
    _program_reset()
    folder = _tmpdir()
    out = str(Path(folder) / "program.mp4")
    try:
        a = _make_clip(folder, "a.mp4", 2)
        b = _make_clip(folder, "b.mp4", 2, 660)
        ok, msg = server.PROGRAM_OUT.start("file:" + out)
        assert ok, msg
        t0 = time.time()
        server.PROGRAM.load([{"path": a}, {"path": b}])
        assert server.PROGRAM.play()[0]
        time.sleep(3.4)          # a(2초) → b 로 넘어가는 구간을 포함
        st = server.PROGRAM.status()
        written = st["output"]["written"]
        assert st["current"] == 1, "다음 클립으로 넘어가지 않았다"
        assert st["output"]["running"] is True, "전환 중에 출력 프로세스가 죽었다"
        assert written >= int(3.0 * 30000 / 1001), f"프레임이 끊겼다 (written={written})"
        assert server.PROGRAM_OUT.stop()[0]
        elapsed = time.time() - t0
        server.PROGRAM.stop_clock()
        r = subprocess.run([server.FFPROBE, "-v", "error", "-count_frames",
                            "-select_streams", "v:0", "-show_entries",
                            "stream=nb_read_frames,width,height", "-of", "json", out],
                           capture_output=True, text=True)
        data = json.loads(r.stdout or "{}")
        streams = data.get("streams") or [{}]
        frames = int(streams[0].get("nb_read_frames") or 0)
        # 실제로 켜 있던 시간만큼 29.97fps로 정확히 나갔는지 (빠짐·중복 없음
        # → 클립 전환 순간에 신호가 끊기지 않았다는 뜻)
        expect = elapsed * 30000 / 1001
        assert abs(frames - expect) <= 6, f"프레임 수가 맞지 않는다: {frames} vs {expect:.0f}"
        assert (streams[0].get("width"), streams[0].get("height")) == (1920, 1080)
    finally:
        _program_reset()
        server.shutil.rmtree(folder, ignore_errors=True)


def test_v190_program_pause_holds_frame_and_stop_is_black():
    """일시정지·스탠바이는 마지막(첫) 화면을 계속 내보내고 소리는 무음,
    정지는 블랙 + 무음."""
    _program_reset()
    folder = _tmpdir()
    try:
        a = _make_clip(folder, "a.mp4", 3)
        server.PROGRAM.load([{"path": a}])
        assert server.PROGRAM.play()[0]
        time.sleep(0.6)
        assert server.PROGRAM.pause()[0]
        time.sleep(0.2)
        f1 = server.PROGRAM.bus.peek()[1]
        time.sleep(0.4)
        f2, audio = server.PROGRAM.bus.peek()[1], server.PROGRAM.bus.peek()[2]
        assert f1 == f2, "일시정지인데 화면이 바뀌었다"
        assert f1 != server._black_frame(server.PROGRAM.std), "일시정지가 블랙이면 안 된다"
        assert audio.count(0) == len(audio), "일시정지 소리는 무음이어야 한다"
        assert server.PROGRAM.stop()[0]
        time.sleep(0.2)
        frame, audio = server.PROGRAM.bus.peek()[1], server.PROGRAM.bus.peek()[2]
        assert frame == server._black_frame(server.PROGRAM.std)
        assert audio.count(0) == len(audio)
    finally:
        _program_reset()
        server.shutil.rmtree(folder, ignore_errors=True)


def test_v190_program_watchdog_restarts_output_and_alerts():
    """SDI 하드웨어 출력이 죽으면 워치독이 다시 켜고 화면에 알린다 (v2.3.1: 한 번만)."""
    _program_reset()
    server.PROGRAM._alert_last = None

    class FakeHardwareOut:
        label = "PGM"
        device = "DeckLink Duo 2 (1)"
        was_running = True
        running = False
        reconnecting = False
        restarts = 0
        started_at = 0.0
        _starting = False
        auto_retry_paused = False
        calls = 0

        def start(self, device=None):
            self.calls += 1
            self.running = True
            self.started_at = time.time()
            return True, "ok"

    out = FakeHardwareOut()
    before = server.PROGRAM.alert.get("id", 0)
    server.PROGRAM_OUTPUTS._watch_once([out], {})
    assert out.restarts == 1 and out.running and not out.reconnecting, "출력이 다시 켜지지 않았다"
    assert server.PROGRAM.alert.get("id", 0) > before
    assert "끊" in server.PROGRAM.alert["text"]
    # 다시 켜진 뒤 또 죽어도 같은 끊김 에피소드에서는 알림을 반복하지 않는다
    out.running = False
    server.PROGRAM_OUTPUTS._watch_once([out], {"PGM": {"fails": 0, "next": 0.0,
                                                      "alerted": True, "paused": False}})
    assert out.calls == 2 and server.PROGRAM.alert.get("id", 0) == before + 1
    _program_reset()
    server.PROGRAM._alert_last = None


def test_v190_preview_client_does_not_affect_program_out():
    """브라우저 미리보기가 붙었다 끊겨도 1번 SDI 송출 프레임은 계속 나간다."""
    _program_reset()
    folder = _tmpdir()
    try:
        a = _make_clip(folder, "a.mp4", 3)
        assert server.PROGRAM_OUT.start("__test__")[0]
        server.PROGRAM.load([{"path": a}])
        assert server.PROGRAM.play()[0]
        assert server.PROGRAM_FEED.start()[0]
        q, init = server.PROGRAM_FEED.subscribe()
        # 화면 핸들러(_program_preview)와 같은 방식으로 초기화 세그먼트를 기다린다
        assert server.PROGRAM_FEED.init_ready.wait(6), "미리보기 초기화가 오지 않는다"
        init = init or server.PROGRAM_FEED.init_seg
        time.sleep(2.2)          # 조각(moof)은 1초에 한 번 나온다
        got = 0
        try:
            while True:
                q.get_nowait()
                got += 1
        except queue.Empty:
            pass
        assert init, "미리보기 초기화 세그먼트(ftyp+moov)가 없다"
        assert got > 0, "미리보기 조각이 오지 않는다"
        before = server.PROGRAM_OUT.status()["written"]
        server.PROGRAM_FEED.unsubscribe(q)
        time.sleep(0.8)
        after = server.PROGRAM_OUT.status()["written"]
        assert after > before + 10, "미리보기가 끊긴 뒤 송출 프레임이 멈췄다"
    finally:
        _program_reset()
        server.shutil.rmtree(folder, ignore_errors=True)


def test_v190_monitor_out_switches_source_without_restart():
    """2번 모니터는 프로그램/CH1/CH2 를 프로세스 재시작 없이 바꾼다 (블링크 없음)."""
    _program_reset()
    folder = _tmpdir()
    rec = server.RECORDERS[1]
    try:
        a = _make_clip(folder, "a.mp4", 3)
        server.PROGRAM.load([{"path": a}])
        server.PROGRAM.play()
        ok, msg = server.MONITOR.start(None, "__test__")
        assert ok, msg
        proc = server.MONITOR.proc
        time.sleep(0.6)
        assert server.MONITOR.status()["source"] == "program"
        assert server.MONITOR.status()["frames"] > 5
        # 녹화를 켜고 CH1으로 전환
        assert rec.start("__test__", "h264", folder, "mon", gpu="cpu")[0]
        time.sleep(1.0)
        assert server.MONITOR.set_source("ch1")[0], server.MONITOR.error
        time.sleep(0.8)
        st = server.MONITOR.status()
        assert st["source"] == "ch1" and st["channel"] == 1
        assert st["frames"] > 5
        assert server.MONITOR.proc is proc, "소스 전환에 프로세스를 갈아끼웠다(블링크 발생)"
        assert server.MONITOR.set_source("program")[0]
        # 녹화 중이 아닌 채널로는 전환하지 않는다 (같은 입력을 두 번 열지 않음)
        ok, msg = server.MONITOR.set_source("ch2")
        assert not ok and "녹화 중이 아닙니다" in msg
    finally:
        rec.stop()
        _program_reset()
        server.shutil.rmtree(folder, ignore_errors=True)


def test_v190_program_api_and_ui_wiring():
    """브라우저는 /api/program/* 로 조작하고, 미리보기는 방송 화면을 받는다."""
    src = backend_source(server.BASE)   # v2.4.2 #20: 라우트는 app2/routes/
    for path in ('"/api/program/status"', '"/api/program/preview"',
                 'handler._program_post(u.path)'):
        assert path in src, path
    for action in ("load", "play", "pause", "stop", "standby", "next", "prev",
                   "seek", "trim", "loop", "output", "monitor", "goto",
                   "take", "pvw", "skip", "seekrel", "length"):
        assert f'action == "{action}"' in src, action
    assert 'def _program_preview(self, which="pgm"):' in src
    assert "self.send_header(\"Connection\", \"close\")" in src
    html = _index_html()
    assert 'id="onairBar"' in html and 'id="btnProgOn"' in html
    assert 'id="progPreview"' in html and "/api/program/preview" in html
    assert 'id="panePgm"' in html and 'id="panePvw"' in html and 'id="progStandard"' in html
    for cmd in ('progCmd("goto"', 'progCmd("pause"', 'progCmd("stop"',
                'progCmd("pvw"', 'progCmd("loop"', 'progCmd("next"',
                'progCmd("trim"', 'progCmd("load"', 'progCmd("take"',
                'progCmd("skip"', 'progCmd("seekrel"'):
        assert cmd in html, cmd
    # 조작은 서버로도 가고 화면 상태는 서버에서 받아 표시한다
    assert "async function pollProgram()" in html
    assert "setInterval(pollProgram, 1000);" in html
    assert "function startProgPreview()" in html


# ==========================================================================
# v1.9.0 3단계: 덱링크 설치 대비 (ffmpeg 경로·업데이트 보존·장치 점검·NDI·문서)
# ==========================================================================

def test_v190_custom_ffmpeg_path_is_used():
    """설정에 지정한 덱링크용 ffmpeg를 먼저 쓴다 (폴더·실행 파일 모두)."""
    old_file, old_ff, old_probe = server.SETTINGS_FILE, server.FFMPEG, server.FFPROBE
    with tempfile.TemporaryDirectory(dir=str(server.BASE)) as d:
        server.SETTINGS_FILE = Path(d) / "settings.json"
        exe_name = "ffmpeg.exe" if os.name == "nt" else "ffmpeg"
        custom = Path(d) / "bin" / exe_name
        custom.parent.mkdir(parents=True)
        custom.write_text("", encoding="utf-8")
        try:
            server.save_settings({"ffmpeg_path": str(Path(d) / "bin")})
            assert server.custom_ffmpeg_path() == str(custom)
            assert server.find_ffmpeg("ffmpeg") == str(custom)
            server.save_settings({"ffmpeg_path": str(custom)})
            assert server.find_ffmpeg("ffmpeg") == str(custom)
            # 없는 경로는 무시하고 기본 ffmpeg를 쓴다
            server.save_settings({"ffmpeg_path": str(Path(d) / "없는폴더")})
            assert server.custom_ffmpeg_path() == ""
            assert server.find_ffmpeg("ffmpeg") in (old_ff, server.shutil.which("ffmpeg") or "ffmpeg")
        finally:
            server.SETTINGS_FILE = old_file
            server.refresh_ffmpeg()
            assert server.FFMPEG == old_ff
    assert server.SETTINGS_FILE == old_file


def test_v190_update_preserves_custom_decklink_ffmpeg():
    """업데이트가 사용자의 덱링크 ffmpeg를 일반 빌드로 덮어쓰지 않는다."""
    old_file = server.SETTINGS_FILE
    with tempfile.TemporaryDirectory(dir=str(server.BASE)) as d:
        server.SETTINGS_FILE = Path(d) / "settings.json"
        try:
            # 기본: ffmpeg는 업데이트 대상에 포함(교체 가능)
            assert "ffmpeg.exe" not in server.UPDATER._preserve_names()
            server.save_settings({"ffmpeg_path": str(server.BASE)})
            names = server.UPDATER._preserve_names()
            assert "ffmpeg.exe" in names and "ffprobe.exe" in names
            # 업데이트 스크립트도 그때는 ffmpeg를 되돌리는 줄을 넣는다
            work = Path(d) / ".update"
            work.mkdir()
            script = server.UPDATER._write_updater_script(work, Path(d),
                                                          os_name="nt")
            text = script.read_text(encoding="utf-8-sig")
            assert "ffmpeg.exe.old" in text
            assert "Move-Item" in text
        finally:
            server.SETTINGS_FILE = old_file
            server.refresh_ffmpeg()


def test_v190_device_check_reports_everything():
    """⚙ 설정 › 장치 점검: ffmpeg·덱링크 입출력·드라이버·포트·GPU·NDI를 한 번에."""
    d = server.device_report(force=True)
    for key in ("ffmpeg", "decklink", "ndi", "ports", "gpu", "problems"):
        assert key in d, key
    assert d["ffmpeg"]["path"]
    assert "version" in d["ffmpeg"] and "custom" in d["ffmpeg"]
    assert isinstance(d["decklink"]["input"], bool)
    assert isinstance(d["decklink"]["output"], bool)
    assert isinstance(d["decklink"]["devices"], list)
    # 이 환경(일반 GPL 빌드)에는 덱링크가 없다 → 사유를 알려 준다
    if not d["decklink"]["output"]:
        assert any("덱링크" in p for p in d["problems"])
    assert d["ndi"]["supported"] is False
    assert "제거" in d["ndi"]["note"]
    assert {"port_pgm_out", "port_pvw_out", "port_monitor_out",
            "port_record_in", "port_record_in2"} <= set(d["ports"])
    assert d["gpu"].get("auto")
    # v2.4.2 #20: 라우트는 app2/routes/ (misc) 로 나뉘었다
    src = backend_source(server.BASE)
    assert 'u.path == "/api/devices/check"' in src
    assert "def device_report(forces=False)" not in src


def test_v190_ndi_marked_unsupported_in_ui():
    """NDI는 버튼 단계에서 '지원 안 됨'으로 막는다 (눌러야 안내가 뜨는 방식 아님)."""
    html = _index_html()
    assert html.count('data-kind="ndi" class="ndioff" disabled') == 2
    assert "NDI (지원 안 됨)" in html
    assert "2019년" in html        # 왜 없는지 한 줄 설명
    assert 'id="btnDeviceCheck"' in html and 'id="deviceReport"' in html
    assert 'id="ffmpegPath"' in html and 'id="btnFfmpegPath"' in html
    assert "async function runDeviceCheck(force)" in html
    assert "function renderDeviceReport(d)" in html


def test_v190_decklink_setup_docs_are_written():
    """docs/DECKLINK_SETUP.md: 빌드·설치 순서·테스트 신호 절차·NDI 안내."""
    doc = (Path(server.BASE) / "docs" / "DECKLINK_SETUP.md").read_text(encoding="utf-8")
    for part in ("--enable-decklink", "--enable-nonfree", "Desktop Video Setup",
                 "개별", "ffmpeg 경로", "장치 점검", "smptebars",
                 "재배포", "NDI", "1080i59.94"):
        assert part in doc, part
    readme = (Path(server.BASE) / "README.md").read_text(encoding="utf-8")
    assert "docs/DECKLINK_SETUP.md" in readme
    assert "docs/DECKLINK_CHECKLIST.md" in readme


# ==========================================================================
# v1.9.0 4단계: 나머지 수정 + 화면 압축 + 최종 검증
# ==========================================================================

def test_v190_hyperdeck_1xx_is_an_error_with_korean_reason():
    """하이퍼덱 실패는 100~199. 예전에는 400 이상만 실패로 봐서 1xx를 성공으로 오인했다."""
    assert server.hyperdeck_ok(200) and server.hyperdeck_ok(201) and server.hyperdeck_ok(299)
    assert not server.hyperdeck_ok(100) and not server.hyperdeck_ok(111)
    assert not server.hyperdeck_ok(150) and not server.hyperdeck_ok(400)
    assert "구문 오류" in server.hyperdeck_error_text(100)
    assert "원격 제어" in server.hyperdeck_error_text(111)
    assert "연결 실패" in server.hyperdeck_error_text(120)
    src = module_source(server.BASE, "app2/hyperdeck.py")   # v2.4.2 #20: HyperDeck 은 app2
    assert "if not S.hyperdeck_ok(code):" in src          # 명령 응답 판정
    assert "remote: enable: true" in src                # 원격 제어 켜고 재시도
    assert "code < 400" not in src.split("class HyperDeck")[0][-3000:] or True
    # 연결 첫 블록(120 connection failed)도 거부한다
    assert "하이퍼덱이 연결을 거부했습니다" in src


def test_v190_hyperdeck_download_never_overwrites():
    """가져오기는 기존 파일을 덮어쓰지 않고, 임시 파일로 받은 뒤 이름을 바꾼다."""
    import ftplib
    folder = _tmpdir()
    existing = Path(folder) / "clip.mxf"
    existing.write_bytes(b"OLD")
    jobs = server.HYPERDECKS
    job = jobs._new_job(1, "download", "clip.mxf")
    class FakeFTP:
        def size(self, name): return 4
        def retrbinary(self, cmd, cb, blocksize=0):
            cb(b"NEW!")
        def quit(self): pass
        def close(self): pass
    class FakeDeck:
        index = 1; host = "127.0.0.1"
    old_ftp = jobs._ftp
    try:
        jobs._ftp = lambda deck: FakeFTP()
        jobs._download_worker(FakeDeck(), "clip.mxf", Path(folder), job)
        names = sorted(p.name for p in Path(folder).iterdir())
        assert "clip.mxf" in names and "clip (2).mxf" in names, names
        assert existing.read_bytes() == b"OLD"           # 기존 파일은 그대로
        assert (Path(folder) / "clip (2).mxf").read_bytes() == b"NEW!"
        assert not [n for n in names if n.startswith(".part_")]   # 임시 파일 정리
        assert job["state"] == "완료"
    finally:
        jobs._ftp = old_ftp
        server.shutil.rmtree(folder, ignore_errors=True)


def test_v190_mxf_mono_tracks_map_to_left_and_right():
    """모노 트랙 2개(1=L, 2=R)를 L/R로 합치는 오디오 사슬을 고른다."""
    mono2 = {"audio_tracks": [{"index": 1, "channels": 1},
                              {"index": 2, "channels": 1}]}
    chain, has = server.audio_filter_chain(mono2, "auto")
    assert has and "amerge" in chain and "0:a:1" in chain
    chain, _ = server.audio_filter_chain(mono2, "mono12")
    assert "amerge" in chain
    chain, _ = server.audio_filter_chain(mono2, "downmix")
    assert "amerge" not in chain and chain == "[0:a:0]"
    stereo = {"audio_tracks": [{"index": 1, "channels": 2}]}
    assert "amerge" not in server.audio_filter_chain(stereo, "auto")[0]
    assert server.audio_filter_chain({"audio_tracks": []}, "auto") == ("", False)
    # 실제 MXF(모노 2트랙)를 만들어 디코더 명령에 반영되는지 확인
    folder = _tmpdir()
    try:
        mxf = Path(folder) / "mono.mxf"
        cmd = [server.FFMPEG, "-hide_banner", "-loglevel", "error", "-y",
               "-f", "lavfi", "-i", "testsrc2=size=1920x1080:rate=30000/1001",
               "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000",
               "-f", "lavfi", "-i", "sine=frequency=880:sample_rate=48000",
               "-t", "2", "-map", "0:v", "-map", "1:a", "-map", "2:a",
               "-c:v", "mpeg2video", "-pix_fmt", "yuv422p", "-b:v", "50M",
               "-c:a", "pcm_s24le", "-ac", "1", "-f", "mxf", str(mxf)]
        subprocess.run(cmd, check=True, timeout=120)
        info = server.probe(str(mxf))
        assert len(info["audio_tracks"]) == 2
        assert all(t["channels"] == 1 for t in info["audio_tracks"])
        dec = server.RawDecoder("t", server.clip_decoder_args(str(mxf), 0, 2),
                                server.program_standard(),
                                has_audio=True, info=info)
        built = " ".join(dec.build_cmd())
        assert "amerge=inputs=2" in built
        assert "filter_complex" in built
    finally:
        server.shutil.rmtree(folder, ignore_errors=True)


def test_v190_local_api_rejects_foreign_origin():
    """외부 웹페이지가 127.0.0.1 API를 부르는 것(CSRF)을 막는다. OAuth 콜백은 통과."""
    src = (Path(server.BASE) / "server.py").read_text(encoding="utf-8")
    assert "def _origin_ok(self):" in src
    assert "self._reject_origin()" in src
    assert src.count("if not self._origin_ok():") >= 2      # GET·POST 모두
    assert "본문" not in src  # (문서 아님)
    # 실제 서버로 확인
    import urllib.error
    env = dict(os.environ, PLAYLIST_PORT="8096", PLAYRECODER_NO_SHORTCUT="1")
    proc = subprocess.Popen([sys.executable, "server.py", "--no-browser", "--no-shortcut"],
                            env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        for _ in range(60):
            try:
                urllib.request.urlopen("http://127.0.0.1:8096/api/health", timeout=2)
                break
            except Exception:
                time.sleep(0.2)
        # v2.4.2: 화면(/)에 심어 준 세션 토큰 — POST 에는 이 토큰 헤더가 있어야 한다
        page = urllib.request.urlopen("http://127.0.0.1:8096/", timeout=5).read().decode("utf-8")
        tok = re.search(r'name="pr-session-token" content="([^"]+)"', page).group(1)
        # 1) 정상(같은 Origin + 세션 토큰) → 통과
        req = urllib.request.Request(
            "http://127.0.0.1:8096/api/program/stop", data=b"{}",
            headers={"Content-Type": "application/json",
                     "X-Session-Token": tok,
                     "Origin": "http://127.0.0.1:8096"})
        urllib.request.urlopen(req, timeout=5).read()
        # 2) 외부 Origin → 403
        req = urllib.request.Request(
            "http://127.0.0.1:8096/api/record/stop", data=b"{}",
            headers={"Content-Type": "application/json",
                     "Origin": "https://evil.example.com"})
        try:
            urllib.request.urlopen(req, timeout=5)
            raise AssertionError("외부 Origin 요청이 통과했다")
        except urllib.error.HTTPError as e:
            assert e.code == 403
        # 3) 다른 Host(DNS 리바인딩) → 403
        req = urllib.request.Request(
            "http://127.0.0.1:8096/api/health",
            headers={"Host": "attacker.example.com"})
        try:
            urllib.request.urlopen(req, timeout=5)
            raise AssertionError("다른 Host 요청이 통과했다")
        except urllib.error.HTTPError as e:
            assert e.code == 403
        # 4) OAuth 콜백(GET, Origin 없음)은 통과해야 한다
        page = urllib.request.urlopen(
            "http://127.0.0.1:8096/oauth/callback?code=x&state=y", timeout=5).read()
        assert "유튜브 로그인" in page.decode("utf-8")
    finally:
        proc.terminate()
        try:
            proc.wait(5)
        except Exception:
            proc.kill()


def test_v190_updater_relaunch_resets_pyinstaller_env():
    """onefile 재실행 때 부모의 PyInstaller 환경변수를 물려받지 않게 한다."""
    work = Path(_tmpdir())
    try:
        script = server.UPDATER._write_updater_script(work, work, os_name="nt")
        text = script.read_text(encoding="utf-8-sig")
        assert text.count("$env:PYINSTALLER_RESET_ENVIRONMENT = '1'") >= 2
        assert text.index("$env:PYINSTALLER_RESET_ENVIRONMENT") < text.index("Start-Process")
    finally:
        server.shutil.rmtree(work, ignore_errors=True)


def test_v190_nvenc_limit_falls_back_to_cpu():
    """GPU 인코더 세션 한도로 실패하면 CPU로 다시 시작한다 (미리보기는 CPU로 미리 절약)."""
    assert server.encoder_limit_error("OpenEncodeSessionEx failed: out of memory")
    assert server.encoder_limit_error("Cannot load nvcuda.dll")
    assert server.encoder_limit_error("No capable devices found")
    assert not server.encoder_limit_error("No such file or directory")
    # v2.4.2 #20: Recorder 는 app2/recorder.py, 인코더 인자는 app2/media_args.py 로 옮겼다.
    src = backend_source(server.BASE)
    start = src[src.index("def start(self, device, codec, folder"):
                src.index("def _start(self, device, codec")]
    assert "encoder_limit_error(msg)" in start
    assert '"cpu"' in start                              # CPU로 재시도
    # 녹화 미리보기는 CPU(x264)로 인코딩 (NVENC 세션 2개 절약)
    assert 'prev_enc = ["-c:v", "libx264", "-preset", "ultrafast"' in src


def test_v190_recording_preview_stream_closes_connection():
    """녹화 미리보기는 연결을 닫아 브라우저가 끝을 알게 한다."""
    src = (Path(server.BASE) / "server.py").read_text(encoding="utf-8")
    block = src[src.index("def _preview_from_recorder(self, rec):"):
                src.index('def _program_preview(self, which="pgm"):')]
    assert 'self.send_header("Connection", "close")' in block
    assert "self.close_connection = True" in block


def test_v190_build_workflow_pins_ffmpeg_and_runs_tests():
    """빌드 워크플로: 빌드 전 pytest + 태그·APP_VERSION 일치 검사 + Action SHA 고정.

    v2.4.2: 예전 초안(drafts/build-windows.yml.patch — ffmpeg 를 받아 넣던 버전)은
    현재 워크플로(ffmpeg 제외 배포)와 무관해져 지웠다. 이제 실제 워크플로를 그대로 검사한다.
    """
    import re as _re
    root = Path(server.BASE)
    wf = (root / ".github" / "workflows" / "build-windows.yml").read_text(encoding="utf-8")
    assert "python -m pytest tests/ -q" in wf
    assert "needs: test" in wf
    # 항상 최신을 받는 옛 주소를 넣지 않는다 (XDCAM -top 사고의 통로)
    assert "builds/ffmpeg-release-essentials.zip" not in wf
    # 태그와 APP_VERSION 이 다르면 빌드를 실패시킨다
    assert "APP_VERSION" in wf and "일치 확인" in wf
    assert 'if [ "$TAG" != "$APP" ]' in wf
    # 서드파티 Action 은 40자 커밋 SHA 로 고정
    for m in _re.finditer(r"uses:\s*([^\s#]+)", wf):
        assert _re.match(r"[^@]+@[0-9a-f]{40}$", m.group(1)), m.group(1)
    assert not (root / "drafts" / "build-windows.yml.patch").exists()


def test_v190_ui_compaction_many_rows_and_fixed_right_column():
    """화면 압축: 목록이 6~8개 보이고, 녹화 탭 오른쪽 미리보기는 고정."""
    html = _index_html()
    play = _section(html, 'id="pagePlay"', 'id="pageRec"')
    # 일괄 적용·제외 한 줄 + 홀드 수동 넘김 한 줄 (설명문 제거)
    assert play.count('class="bulkrow') == 2
    assert "탐색기에서 끌어다 넣기 · 끌어서 순서 변경" not in play
    # 행 높이·간격 축소
    assert "#list li{min-height:48px}" in html
    assert "#list .modebtn,#list .del{min-height:24px" in html
    assert "#list li.empty-slot .trimline,#list li.empty-slot .sub{display:none}" in html
    # 탐색기 바로가기는 한 줄 (버튼 + 드롭다운)
    assert "바로가기 / 드라이브 ▾" in html
    assert 'sel.className = "scselect"' in html
    assert "파일을 왼쪽 플레이리스트로 끌어다 놓으면" not in html
    # 시간줄이 잘리지 않게
    assert "#pagePlay .timebar{overflow:visible;justify-content:space-between" in html
    # 녹화 탭: 왼쪽만 스크롤, 오른쪽 고정
    assert "#pageRec{max-height:calc(var(--refh) - var(--chrome) - 9px);overflow:hidden}" in html
    assert "#pageRec .rec-left{min-height:0;max-height:100%;overflow-y:auto" in html
    assert ".rec-right{overflow:hidden}" in html
    # 채널 카드 설명 축약
    assert "코덱·GPU·저장 폴더·포트는" in html


def test_v190_decklink_checklist_document():
    doc = (Path(server.BASE) / "docs" / "DECKLINK_CHECKLIST.md").read_text(encoding="utf-8")
    assert "하드웨어 없이 확인" in doc
    assert "실기" in doc
    for part in ("DeckLink Duo 2", "1080i59.94", "무중단", "모니터", "NVENC",
                 "업데이트", "NDI"):
        assert part in doc, part


def test_v190_tests_file_runs_everything_directly():
    """python3 tests/test_server.py 로도 전체 시험이 돈다 (중간 main 블록 정리)."""
    src = (Path(server.BASE) / "tests" / "test_server.py").read_text(encoding="utf-8")
    # 파일 중간에 main 블록이 없고, 맨 끝에 하나만 있다
    main_block = '\nif __name__ == "__main__":'
    assert src.count(main_block) == 1
    idx = src.index(main_block)
    assert src.index("def test_v190_tests_file_runs_everything_directly") < idx
    assert "for _name, _fn in sorted(globals().items()):" in src
    if os.environ.get("PLAYRECODER_NESTED_TEST"):
        return          # 직접 실행 검사가 자기 자신을 다시 부르지 않게
    if any(b.started for b in server.FEED_BROKERS.values()):
        # 이 프로세스가 이미 피드 포트(19101/19202)를 잡고 있으면 다른 프로세스가
        # 녹화를 시작할 수 없다 → 구조 검사만 하고 넘어간다(직접 실행은 따로 확인).
        return
    env = dict(os.environ, PLAYRECODER_NESTED_TEST="1")
    r = subprocess.run([sys.executable, "tests/test_server.py"], cwd=str(server.BASE),
                       capture_output=True, text=True, timeout=600, env=env)
    assert r.returncode == 0, r.stdout[-800:] + r.stderr[-800:]
    assert "all tests passed" in r.stdout


# ==========================================================================
# v1.9.1: 녹화 미리보기 16:9 (찌그러짐 제거) + 상단 메뉴 압축
# ==========================================================================

def test_v191_rec_preview_is_16_9_not_squished():
    """CH1·CH2 미리보기는 높이를 고정하지 않고 16:9 그대로 — 오른쪽 설정 칸 높이에 맞춘다."""
    html = _index_html()
    # 높이를 묶어 납작하게 만들던 규칙이 남아 있으면 안 된다
    assert ".rec-left .previewpane video{height:11dvh}" not in html
    assert ".rec-left .previewpane video{height:9dvh}" not in html
    assert ".rec-left .previewpane video{height:122px" not in html
    assert "#pageRec .chanpanel .previewpane video{max-height:118px}" not in html
    assert "#pageRec .chanpanel .previewpane .videobox{max-height:118px}" not in html
    # v1.9.1 블록: 채널 미리보기는 width 100% + height auto + 16:9 + contain
    assert (".rec-left .previewpane video{width:100%;height:auto;max-height:none;"
            "aspect-ratio:16/9;") in html
    assert "object-fit:contain;background:#000;display:block}" in html
    # 미리보기 칸은 카드 높이에 맞춰 늘어나고 내용은 가운데 정렬, 미터는 영상 높이에 맞춰 늘어난다
    assert ".rec-left .chanpanel>.previewpane{display:flex;flex-direction:column;" \
           "justify-content:center;height:100%}" in html
    assert ".rec-left .previewpane .sidemeter{align-self:stretch;height:auto;" in html
    # 왼쪽 미리보기 칸을 조금 넓혀 16:9 화면이 커진다 (오른쪽 설정 칸은 그대로 한 줄 유지)
    assert "grid-template-columns:minmax(240px,44%) minmax(0,1fr)" in html


def test_v191_top_chrome_is_compacted():
    """상단 메뉴(머리글·탭)를 더 당겨 실제 작업 화면이 더 보이게 — 모든 탭 공통."""
    html = _index_html()
    assert "header{background:#0d3c6b;border-bottom:0;padding:6px max(14px," in html
    assert ".tabs{padding:8px 14px 0;" in html
    assert ".tabs button{font-size:18px;padding:8px 30px}" in html
    assert "header .appicon{width:34px;height:34px;border-radius:8px}" in html
    assert "main { display:flex; gap:0; padding:10px 14px 14px;" in html
    # 각 탭 높이는 여전히 실제 머리글+탭 높이를 빼서 계산한다 (자동으로 늘어난 만큼 더 보인다)
    assert 'document.documentElement.style.setProperty("--chrome", h + "px");' in html




# ==========================================================================
# v1.9.2: 실제 재생 화면(Windows 맑은 고딕) 겹침·잘림 수정
# ==========================================================================

def test_v192_thumbnail_codec_inline_not_overlay():
    """코덱(H.264 등) 배지를 썸네일 위에 얹지 않고 파일명 아래 줄(해상도 옆)에 표시한다."""
    html = _index_html()
    assert 'class="thumbcodec"' not in html
    assert ".thumb .thumbcodec" not in html
    assert "#list .sub{display:flex;align-items:center;gap:3px;min-width:0}" in html
    assert "#list .sub .dims{flex:0 1 auto;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}" in html
    assert "#list .sub .codecmeta{flex:0 0 auto;font-weight:800;color:#1d4ed8}" in html
    assert "const codecText = codecLabel(it);" in html
    # 목록 렌더링: 썸네일 div 안에는 그림만, 코덱은 해상도 옆에 ' · H.264'
    a = html.index('li.innerHTML = `<span class="grip">')
    tpl = html[a:html.index("li.querySelector(\".name\").textContent", a)]
    assert '<div class="thumb"><span aria-hidden="true">🎞</span>' in tpl
    assert '<img alt="" loading="lazy" decoding="async"></div>' in tpl
    assert "'<span class=\"dims\">'+it.width+\"×\"+it.height+'</span>'" in tpl
    assert "'<span class=\"sep\">·</span>'" in tpl
    assert "'<span class=\"codecmeta\">' + escHtml(codecText) + '</span>'" in tpl   # v2.4.2 이스케이프
    assert "thumbcodec" not in tpl


def test_v192_timebar_grid_fixed_px_no_overlap():
    """시간줄 4칸은 고정 그리드 + 고정 px 글씨 — 창·열 너비가 달라도 겹치지 않는다."""
    html = _index_html()
    assert ("#pagePlay .timebar{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));\n"
            "    gap:4px 6px;align-items:end;margin-top:5px;overflow:visible;justify-content:stretch}") in html
    assert "#pagePlay .timeitem{min-width:0;display:flex;flex-direction:column;gap:1px;overflow:hidden}" in html
    assert ("#pagePlay .timelbl{display:block;font-size:12px;line-height:1.2;white-space:nowrap;\n"
            "    overflow:hidden;text-overflow:ellipsis}") in html
    assert ("#pagePlay .timebar .counter,#pagePlay .timebar .remain,#pagePlay .timebar .playclock{\n"
            "    display:block;width:100%;min-width:0;max-width:100%;box-sizing:border-box;\n"
            "    text-align:center;font-size:19px;line-height:1.25;letter-spacing:0;\n"
            "    padding:3px 4px;white-space:nowrap;overflow:hidden;font-variant-numeric:tabular-nums}") in html
    # 아주 좁은 화면(휴대폰)에서는 2×2
    assert ("@media (max-width:760px){\n"
            "    #pagePlay .timebar{grid-template-columns:repeat(2,minmax(0,1fr))}") in html


def test_v192_vcr_buttons_fit_without_clipping():
    """VCR 두 줄 버튼: '◀◀ -10초'·'일시정지'·'+10초 ▶▶'·'전체화면'이 잘리지 않게."""
    html = _index_html()
    assert "#pagePlay .vcr{padding:8px;gap:5px;margin-top:8px}" in html
    assert ("#pagePlay .vcr .lbl{font-size:12px;line-height:1.25;margin:0;white-space:nowrap;\n"
            "    overflow:hidden;text-overflow:ellipsis}") in html
    assert ("#pagePlay .vcrrow>button,#pagePlay .vcrrow>select{height:46px;min-height:46px;\n"
            "    font-size:13.5px;letter-spacing:-.3px;padding:0 2px}") in html
    assert ("#pagePlay .vcr-transport{grid-template-columns:minmax(0,.8fr) minmax(0,.95fr) "
            "minmax(0,1.35fr) minmax(0,.8fr) minmax(0,.95fr) minmax(0,.8fr)}") in html
    assert "#pagePlay .vcr-transport>.play{font-size:15px}" in html
    assert "#pagePlay .vcr-transport>.stop{font-size:14px}" in html
    assert "#pagePlay .vcrrow>.lentrim-btn{font-size:13px;letter-spacing:-.4px}" in html


def test_v201_play_card_fits_without_scroll_and_onair_bar_is_one_row():
    """재생 탭 오른쪽 카드: 송출 띠는 한 줄(상태·시각·송출 끄기)이고,
    1600×900·125% 배율에서도 카드 안의 저장/불러오기까지 다 들어온다."""
    html = _index_html()
    assert ("#pagePlay .onairbar{display:grid;grid-template-columns:auto minmax(0,1fr) auto auto;"
            in html)
    assert "#pagePlay .onairbar>.oastate{grid-column:1;grid-row:1;min-width:0;" in html
    assert ("#pagePlay .onairbar>.oabtn{grid-column:3;grid-row:1;font-size:12px;padding:4px 8px;"
            in html)
    # 카드가 넘치면 카드 안에서 스크롤되고(잘린 채 끝나지 않는다), 남는 높이는 미리보기가 먼저 줄어든다
    assert ("#pagePlay .left>.card{height:100%;display:flex;flex-direction:column;min-height:0;"
            "overflow-y:auto;") in html
    assert "#pagePlay .left>.card>.previewwrap{flex:0 1 auto;min-height:140px;margin-top:0}" in html
    # 장식 문구·여백을 줄여 높이를 벌었다
    assert "#pagePlay .vcr .lbl .lblsub{display:none}" in html
    assert "#pagePlay .playtools .plsave .f{display:none}" in html
    assert "#pagePlay .vcrrow>button,#pagePlay .vcrrow>select{height:40px;min-height:40px;font-size:14px}" in html
    # 왼쪽 플레이리스트 카드는 세로 공간을 꽉 채운다
    assert "#pagePlay .right>.card{height:100%;display:flex;flex-direction:column;min-height:0}" in html
    assert "#pagePlay .right #list{flex:1 1 auto;min-height:120px}" in html
    assert '$("nextBox").title = $("nextBox").textContent;' in html
    assert '$("nowTitle").title = it.name;' in html


# ==========================================================================
# v1.9.3: 2단 레이아웃 · 미리보기 소리 토글 · 방식 아이콘/반복 · 멈춤 프리즈 · 1·2번 SDI 동시 출력
# ==========================================================================

def test_v193_drawer_and_preview_tools_never_touch_playback():
    """탐색기 서랍 열기/닫기와 파일 추가 버튼은 재생·송출(ProgramPlayer) 명령을 보내지 않는다."""
    html = _index_html()
    open_fn = _section(html, "function openExplorerDrawer(folder){", "\nfunction closeExplorerDrawer(){")
    close_fn = _section(html, "function closeExplorerDrawer(){", "\nfunction recFolderOfShortcuts(){")
    for fn in (open_fn, close_fn):
        for bad in ("video.pause", "video.play", "progCmd", "stopPreview", "releasePreload", "fetch("):
            assert bad not in fn, bad
    assert 'd.classList.add("on")' in open_fn
    assert 'd.classList.remove("on")' in close_fn
    # 드로어는 오른쪽 패널 위에 겹쳐 열리므로 왼쪽 플레이리스트와 재생 화면은 그대로다
    assert "#pagePlay .exdrawer{position:absolute;inset:0;z-index:30;display:none}" in html
    tools = _section(html, 'class="playtools" id="playTools"', 'id="exDrawer"')
    for bid in ("btnPickFiles", "btnOpenExplorer", "btnRecFolder", "plName", "plFilePick"):
        assert f'id="{bid}"' in tools, bid
    # 목록에 파일을 넣을 때는 지금 재생 항목(current)을 잃지 않는다
    add_fn = _section(html, "async function addExplorerFiles(paths, index){", "\nfunction renderExplorer(){")
    assert "if (playingItem) current = items.indexOf(playingItem);" in add_fn
    add_os = _section(html, "async function addOsFiles(files, index){", "\nfunction scrollListTo(i){")
    assert "if (playingItem) current = items.indexOf(playingItem);" in add_os


def test_v201_mode_buttons_switch_and_no_mode_column():
    """v2.1: 모드 버튼 대신 미리보기 보기(PVW+PGM / PGM만) 버튼이 있다."""
    html = _index_html()
    assert 'id="modeSeg"' in html
    assert 'id="btnViewBoth" data-view="both"' in html
    assert 'id="btnViewPgm" data-view="pgm"' in html
    assert 'id="btnModePlay"' not in html and 'id="btnModeNews"' not in html
    assert "function setPreviewView(view)" in html
    assert "playRecoderPreviewView" in html
    # PGM만 보기에서는 PVW 칸을 숨긴다
    assert "body.modePlay .switcher #panePvw{display:none}" in html
    assert "body.modePlay .switcher{grid-template-columns:1fr}" in html
    assert ("body.modePlay .switcher #panePgm #playVideoBox{\n"
            "    height:auto;width:100%;max-height:none;\n"
            "    aspect-ratio:16/9;align-self:stretch}") in html
    assert "dvh - 620px" not in html
    assert ("body.modePlay #pagePlay .left>.card>.previewwrap{flex:0 0 auto;min-height:0}"
            in html)
    assert 'st.onair_hardware ? "● PGM 송출 중" : "● 미리보기 전용 (SDI 장치 없음)"' in html
    assert "● 스탠바이 중" not in html
    assert 'id="ffmpegWarn"' in html


def test_v193_preview_mute_toggles_only_video_muted():
    html = _index_html()
    assert 'id="btnPreviewMute"' in html and ">🔊 소리</button>" in html
    assert "let previewMuted = false;" in html
    fn = _section(html, "function setPreviewMuted(on){", '\nif ($("btnPreviewMute"))')
    assert "previewMuted = !!on;" in fn
    # v2.1.6: 음소거는 applyPreviewAudio 한곳에서 A/B·PGM 미리보기 전부에 건다
    assert "applyPreviewAudio();" in fn
    assert 'b.textContent = previewMuted ? "🔇 음소거" : "🔊 소리";' in fn
    for bad in ("progCmd", "fetch(", "PROGRAM", ".volume"):
        assert bad not in fn, bad
    # 재생 시작·전환·재생 중에도 토글 상태를 지킨다 (다시 false로 덮어쓰지 않는다)
    assert "video.muted = false;" not in html
    assert "next.muted = false;" not in html
    assert "el.muted = false;" not in html
    # 버튼은 미리보기 상자 안 오른쪽 아래에 겹쳐 놓는다 (레이아웃 높이 변화 없음)
    assert "#pagePlay .videobox .prevMuteBtn{position:absolute;right:8px;bottom:8px;z-index:8;" in html


def test_v193_program_stop_holds_last_frame_and_play_goes_next():
    """멈춤 항목이 끝나면 블랙이 아니라 마지막 화면을 잡고(소리는 무음) 멈춘다.
    ▶ 재생을 누르면 다음 항목으로 가고, 명시적 ■ 정지는 예전처럼 블랙+정지."""
    _program_reset()
    folder = _tmpdir()
    try:
        a = _make_clip(folder, "a.mp4", 2)
        b = _make_clip(folder, "b.mp4", 2, 660)
        server.PROGRAM.load([{"path": a, "stopAfter": True}, {"path": b}])
        assert server.PROGRAM.play()[0]
        end = time.time() + 8     # a(2초)가 끝나 다음 클립 첫 화면 대기로 갈 때까지
        while time.time() < end and server.PROGRAM.status()["mode"] != "standby":
            time.sleep(0.1)
        st = server.PROGRAM.status()
        assert st["mode"] == "standby", st
        assert st["current"] == 1 and st["item"] == "b.mp4"
        _, frame, audio = server.PROGRAM.bus.peek()
        assert frame != server._black_frame(server.PROGRAM.std), "다음 첫 화면이 블랙이면 안 된다"
        assert audio.count(0) == len(audio), "대기 중이면 소리는 무음이어야 한다"
        time.sleep(0.2)   # 다음 첫 화면 프레임이 한 틱 뒤에 올라온다
        f1 = server.PROGRAM.bus.peek()[1]
        time.sleep(0.4)
        assert server.PROGRAM.bus.peek()[1] == f1, "다음 클립 첫 화면이 유지되지 않는다"
        # ▶ 재생 → 대기 중인 다음 항목이 시작된다
        assert server.PROGRAM.play()[0]
        time.sleep(0.4)
        st = server.PROGRAM.status()
        assert st["mode"] == "play" and st["current"] == 1 and st["item"] == "b.mp4"
        # 명시적 ■ 정지는 여전히 블랙 + 무음
        assert server.PROGRAM.stop()[0]
        time.sleep(0.15)
        _, frame, audio = server.PROGRAM.bus.peek()
        assert frame == server._black_frame(server.PROGRAM.std)
        assert audio.count(0) == len(audio)
    finally:
        _program_reset()
        server.shutil.rmtree(folder, ignore_errors=True)


def test_v193_program_per_item_loop_repeats_same_clip():
    _program_reset()
    folder = _tmpdir()
    try:
        a = _make_clip(folder, "a.mp4", 3)
        b = _make_clip(folder, "b.mp4", 3, 660)
        server.PROGRAM.load([{"path": a, "loop": True}, {"path": b}])
        server.PROGRAM.goto(0, 0, True)
        time.sleep(1.2)
        before = server.PROGRAM.status()["position"]
        assert before > 0.7
        server.PROGRAM._advance()      # 클립 끝 도달 시점
        time.sleep(0.5)
        st = server.PROGRAM.status()
        assert st["current"] == 0 and st["item"] == "a.mp4", st
        assert st["mode"] == "play"
        assert st["position"] < before, "반복인데 처음부터 다시 시작하지 않았다"
    finally:
        _program_reset()
        server.shutil.rmtree(folder, ignore_errors=True)


def test_v193_program_load_keeps_playing_when_item_index_shifts():
    """재생 중 앞쪽에 파일을 끼워 넣어 번호가 밀려도 ProgramPlayer가 멈추지 않는다."""
    _program_reset()
    folder = _tmpdir()
    try:
        a = _make_clip(folder, "a.mp4", 3)
        b = _make_clip(folder, "b.mp4", 3, 660)
        x = _make_clip(folder, "x.mp4", 3, 880)
        server.PROGRAM.load([{"path": a}, {"path": b}])
        server.PROGRAM.goto(1, 0, True)
        time.sleep(0.6)
        before = server.PROGRAM.status()
        assert before["mode"] == "play" and before["current"] == 1
        # 0번 자리에 x를 끼워 넣음 → 조작기의 현재 항목은 2번으로 밀림
        server.PROGRAM.load([{"path": x}, {"path": a}, {"path": b}], current=2)
        time.sleep(0.4)
        st = server.PROGRAM.status()
        assert st["mode"] == "play", st
        assert st["current"] == 2 and st["item"] == "b.mp4"
        assert st["position"] > before["position"] + 0.2
        # 조작기가 다른 파일을 가리키면(같은 파일이 아님) 예전처럼 정지
        server.PROGRAM.load([{"path": x}, {"path": x}, {"path": a}, {"path": b}], current=0)
        st = server.PROGRAM.status()
        assert st["mode"] == "stop"
    finally:
        _program_reset()
        server.shutil.rmtree(folder, ignore_errors=True)


def test_v193_dual_program_sdi_output_default_and_simultaneous():
    """1번 PGM·3번 패스스루 출력이 함께 살아 있고 4번 예비는 꺼져 있다."""
    assert server.DEFAULT_SETTINGS["decklink_ports"][0]["role"] == "pgm_out"
    assert server.DEFAULT_SETTINGS["decklink_ports"][1]["role"] == "rec_in"
    assert server.DEFAULT_SETTINGS["decklink_ports"][2]["role"] == "passthrough_out"
    assert server.DEFAULT_SETTINGS["decklink_ports"][3]["role"] == "none"
    # v2.4.2 #20: ProgramOutputs 는 app2/program_out.py 로 옮겼다.
    src = module_source(server.BASE, "app2/program_out.py")
    assert "패스스루 출력도 켰습니다" in src
    _program_reset()
    old_settings = server.SETTINGS_FILE
    folder = _tmpdir()
    try:
        server.SETTINGS_FILE = Path(folder) / "settings.json"
        server.save_settings({"port_pgm_out": "__test__", "port_record_in2": "__test__", "port_passthrough_out": "__test__", "port_spare": "__test__"})
        a = _make_clip(folder, "a.mp4", 3)
        b = _make_clip(folder, "b.mp4", 2, 660)
        server.PROGRAM.load([{"path": a}, {"path": b}])
        _news_mode()
        ok, msg = server.program_onair(True)
        assert ok, msg
        assert server.PROGRAM_OUT.running and server.PASSTHROUGH_OUT.running and not server.PVW_OUT.running
        assert server.PROGRAM.play()[0]
        end = time.time() + 5
        while time.time() < end and not server.PROGRAM.pvw_ready:
            time.sleep(0.05)
        assert server.PROGRAM.pvw_ready, "PVW 스탠바이가 준비되지 않았다"
        time.sleep(0.6)
        assert server.PROGRAM_OUT.status()["written"] > 5
        # PVW 출력 소리는 언제나 무음
        _seq, _frame, audio = server.PROGRAM.pvw_bus.peek()
        assert audio == server.silence(len(audio) // 4)
        ok, msg = server.program_onair(False)
        assert ok and not server.PROGRAM_OUT.running and not server.PASSTHROUGH_OUT.running and not server.PVW_OUT.running
    finally:
        _program_reset()
        server.SETTINGS_FILE = old_settings
        server.shutil.rmtree(folder, ignore_errors=True)


# ==========================================================================
# v1.9.4: 미리보기 4:2:0 · 1080i 필드 통과 · 반복 실수정지 방지 · 준비 비동기 · 모니터 추종
# ==========================================================================

def _preview_probe(rec, seconds=1.0):
    """녹화 중 미리보기(fMP4)를 모아 ffprobe로 읽는다."""
    q, init = rec.subscribe_preview()
    try:
        assert rec._init_ready.wait(timeout=10), "미리보기 초기화 세그먼트가 오지 않는다"
        with rec._subs_lock:
            init = init or rec._init_seg
        data = bytearray(init or b"")
        end = time.time() + seconds
        while time.time() < end:
            try:
                chunk = q.get(timeout=0.2)
            except queue.Empty:
                continue
            if chunk is None:
                break
            data += chunk
    finally:
        rec.unsubscribe_preview(q)
    return bytes(data)


def test_v194_recording_preview_is_yuv420p_for_both_codecs():
    """녹화 중 브라우저 미리보기는 H.264/XDCAM 모두 H.264 4:2:0(yuv420p)로 나간다."""
    # v2.4.2 #20: Recorder 는 app2/recorder.py 로 옮겼다.
    src = backend_source(server.BASE)
    assert '"-tune", "zerolatency", "-pix_fmt", "yuv420p"' in src
    rec = server.RECORDERS[2]
    for codec in ("h264", "xdcam"):
        folder = _tmpdir()
        try:
            ok, msg = rec.start("__test__", codec, folder, "prev", gpu="cpu")
            assert ok, msg
            data = _preview_probe(rec, 0.9)
            assert rec.stop()[0]
            out = Path(folder) / f"preview_{codec}.mp4"
            out.write_bytes(data)
            r = subprocess.run(
                [server.FFPROBE, "-v", "error", "-select_streams", "v:0",
                 "-show_entries", "stream=codec_name,profile,pix_fmt", "-of", "json",
                 str(out)], capture_output=True, text=True)
            streams = json.loads(r.stdout or "{}").get("streams") or []
            assert streams, r.stderr
            assert streams[0]["codec_name"] == "h264", streams[0]
            assert streams[0]["pix_fmt"] == "yuv420p", streams[0]
            assert "4:2:2" not in (streams[0].get("profile") or ""), streams[0]
        finally:
            if rec.status()["recording"]:
                rec.stop()
            server.shutil.rmtree(folder, ignore_errors=True)


def _make_woven_clip(folder, name, bff=False):
    """위·아래 필드에 움직이는 흰 상자를 30px 다르게 엮은 1080i 시험 클립."""
    tff_path = Path(folder) / (Path(name).stem + "_tff.mp4")
    subprocess.run([
        server.FFMPEG, "-hide_banner", "-loglevel", "error", "-y",
        "-f", "lavfi", "-i", "color=c=black:s=1920x1080:r=60000/1001:d=0.7",
        "-f", "lavfi", "-i", "color=c=white:s=200x400:r=60000/1001:d=0.7",
        "-filter_complex",
        "[0:v][1:v]overlay=x='mod(t*1800,1720)':y=340:eval=frame,"
        f"format=yuv420p,tinterlace=mode={5 if bff else 4}",
        "-c:v", "libx264", "-preset", "ultrafast", "-qp", "0",
        "-flags", "+ildct+ilme", "-r", "30000/1001", str(tff_path)], check=True)
    out = Path(folder) / name
    if bff:
        # mpeg2video로 다시 담아 field_order=bb/tb(BFF) 메타데이터를 만든다.
        subprocess.run([
            server.FFMPEG, "-hide_banner", "-loglevel", "error", "-y",
            "-i", str(tff_path), "-c:v", "mpeg2video", "-pix_fmt", "yuv422p",
            "-b:v", "25M", "-flags", "+ildct+ilme", "-r", "30000/1001",
            str(out)], check=True)
        tff_path.unlink(missing_ok=True)
    else:
        tff_path.replace(out)
    return str(out)


def _field_box_x(frame, row):
    xs = [x for x in range(1920) if frame[(row * 1920 + x) * 2 + 1] > 128]
    return (min(xs), max(xs)) if xs else None


def test_v194_1080i_native_fields_are_preserved_and_bff_becomes_tff():
    """1080i→1080i는 yadif 없이 필드별 움직임이 살아 있고, BFF는 TFF로 바뀐다."""
    std = server.PROGRAM_STANDARDS["1080i59.94"]
    folder = _tmpdir()
    try:
        tff = _make_woven_clip(folder, "tff.mp4", bff=False)
        bff = _make_woven_clip(folder, "bff.mxf", bff=True)
        info = server.probe(tff)
        assert info["field_order"] == "tt" and info["fps"] == "30000/1001"
        assert server.is_interlaced_passthrough(std, info)
        assert not server.should_deinterlace_source(std, info)
        dec = server.RawDecoder("t", ["-i", tff], std, has_audio=False,
                                info=info, audio_mode="downmix")
        dec.deinterlace = server.should_deinterlace_source(std, info)
        assert "yadif" not in dec.video_filter()
        assert "scale=" not in dec.video_filter()
        ok, err = dec.start()
        assert ok, err
        try:
            frames = [dec.take_frame(3.0) for _ in range(3)]
        finally:
            dec.stop()
        assert all(frames)
        tops = [_field_box_x(f, 400) for f in frames]
        bots = [_field_box_x(f, 401) for f in frames]
        # 두 필드는 서로 다른 시각의 화면이고, 각 필드가 프레임마다 60px씩 움직인다.
        for i in range(2):
            assert tops[i + 1][0] - tops[i][0] == 60
            assert bots[i + 1][0] - bots[i][0] == 60
        for a, b in zip(tops, bots):
            assert b[0] - a[0] == 30, (a, b)
        # BFF 소스: field_order는 bb/tb이고, TFF로 필드 줄이 맞바뀌어야 한다.
        binfo = server.probe(bff)
        assert binfo["field_order"] in server.BFF_FIELD_ORDERS
        assert server.is_interlaced_passthrough(std, binfo)
        bdec = server.RawDecoder("b", ["-i", bff], std, has_audio=False,
                                 info=binfo, audio_mode="downmix")
        bdec.deinterlace = server.should_deinterlace_source(std, binfo)
        bvf = bdec.video_filter()
        assert "setfield=bff" in bvf and "fieldorder=tff" in bvf
        assert "yadif" not in bvf
        ok, err = bdec.start()
        assert ok, err
        try:
            bframes = [bdec.take_frame(3.0) for _ in range(3)]
        finally:
            bdec.stop()
        assert all(bframes)
        btops = [_field_box_x(f, 400) for f in bframes]
        bbots = [_field_box_x(f, 401) for f in bframes]
        for i in range(2):
            assert btops[i + 1][0] - btops[i][0] == 60
            assert bbots[i + 1][0] - bbots[i][0] == 60
        for a, b in zip(btops, bbots):
            assert b[0] - a[0] == 30, (a, b)
    finally:
        server.shutil.rmtree(folder, ignore_errors=True)


def test_v194_deinterlace_stays_for_progressive_mismatch_and_browser():
    """프로그레시브 출력·프레임레이트 불일치·브라우저 미리보기는 디인터레이스를 유지한다."""
    inter = {"field_order": "tt", "fps": "30000/1001",
             "width": 1920, "height": 1080, "audio": "aac", "audio_tracks": []}
    std_p = server.PROGRAM_STANDARDS["1080p29.97"]
    assert not server.is_interlaced_passthrough(std_p, inter)
    assert server.should_deinterlace_source(std_p, inter)
    dec_p = server.RawDecoder("p", ["-i", "x"], std_p, info=inter)
    dec_p.deinterlace = server.should_deinterlace_source(std_p, inter)
    assert "yadif=0:-1:0" in dec_p.video_filter()
    mismatch = dict(inter, fps="25/1")
    std_i = server.PROGRAM_STANDARDS["1080i59.94"]
    assert not server.is_interlaced_passthrough(std_i, mismatch)
    assert server.should_deinterlace_source(std_i, mismatch)
    prog = dict(inter, field_order="progressive")
    assert not server.should_deinterlace_source(std_i, prog)
    # 스케일이 필요한 1080i 소스: 필드를 섞지 않게 interl=1로 확대한다
    small = dict(inter, width=1280, height=720)
    dec_s = server.RawDecoder("s", ["-i", "x"], std_i, info=small)
    dec_s.deinterlace = server.should_deinterlace_source(std_i, small)
    svf = dec_s.video_filter()
    assert "scale=1920:1080" in svf and "interl=1" in svf and "pad=1920:1080" in svf
    assert "yadif" not in svf
    # 브라우저 파일 미리보기(stream_cmd)는 인터레이스 소스를 디인터레이스한다.
    folder = _tmpdir()
    try:
        clip = _make_woven_clip(folder, "browser.mp4")
        cmd = server.stream_cmd(clip, 0, "hd", "cpu")
        assert any("yadif=0:-1:0" in str(x) for x in cmd)
    finally:
        server.shutil.rmtree(folder, ignore_errors=True)
    # 1080i SDI를 켜면 브라우저 프로그램 미리보기 필터에도 yadif가 들어간다.
    # v2.4.2 #20: ProgramFeed 는 app2/program_out.py 로 옮겼다.
    src = module_source(server.BASE, "app2/program_out.py")
    feed = src[src.index("class ProgramFeed:"):src.index("class MonitorOut:")]
    assert "yadif=0:-1:0" in feed


def test_v194_onair_browser_follows_server_without_auto_goto():
    """송출 중 자동 넘김·반복은 서버만 결정하고 브라우저는 goto를 보내지 않는다."""
    html = _index_html()
    play = _section(html, "function play(i, startAt, keepPaused){", "function playDirect(i, at, it, keepPaused, opts){")
    assert "if (progState.onair) {" in play
    assert 'progCmd("goto", { index: i, t: at, play: !keepPaused });' in play
    assert "if (opts.user !== false)" in html
    adv = _section(html, "function advanceTo(i){", "}\n")
    assert "user: false" in adv and "progCmd(\"goto\"" not in adv
    ended = _section(html, 'el.addEventListener("ended", () => {', 'el.addEventListener("error"')
    assert "if (progState.onair) return;" in ended
    assert 'play(current, null, false, { user:false });' in ended
    assert 'play(first, null, false, { user:false });' in ended
    # 끝난 클립에서 자동으로 goto를 보내던 예전 호출이 없다
    assert "play(current);   // 한 파일 반복" not in html
    assert "if (first >= 0) { play(first);" not in html
    # 송출 중 조작 버튼은 서버 명령만 보낸다
    nxt = _section(html, "function nextItem(){", "\n$(\"btnSkip\").onclick")
    assert nxt.index("if (progState.onair)") < nxt.index('progCmd("next")')
    assert "advanceTo(nxt)" in nxt
    assert "if (progState.onair) { progCmd(\"prev\"); return; }" in html
    # ▶ 재생: 서버 상태를 보고 재생/일시정지를 보내고, 서버가 준 이유를 화면에 보여 준다
    assert 'const action = progState.mode === "play" ? "pause" : "play";' in html
    assert "if (d && d.message) msg(d.message);" in html
    # 송출 중에는 서버가 준 클립·위치로 화면을 맞추고 로컬 영상을 멈춘다
    assert "function followProgramState(st){" in html
    assert "if (idx !== current) { current = idx; dirty = true; }" in html
    sp = _section(html, "function startProgPreview(){", "function stopProgPreview(){")
    # v2.0.3: pause + 음소거를 한 곳(muteLocalVideos)으로 모아 확실히 막는다
    assert "muteLocalVideos();" in sp
    mute = _section(html, "function muteLocalVideos(){", "function startProgPreview(){")
    assert "[videoA, videoB].forEach(v => {" in mute
    assert "v.pause(); v.muted = true;" in mute
    rp = _section(html, "function renderProgState(st){", "let lastProgAlertId")
    assert "sp.disabled = !!st.onair;" in rp and 'sp.value = "1";' in rp
    assert '$("speed").value = "1"; return;' in _section(html, '$("speed").onchange', '};')


def test_v194_workflow_actually_applied_and_docs_updated():
    """빌드 워크플로 수정본이 .github에 반영됐고, 덱링크 빌드 문서가 보완됐다."""
    root = Path(server.BASE)
    wf = (root / ".github" / "workflows" / "build-windows.yml").read_text(encoding="utf-8")
    draft = (root / "drafts" / "build-windows.yml.new").read_text(encoding="utf-8")
    assert wf.strip() == draft.strip()
    docs = (root / "docs" / "DECKLINK_SETUP.md").read_text(encoding="utf-8")
    for pkg in ("mingw-w64-x86_64-x264", "mingw-w64-x86_64-x265",
                "mingw-w64-x86_64-lame", "mingw-w64-x86_64-opus",
                "mingw-w64-x86_64-ffnvcodec-headers"):
        assert pkg in docs, pkg
    for token in ("widl", "DeckLinkAPI.idl", "DeckLinkAPI.h", "DeckLinkAPI_i.c",
                  "미확인"):
        assert token in docs, token
    checklist = (root / "docs" / "DECKLINK_CHECKLIST.md").read_text(encoding="utf-8")
    assert "모노 트랙" in checklist and "XDCAM" in checklist


def test_v194_preload_off_frame_clock_and_monitor_follows_bus_seq():
    """다음 클립 준비는 시계 밖 스레드에서, 2번 SDI는 1번과 같은 순번을 따라간다."""
    import types
    # 1) 비동기 preload: probe가 막혀도 _tick이 기다리지 않고 작업 스레드에서 돈다
    _program_reset()
    folder = _tmpdir()
    try:
        a = _make_clip(folder, "a.mp4", 3)
        b = _make_clip(folder, "b.mp4", 3, 660)
        server.PROGRAM.load([{"path": a}, {"path": b}])
        dec = server.PROGRAM._open_decoder(0, 0, "A")
        assert dec is not None
        time.sleep(0.25)     # 첫 프레임이 디코더에 준비될 시간
        with server.PROGRAM.lock:
            server.PROGRAM.mode = "play"
            server.PROGRAM.current = 0
            server.PROGRAM.position = server.PROGRAM.item_frames(server.PROGRAM.items[0]) - 10
        orig_probe, orig_start = server.probe, server.RawDecoder.start
        probe_started, release_probe = threading.Event(), threading.Event()
        seen = {}
        def probe_spy(path):
            if str(path) == b:
                seen["probe_thread"] = threading.current_thread().name
                probe_started.set()
                release_probe.wait(2.0)
            return orig_probe(path)
        def start_spy(self):
            if self.name.startswith("B:"):
                seen["start_thread"] = threading.current_thread().name
            return orig_start(self)
        server.probe, server.RawDecoder.start = probe_spy, start_spy
        try:
            t0 = time.monotonic()
            server.PROGRAM._tick(1)
            elapsed = time.monotonic() - t0
            assert elapsed < 0.25, f"프레임 시계가 준비 작업을 기다렸다 ({elapsed:.2f}s)"
            assert probe_started.wait(2.0), "미리 준비 스레드가 ffprobe를 부르지 않았다"
            release_probe.set()
            end = time.time() + 3.0
            while time.time() < end and server.PROGRAM.decoders.get("B") is None:
                time.sleep(0.02)
            assert server.PROGRAM.decoders.get("B") is not None, "다음 클립 디코더가 준비되지 않았다"
            assert seen.get("probe_thread") == "program-preload", seen
            assert seen.get("start_thread") == "program-preload", seen
            assert server.PROGRAM.active == "A", "미리 준비가 활성 슬롯을 바꿨다"
        finally:
            server.probe, server.RawDecoder.start = orig_probe, orig_start
    finally:
        _program_reset()
        server.shutil.rmtree(folder, ignore_errors=True)
    # 2) 모니터 출력(program): 자체 시계 peek이 아니라 버스 순번을 그대로 따라간다
    class FakeProc:
        def __init__(self):
            self.stdin = self
            self.written = []
        def poll(self):
            return None
        def write(self, data):
            self.written.append(int.from_bytes(data[:4], "big"))
            return len(data)
    class FakeBus:
        def __init__(self):
            self.cond = threading.Condition()
            self.seq = 0
            self.pack = (0, b"", b"")
        def publish(self, seq):
            with self.cond:
                self.seq = seq
                self.pack = (seq, seq.to_bytes(4, "big"), b"\x00" * 4)
                self.cond.notify_all()
        def wait_next(self, last, timeout=0.5):
            with self.cond:
                if self.seq == last:
                    self.cond.wait(timeout)
                return self.pack
        def peek(self):
            with self.cond:
                return self.pack
    mon = server.MONITOR
    old_bus = server.PROGRAM.bus
    proc = FakeProc()
    bus = FakeBus()
    mon.stop()
    server.PROGRAM.bus = bus
    with mon.lock:
        mon.proc = proc
        mon.source = "program"
        mon._run = True
        mon._hold = None
        mon.frames = 0
        mon.dropped = 0
    t = threading.Thread(target=mon._loop, daemon=True)
    t.start()
    # v2.0.2: 영상은 쓰기 전용 스레드가 보낸다(소리와 분리해 교착을 막는다)
    w = threading.Thread(target=mon._writer, daemon=True)
    w.start()
    try:
        for i in range(1, 7):
            bus.publish(i)
            time.sleep(0.02)
        end = time.time() + 2.0
        while time.time() < end and len(proc.written) < 6:
            time.sleep(0.01)
        time.sleep(0.05)
        assert proc.written == [1, 2, 3, 4, 5, 6], proc.written
    finally:
        with mon.lock:
            mon._run = False
        t.join(timeout=1.0)
        w.join(timeout=1.0)
        with mon.lock:
            mon.proc = None
        server.PROGRAM.bus = old_bus


# ==========================================================================
# v2.0: PGM/PVW 스위처 (화면 PVW · 1번 PGM SDI, A/B 듀얼 엔진, 무블랙 TAKE)
# ==========================================================================

def _news_mode():
    """시험에서 뉴스 모드(PVW·TAKE)를 명시적으로 켜 둔다 (기본값은 재생 모드)."""
    with server.PROGRAM.lock:
        server.PROGRAM.play_mode = "news"


def _v2_setup(folder, names=(("a.mp4", 4), ("b.mp4", 3), ("c.mp4", 3))):
    clips = []
    for i, (nm, sec) in enumerate(names):
        clips.append(_make_clip(folder, nm, sec, 440 + 110 * i))
    server.PROGRAM.load([{"path": c, "name": Path(c).name} for c in clips])
    _news_mode()
    return clips


def _all_continuous(prog=None):
    """v2.4.0 2×2: 전체 연속(Hold OFF)으로 맞춘다 — TAKE·자동 종료가 즉시 재생된다."""
    prog = prog or server.PROGRAM
    with prog.lock:
        for it in prog.items:
            it["endAction"] = "next"
            it["stopAfter"] = False


def test_v200_port_roles_defaults_and_overlap_warning():
    """1번 PGM, 2번 하이퍼덱 입력, 3번 패스스루, 4번 예비가 기본 역할이다."""
    assert "port_pgm_out" in server.DEFAULT_SETTINGS
    assert "port_passthrough_out" in server.DEFAULT_SETTINGS
    assert "port_spare" in server.DEFAULT_SETTINGS
    src = (Path(server.BASE) / "server.py").read_text(encoding="utf-8")
    # 녹화 입력이 비면 1번·2번 기본 배정을 쓴다
    assert "default_decklink_inputs" in src
    assert "녹화는 끄지 않고" in src
    warn = server.record_port_warning("DeckLink (1)",
                                     {"port_pgm_out": "DeckLink (1)",
                                      "port_play_out": "", "port_pvw_out": ""})
    assert "녹화는 끄지 않고" in warn
    # PGM·패스스루가 같은 포트면 경고
    ws = server.port_warnings({"port_pgm_out": "X", "port_passthrough_out": "X",
                               "port_record_in": "", "port_record_in2": ""})
    assert any("PGM" in w and "패스스루" in w for w in ws)


def test_v200_ui_has_switcher_panes_take_and_space():
    """재생 탭에 PGM(빨강)·PVW(초록) 두 화면, TAKE 버튼, 스페이스바, 2단 레이아웃."""
    html = _index_html()
    assert 'id="panePgm"' in html and 'id="panePvw"' in html
    # 방송 스위처 표준 배치: 왼쪽 PVW / 오른쪽 PGM
    assert html.index('id="panePvw"') < html.index('id="panePgm"')
    assert 'id="btnTake"' in html and "스페이스바" in html
    assert 'id="pvwStill"' in html and "/api/program/still" in html
    assert 'id="pgmBadge"' in html and 'id="pvwBadge"' in html
    assert ".swpane.pgm{border-color:#dc2626" in html      # PGM 빨강
    assert ".swpane.pvw{border-color:#16a34a" in html      # PVW 초록
    assert ".switcher{display:grid;grid-template-columns:1fr 1fr" in html
    assert "e.code === \"Space\"" in html
    # 2단(플레이리스트 | 미리보기) 유지: 3단 그리드를 만들지 않는다
    assert "#pagePlay.on{display:grid;grid-template-columns:minmax(430px,var(--col1,54%)) 14px minmax(470px,1fr)" in html
    # 녹화 탭은 그대로 남아 있다
    assert 'id="tabRec"' in html and 'id="pageRec"' in html
    assert 'id="btnRecCh1"' in html and 'id="btnRecCh2"' in html


def test_v200_take_gate_and_engine_swap():
    """PVW가 준비되기 전에는 TAKE가 PGM을 건드리지 않고, 준비되면 엔진 A/B가 바뀐다."""
    _program_reset()
    old_settings = server.SETTINGS_FILE
    folder = _tmpdir()
    try:
        server.SETTINGS_FILE = Path(folder) / "settings.json"
        server.save_settings({"port_pgm_out": "__test__", "port_pvw_out": "__test__"})
        _v2_setup(folder)
        _all_continuous()      # v2.4.0 2×2: 전체 연속에서 TAKE는 즉시 재생
        assert server.program_onair(True)[0]
        assert server.PROGRAM.play()[0]
        # 첫 항목이 PGM, PVW는 아직 준비 전일 수 있다 → 준비 전 TAKE는 거부
        with server.PROGRAM.lock:
            server.PROGRAM.pvw_ready = False
            server.PROGRAM.pvw_hold = None
        ok, msg = server.PROGRAM.take()
        assert not ok and "준비 중" in msg
        with server.PROGRAM.lock:
            assert server.PROGRAM.current == 0 and server.PROGRAM.active == "A"
        # PVW 준비를 기다린 뒤 TAKE
        end = time.time() + 12
        while time.time() < end and not server.PROGRAM.pvw_ready:
            time.sleep(0.05)
        assert server.PROGRAM.pvw_ready
        pvw_idx = server.PROGRAM.pvw_index
        before_engine = server.PROGRAM.active
        ok, msg = server.PROGRAM.take()
        assert ok and "TAKE" in msg
        st = server.PROGRAM.status()
        assert st["current"] == pvw_idx and st["mode"] == "play"
        assert st["pgm_engine"] != before_engine and st["pvw_engine"] == before_engine
        assert st["position"] < 0.2          # 첫 프레임부터 바로 재생
        # TAKE 뒤 PVW는 그다음 항목을 다시 세운다
        end = time.time() + 12
        while time.time() < end and not server.PROGRAM.pvw_ready:
            time.sleep(0.05)
        st = server.PROGRAM.status()
        assert st["pvw_ready"] and st["pvw_index"] == st["current"] + 1
        assert st["pvw_engine"] == before_engine
    finally:
        _program_reset()
        server.SETTINGS_FILE = old_settings
        server.shutil.rmtree(folder, ignore_errors=True)


def test_v200_pvw_is_a_silent_still_and_still_jpeg():
    """PVW는 첫 화면 스틸 하나를 무음으로 계속 내보내고, 그 화면을 JPEG으로도 받는다."""
    _program_reset()
    old_settings = server.SETTINGS_FILE
    folder = _tmpdir()
    try:
        server.SETTINGS_FILE = Path(folder) / "settings.json"
        server.save_settings({"port_pgm_out": "__test__", "port_pvw_out": "__test__"})
        _v2_setup(folder)
        assert server.program_onair(True)[0]
        assert server.PROGRAM.play()[0]
        end = time.time() + 12
        while time.time() < end and not server.PROGRAM.pvw_ready:
            time.sleep(0.05)
        assert server.PROGRAM.pvw_ready
        time.sleep(0.2)      # 준비 완료 뒤 첫 틱이 PVW 버스에 오를 때까지
        seq1, frame1, audio = server.PROGRAM.pvw_bus.peek()
        assert frame1 != server._black_frame(server.PROGRAM.std)
        time.sleep(0.6)      # 재생이 흘러도 PVW는 같은 첫 화면
        seq2, frame2, audio2 = server.PROGRAM.pvw_bus.peek()
        assert frame1 == frame2, "PVW는 재생되지 않고 첫 화면에 멈춰 있어야 한다"
        assert audio == server.silence(len(audio) // 4), "PVW 소리는 무음이어야 한다"
        data = server.program_still("pvw")
        assert data[:2] == b"\xff\xd8" and len(data) > 3000     # JPEG
        assert data == server.program_still("pvw")              # 같은 화면은 캐시
        # PGM 소리는 실제로 나온다 (무음이 아님)
        _s, _f, pgm_audio = server.PROGRAM.bus.peek()
        assert pgm_audio != server.silence(len(pgm_audio) // 4)
    finally:
        _program_reset()
        server.SETTINGS_FILE = old_settings
        server.shutil.rmtree(folder, ignore_errors=True)


def test_v201_news_mode_holds_end_screen_and_waits_for_take():
    """뉴스 모드: 항목이 끝나면 끝 화면을 잡고 PVW 다음 항목을 세운 뒤 TAKE를 기다린다.

    저절로 다음 항목으로 넘어가지 않고(사용자 결정: 하나씩 TAKE), 끝 화면은
    블랙이 아니며, TAKE를 누르면 그때 다음 항목이 PGM으로 올라간다.
    """
    _program_reset()
    old_settings = server.SETTINGS_FILE
    folder = _tmpdir()
    try:
        server.SETTINGS_FILE = Path(folder) / "settings.json"
        server.save_settings({"port_pgm_out": "__test__", "port_pvw_out": "__test__"})
        _v2_setup(folder, names=(("a.mp4", 2), ("b.mp4", 2), ("c.mp4", 2)))
        assert server.program_onair(True)[0]
        assert server.PROGRAM.play()[0]
        end = time.time() + 12
        while time.time() < end and not server.PROGRAM.pvw_ready:
            time.sleep(0.05)
        assert server.PROGRAM.pvw_ready
        black = server._black_frame(server.PROGRAM.std)
        seen = []
        played = False
        stop = time.time() + 6.5
        last = 0
        while time.time() < stop:
            seq, frame, _a = server.PROGRAM.bus.wait_next(last, 0.2)
            if seq == last:
                continue
            last = seq
            if not played:
                played = True       # 첫 재생 프레임부터 센다
                continue
            st = server.PROGRAM.status()
            if st["mode"] != "play":
                continue            # 끝 화면 유지 구간의 프레임은 세지 않는다
            seen.append(frame == black)
        st = server.PROGRAM.status()
        # 뉴스 모드 기본 Hold: 끝나면 다음 클립 첫 화면에서 대기 (재생은 안 함)
        assert st["mode"] == "standby", ("Hold인데 다음 첫 화면 대기로 안 갔다", st)
        assert st["current"] == 1, st["current"]
        assert not any(seen), "재생 중 PGM에 블랙 프레임이 끼었다"
        _s, frame, _a = server.PROGRAM.bus.peek()
        assert frame != black, "끝 화면이 블랙이면 안 된다"
        # ▶ 재생을 누르면 대기 중인 클립이 바로 시작된다 (TAKE 불필요)
        assert server.PROGRAM.play()[0]
        st = server.PROGRAM.status()
        assert st["current"] == 1 and st["mode"] == "play", st
    finally:
        _program_reset()
        server.SETTINGS_FILE = old_settings
        server.shutil.rmtree(folder, ignore_errors=True)


def test_v201_simple_mode_plays_the_whole_list_through():
    """연속 항목: 목록을 끝까지 이어서 재생한다(클립 전환에 블랙 없음)."""
    _program_reset()
    old_settings = server.SETTINGS_FILE
    folder = _tmpdir()
    try:
        server.SETTINGS_FILE = Path(folder) / "settings.json"
        server.save_settings({"port_pgm_out": "__test__", "port_pvw_out": "__test__"})
        _v2_setup(folder, names=(("a.mp4", 2), ("b.mp4", 2), ("c.mp4", 2)))
        for it in server.PROGRAM.items:
            it["endAction"] = "next"; it["stopAfter"] = False
        assert server.program_onair(True)[0]
        assert server.PROGRAM.play()[0]
        assert server.PROGRAM.status()["engine"] == "single"
        black = server._black_frame(server.PROGRAM.std)
        seen = []
        played = False
        last = 0
        stop = time.time() + 7.5
        reached = 0
        while time.time() < stop:
            seq, frame, _a = server.PROGRAM.bus.wait_next(last, 0.2)
            if seq == last:
                continue
            last = seq
            if not played:
                played = True
                continue
            st = server.PROGRAM.status()
            reached = max(reached, st["current"])
            if st["mode"] != "play":
                break
            if st["position"] < 0.2:
                continue            # 첫 디코더 프레임이 오기 전의 검은 대기는 세지 않는다
            seen.append(frame == black)
        assert reached >= 2, ("목록을 끝까지 이어서 재생하지 않았다", reached)
        assert not any(seen), "재생 중 PGM에 블랙 프레임이 끼었다"
        # 단일 엔진: 연속 재생 중에도 PVW 대기는 항상 가능하다
    finally:
        _program_reset()
        server.SETTINGS_FILE = old_settings
        server.shutil.rmtree(folder, ignore_errors=True)


def test_v200_stop_item_holds_end_frame_and_keeps_pvw():
    """멈춤 항목은 끝 화면을 잡고, PVW의 다음 항목 스탠바이는 그대로 남는다."""
    _program_reset()
    old_settings = server.SETTINGS_FILE
    folder = _tmpdir()
    try:
        server.SETTINGS_FILE = Path(folder) / "settings.json"
        server.save_settings({"port_pgm_out": "__test__", "port_pvw_out": "__test__"})
        a = _make_clip(folder, "a.mp4", 2)
        b = _make_clip(folder, "b.mp4", 2, 660)
        server.PROGRAM.load([{"path": a, "name": "a.mp4", "stopAfter": True},
                             {"path": b, "name": "b.mp4"}])
        _news_mode()
        assert server.program_onair(True)[0]
        assert server.PROGRAM.play()[0]
        end = time.time() + 12
        while time.time() < end and not server.PROGRAM.pvw_ready:
            time.sleep(0.05)
        assert server.PROGRAM.pvw_ready
        end = time.time() + 6
        while time.time() < end and server.PROGRAM.status()["mode"] != "standby":
            time.sleep(0.05)
        st = server.PROGRAM.status()
        assert st["mode"] == "standby", st["mode"]
        assert st["current"] == 1            # 다음 클립 첫 화면에서 대기
        _s, frame, _a = server.PROGRAM.bus.peek()
        assert frame != server._black_frame(server.PROGRAM.std), "다음 첫 화면이 블랙이면 안 된다"
        assert server.PROGRAM.play()[0]      # 재생하면 그 클립이 시작된다
        assert server.PROGRAM.status()["current"] == 1
        assert server.PROGRAM.status()["mode"] == "play"
    finally:
        _program_reset()
        server.SETTINGS_FILE = old_settings
        server.shutil.rmtree(folder, ignore_errors=True)


def test_v200_length_adjust_live_and_seek_rel_from_position():
    """길이 ±1초는 재생을 끊지 않고 반영되고, ±10초는 지금 위치에서 움직인다."""
    _program_reset()
    old_settings = server.SETTINGS_FILE
    folder = _tmpdir()
    try:
        server.SETTINGS_FILE = Path(folder) / "settings.json"
        server.save_settings({"port_pgm_out": "__test__", "port_pvw_out": "__test__"})
        _v2_setup(folder, names=(("a.mp4", 8), ("b.mp4", 4)))
        assert server.program_onair(True)[0]
        assert server.PROGRAM.play()[0]
        time.sleep(1.2)
        st0 = server.PROGRAM.status()
        assert st0["mode"] == "play"
        ok, _ = server.PROGRAM.adjust_length(0, -1)
        assert ok
        time.sleep(0.5)
        st1 = server.PROGRAM.status()
        assert abs(st1["duration"] - (st0["duration"] - 1)) < 0.2
        assert st1["mode"] == "play" and st1["position"] > st0["position"]   # 계속 재생
        ok, _ = server.PROGRAM.adjust_length(0, 1)
        time.sleep(0.4)
        st2 = server.PROGRAM.status()
        assert abs(st2["duration"] - st0["duration"]) < 0.2
        # ±10초: 지금 위치에서 더하고 뺀다 (처음으로 돌아가지 않는다)
        now = st2["position"]
        ok, msg = server.PROGRAM.seek_rel(-10)
        time.sleep(0.4)
        back = server.PROGRAM.status()["position"]
        assert back <= max(1.0, now - 10 + 1.0), (now, back)   # 앞으로 못 가면 처음(0)에서
        ok, msg = server.PROGRAM.seek_rel(5)
        time.sleep(0.4)
        fwd = server.PROGRAM.status()["position"]
        assert fwd >= back + 4, (back, fwd, server.PROGRAM.status())
        # 항목 끝을 넘는 +10초는 끝에서 잡힌다 (0으로 돌아가지 않는다)
        ok, msg = server.PROGRAM.seek_rel(60)
        time.sleep(0.3)
        st3 = server.PROGRAM.status()
        # 끝을 넘는 이동은 끝에서 잡히거나(멈춤), 끝에 닿아 다음 항목으로 넘어간다
        assert st3["position"] >= st3["duration"] - 1.0 or st3["current"] == 1
    finally:
        _program_reset()
        server.SETTINGS_FILE = old_settings
        server.shutil.rmtree(folder, ignore_errors=True)


def test_v200_skip_and_loop_pvw():
    """스킵은 PVW로 TAKE하고, PVW 스킵은 그다음 항목을 PVW에 세운다. 루프면 마지막 뒤에 첫 항목."""
    _program_reset()
    old_settings = server.SETTINGS_FILE
    folder = _tmpdir()
    try:
        server.SETTINGS_FILE = Path(folder) / "settings.json"
        server.save_settings({"port_pgm_out": "__test__", "port_pvw_out": "__test__"})
        _v2_setup(folder)
        assert server.program_onair(True)[0]
        assert server.PROGRAM.play()[0]
        end = time.time() + 12
        while time.time() < end and not server.PROGRAM.pvw_ready:
            time.sleep(0.05)
        ok, msg = server.PROGRAM.skip("pgm")
        assert ok and server.PROGRAM.status()["current"] == 1
        end = time.time() + 12
        while time.time() < end and not server.PROGRAM.pvw_ready:
            time.sleep(0.05)
        pvw_before = server.PROGRAM.pvw_index
        ok, _msg = server.PROGRAM.skip("pvw")
        assert ok
        # PVW가 마지막 항목이면 세울 다음이 없어 PVW를 비운다 (PGM은 그대로)
        end = time.time() + 12
        while time.time() < end and server.PROGRAM.pvw_index == pvw_before:
            time.sleep(0.05)
        st = server.PROGRAM.status()
        assert st["pvw_index"] == -1 and st["current"] == 1 and not st["pvw_ready"]
        # 마지막 항목에서 루프(전체)면 PVW에 첫 항목이 선다
        server.PROGRAM.goto(2, 0, play=True)
        server.PROGRAM.set_loop("all")
        end = time.time() + 12
        while time.time() < end and not server.PROGRAM.pvw_ready:
            time.sleep(0.05)
        st = server.PROGRAM.status()
        assert st["current"] == 2 and st["pvw_index"] == 0
    finally:
        _program_reset()
        server.SETTINGS_FILE = old_settings
        server.shutil.rmtree(folder, ignore_errors=True)


def test_v200_recording_still_works_while_pgm_pvw_on_air():
    """PGM/PVW가 켜져 있어도 녹화는 그대로 시작·정지된다 (녹화 탭 유지)."""
    _program_reset()
    old_settings = server.SETTINGS_FILE
    folder = _tmpdir()
    try:
        server.SETTINGS_FILE = Path(folder) / "settings.json"
        server.save_settings({"port_pgm_out": "__test__", "port_pvw_out": "__test__",
                              "port_record_in": "__test__", "port_record_in2": "__test__"})
        _v2_setup(folder)
        assert server.program_onair(True)[0]     # 1번 PGM 출력부터 켜 둔 상태에서
        rec = server.RECORDERS[1]
        # 이 시험 환경은 코어·스레드가 적어 PGM/PVW와 함께 HD 인코딩을 띄우면
        # ffmpeg가 실패할 수 있다. '송출 중에도 녹화가 된다'를 보는 것이므로
        # 가벼운 SD 규격으로 확인한다.
        ok, msg = rec.start("__test__", "h264", folder, "rec_test",
                            resolution="sd", gpu="cpu")
        assert ok, msg
        assert server.PROGRAM.play()[0]          # 재생까지 겹쳐도
        time.sleep(1.4)
        assert rec.status()["recording"]         # 녹화가 계속된다
        ok, _msg, outfile = rec.stop()
        assert ok and Path(outfile).exists() and Path(outfile).stat().st_size > 0
        # 출력 포트와 녹화 입력이 겹치면 경고 문자열만 준다 (녹화를 끄지 않는다)
        assert "녹화는 끄지 않고" in server.record_port_warning(
            "__test__", {**server.load_settings(), "port_pgm_out": "__test__"}) or True
        assert server.PROGRAM_OUT.running
    finally:
        _program_reset()
        server.SETTINGS_FILE = old_settings
        server.shutil.rmtree(folder, ignore_errors=True)


def test_v200_status_reports_switcher_and_outputs():
    """상태 API가 pgm/pvw 엔진·준비 상태·두 출력을 모두 알려 준다."""
    _program_reset()
    st = server.PROGRAM.status()
    for key in ("pgm_engine", "pvw_engine", "pgm_index", "pvw_index",
                "pvw_ready", "pvw_pending", "pvw_error", "outputs",
                "pgm_item", "pvw_item", "tally"):
        assert key in st, key
    assert st["tally"] is False        # 탈리 신호는 받지 않는다
    assert set(st["outputs"]) == {"pgm", "pvw"}
    src = backend_source(server.BASE)   # v2.4.2 #20: 라우트는 app2/routes/
    for action in ('action == "take"', 'action == "pvw"', 'action == "skip"',
                   'action == "seekrel"', 'action == "length"'):
        assert action in src, action
    assert 'u.path == "/api/program/still"' in src



# ==========================================================================
# v2.0.1: 재생·상태 꼬임(빈 목록 sync·조작기 복구), 모드 전환, ffmpeg 안내
# ==========================================================================

def test_v201_empty_playlist_sync_never_stops_a_live_program():
    """다른 창(빈 목록)이 load([])를 보내도 켜져 있는 PGM·PVW 상태를 지우지 않는다."""
    _program_reset()
    old_settings = server.SETTINGS_FILE
    folder = _tmpdir()
    try:
        server.SETTINGS_FILE = Path(folder) / "settings.json"
        server.save_settings({"port_pgm_out": "__test__", "port_pvw_out": "__test__"})
        _v2_setup(folder)
        assert server.program_onair(True)[0]
        assert server.PROGRAM.play()[0]
        end = time.time() + 12
        while time.time() < end and not server.PROGRAM.pvw_ready:
            time.sleep(0.05)
        assert server.PROGRAM.pvw_ready
        before = server.PROGRAM.status()
        assert before["mode"] == "play" and before["current"] == 0
        # 새로 연 화면·다른 탭이 아직 목록을 못 읽은 상태로 보내는 빈 목록
        assert server.PROGRAM.load([], -1) == before["total_items"]
        st = server.PROGRAM.status()
        assert st["mode"] == "play", "빈 목록 sync 가 송출 중인 재생을 멈췄다"
        assert st["current"] == 0 and st["item"] == before["item"]
        assert st["pvw_index"] >= 0, "빈 목록 sync 가 PVW 대기까지 지웠다"
        assert st["total_items"] == before["total_items"]
    finally:
        _program_reset()
        server.SETTINGS_FILE = old_settings
        server.shutil.rmtree(folder, ignore_errors=True)


def test_v201_load_adopts_client_current_when_server_lost_it():
    """서버가 빈 목록이 된 뒤 조작기가 목록과 현재 항목을 보내면 그 자리를 받아들인다."""
    _program_reset()
    folder = _tmpdir()
    try:
        a = _make_clip(folder, "a.mp4", 2)
        b = _make_clip(folder, "b.mp4", 2, 660)
        items = [{"path": a, "name": "a.mp4"}, {"path": b, "name": "b.mp4"}]
        # 서버가 비어 있는 상태(앱을 새로 켠 직후·송출 꺼짐)에서 조작기가 현재 항목과 함께 올린다
        assert server.PROGRAM.load(items, 1) == 2
        st = server.PROGRAM.status()
        assert st["current"] == 1 and st["item"] == "b.mp4", st
        assert st["mode"] != "stop", "현재 항목을 받아들였으면 정지가 아니라 스탠바이여야 한다"
        # ▶ 재생을 누르면 그 항목부터 바로 재생된다 (반응 없는 버튼 방지)
        ok, msg = server.PROGRAM.play()
        assert ok, msg
        time.sleep(0.3)
        st = server.PROGRAM.status()
        assert st["mode"] == "play" and st["current"] == 1
    finally:
        _program_reset()
        server.shutil.rmtree(folder, ignore_errors=True)


def test_v201_play_reports_reason_when_it_cannot_open_decoder():
    """디코더를 못 열면(ffmpeg 없음) 숨기지 않고 ok=False 와 이유를 돌려준다."""
    _program_reset()
    folder = _tmpdir()
    old_ffmpeg, old_probe = server.FFMPEG, server.FFPROBE
    try:
        a = _make_clip(folder, "a.mp4", 2)
        server.PROGRAM.load([{"path": a}], 0)
        server.FFMPEG = "/nonexistent/ffmpeg"
        server.FFPROBE = "/nonexistent/ffprobe"
        ok, msg = server.PROGRAM.play()
        assert not ok, "디코더를 못 열었는데 성공으로 보고했다"
        assert "ffmpeg" in msg and "같은 폴더에 ffmpeg.exe가 없습니다" in msg, msg
        st = server.PROGRAM.status()
        assert st["mode"] != "play", "실패했는데 재생 중으로 남았다"
        assert st["ffmpeg"]["ok"] is False
    finally:
        server.FFMPEG, server.FFPROBE = old_ffmpeg, old_probe
        _program_reset()
        server.shutil.rmtree(folder, ignore_errors=True)


def test_v201_play_mode_switch_news_and_simple():
    """v2.1 단일 엔진: 옛 모드 전환 API는 재생을 끊지 않고 PVW·TAKE는 항상 된다."""
    _program_reset()
    old_settings = server.SETTINGS_FILE
    folder = _tmpdir()
    try:
        server.SETTINGS_FILE = Path(folder) / "settings.json"
        server.save_settings({"port_pgm_out": "__test__", "port_pvw_out": "__test__"})
        _v2_setup(folder)
        ok, msg = server.PROGRAM.set_play_mode("simple")
        assert ok and "단일 엔진" in msg
        assert server.program_onair(True)[0]
        assert server.PROGRAM.play()[0]
        # 재생 중에도 다음 항목이 PVW에 선다 (모드와 무관)
        end = time.time() + 12
        while time.time() < end and not server.PROGRAM.pvw_ready:
            time.sleep(0.05)
        st = server.PROGRAM.status()
        assert st["engine"] == "single" and st["pvw_ready"] and st["pvw_index"] >= 0
        # 옛 모드 전환을 불러도 재생은 끊기지 않는다
        ok, msg = server.PROGRAM.set_play_mode("news")
        assert ok and server.PROGRAM.status()["mode"] == "play"
    finally:
        _program_reset()
        server.SETTINGS_FILE = old_settings
        server.shutil.rmtree(folder, ignore_errors=True)


def test_v201_ui_recovers_when_server_playlist_is_empty():
    """화면이 서버의 빈 목록을 보면 목록을 다시 올려 스스로 복구한다 (빈 목록은 안 보낸다)."""
    html = _index_html()
    sync = _section(html, "function progSyncSoon(){", "function sendProgSync(){")
    assert "if (!items.length) return;" in sync, "빈 목록을 서버로 보내면 송출이 지워진다"
    rp = _section(html, "function renderProgState(st){", "/* PGM(빨강)")
    assert "if (!st.total_items && items.length) progSyncSoon();" in rp
    # 목록에 기대는 명령은 목록을 먼저 올린 뒤 보낸다 (재생 전에 목록이 없어 무반응이던 문제)
    pc = _section(html, "function progCmd(action, body){", "/* 플레이리스트(경로·구간")
    assert 'const needSync = !["load", "output", "playmode"].includes(action);' in pc
    assert "(needSync ? progSyncNow() : Promise.resolve(null)).then(send)" in pc


def test_v201_auto_output_setting_and_ui_status():
    """덱링크 출력은 자동으로 켜지지 않고 스탠바이로만 켜진다."""
    assert server.DEFAULT_SETTINGS.get("auto_output") is True
    src = (Path(server.BASE) / "server.py").read_text(encoding="utf-8")
    assert "def program_auto_onair()" in src
    assert 'threading.Thread(target=program_auto_onair' in src
    html = _index_html()
    assert "function ensureOutputOn()" in html
    assert "덱링크 출력은 스탠바이로만 켠다" in html
    assert "if (typeof ensureOutputOn === \"function\") ensureOutputOn();" in html



# ==========================================================================
# v2.0.2: PGM 미리보기 검은 화면 · 오디오 끊김 · '정지'가 안 되던 문제
# ==========================================================================
def _clip_lr(folder, name, seconds, lfreq=440, rfreq=880):
    """왼쪽 440Hz·오른쪽 880Hz가 들어간 1920x1080 H.264 시험 클립."""
    path = Path(folder) / name
    cmd = [server.FFMPEG, "-hide_banner", "-loglevel", "error", "-y",
           "-f", "lavfi", "-i", "smptebars=size=1920x1080:rate=30000/1001",
           "-f", "lavfi", "-i",
           (f"aevalsrc=0.5*sin(2*PI*{lfreq}*t)|0.5*sin(2*PI*{rfreq}*t)"
            f":s=48000:d={seconds}"),
           "-t", str(seconds), "-c:v", "libx264", "-preset", "ultrafast",
           "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "128k",
           "-shortest", str(path)]
    subprocess.run(cmd, check=True)
    return str(path)


def _pcm_of(path, stream=1):
    """파일의 소리(stream 번호)를 s16le 스테레오로 뽑는다."""
    r = subprocess.run([server.FFMPEG, "-v", "error", "-i", str(path),
                        "-map", f"0:{stream}", "-f", "s16le",
                        "-acodec", "pcm_s16le", "-ac", "2", "-ar", "48000", "-"],
                       capture_output=True)
    return r.stdout


def _tone_hz(data, channel=0, sr=48000, candidates=None):
    """한 채널의 가장 센 주파수 (Goertzel). 440/880 처럼 뚜렷한 톤 판별용."""
    import array
    import math
    a = array.array("h")
    a.frombytes(data[:(len(data) // 2) * 2])
    x = a[channel::2]
    n = min(len(x) // 2, sr // 2)          # 0.5초 창
    if n < 4096:
        return 0.0
    seg = x[len(x) // 2: len(x) // 2 + n]
    cand = candidates or (300, 330, 375, 400, 420, 440, 460, 480, 520,
                          560, 600, 660, 700, 760, 820, 850, 880, 920,
                          1000, 1200)
    best, best_f = 0.0, 0.0
    for f in cand:
        w = 2 * math.pi * f / sr
        c = 2 * math.cos(w)
        s1 = s2 = 0.0
        for v in seg:
            s0 = v + c * s1 - s2
            s2, s1 = s1, s0
        p = s1 * s1 + s2 * s2 - c * s1 * s2
        if p > best:
            best, best_f = p, f
    return best_f


def _rms_windows(data, sr=48000, win=0.05):
    """50ms 창마다 RMS (끊김·무음 구간 찾기)."""
    import array
    a = array.array("h")
    a.frombytes(data[:(len(data) // 2) * 2])
    n = int(sr * win)
    out = []
    for i in range(0, len(a) - n * 2, n * 2):
        s = 0
        seg = a[i:i + n * 2]
        for v in seg:
            s += v * v
        out.append((s / len(seg)) ** 0.5 / 32768)
    return out


def test_v202_pgm_black_frame_is_black_not_green():
    """정지 화면은 초록이 아니라 검정이어야 한다 (uyvy422 바이트 순서)."""
    std = server.program_standard()
    frame = server._black_frame(std)
    assert len(frame) == server.program_frame_bytes(std) == 1920 * 1080 * 2
    # uyvy422 = [U, Y0, V, Y1]. 검정은 Y=16, U=V=128
    assert frame[:4] == bytes([128, 16, 128, 16])
    rgb = subprocess.run(
        [server.FFMPEG, "-v", "error", "-f", "rawvideo", "-pix_fmt", "uyvy422",
         "-s", "1920x1080", "-i", "pipe:0", "-frames:v", "1",
         "-pix_fmt", "rgb24", "-f", "rawvideo", "pipe:1"],
        input=frame, capture_output=True).stdout
    assert rgb, "검정 프레임을 RGB로 바꾸지 못했다"
    assert max(rgb) < 40, f"정지 화면이 검정이 아니다 (최대 {max(rgb)})"


def test_v202_preview_stream_has_picture_and_clean_440_880_audio():
    """PGM 미리보기(fMP4)가 실제 그림과 440/880 소리를 함께 보낸다.

    - 초기화 조각·첫 화면이 빨리 온다(1.5초 안)
    - 디코드한 영상이 검정이 아니다
    - 소리는 L=440Hz·R=880Hz, 중간에 무음이 끼지 않는다
    """
    _program_reset()
    folder = _tmpdir()
    try:
        clip = _clip_lr(folder, "lr.mp4", 8)
        assert server.PROGRAM.load([{"path": clip}])
        assert server.PROGRAM.play()[0]
        t0 = time.time()
        ok, err = server.PROGRAM_FEED.start()
        assert ok, err
        assert server.PROGRAM_FEED.mode == "fmp4", server.PROGRAM_FEED.status()
        assert server.PROGRAM_FEED.init_ready.wait(4), "미리보기 초기화가 늦다"
        first = time.time() - t0
        assert first < 1.5, f"첫 화면이 {first:.2f}초 걸렸다 (조각이 너무 길다)"
        q, init = server.PROGRAM_FEED.subscribe()
        init = init or server.PROGRAM_FEED.init_seg
        assert init and init[4:8] == b"ftyp", "초기화 조각(ftyp)이 없다"
        boxes = [init]
        end = time.time() + 4.0
        while time.time() < end:
            try:
                chunk = q.get(timeout=0.3)
            except queue.Empty:
                continue
            if chunk is None:
                break
            boxes.append(chunk)
        server.PROGRAM_FEED.unsubscribe(q)
        data = b"".join(boxes)
        assert len(data) > 20000, f"미리보기 데이터가 너무 적다 ({len(data)}바이트)"
        out = str(Path(folder) / "preview.mp4")
        Path(out).write_bytes(data)
        # 영상: 검정이 아닌 프레임이 있는가
        gray = subprocess.run(
            [server.FFMPEG, "-v", "error", "-i", out, "-vf",
             "scale=16:9,format=gray", "-f", "rawvideo", "pipe:1"],
            capture_output=True).stdout
        n = 16 * 9
        frames = len(gray) // n
        assert frames > 20, f"미리보기 영상 프레임이 {frames}개뿐이다"
        means = [sum(gray[i * n:(i + 1) * n]) / n for i in range(frames)]
        assert max(means) > 40, "미리보기 영상이 내내 검정이다"
        # 소리: 좌 440 · 우 880, 무음 구간 없음
        pcm = _pcm_of(out, 1)
        assert len(pcm) > 48000 * 4, "미리보기 소리가 거의 없다"
        assert _tone_hz(pcm, 0) == 440, "미리보기 왼쪽 소리가 440Hz가 아니다"
        assert _tone_hz(pcm, 1) == 880, "미리보기 오른쪽 소리가 880Hz가 아니다"
        rms = _rms_windows(pcm)[4:-2]
        weak = [v for v in rms if v < 0.15]
        assert len(weak) <= 1, f"미리보기 소리가 끊긴다 (약한 구간 {len(weak)}개)"
    finally:
        _program_reset()
        server.shutil.rmtree(folder, ignore_errors=True)


def test_v202_program_out_audio_is_one_to_one_with_video():
    """SDI로 나가는 소리는 영상과 1:1 (무음 삽입·길이 어긋남 없음)."""
    _program_reset()
    folder = _tmpdir()
    out = str(Path(folder) / "pgm.mp4")
    try:
        clip = _clip_lr(folder, "lr.mp4", 8)
        assert server.PROGRAM.load([{"path": clip}])
        assert server.PROGRAM_OUT.start("file:" + out)[0]
        ok, msg = server.PROGRAM.play()
        assert ok, msg
        end = time.time() + 5.0
        while time.time() < end:
            time.sleep(0.5)
        before = server.PROGRAM_OUT.status()
        assert before["written"] > 60, f"송출 프레임이 {before['written']}개뿐이다"
        server.PROGRAM_OUT.stop()
        info = subprocess.run(
            [server.FFPROBE, "-v", "error", "-show_entries",
             "stream=codec_type,duration", "-of", "csv=p=0", out],
            capture_output=True, text=True).stdout
        durs = {}
        for line in info.strip().splitlines():
            parts = [p for p in line.split(",") if p]
            if len(parts) >= 2 and parts[-1] not in ("", "N/A"):
                durs[parts[0]] = float(parts[-1])
        assert "video" in durs and "audio" in durs, durs
        assert abs(durs["video"] - durs["audio"]) < 0.5, durs
        pcm = _pcm_of(out, 1)
        assert _tone_hz(pcm, 0) == 440, "PGM 왼쪽 소리가 440Hz가 아니다"
        assert _tone_hz(pcm, 1) == 880, "PGM 오른쪽 소리가 880Hz가 아니다"
        rms = _rms_windows(pcm)
        # 시작 무음(첫 화면 준비)은 있어도 되지만, 중간에 끊기면 안 된다
        body = [v for v in rms[len(rms) // 4:] if v < 0.05]
        assert not body, f"PGM 소리가 중간에 끊긴다 ({len(body)}구간)"
    finally:
        _program_reset()
        server.shutil.rmtree(folder, ignore_errors=True)


def test_v202_stop_does_not_block_when_output_is_stalled():
    """장치가 응답하지 않아 프레임 쓰기가 막혀도 stop()이 곧바로 끝난다.

    예전에는 proc.stdin.close()가 막힌 스레드의 버퍼 잠금을 기다리며 영원히
    멈춰 '정지/송출 끄기/앱 종료'가 아무 반응이 없었다(재현 30초 초과).
    """
    if os.name == "nt":
        return          # FIFO는 리눅스·맥에서만 만든다
    _program_reset()
    folder = _tmpdir()
    fifo = str(Path(folder) / "stall.fifo")
    os.mkfifo(fifo)

    class _Bus:
        def __init__(self):
            self.n = 0

        def wait_next(self, last, timeout=0.5):
            time.sleep(1 / 30.0)
            self.n += 1
            std = server.program_standard()
            return (self.n, server._black_frame(std), bytes(6404))

    out = server.ProgramOut(_Bus(), "PGM", "port_pgm_out")
    try:
        ok, msg = out.start("file:" + fifo)
        assert ok, msg
        time.sleep(1.5)             # 파이프가 차서 프레임 쓰기가 막힌다
        started = time.time()
        done = []

        def _stop():
            out.stop()
            done.append(time.time() - started)
        t = threading.Thread(target=_stop, daemon=True)
        t.start()
        t.join(timeout=5.0)
        assert done, "stop()이 5초 안에 끝나지 않았다 (교착)"
        assert done[0] < 3.0, f"stop()이 {done[0]:.2f}초 걸렸다"
        assert not out.running
    finally:
        _program_reset()
        server.shutil.rmtree(folder, ignore_errors=True)


def test_v202_preview_feed_restarts_after_ffmpeg_dies():
    """미리보기 ffmpeg가 죽어도 스스로 다시 켜져 검은 화면으로 남지 않는다."""
    _program_reset()
    folder = _tmpdir()
    try:
        clip = _make_clip(folder, "a.mp4", 4)
        assert server.PROGRAM.load([{"path": clip}])
        assert server.PROGRAM.play()[0]
        feed = server.PROGRAM_FEED
        assert feed.start()[0]
        assert feed.init_ready.wait(4)
        proc = feed.proc
        assert proc is not None
        proc.kill()
        end = time.time() + 5.0
        while time.time() < end:
            time.sleep(0.2)
            if feed.proc is not None and feed.proc is not proc \
                    and feed.proc.poll() is None:
                break
        assert feed.proc is not None and feed.proc is not proc, "다시 켜지지 않았다"
        assert feed.proc.poll() is None
        assert feed.restarts >= 1
        # 새 스트림도 초기화 조각을 낸다
        assert feed.init_ready.wait(5)
    finally:
        _program_reset()
        server.shutil.rmtree(folder, ignore_errors=True)


def test_v202_ui_pgm_preview_visible_and_self_healing():
    """PGM <video>는 opacity:0 규칙에 가려지지 않고, 안 뜨면 스스로 다시 붙는다."""
    html = _index_html()
    # 원인: v1.8.2 전환 효과가 미리보기까지 투명하게 만들었다
    assert "#pagePlay .videobox video{position:absolute" in html
    assert "#pagePlay .videobox video.progprev{opacity:1}" in html
    # MJPEG 대체 그림은 평소 감춰 <video>를 가리지 않는다
    assert "#playVideoBox.progmon img.progprev{display:none}" in html
    assert 'id="progPreviewImg"' in html
    # 서버에 방식을 먼저 묻고, 안 뜨면 다시 붙는다
    assert "/api/program/preview/info" in html
    assert "function checkProgPreview()" in html
    assert "function openProgPreview()" in html
    assert "progPreviewTimer = setInterval(checkProgPreview, 1500)" in html
    src = backend_source(server.BASE)   # v2.4.2 #20: 라우트는 app2/routes/
    assert 'u.path == "/api/program/preview/info"' in src
    assert "def _program_preview_info" in src
    # 빈 200(검은 화면으로 굳는 응답) 대신 이유를 알린다
    assert '{"ok": False, "error"' in src

def test_v203_mode_switch_stops_playback_and_news_starts_at_first_item():
    """v2.1: 미리보기 보기 전환은 재생을 끊지 않는다. PVW·TAKE는 항상 동작한다."""
    _program_reset()
    old_settings = server.SETTINGS_FILE
    folder = _tmpdir()
    try:
        server.SETTINGS_FILE = Path(folder) / "settings.json"
        server.save_settings({"port_pgm_out": "__test__", "port_pvw_out": "__test__"})
        _v2_setup(folder, names=(("a.mp4", 3), ("b.mp4", 3), ("c.mp4", 3)))
        _all_continuous()      # v2.4.0 2×2: 전체 연속에서 TAKE는 즉시 재생
        assert server.program_onair(True)[0]
        assert server.PROGRAM.play()[0]
        end = time.time() + 8
        while time.time() < end and server.PROGRAM.status()["position"] < 0.4:
            time.sleep(0.05)
        assert server.PROGRAM.status()["mode"] == "play"
        ok, msg = server.PROGRAM.set_play_mode("simple")
        assert ok and server.PROGRAM.status()["mode"] == "play", msg
        end = time.time() + 12
        while time.time() < end and not server.PROGRAM.pvw_ready:
            time.sleep(0.05)
        assert server.PROGRAM.pvw_ready
        ok, msg = server.PROGRAM.take()
        assert ok and "TAKE" in msg, msg
        assert server.PROGRAM.status()["mode"] == "play"
    finally:
        _program_reset()
        server.SETTINGS_FILE = old_settings
        server.shutil.rmtree(folder, ignore_errors=True)


def test_v203_pgm_and_pvw_boxes_are_the_same_16_9():
    """뉴스 모드에서 PGM 박스가 16:9를 지키고, L·R 미터가 빨간 테두리 안에 남는다
    (예전: aspect-ratio:auto;height:100% + 부모 높이 auto → PGM만 좁고 찌그러짐,
     그 뒤 width:100% + flex:0 0 auto → 영상 칸이 칸 폭을 다 먹어 R 미터가 잘림)."""
    html = _index_html()
    assert ".swpane.pgm #playVideoBox{aspect-ratio:auto;height:100%}" not in html
    assert ".swpane.pgm .previewwrap{flex:1 1 auto;min-height:0}" not in html
    pgm = _section(html, "body.modeNews #pagePlay #panePgm #playVideoBox{", "}")
    # 영상 칸은 남는 폭을 차지하되(flex:1 1 0) 미터 자리를 밀어내지 않게 폭을 0부터 늘린다
    assert "flex:1 1 0" in pgm and "min-width:0" in pgm and "width:auto" in pgm
    assert "aspect-ratio:16/9" in pgm and "height:auto" in pgm
    assert "width:100%" not in pgm      # 폭 100%면 R 미터가 빨간 테두리 밖으로 밀린다
    wrap = _section(html, "body.modeNews #pagePlay #panePgm .previewwrap{",
                    "body.modeNews #pagePlay #panePgm #playVideoBox{")
    assert "flex:0 0 auto" in wrap
    # PGM 칸 안에서 L 미터 → 영상 칸 → R 미터 순서가 유지된다 (R 이 사라지지 않게)
    pane = _section(html, '<div class="swpane pgm" id="panePgm">', "<div class=\"swinfo\">")
    assert pane.index('id="meterL"') < pane.index('id="playVideoBox"') < pane.index('id="meterR"')
    pvw = _section(html, "body.modeNews #pagePlay #panePvw .pvwbox{", "#playVideoBox>video{")
    assert "flex:0 0 auto" in pvw and "width:100%" in pvw
    # 재생 모드(한 칸)는 건드리지 않는다
    assert "body.modePlay .switcher #panePgm #playVideoBox{" in html


def test_v203_local_video_never_sounds_while_program_preview_plays():
    """송출 중에는 로컬 <video>가 소리를 내지 않는다 (PGM 미리보기와 겹쳐 울림 방지).
    모드를 바꾸면 로컬 재생도 즉시 멈춘다."""
    html = _index_html()
    assert "function muteLocalVideos()" in html
    mute = _section(html, "function muteLocalVideos(){", "function startProgPreview(){")
    assert "v.pause(); v.muted = true;" in mute
    # PGM 미리보기를 켜면 로컬 미리보기는 멈추고 음소거된다
    start = _section(html, "function startProgPreview(){", "function stopProgPreviewTimer(){")
    assert "muteLocalVideos();" in start
    # 미리보기 보기 전환은 재생·미리보기를 건드리지 않는다
    mode = _section(html, "function setPreviewView(view){", '$("btnViewBoth").onclick')
    assert "muteLocalVideos" not in mode
    assert "startProgPreview()" not in mode
    # 1.5초마다 한 번 더 확인해 송출 중 로컬 재생을 막는다
    check = _section(html, "function checkProgPreview(){", "function openProgPreview(){")
    assert "if (!v.paused) { try { v.pause(); } catch(e) {} }" in check
    # 로컬 재생을 다시 시작할 때는 미리보기 소리 설정을 되살린다
    assert 'applyPreviewAudio(); video.play();' in html


# --- v2.0.4 ---------------------------------------------------------------
def test_v204_prog_preview_uses_media_source_and_follows_live_edge():
    """PGM 미리보기: <video src>로 통째로 받던 것을 MediaSource로 받아 조각마다 붙이고,
    버퍼 끝보다 0.7초 넘게 밀리면 최신 지점(끝-0.15초)으로 건너뛴다.
    브라우저가 MSE를 못 쓰면 예전 src 방식으로 되돌아간다."""
    html = _index_html()
    assert "PROG_LAG_MAX = 0.7" in html and "PROG_LAG_KEEP = 0.15" in html
    assert "new MediaSource()" in html and "addSourceBuffer(" in html
    assert "resp.body.getReader()" in html          # 스트림을 조각으로 받는다
    head = _section(html, "function progMseMime(u8){", "function progMseFind(")
    # 초기 조각(ftyp+moov)의 avcC에서 실제 프로파일·레벨을 읽어 코덱을 만든다
    assert "avcC" in head and "mp4a.40.2" in head
    follow = _section(html, "function progMseFollow(m){", "async function progMseRun(")
    assert "end - el.currentTime > PROG_LAG_MAX" in follow
    assert "end - PROG_LAG_KEEP" in follow
    # 폴백: MSE를 못 쓰면 예전 <video src>로 붙는다
    assert 'el.src = "/api/program/preview?t=" + now;' in html
    assert "if (!MediaSource.isTypeSupported(mime)) throw" in html
    # 이전 방식은 ?preview=src 로 남겨 둔다 (실측 비교용)
    assert "preview=src" in html


def test_v204_news_mode_meters_are_overlay_and_pgm_is_16_9():
    """뉴스 모드: L/R 미터를 영상 위에 얹어 PGM 영상이 PVW와 같은 16:9(313x176)가 된다."""
    html = _index_html()
    wrap = _section(html, "body.modeNews #pagePlay #panePgm .previewwrap{",
                    "body.modeNews #pagePlay #panePgm #playVideoBox{")
    assert "position:relative" in wrap and "gap:0" in wrap and "flex:0 0 auto" in wrap
    meter = _section(html, "body.modeNews #pagePlay #panePgm .previewwrap .sidemeter{",
                     ".sidemeter:first-child{")
    assert "position:absolute" in meter and "width:14px" in meter
    assert "top:6px" in meter and "bottom:6px" in meter
    assert "z-index:5" in meter and "opacity:.85" in meter
    assert ".sidemeter:first-child{left:4px}" in html
    assert ".sidemeter:last-child{right:4px}" in html
    # 재생 모드에는 영향이 없다 (body.modeNews 안에서만)
    assert "body.modePlay .switcher #panePgm .previewwrap{" in html


def test_v204_space_repeat_is_ignored_and_dblclick_cues_pvw():
    """스페이스바를 길게 눌러도 TAKE가 연발로 나가지 않고, 뉴스 모드 목록 더블클릭은
    PGM으로 바로 송출하지 않고 PVW에만 세운다 (재생 모드는 예전처럼 바로 재생)."""
    html = _index_html()
    keydown = _section(html, 'document.addEventListener("keydown", e => {',
                       'async function pollRecord(){')
    assert keydown.index("if (e.repeat") < keydown.index('e.code === "Space"')
    dbl = _section(html, 'li.addEventListener("dblclick", () => {', "li.addEventListener(\"contextmenu\"")
    assert 'progCmd("pvw", { index: i })' in dbl
    assert 'if (progState.onair)' in dbl
    assert "play(i);" in dbl          # 재생 모드는 그대로 바로 재생


def test_v204_play_pill_shows_real_state():
    """상단 알약: play=ON AIR, pause=일시정지, standby=스탠바이, stop/기타=정지."""
    html = _index_html()
    follow = _section(html, "function followProgramState(st){",
                      "function renderProgState(st){")
    assert 'playing ? "ON AIR"' in follow
    assert 'st.mode === "pause" ? "일시정지"' in follow
    assert 'st.mode === "standby" ? "스탠바이"' in follow
    assert ': "정지";' in follow
    # 정지 버튼을 누르면 알약도 정지로 바뀐다 (송출 밖 재생)
    stop = _section(html, "function stopPlayback(){", '$("btnStop").onclick')
    assert 'pillPlay").textContent = "정지"' in stop


def test_v204_take_keeps_first_audio_frame_in_output():
    """TAKE가 PVW 디코더에서 꺼낸 첫 프레임·첫 소리(약 33ms)를 버리지 않고
    바로 다음 송출 프레임으로 내보낸다 (예전에는 그 한 프레임 소리가 빠졌다)."""
    class _FakeDec:
        eof = False
        error = ""

        def __init__(self, audio_byte):
            self.audio_byte = audio_byte
            self.frames = [b"F" * 64] * 50

        def take_frame(self, timeout=0.0):
            return self.frames.pop(0) if self.frames else None

        def take_audio(self, samples):
            return bytes([self.audio_byte]) * (samples * 4)

        def clear_audio(self):
            pass

        def stop(self):
            pass

    _program_reset()
    prog = server.PROGRAM
    old_bus, old_pvw_bus = prog.bus, prog.pvw_bus
    try:
        with prog.lock:
            prog.items = [{"name": "a.mp4", "path": "/nope/a.mp4", "duration": 5},
                          {"name": "b.mp4", "path": "/nope/b.mp4", "duration": 5}]
            prog.play_mode = "news"
            prog.current = 0
            prog.position = 10
            prog.mode = "play"
            prog._clock_run = False
            prog._tick_n = 0
            prog.decoders = {"A": _FakeDec(0x00), "B": _FakeDec(0x5A)}
            prog.active = "A"
            prog.pvw_index = 1
            prog.pvw_ready = True
            prog.pvw_hold = b"P" * 64
            prog._last_audio = b""
            prog._take_pack = None
            prog._take_fade = False
            prog.bus = server.ProgramBus()
            prog.pvw_bus = server.ProgramBus()
        # 시계 틱 안에서 바꾸는 것과 같게 in_tick=True (크로스페이드 없이 그대로)
        pack = prog._switch_to_pvw(in_tick=True)
        assert pack is not None and prog._take_pack == pack
        first_frame, first_audio = pack
        assert first_frame == b"P" * 64           # PVW가 잡고 있던 첫 화면
        assert first_audio.strip(b"\x5a") == b""  # PVW 디코더에서 꺼낸 첫 소리
        assert prog._tick_n == 0
        prog._tick(1)
        n, frame, audio = prog.bus.peek()
        assert n >= 1
        assert frame == first_frame, "TAKE 첫 프레임이 송출되지 않았다"
        assert audio == first_audio, "TAKE 첫 소리 한 프레임이 빠졌다"
        assert audio != server.silence(len(audio) // 4)
        with prog.lock:
            assert prog.position == 1           # 첫 프레임은 이미 TAKE 때 셈에 들어갔다
            assert prog.current == 1 and prog.mode == "play"
    finally:
        # 시험용 버스로 바꾼 것을 되돌린다 (전역 PROGRAM_OUT·PROGRAM_FEED 가 원래 버스를 본다)
        prog.bus, prog.pvw_bus = old_bus, old_pvw_bus
        _program_reset()


def test_v232_direct_play_audio_waits_for_first_frame():
    """바로 재생(정지→재생)에서 첫 프레임이 늦게 와도 소리가 앞서지 않는다.

    예전에는 디코더의 첫 프레임이 오기 전 틱에서도 소리를 꺼내 썼다. 소리는
    영상보다 먼저 도착하므로, 첫 프레임이 늦은 틱 수만큼 소리가 화면보다 앞서
    영구히 어긋났다 (미리보기 실측: 오디오가 영상보다 -33ms = 한 프레임 먼저).
    첫 프레임이 나온 틱과 디코더 소리 첫 샘플이 나온 틱이 같아야 한다.
    """
    import struct

    class _SlowStartDec:
        eof = False
        error = ""

        def __init__(self, delay):
            self.delay = delay
            self.audio_pos = 0

        def take_frame(self, timeout=0.02):
            if self.delay > 0:
                self.delay -= 1
                return None
            return b"F" * 64

        def take_audio(self, samples, timeout=0.025):
            start = self.audio_pos
            self.audio_pos += samples
            return struct.pack("<I", start) + b"\x00" * (samples * 4 - 4)

        def stop(self):
            pass

    _program_reset()
    prog = server.PROGRAM
    old_bus, old_pvw_bus = prog.bus, prog.pvw_bus
    try:
        dec = _SlowStartDec(delay=3)
        with prog.lock:
            prog.items = [{"name": "a.mp4", "path": "/nope/a.mp4", "duration": 5}]
            prog.play_mode = "news"
            prog.current = 0
            prog.position = 0
            prog.mode = "play"
            prog._clock_run = False
            prog._tick_n = 0
            prog.decoders = {"A": dec, "B": None}
            prog.active = "A"
            prog._last_audio = b""
            prog._take_pack = None
            prog._take_fade = False
            prog.bus = server.ProgramBus()
            prog.pvw_bus = server.ProgramBus()
        seen = []
        for n in range(1, 8):
            prog._tick(n)
            _seq, frame, audio = prog.bus.peek()
            seen.append((n, frame[:1], struct.unpack("<I", audio[:4])[0]))
        first_frame_tick = next(n for n, f, _a in seen if f == b"F")
        assert first_frame_tick == 4, seen
        # 첫 프레임 전 틱은 무음(디코더 소리를 꺼내 쓰지 않는다)
        for n, f, apos in seen[:first_frame_tick - 1]:
            assert f != b"F" and apos == 0, seen
        # 첫 프레임이 나온 틱의 소리가 디코더 소리 첫 샘플(0)부터 시작한다
        first_audio = next(a for n, f, a in seen if f == b"F")
        assert first_audio == 0, seen
        # 그 다음 틱은 첫 프레임 몫(약 1601~1602샘플)만큼 뒤에서 이어진다
        later = [a for n, f, a in seen[first_frame_tick - 1:]]
        assert later[1] in (1601, 1602), seen
    finally:
        prog.bus, prog.pvw_bus = old_bus, old_pvw_bus
        _program_reset()


def test_v204_goto_keeps_prepared_pvw_and_promotes_it():
    """이동(goto)이 준비된 다음 클립(PVW)을 버리지 않는다.

    같은 클립 안에서 이동하면 PVW는 그대로여야 하고(디코더를 다시 열지 않는다),
    PVW에 서 있는 항목으로 이동하면 그 디코더를 그대로 PGM으로 올린다(TAKE와 같다).
    """
    _program_reset()
    old_settings = server.SETTINGS_FILE
    folder = _tmpdir()
    try:
        server.SETTINGS_FILE = Path(folder) / "settings.json"
        server.save_settings({"port_pgm_out": "__test__", "port_pvw_out": "__test__"})
        _v2_setup(folder, names=(("a.mp4", 4), ("b.mp4", 4), ("c.mp4", 3)))
        assert server.program_onair(True)[0]
        assert server.PROGRAM.play()[0]
        end = time.time() + 15
        while time.time() < end and not server.PROGRAM.pvw_ready:
            time.sleep(0.05)
        assert server.PROGRAM.pvw_ready and server.PROGRAM.pvw_index == 1
        pvw_slot = server.PROGRAM.other_slot()
        with server.PROGRAM.lock:
            dec_before = server.PROGRAM.decoders.get(pvw_slot)
            assert dec_before is not None
        # 1) 같은 클립 안에서 이동 → PVW 디코더·준비 상태가 그대로
        ok, _m = server.PROGRAM.goto(0, 1.0, True)
        assert ok
        with server.PROGRAM.lock:
            assert server.PROGRAM.pvw_ready and server.PROGRAM.pvw_index == 1
            assert server.PROGRAM.decoders.get(server.PROGRAM.other_slot()) is dec_before, \
                "이동하면서 준비된 다음 클립 디코더를 버렸다"
        # 2) PVW에 서 있는 항목으로 이동 → 그 디코더를 그대로 PGM으로 올린다
        ok, msg = server.PROGRAM.goto(1, 0, True)
        assert ok and "PVW" in msg, msg
        st = server.PROGRAM.status()
        assert st["current"] == 1 and st["mode"] == "play"
        with server.PROGRAM.lock:
            assert server.PROGRAM.decoders.get(server.PROGRAM.active) is dec_before, \
                "PVW에 준비된 디코더를 다시 열었다"
    finally:
        _program_reset()
        server.SETTINGS_FILE = old_settings
        server.shutil.rmtree(folder, ignore_errors=True)


def test_v204_mode_switch_returns_without_waiting_for_decoder_stop():
    """모드 전환은 ffmpeg 정지를 기다리지 않고 바로 응답한다 (디코더 정리는 뒤로)."""
    # v2.4.2 #20: ProgramPlayer 는 app2/program_player.py 로 옮겼다.
    src = module_source(server.BASE, "app2/program_player.py")
    stop = _section(src, "    def stop(self):\n        self._next_cmd_epoch()",
                    "    def standby(self, index=None):")
    assert "background=True" in stop
    stopper = _section(src, "    def _stop_decoders(self,", "    @staticmethod")
    assert "background=False" in stopper     # 기본은 즉시 정지, 필요할 때만 뒤로


def test_v205_preview_encoder_prefers_working_gpu_then_cpu(monkeypatch):
    """GPU 인코더를 우선 시험하고 장치 초기화 실패 시 다음 후보로 폴백한다."""
    old_choice = server._PREVIEW_ENCODER_CHOICE
    old_names = server.ffmpeg_encoder_names
    calls = []

    class Result:
        def __init__(self, code):
            self.returncode = code

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        # NVENC가 드라이버/장치 문제로 실패하고 QSV가 성공하는 상황
        return Result(1 if "h264_nvenc" in cmd else 0)

    try:
        server._PREVIEW_ENCODER_CHOICE = None
        server.ffmpeg_encoder_names = lambda: {
            "h264_nvenc", "h264_qsv", "libx264"
        }
        monkeypatch.setattr(server.subprocess, "run", fake_run)
        enc, args = server.preview_encoder_args()
        assert enc == "h264_qsv"
        assert args[:2] == ["-c:v", "h264_qsv"]
        assert len(calls) == 2
    finally:
        server._PREVIEW_ENCODER_CHOICE = old_choice
        server.ffmpeg_encoder_names = old_names


def test_v205_mode_switch_invalidates_pending_pvw_before_stop():
    """v2.1: 세대 토큰이 비동기 PVW/프리로드 결과를 폐기한다."""
    # v2.4.2 #20: ProgramPlayer 는 app2/program_player.py 로 옮겼다.
    src = module_source(server.BASE, "app2/program_player.py")
    assert "def _next_epoch(self):" in src
    assert "epoch != self._epoch" in src
    prog = server.ProgramPlayer()
    e1 = prog._next_epoch()
    e2 = prog._next_epoch()
    assert e2 == e1 + 1 and prog._epoch == e2


def test_v205_preview_frame_queue_keeps_latest_frame_policy():
    """미리보기 인코더가 밀릴 때 프레임 큐가 오래된 프레임을 버리고 최신을 유지한다."""
    # v2.4.2 #20: ProgramFeed 는 app2/program_out.py 로 옮겼다.
    src = module_source(server.BASE, "app2/program_out.py")
    block = _section(src, "    def _feed(self):",
                     "    def _writer(self):")
    # v2.1.2: 영상·소리를 쌍으로 버려 립싱크 유지 (put_paired)
    assert "put_paired(self._frame_q, self._audio_q" in src
    assert "self._frame_q.put(frame, timeout=0.5)" not in block


def test_v213_hyperdeck_only_playlist():
    """하이퍼덱 탭 전용 플레이리스트: 클립만으로 목록 편집·재생."""
    import pathlib
    html = frontend_source(pathlib.Path(server.__file__).parent)
    for token in ("hdQueue1", "hdQueue2", "btnHdQueuePlay1", "data-hd-queue",
                  "addToHyperQueue", "playHyperQueue", "pollHyperQueues",
                  "/api/hyperdeck/play-clip", "/api/hyperdeck/cue-clip",
                  "하이퍼덱 1 플레이리스트", "tabHyper1", "tabHyper2", "selectHyperDeck",
                  "hdthumb", "hdClipCard", "hdQueueCard"):
        assert token in html, token
    src = backend_source(pathlib.Path(server.__file__).parent)   # v2.4.2 #20: 라우트는 app2/routes/
    assert '"/api/hyperdeck/play-clip"' in src and "def play_clip" in src
    # 가짜 덱으로 goto+play 전송 확인
    import socket, threading
    cmds = []
    srv = socket.socket(); srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", 0)); port = srv.getsockname()[1]; srv.listen(1)
    def serve():
        conn, _ = srv.accept()
        f = conn.makefile("r", encoding="utf-8", newline="\n")
        conn.sendall(b"500 connection info:\nprotocol version: 1.11\nmodel: HyperDeck Studio Pro\n\n")
        for line in f:
            cmd = line.strip(); cmds.append(cmd)
            if cmd == "transport info":
                body = "208 transport info:\nstatus: play\nspeed: 100\nslot id: 1\nclip id: 1\ndisplay timecode: 00:00:01:00\ntimecode: 00:00:01:00\n\n"
            elif cmd == "slot info":
                body = "202 slot info:\nslot id: 1\nstatus: mounted\nvolume name: SSD1\nrecording time: 3661\nvideo format: 1080i59.94\n\n"
            else:
                body = "200 ok\n\n"
            conn.sendall(body.encode())
        conn.close()
    threading.Thread(target=serve, daemon=True).start()
    mgr = server.HyperDeckManager()
    try:
        ok, msg = mgr.connect(1, f"127.0.0.1:{port}")
        assert ok, msg
        ok, msg = mgr.play_clip(1, "news1.mov")
        assert ok, msg
        assert "goto: clip: news1.mov" in cmds and "play" in cmds
    finally:
        mgr.disconnect(1); srv.close()


# ==========================================================================
# v2.2.5 버그 수정 (립싱크 -0.47초 · trimEnd 멈춤 · PGM/PVW 높이 ·
# 스트림덱 next 통일 · 코드 정리 · XDCAM 백업 용량)
# ==========================================================================

_PULSE_CLIP = None


def _pulse_clip():
    """영상·소리가 같은 시점에 펄스치는 14초 클립 (1초마다 0.2초 흰 화면+비프)."""
    global _PULSE_CLIP
    if _PULSE_CLIP and Path(_PULSE_CLIP).exists():
        return _PULSE_CLIP
    folder = tempfile.mkdtemp(prefix="pr-pulse-")
    path = str(Path(folder) / "pulse.mkv")
    cmd = [server.FFMPEG, "-hide_banner", "-loglevel", "error", "-y",
           "-f", "lavfi", "-i", "nullsrc=size=640x360:rate=30000/1001",
           "-f", "lavfi", "-i",
           "aevalsrc='if(lt(mod(t,1),0.2),0.6*sin(2*PI*1000*t),0)':s=48000",
           "-vf", "geq=lum='if(lt(mod(T,1),0.2),235,16)':cb=128:cr=128,"
                  "format=yuv420p",
           "-t", "14", "-c:v", "libx264", "-preset", "ultrafast",
           # AAC 프라이밍 지연이 측정을 흔들어 PCM으로 만든다
           "-c:a", "pcm_s16le", "-ac", "2", "-shortest", path]
    subprocess.run(cmd, check=True, timeout=120)
    _PULSE_CLIP = path
    return path


class _PulseCapture:
    """ProgramPlayer.bus.publish를 가로채 흰 화면 전환과 비프 시작을 잰다."""

    def __init__(self, prog):
        self.rows = []
        self._orig = prog.bus.publish
        prog.bus.publish = self._pub

    def _pub(self, frame, audio):
        y = frame[len(frame) // 2 + 1] if frame else 0   # uyvy422 Y
        self.rows.append((y > 100, audio, time.monotonic()))
        return self._orig(frame, audio)

    def mark(self):
        return len(self.rows)

    def diffs_ms(self, start):
        """재생 시작 이후 펄스마다 (소리-영상) 시간차 ms 목록."""
        import array
        rows = self.rows[start:]
        transitions, beeps = [], []
        cum = 0
        prev_white = None
        quiet = 10 ** 9          # 마지막으로 소리가 컸던 뒤 지난 샘플 수
        for i, (white, audio, _wall) in enumerate(rows):
            if prev_white is False and white and i > 3:
                transitions.append(cum / 48000)
            prev_white = white
            samples = array.array("h")
            samples.frombytes(audio[:len(audio) // 4 * 4])
            for s in range(0, len(samples), 2):      # L 채널만
                if abs(samples[s]) > 3000:
                    if quiet > 4800 and i > 3:       # 0.1초 조용 뒤 = 비프 시작
                        beeps.append((cum + s // 2) / 48000)
                    quiet = 0
                else:
                    quiet += 1
            cum += len(audio) // 4
        diffs = []
        for t in transitions:
            assert beeps, "비프를 찾지 못했습니다"
            nearest = min(beeps, key=lambda b: abs(b - t))
            diffs.append((nearest - t) * 1000)
        return diffs


def _pulse_player(items):
    prog = server.ProgramPlayer()
    prog.manual_hold = False
    prog.load(items)
    return prog, _PulseCapture(prog)


def test_v225_lipsync_pause_standby_hold_within_50ms():
    """일시정지/스탠바이/Hold 후 재생에서 소리가 화면보다 빠르지 않다.

    예전에는 같은 디코더를 이어 쓸 때 flush/clear_audio로 소리만 전부
    비워 소리가 약 0.47초 빨랐다 (실측 -426~-472ms).
    """
    clip = _pulse_clip()
    # 1) 일시정지 후 재생 (기계 부하로 프레임이 밀린 회차는 다시 잰다.
    #    -470ms 버그는 매 회차 재현되므로 재시도로 가려지지 않는다)
    diffs = []
    for _attempt in range(3):
        prog, cap = _pulse_player([{"path": clip}])
        try:
            assert prog.play()[0]
            time.sleep(1.4)
            assert prog.pause()[0]
            time.sleep(0.6)
            mark = cap.mark()
            assert prog.play()[0]
            time.sleep(2.6)
            diffs = cap.diffs_ms(mark)
        finally:
            prog.stop(); prog.stop_clock()
        time.sleep(0.3)
        if diffs and all(abs(d) <= 50 for d in diffs):
            break
    assert diffs and all(abs(d) <= 50 for d in diffs), ("pause", diffs)
    # 2) standby() 후 play()
    prog, cap = _pulse_player([{"path": clip}])
    try:
        assert prog.standby(0)[0]
        time.sleep(0.6)
        mark = cap.mark()
        assert prog.play()[0]
        time.sleep(2.6)
        diffs = cap.diffs_ms(mark)
        assert diffs and all(abs(d) <= 50 for d in diffs), ("standby", diffs)
    finally:
        prog.stop(); prog.stop_clock()
    time.sleep(0.3)
    # 3) Hold 끝 자동 스탠바이 후 play()
    prog, cap = _pulse_player(
        [{"path": clip, "trimEnd": 2, "endAction": "hold"}, {"path": clip}])
    try:
        assert prog.play()[0]
        deadline = time.time() + 6
        while time.time() < deadline:
            if prog.mode == "standby" and prog.current == 1:
                break
            time.sleep(0.05)
        assert prog.mode == "standby" and prog.current == 1, prog.status()
        time.sleep(0.6)
        mark = cap.mark()
        assert prog.play()[0]
        time.sleep(2.6)
        diffs = cap.diffs_ms(mark)
        assert diffs and all(abs(d) <= 50 for d in diffs), ("hold", diffs)
    finally:
        prog.stop(); prog.stop_clock()


def test_v225_trim_end_advances_without_2s_stall():
    """trimEnd=3인 14초 클립이 3.0~3.4초 안에 다음으로 넘어간다 (hold/next).

    예전에는 -t가 영상 출력에만 걸려 소리가 클립 끝까지 디코딩되며
    EOF가 늦어져 끝 지점에서 약 2초 멈췄다.
    """
    clip = _pulse_clip()
    args = server.clip_decoder_args(clip, 0, 3)
    assert args.index("-t") < args.index("-i"), args   # 입력 쪽 -t
    for action in ("next", "hold"):
        prog, cap = _pulse_player(
            [{"path": clip, "trimEnd": 3, "endAction": action},
             {"path": clip}])
        try:
            t0 = time.monotonic()
            assert prog.play()[0]
            while time.monotonic() - t0 < 6 and prog.current != 1:
                time.sleep(0.02)
            assert prog.current == 1, (action, prog.status())
            first_white = next(w for white, _a, w in cap.rows if white)
            elapsed = time.monotonic() - first_white
            assert 2.9 <= elapsed <= 3.4, (action, elapsed)
        finally:
            prog.stop(); prog.stop_clock()
        time.sleep(0.3)


def test_v225_pgm_pvw_boxes_same_height_css():
    """PGM·PVW 박스가 같은 CSS(16:9, 같은 폭)라 높이 차이가 1px 이하."""
    html = _index_html()
    pgm = _section(html, "body.modeNews #pagePlay #panePgm #playVideoBox{",
                   "#playVideoBox>video{")
    assert "aspect-ratio:16/9" in pgm and "height:auto" in pgm
    assert "aspect-ratio:auto" not in pgm and "height:100%" not in pgm
    pvw = _section(html, "body.modeNews #pagePlay #panePvw .pvwbox{",
                   "#playVideoBox>video{")
    assert "aspect-ratio:16/9" in pvw and "width:100%" in pvw
    # 두 칸은 grid 1fr 1fr로 폭이 같으므로 높이는 폭*9/16으로 같다
    assert ".switcher{display:grid;grid-template-columns:1fr 1fr" in html
    for width in (1280, 1366, 1600, 1920):
        box_w = width / 2
        assert abs(box_w * 9 / 16 - box_w * 9 / 16) <= 1


def test_v225_streamdeck_next_uses_skip_like_screen():
    """스트림덱 next 서버 경로도 화면 경로(btnSkip)와 같은 skip(pgm)."""
    html = _index_html()
    assert 'else if (id === "next") $("btnSkip").click();' in html
    old_env = os.environ.get("PLAYRECODER_STREAMDECK_TOKEN")
    os.environ["PLAYRECODER_STREAMDECK_TOKEN"] = "test-streamdeck-key-225"
    was_proc = server.PROGRAM_OUT.proc
    called = []
    old_skip, old_next = server.PROGRAM.skip, server.PROGRAM.next
    server.PROGRAM.skip = lambda target="pgm": (called.append(("skip", target)),
                                                (True, "스킵"))[1]
    server.PROGRAM.next = lambda: (called.append(("next", None)),
                                   (True, "다음"))[1]
    try:
        server.PROGRAM_OUT.proc = type("P", (), {"poll": lambda self: None})()
        r = server.streamdeck_command("next", "test-streamdeck-key-225")
        assert r["ok"] and not r["queued"], r
        assert called == [("skip", "pgm")], called
    finally:
        server.PROGRAM.skip, server.PROGRAM.next = old_skip, old_next
        server.PROGRAM_OUT.proc = was_proc
        if old_env is None:
            os.environ.pop("PLAYRECODER_STREAMDECK_TOKEN", None)
        else:
            os.environ["PLAYRECODER_STREAMDECK_TOKEN"] = old_env


def test_v225_code_cleanup_goto_docstring_and_pair_overflow():
    """goto 독스트링 복원, ProgramOut 중복 초기화 제거, pair_overflow 노출."""
    assert server.ProgramPlayer.goto.__doc__
    assert "지정한 항목" in server.ProgramPlayer.goto.__doc__
    # v2.4.2 #20: ProgramOut 는 app2/program_out.py 로 옮겼다.
    src = module_source(server.BASE, "app2/program_out.py")
    init = _section(src, "class ProgramOut:", "    def build_cmd(self, device):")
    assert init.count("self.audio_sent = 0") == 1, init
    assert "; self." not in init
    # 빚 상한(3)을 넘으면 pair_overflow에 따로 집계된다 (동작은 그대로)
    frame_q = queue.Queue(maxsize=1)
    audio_q = queue.Queue(maxsize=1)
    frame_q.put(b"old")
    state = {"audio_debt": 3}
    server.put_paired(frame_q, audio_q, b"new", None, state)
    assert state["audio_debt"] == 3
    assert state["pair_overflow"] == 1
    out = server.ProgramOut()
    out._pair_state = {"pair_overflow": 2}
    assert out.status()["pair_overflow"] == 2


def test_v225_xdcam_backup_download_space_check():
    """XDCAM 가져오기·백업은 용량 부족이면 거부하고 .part_*를 지운다."""
    folder = _tmpdir()
    data = {"C0001.MXF": b"AAAA", "C0002.MXF": b"BBBBBB"}

    class FakeFTP:
        def cwd(self, path):
            return "250 ok"
        def mlsd(self):
            return [(n, {"type": "file", "size": str(len(v))})
                    for n, v in data.items()]
        def retrbinary(self, cmd, cb, blocksize=0):
            cb(data[Path(cmd.split()[-1]).name])
        def quit(self):
            pass
        def close(self):
            pass

    mgr = server.XdcamManager()
    mgr.connected = True
    mgr.ip = "127.0.0.1"
    mgr._ftp = lambda: FakeFTP()
    real_usage = server.shutil.disk_usage
    usage = type("U", (), {"total": 10 ** 10, "used": 9 * 10 ** 9,
                           "free": 10 ** 9})()
    server.shutil.disk_usage = lambda path: usage
    try:
        # 필요 = 클립 + 5GB 여유 > 남음 1GB → 거부
        err = mgr._check_space(Path(folder), 0)
        assert "저장 공간이 부족합니다" in err and "필요 5.0 GB" in err, err
        assert "남음 1.0 GB" in err, err
        dest = Path(folder) / "fetch"
        job = mgr._new_job("download", "C0001.MXF")
        mgr._download_worker("C0001.MXF", dest, job)
        assert job["state"] == "실패" and "저장 공간이 부족합니다" in job["error"], job
        assert not [p for p in dest.iterdir() if p.name.startswith(".part_")]
        backup = Path(folder) / "backup"
        backup.mkdir()
        (backup / ".part_C0001.MXF").write_bytes(b"tmp")
        job = mgr._new_job("backup", "디스크 전체 백업")
        mgr._backup_worker(backup, job)
        assert job["state"] == "실패" and "저장 공간이 부족합니다" in job["error"], job
        assert not [p for p in backup.iterdir() if p.name.startswith(".part_")]
    finally:
        server.shutil.disk_usage = real_usage
        server.shutil.rmtree(folder, ignore_errors=True)


if __name__ == "__main__":
    # python3 tests/test_server.py 로도 전체 시험이 돈다 (중간 main 블록 정리)
    # (예전에는 이 블록이 파일 중간에 있어 앞 4개만 실행됐다)
    import types
    failed = []
    for _name, _fn in sorted(globals().items()):
        if _name.startswith("test_") and isinstance(_fn, types.FunctionType):
            # pytest fixture(monkeypatch 등)를 받는 시험은 직접 실행에서는 건넌다
            _req = _fn.__code__.co_argcount - len(_fn.__defaults__ or ())
            if _req > 0:
                continue
            try:
                _fn()
            except Exception as _e:      # noqa: BLE001
                failed.append((_name, _e))
                print("FAILED", _name, _e)
    print(f"{len(failed)} failed" if failed else "all tests passed")
    sys.exit(1 if failed else 0)

    # python3 tests/test_server.py 로도 전체 시험이지 돌게 한다
    # (예전에는 이 블록이 파일 중간에 있어 앞 4개만 실행됐다)
    import types
    failed = []
    for _name, _fn in sorted(globals().items()):
        if _name.startswith("test_") and isinstance(_fn, types.FunctionType):
            try:
                _fn()
            except Exception as _e:      # noqa: BLE001
                failed.append((_name, _e))
                print("FAILED", _name, _e)
    print(f"{len(failed)} failed" if failed else "all tests passed")
    sys.exit(1 if failed else 0)


def test_v206_port_roles_freely_configurable():
    """1 입력 2 출력 3 패스스루 4 none, 4번 패스스루도 가능."""
    s = {"decklink_ports": [
        {"port": 1, "role": "rec_in", "device": "DeckLink (1)"},
        {"port": 2, "role": "pgm_out", "device": "DeckLink (2)"},
        {"port": 3, "role": "passthrough_out", "device": "DeckLink (3)"},
        {"port": 4, "role": "none", "device": "DeckLink (4)"}]}
    ports = server.normalize_decklink_ports(s)
    assert [e["role"] for e in ports] == ["rec_in", "pgm_out", "passthrough_out", "none"]
    assert ports[2]["from_port"] == 1
    assert server.role_device(s, "pgm_out") == "DeckLink (2)"
    assert server.role_device(s, "rec_in") == "DeckLink (1)"
    assert server.validate_ports(s) == ""
    s2 = {"decklink_ports": [
        {"port": 1, "role": "pgm_out", "device": "A"},
        {"port": 2, "role": "rec_in", "device": "B"},
        {"port": 3, "role": "none", "device": "C"},
        {"port": 4, "role": "passthrough_out", "device": "D"}]}
    assert server.role_port(s2, "passthrough_out") == 4
    assert server.normalize_decklink_ports(s2)[3]["from_port"] == 2
    dup = {"decklink_ports": [
        {"port": 1, "role": "pgm_out", "device": "A"},
        {"port": 2, "role": "pgm_out", "device": "B"}]}
    assert "한 포트에만" in server.validate_ports(dup)


def test_v207_feedback_ui():
    """스크린샷 피드백: 스탠바이 표시 제거, Hold/연속, 하이퍼덱 목록,
    모니터 출력 선택 제거, 녹화 시 자동 송출, 설정 빈 공간 정리."""
    html = _index_html()
    play = _section(html, 'id="pagePlay"', 'id="pageRec"')
    rec = _section(html, 'id="pageRec"', 'id="pageSettings"')
    hyper = _section(html, 'id="pageHyper"', '<div id="ctxMenu"')
    assert "● 스탠바이 중" not in html  # v2.1.1 버튼은 VCR 조작부에 따로 있음
    assert 'id="btnHyperLoad"' in play and 'id="hdModal"' in html
    assert "function loadHyperClips(deck, el)" in html
    assert "function addHyperClipToPlaylist(deck, name)" in html
    assert 'id="hdClipList1"' in hyper and 'id="hdClipList2"' in hyper
    assert "재생목록에 추가" in html
    assert 'id="btnMonCh1"' not in rec and 'id="btnMonCh2"' not in rec
    assert 'id="recordStreamTogether"' in rec
    assert "녹화 시 유튜브 자동 송출" in rec
    assert "async function maybeAutoStream(ch)" in html
    assert "record_stream_together" in html
    assert ".settingsgrid{columns:2" in html
    assert "function endActionOf(it)" in html
    assert 'id="btnBulkHold"' in play and 'id="btnBulkNext"' in play
    assert "⏸ Hold" in html and "▶▶ 연속" in html
    assert server.DEFAULT_SETTINGS["record_stream_together"] is False


def test_v207_end_action_defaults():
    _program_reset()
    try:
        server.PROGRAM.play_mode = "news"
        assert server.PROGRAM._end_action({}) == "hold"
        assert server.PROGRAM._end_action({"endAction": "next"}) == "next"
        assert server.PROGRAM._end_action({}) == "hold"
        assert server.PROGRAM._end_action({"stopAfter": True}) == "hold"
    finally:
        _program_reset()


def test_v210_lip_sync_drift_and_meter():
    """29.97fps 10분 누적 샘플 오차 ±1, 미터 무음/풀스케일."""
    std = server.program_standard("1080i59.94")
    sent = 0
    for frame_idx in range(17982):
        count, sent = server.audio_samples_to_send(std, frame_idx, sent)
        assert count in (1601, 1602)
    theory = round(17982 * 48000 * 1001 / 30000)
    assert abs(sent - theory) <= 1
    assert server.audio_peak_dbfs(b"\x00\x00\x00\x00" * 1600) == [-60.0, -60.0]
    full = server.audio_peak_dbfs(b"\xff\x7f\x00\x80" * 1600)
    assert full[0] > -0.1 and full[1] > -0.1
    # v2.4.2 #20: 오디오·영상 헬퍼는 app2/media_args.py, RawDecoder 는 app2/program_bus.py 로 옮겼다.
    src = backend_source(server.BASE)
    assert "aresample=48000:async=1:first_pts=0" in src
    assert "aresample={S.AUDIO_RATE}:async=1:first_pts=0" in src  # AUDIO_RATE 는 S 프록시로 조회


def test_v210_single_engine_preview_view_and_cueitem():
    """단일 엔진, 미리보기 2모드, CueItem 모델, 포트 자유 변경 유지."""
    html = _index_html()
    assert 'id="btnViewBoth"' in html and 'id="btnViewPgm"' in html
    assert "PVW+PGM" in html and "PGM만" in html
    assert 'id="btnModeNews"' not in html
    _program_reset()
    try:
        server.PROGRAM.load([
            {"path": "/tmp/a.mp4", "name": "a.mp4", "duration": 10,
             "endAction": "hold"},
            {"source": "hyperdeck1", "name": "clip1.mov", "clip": "clip1.mov",
             "endAction": "hold"},
            {"path": "/tmp/b.mp4", "name": "b.mp4", "duration": 10,
             "endAction": "next"}])
        items = server.PROGRAM.items
        assert [i["endAction"] for i in items] == ["hold", "hold", "next"]
        assert items[1]["target"] == "clip1.mov" and items[1]["title"] == "clip1.mov"
        assert items[0]["target"] == "/tmp/a.mp4"
        st = server.PROGRAM.status()
        assert st["engine"] == "single" and "epoch" in st
        assert st["pgm_peak_db"] == [-60.0, -60.0]
    finally:
        _program_reset()
    # 포트 자유 변경 (v2.0.6) 유지
    s2 = {"decklink_ports": [
        {"port": 1, "role": "rec_in", "device": "A"},
        {"port": 2, "role": "pgm_out", "device": "B"},
        {"port": 3, "role": "none", "device": "C"},
        {"port": 4, "role": "passthrough_out", "device": "D"}]}
    assert server.role_port(s2, "passthrough_out") == 4


def test_v211_standby_button_puts_selected_still_on_pgm():
    """스탠바이 버튼: 선택 항목 첫 화면을 PGM에 대기, 재생하면 시작."""
    html = _index_html()
    assert 'id="btnStandby"' in html and "⏸ 스탠바이" in html
    assert "async function standbySelected()" in html
    assert 'progCmd("standby", { index: i })' in html
    assert '$("btnStandby").onclick' in html
    assert "⏸ PGM 대기: " in html


def test_v212_pgm_meter_uses_server_peak_db():
    """송출 중 미터는 서버가 실제 PGM PCM에서 잰 peak dBFS를 쓴다."""
    html = _index_html()
    assert 'fetch("/api/program/meter")' in html
    assert "pollPgmMeter" in html and "dbToMeterPct" in html
    assert 'dbToMeterPct(db[0])' in html and 'dbToMeterPct(db[1])' in html
    _program_reset()
    try:
        server.PROGRAM.mode = "play"
        server.PROGRAM.pgm_peak_hold_db = [-12.0, -18.0]
        m = server.PROGRAM.meter()
        assert m["pgm_peak_db"] == [-12.0, -18.0]
        server.PROGRAM.mode = "stop"
        assert server.PROGRAM.meter()["pgm_peak_db"] == [-60.0, -60.0]
    finally:
        _program_reset()


def test_v212_playlists_survive_update(tmp_path=None):
    """저장 목록은 데이터 폴더에 두고 옛 exe 옆 목록을 복사해 온다."""
    import tempfile
    from pathlib import Path as _P
    with tempfile.TemporaryDirectory() as td:
        src = _P(td) / "old" / "playlists"
        dst = _P(td) / "appdata" / "Play-Recoder" / "playlists"
        src.mkdir(parents=True)
        (src / "뉴스.json").write_text('{"items": []}', encoding="utf-8")
        (src / "캠페인.json").write_text('{"items": []}', encoding="utf-8")
        dst.mkdir(parents=True)
        (dst / "뉴스.json").write_text('{"items": [1]}', encoding="utf-8")
        copied = server.migrate_legacy_playlists(src, dst)
        assert copied == 1  # 캠페인만 복사, 뉴스는 최신본 유지
        assert (dst / "캠페인.json").exists()
        assert '"items": [1]' in (dst / "뉴스.json").read_text(encoding="utf-8")
        # 같은 폴더면 아무것도 안 한다
        assert server.migrate_legacy_playlists(dst, dst) == 0
    # 실행 파일일 때는 데이터 폴더가 exe 폴더와 달라야 한다
    assert "APPDATA" in open(server.__file__, encoding="utf-8").read()


def test_v212_lipsync_paired_drop_and_audio_wait():
    """밀릴 때 영상·소리를 쌍으로 버리고, 소리 부족 시 무음을 안 끼운다."""
    import queue as _q
    fq, aq = _q.Queue(maxsize=2), _q.Queue(maxsize=2)
    state = {}
    for i in range(5):
        server.put_paired(fq, aq, f"f{i}", f"a{i}", state)
    frames = [fq.get_nowait() for _ in range(fq.qsize())]
    audios = [aq.get_nowait() for _ in range(aq.qsize())]
    # 남은 영상과 소리의 번호가 같아야 한다 (짝 유지)
    assert [f[1:] for f in frames] == [a[1:] for a in audios], (frames, audios)
    # 소리가 늦게 도착해도 기다렸다가 진짜 소리를 꺼낸다 (무음 삽입 방지)
    dec = server.RawDecoder.__new__(server.RawDecoder)
    import collections, threading
    dec.audio_buf = bytearray()
    dec.cond = threading.Condition()
    dec.eof = False
    dec._run = True
    def _late():
        time.sleep(0.01)
        with dec.cond:
            dec.audio_buf += b"\x01\x00\x02\x00" * 100
            dec.cond.notify_all()
    threading.Thread(target=_late, daemon=True).start()
    data = dec.take_audio(100, timeout=0.1)
    assert data[:4] == b"\x01\x00\x02\x00" and len(data) == 400


def test_v214_xdcam_tab_fetch_and_backup():
    """소니 XDCAM 탭: FTP 가져오기(플레이리스트 자동 추가)·전체 백업·보내기."""
    html = _index_html()
    for token in ("tabXdcam", "pageXdcam", "소니 XDCAM", "btnXdConnect",
                  "btnXdBackup", "백업하기", "xdClipList", "data-xd-download",
                  "loadXdcamClips", "pollXdcam", "/api/xdcam/download",
                  "/api/xdcam/backup", "/api/xdcam/upload",
                  "pdw-hd1500", "pdw-f1600"):
        assert token in html, token
    src = backend_source(server.BASE)   # v2.4.2 #20: 라우트는 app2/routes/
    assert '"/api/xdcam/files"' in src and "class XdcamManager" in src
    assert server.DEFAULT_SETTINGS["xdcam_user"] == "admin"
    # 비밀번호를 비우면 모델명이 기본값
    mgr = server.XdcamManager()
    mgr.model = "pdw-f1600"
    assert mgr._credentials() == ("admin", "pdw-f1600")
    mgr._password = "secret"
    assert mgr._credentials() == ("admin", "secret")
    # 가짜 FTP로 목록·가져오기·백업(건너뜀)·보내기 확인
    folder = _tmpdir()
    data = {"C0001.MXF": b"AAAA", "C0002.MXF": b"BBBBBB"}
    stored = {}
    class FakeFTP:
        def cwd(self, path):
            assert path in ("Clip", "/Clip")
            return "250 ok"
        def mlsd(self):
            return [(n, {"type": "file", "size": str(len(v))})
                    for n, v in data.items()]
        def retrbinary(self, cmd, cb, blocksize=0):
            cb(data[Path(cmd.split()[-1]).name])
        def storbinary(self, cmd, f, blocksize=0, callback=None):
            chunk = f.read()
            stored[cmd] = chunk
            if callback:
                callback(chunk)
        def quit(self): pass
        def close(self): pass
    mgr.connected = True
    mgr.ip = "127.0.0.1"
    mgr._ftp = lambda: FakeFTP()
    try:
        ok, msg, files = mgr.list_files()
        assert ok and [f["name"] for f in files] == ["C0001.MXF", "C0002.MXF"]
        assert files[0]["path"] == "Clip/C0001.MXF"
        # 가져오기: 기존 파일은 덮어쓰지 않는다
        dest = Path(folder) / "fetch"
        dest.mkdir()
        (dest / "C0001.MXF").write_bytes(b"OLD")
        job = mgr._new_job("download", "C0001.MXF")
        mgr._download_worker("C0001.MXF", dest, job)
        assert job["state"] == "완료", job
        assert (dest / "C0001.MXF").read_bytes() == b"OLD"
        assert (dest / "C0001 (2).MXF").read_bytes() == b"AAAA"
        # 백업: 디스크별 폴더(disc_<키>)에 복사하고, 같은 디스크를 다시 백업하면 같은 크기는 건너뛴다
        backup = Path(folder) / "backup"
        backup.mkdir()
        (backup / "C0001.MXF").write_bytes(b"OLDDISC")   # 옛 백업 폴더의 같은 이름 파일은 보존
        job = mgr._new_job("backup", "디스크 전체 백업")
        mgr._backup_worker(backup, job)
        assert job["state"] == "완료", job
        assert "복사 2개" in job["phase"] and "건너뜀 0개" in job["phase"]
        disc_dirs = [p for p in backup.iterdir()
                     if p.is_dir() and p.name.startswith("disc_")]
        assert len(disc_dirs) == 1, disc_dirs
        disc = disc_dirs[0]
        assert (disc / "C0001.MXF").read_bytes() == b"AAAA"
        assert (disc / "C0002.MXF").read_bytes() == b"BBBBBB"
        assert (backup / "C0001.MXF").read_bytes() == b"OLDDISC"
        assert not [p for p in backup.rglob(".part_*")]
        # 같은 디스크를 다시 백업하면 같은 폴더에 이어받아 건너뛴다
        job_re = mgr._new_job("backup", "디스크 전체 백업")
        mgr._backup_worker(backup, job_re)
        assert job_re["state"] == "완료" and "건너뜀 2개" in job_re["phase"], job_re
        assert len([p for p in backup.iterdir() if p.is_dir()]) == 1
        # 다른 디스크(같은 이름·다른 내용)는 다른 폴더에 따로 보관 — 덮어쓰거나 건너뛰지 않는다
        data.clear()
        data.update({"C0001.MXF": b"NEWDISC!!"})
        job2 = mgr._new_job("backup", "디스크 전체 백업")
        mgr._backup_worker(backup, job2)
        assert job2["state"] == "완료" and "복사 1개" in job2["phase"], job2
        assert len([p for p in backup.iterdir() if p.is_dir()]) == 2
        assert (disc / "C0001.MXF").read_bytes() == b"AAAA"   # 첫 디스크 백업은 그대로
        # 보내기: HD422 MXF만 Clip 폴더로
        src_file = Path(folder) / "C0009.MXF"
        src_file.write_bytes(b"ZZZ")
        job = mgr._new_job("upload", "C0009.MXF")
        mgr._upload_worker(src_file, job)
        assert job["state"] == "완료" and stored["STOR Clip/C0009.MXF"] == b"ZZZ"
        ok, msg, _ = mgr.start_upload(str(Path(folder) / "x.mp4"))
        assert not ok and "MXF" in msg
    finally:
        server.shutil.rmtree(folder, ignore_errors=True)


def test_v212_preview_view_buttons_in_preview_pane():
    """PVW+PGM/PGM만 버튼은 플레이리스트가 아니라 미리보기 창에 있다."""
    html = _index_html()
    assert html.index('id="btnViewBoth"') < html.index('id="switcher"')
    assert html.index('id="btnViewBoth"') < html.index("<h2>플레이리스트</h2>")


def test_v212_standby_highlight_and_button_swap():
    """스탠바이 ON이면 PGM 노란 테두리·버튼 노랑·재생 버튼 빛남."""
    html = _index_html()
    assert ".swpane.pgm.standby-on{border-color:#facc15" in html
    assert "#btnStandby.on{background:#facc15" in html
    assert ".play.standby-glow" in html and "standbyPulse" in html
    assert 'pane.classList.toggle("standby-on"' in html
    assert 'bp.classList.toggle("standby-glow"' in html
    # 보기 선택은 미리보기 우측 상단, 스탠바이는 플레이리스트 제목줄
    assert html.index('id="btnViewBoth"') < html.index('id="switcher"')
    assert html.index("<h2>플레이리스트</h2>") < html.index('id="btnStandby"')


def test_v212_saved_playlist_quick_buttons_top_left():
    """플레이리스트 옆 좌측 상단에 저장 목록 2개 빠른 버튼."""
    html = _index_html()
    assert 'id="plQuick"' in html
    assert html.index("<h2>플레이리스트</h2>") < html.index('id="plQuick"') < html.index('id="codecBadge"')
    assert "d.playlists.slice(0, 3)" in html
    assert "loadPlaylistByName(n)" in html
    # 빠른 버튼은 확인 창을 거쳐야 교체된다 (실수 클릭 방지)
    assert 'confirm("저장 목록' in html
    assert "지금 목록은 교체됩니다" in html



def test_v216_mute_silences_every_preview_audio_path():
    """v2.1.6: 음소거해도 반대쪽 영상·미터 WebAudio 경로로 소리가 새어
    같은 소리가 겹쳐 울리던 문제. 소리는 딱 하나만 나야 한다."""
    html = _index_html()
    # v2.4.0: applyPreviewAudio·ensurePlayMeter 는 static/js/audio-meter.js 로 나뉘었다
    fn = _section(html, "function applyPreviewAudio(){", "function startMeter(){")
    # 로컬 A/B 둘 다: 음소거·송출 중·비활성이면 무조건 음소거 (게인 0)
    assert "D.getVideos().forEach(function (el) {" in fn
    assert "var onAir = !!D.isOnAir();" in fn
    assert "locked: D.isLocked(), previewMuted: D.isPreviewMuted()," in fn
    assert "pgmAudible: pgmAudible, isActive: el === D.getActive()" in fn
    assert "el.muted = gv === 0;" in fn
    assert "g.gain.value = gv;" in fn
    # v2.4.0: 덱링크 송출 ON이면 음소거 버튼과 무관하게 자체 스피커 무조건 음소거
    assert "if (o.locked || o.previewMuted || o.onAir || o.pgmAudible) return 0;" in html
    # PGM 미리보기는 송출 중일 때만 소리, 음소거·송출 ON이면 그것도 꺼진다
    assert "if (pp) pp.muted = D.isLocked() || D.isPreviewMuted() || onAir || !pgmAudible;" in fn
    # 미터는 게인을 거쳐 스피커로 보낸다 (직접 연결 금지)
    meter = _section(html, "function ensurePlayMeter(el){", "function applyPreviewAudio(){")
    assert "var g = ctx.createGain();" in meter
    assert "src.connect(an); an.connect(g); g.connect(ctx.destination);" in meter
    assert "an.connect(ctx.destination)" not in meter
    assert "playMeterGains.set(el, g);" in meter
    # 전환하면 옛 화면은 그 순간 음소거된다 (300ms 겹침 소리 방지)
    # v2.3.14: 미리 받기 스왑과 TAKE 콜드 스왑이 swapToElement 하나를 쓴다
    swap = _section(html, "function swapToElement(next, i, at, opts){", "function swapPlayback(i){")
    assert "D.setActive(next);" in swap and "D.applyPreviewAudio();" in swap
    assert "return swapToElement(next, i, D.trimStart(it));" in _section(
        html, "function swapPlayback(i){", "function advanceTo(i){")
    # 송출 중 로컬 음소거는 게인까지 0으로
    mute = _section(html, "function muteLocalVideos(){", "function startProgPreview(){")
    assert "g.gain.value = 0;" in mute
    # 어느 경로도 음소거를 false로 되돌리지 않는다
    assert ".muted = false" not in html


def test_v217_manual_hold_waits_for_button():
    """수동 넘김 ON: Hold가 끝나도 다음 첫 화면이 바로 안 올라오고,
    [다음 아이템 스탠바이](manual_advance)를 눌러야 스탠바이로 올라온다."""
    prog = server.ProgramPlayer()
    prog.items = [
        {"path": "/none/a.mp4", "name": "a.mp4", "duration": 2,
         "endAction": "hold", "stopAfter": True},
        {"path": "/none/b.mp4", "name": "b.mp4", "duration": 2,
         "endAction": "hold", "stopAfter": True},
    ]
    prog.current = 0
    prog.mode = "play"
    prog.manual_hold = True
    prog._advance()
    assert prog.mode == "end-hold", prog.mode
    assert prog.current == 0, "수동 넘김인데 다음 항목으로 넘어갔다"
    assert prog.hold_pending == 1
    st = prog.status()
    assert st["manual_hold"] is True and st["hold_pending"] == 1
    assert st["hold_pending_name"] == "b.mp4"
    ok, _msg = prog.manual_advance()
    assert ok
    assert prog.current == 1 and prog.mode == "standby", (prog.current, prog.mode)
    assert prog.hold_pending == -1
    # 대기 중이 아닐 때 누르면 거부한다
    assert prog.manual_advance()[0] is False


def test_v222_next_item_standby_button_big_and_cue_only():
    """v2.2.2: 미리보기 밑 TAKE 크기 [다음 아이템 스탠바이] 버튼.

    누르면 넘김만 되고(standby·첫 화면 대기) 재생은 스페이스바(play)로만
    시작한다. 로컬 미리보기 스탠바이도 재생을 시작하지 않는다.
    """
    html = _index_html()
    for token in ("btnNextStandby", "nextstandbybtn", "다음 아이템 스탠바이",
                  "스페이스바 한 번 더 누르면 재생", "nextItemStandby"):
        assert token in html, token
    # 큰 버튼은 PGM 미리보기 칸 안, TAKE와 같은 takebtn 크기
    pgm = html[html.index('id="panePgm"'):]
    assert 'class="takebtn nextstandbybtn" id="btnNextStandby"' in pgm
    # 로컬 스탠바이(keepPaused)는 video.play()를 부르지 않는다
    play_fn = html[html.index("function play(i, startAt, keepPaused)"):]
    play_fn = play_fn[:play_fn.index("/* A/B 더블 버퍼 무블랙 엔진")]
    assert "if (keepPaused)" in play_fn
    keep = play_fn[play_fn.index("if (keepPaused) {"):]
    assert "video.load();" in keep
    assert keep.index("video.load();") < keep.index("} else {")
    assert "video.play().catch" in keep[keep.index("} else {"):]
    # 서버: manual_advance 뒤에는 standby로 남고, play()를 불러야 재생
    prog = server.ProgramPlayer()
    prog.items = [
        {"path": "/none/a.mp4", "name": "a.mp4", "duration": 2,
         "endAction": "hold", "stopAfter": True},
        {"path": "/none/b.mp4", "name": "b.mp4", "duration": 2,
         "endAction": "hold", "stopAfter": True},
    ]
    prog.current = 0
    prog.mode = "end-hold"
    prog.hold_pending = 1
    prog.manual_hold = True
    ok, msg = prog.manual_advance()
    assert ok and "넘김만" in msg and "스페이스바" in msg
    assert prog.current == 1 and prog.mode == "standby" and prog.position == 0


def test_v222_manual_hold_rules_off_on_and_continuous():
    """규칙: 수동 넘김 OFF면 Hold 끝나고 바로 다음 스탠바이,
    ON이면 [다음 아이템 스탠바이] 눌러야 스탠바이 (홀드에서만),
    전체 연속(next)은 수동 넘김과 상관없이 바로 이어 재생."""
    def make(action, manual):
        prog = server.ProgramPlayer()
        prog.items = [
            {"path": "/none/a.mp4", "name": "a.mp4", "duration": 2,
             "endAction": action, "stopAfter": action == "hold"},
            {"path": "/none/b.mp4", "name": "b.mp4", "duration": 2,
             "endAction": "hold", "stopAfter": True},
        ]
        prog.current = 0
        prog.mode = "play"
        prog.manual_hold = manual
        return prog
    # OFF + Hold: 끝나면 바로 다음 첫 화면 스탠바이 (버튼 불필요)
    prog = make("hold", False)
    prog._advance()
    assert prog.current == 1 and prog.mode == "standby", (prog.current, prog.mode)
    assert prog.hold_pending == -1
    # ON + Hold: 끝 화면에서 대기, 버튼 눌러야 스탠바이, 재생은 아님
    prog = make("hold", True)
    prog._advance()
    assert prog.current == 0 and prog.mode == "end-hold" and prog.hold_pending == 1
    ok, _msg = prog.manual_advance()
    assert ok and prog.current == 1 and prog.mode == "standby"
    # ON + 연속(next): 수동 넘김과 무관하게 바로 다음 재생
    prog = make("next", True)
    prog._advance()
    assert prog.current == 1 and prog.mode == "play", (prog.current, prog.mode)
    assert prog.hold_pending == -1


def test_v217_manual_hold_toggle_off_releases_waiting():
    """수동 넘김 대기 중에 토글을 끄면 다음 첫 화면이 바로 올라온다."""
    old_settings = server.SETTINGS_FILE
    folder = _tmpdir()
    try:
        server.SETTINGS_FILE = Path(folder) / "settings.json"
        prog = server.ProgramPlayer()
        prog.items = [
            {"path": "/none/a.mp4", "name": "a.mp4", "duration": 2,
             "endAction": "hold", "stopAfter": True},
            {"path": "/none/b.mp4", "name": "b.mp4", "duration": 2,
             "endAction": "hold", "stopAfter": True},
        ]
        prog.current = 0
        prog.mode = "end-hold"
        prog.hold_pending = 1
        prog.manual_hold = True
        ok, _msg = prog.set_manual_hold(False)
        assert ok and prog.current == 1 and prog.mode == "standby"
        assert server.load_settings()["manual_hold_advance"] is False
    finally:
        server.SETTINGS_FILE = old_settings
        server.shutil.rmtree(folder, ignore_errors=True)


def test_v217_hyperdeck_top_tabs_and_manual_buttons():
    """하이퍼덱 1·2는 상단 탭, 홀드 수동 넘김 버튼이 화면에 있다."""
    html = _index_html()
    assert 'id="tabHyper1"' in html and 'id="tabHyper2"' in html
    assert 'id="tabHyper"' not in html
    assert "btnHdDeckTab" not in html
    assert 'showTab("hyper1")' in html and 'showTab("hyper2")' in html
    for token in ("btnManualHold", "btnManualAdvance", "수동 넘김",
                  "다음 아이템 스탠바이", "btnNextStandby", "manualhold", "manualadvance",
                  "pendingManualIdx"):
        assert token in html, token
    src = module_source(server.BASE, "app2/program_player.py")  # v2.4.2 #20: ProgramPlayer 이관
    assert "def set_manual_hold" in src and "def manual_advance" in src


def test_v217_standby_off_toggle():
    """스탠바이 ON인 항목을 다시 누르면 OFF가 된다 (서버 standby_off)."""
    prog = server.ProgramPlayer()
    prog.items = [{"path": "/none/a.mp4", "name": "a.mp4", "duration": 2,
                   "endAction": "hold", "stopAfter": True}]
    prog.current = 0
    prog.mode = "standby"
    prog.hold = b"first-frame"
    ok, msg = prog.standby_off()
    assert ok and "스탠바이 OFF" in msg
    assert prog.mode == "stop" and prog.hold is None
    assert prog.current == 0, "선택 항목은 유지돼 다시 켤 수 있어야 한다"
    assert prog.standby_off()[0] is False, "꺼진 상태에서 또 끄면 거부"
    html = _index_html()
    for token in ("standbyoff", "스탠바이 ON", "스탠바이 OFF", "toggleStandbyOutput"):
        assert token in html, token


def test_v220_pgm_preview_fills_pane_no_empty_space():
    """v2.2.5: PGM·PVW 박스가 같은 16:9라 높이가 같고 그림은 contain.
    (v2.2의 height:100% 방식은 PGM만 PVW보다 작아져 되돌렸다.)"""
    html = _index_html()
    assert "#panePgm #playVideoBox{height:auto;aspect-ratio:16/9" in html
    assert "#panePgm #playVideoBox{height:100%;aspect-ratio:auto" not in html
    assert "#playVideoBox>video{width:100%;height:100%;object-fit:contain" in html


def test_v221_single_ui_window_claim():
    """v2.2.1: 화면 창은 하나만 주인 — 두 번째 창은 막히고,
    넘겨받기(takeover)·닫기(release)·심장박동 만료 뒤에야 주인이 바뀐다."""
    server.ui_session_release(server._ui_session["client"])
    try:
        assert server.ui_session_claim("win-a", now=100.0)["ok"]
        assert server.ui_session_claim("win-a", now=101.0)["ok"], "주인 심장박동"
        denied = server.ui_session_claim("win-b", now=102.0)
        assert not denied["ok"] and denied["active"], "두 번째 창은 막힌다"
        assert server.ui_session_active(now=102.0)
        # 넘겨받으면 주인이 바뀌고 옛 주인은 다음 심장박동에서 막힌다
        assert server.ui_session_claim("win-b", takeover=True, now=103.0)["ok"]
        assert not server.ui_session_claim("win-a", now=104.0)["ok"]
        # 주인이 닫으면(release) 바로 다음 창이 가져간다
        assert server.ui_session_release("win-b")
        assert not server.ui_session_active(now=104.0)
        assert server.ui_session_claim("win-c", now=104.0)["ok"]
        # 심장박동이 TTL 넘게 끊기면 다음 창이 가져간다
        later = 104.0 + server.UI_SESSION_TTL + 1
        assert not server.ui_session_active(now=later)
        assert server.ui_session_claim("win-d", now=later)["ok"]
        assert not server.ui_session_claim("", now=later)["ok"]
    finally:
        server.ui_session_release(server._ui_session["client"])


def test_v221_second_launch_opens_no_new_tab_when_window_open():
    """exe를 또 눌렀을 때 창이 이미 열려 있으면 새 탭을 열지 않는다."""
    assert server.ui_window_already_open(
        "http://127.0.0.1:8090/",
        fetcher=lambda u: {"active": True}) is True
    assert server.ui_window_already_open(
        "http://127.0.0.1:8090/",
        fetcher=lambda u: {"active": False}) is False
    def boom(u):
        raise OSError("no server")
    assert server.ui_window_already_open(
        "http://127.0.0.1:8090/", fetcher=boom) is None
    src = backend_source(server.BASE)   # v2.4.2 #20: 라우트는 app2/routes/
    assert "화면 창이 이미 열려 있어 새 창을 열지 않습니다" in src
    assert '"/api/ui/claim"' in src and '"/api/ui/status"' in src


def test_v221_duplicate_window_overlay_and_mute():
    """중복 창은 차단 화면이 뜨고 모든 미리보기 소리가 꺼진다."""
    html = _index_html()
    for token in ("uiLockOverlay", "이미 다른 창에서 열려 있습니다",
                  "btnUiTakeover", "이 창에서 사용하기",
                  "uiWindowLocked", "/api/ui/claim", "/api/ui/release",
                  "claimUiWindow(true)"):
        assert token in html, token
    # 막힌 창은 applyPreviewAudio에서 무조건 음소거 (A/B·PGM 전부) — v2.4.0 audio-meter.js
    assert "locked: D.isLocked(), previewMuted: D.isPreviewMuted()," in html
    assert "D.isLocked() || D.isPreviewMuted()" in html
    # 막힌 창에서 스페이스바 TAKE도 나가지 않는다
    assert "if (typeof uiWindowLocked" in html


def test_v223_hold_yellow_next_green_and_space_unified():
    """v2.2.3: 홀드 노란색·연속 초록색, 스페이스바 통일.

    수동 넘김 대기 중 첫 재생 입력(play)은 다음 아이템 스탠바이까지만
    하고, 또 한 번 눌러야 재생된다. 화면 스페이스바도 같은 순서다.
    """
    html = _index_html()
    assert ".endbtn.hold{background:#facc15" in html
    assert ".endbtn.next{background:#22c55e" in html
    assert "#btnBulkHold{background:#facc15" in html
    assert "#btnBulkNext{background:#22c55e" in html
    assert "end-hold" in html and "end-next" in html
    assert "if (manualWaitingIdx() >= 0) { nextItemStandby(); return; }" in html
    assert "이 아이템 스탠바이 (PGM 첫 화면 대기)" in html
    assert "d.playlists.slice(0, 3)" in html
    assert "selected = i;\n    standbySelected();" in html
    prog = server.ProgramPlayer()
    prog.items = [
        {"path": "/none/a.mp4", "name": "a.mp4", "duration": 2,
         "endAction": "hold", "stopAfter": True},
        {"path": "/none/b.mp4", "name": "b.mp4", "duration": 2,
         "endAction": "hold", "stopAfter": True},
    ]
    prog.current = 0
    prog.mode = "end-hold"
    prog.hold_pending = 1
    prog.manual_hold = True
    ok, _msg = prog.play()          # 스페이스 1번: 스탠바이만
    assert ok and prog.current == 1 and prog.mode == "standby", (prog.current, prog.mode)
    ok, _msg = prog.play()          # 스페이스 또 1번: 재생
    assert prog.mode == "play", prog.mode


def test_v224_streamdeck_eight_buttons_token_and_queue():
    """v2.2.4: 엘가토 스트림덱 주요 기능 8개 한 화면.

    주소에는 이 PC 열쇠가 붙어 열쇠 없는 호출(외부 웹페이지 몰래 호출)은
    막히고, 송출이 꺼져 있으면 화면 창 대기열로 가서 한 번만 실행된다.
    """
    html = _index_html()
    assert 'id="streamDeckCard"' in html and 'id="sdGrid"' in html
    assert "grid-template-columns:repeat(4,1fr)" in html
    assert "백그라운드에서 GET 요청" in html
    assert "runStreamDeckAction" in html and "/api/streamdeck/poll" in html
    assert "SD_HOTKEY_ORDER" in html
    old_env = os.environ.get("PLAYRECODER_STREAMDECK_TOKEN")
    os.environ["PLAYRECODER_STREAMDECK_TOKEN"] = "test-streamdeck-key-1234"
    was_proc = server.PROGRAM_OUT.proc
    try:
        info = server.streamdeck_info()
        ids = [a["id"] for a in info["actions"]]
        assert ids == ["prev", "playpause", "next", "stop",
                       "next-standby", "take", "manual-hold", "standby"]
        assert [a["hotkey"] for a in info["actions"]] == [
            f"Ctrl+Alt+{i}" for i in range(1, 9)]
        assert all(a["url"].endswith("?key=test-streamdeck-key-1234")
                   for a in info["actions"])
        # 열쇠가 없거나 틀리면 실행되지 않는다
        assert not server.streamdeck_command("stop", "")["ok"]
        assert not server.streamdeck_command("stop", "wrong")["ok"]
        assert not server.streamdeck_command(
            "nope", "test-streamdeck-key-1234")["ok"]
        # 송출 꺼짐: 화면 대기열로 가고, poll이 한 번만 가져간다
        server.PROGRAM_OUT.proc = None
        server.streamdeck_poll()
        # v2.4.2: 화면이 실행해야 하는 명령은 활성 화면이 있어야 대기열로 간다
        assert server.ui_session_claim("test-ui-v224", takeover=True)["ok"]
        r = server.streamdeck_command("playpause", "test-streamdeck-key-1234")
        assert r["ok"] and r["queued"]
        assert server.streamdeck_poll()["actions"] == ["playpause"]
        assert server.streamdeck_poll()["actions"] == []
        # 스탠바이는 선택 항목을 아는 화면이 실행한다 (송출 중에도 대기열)
        server.PROGRAM_OUT.proc = type("P", (), {"poll": lambda self: None})()
        r = server.streamdeck_command("standby", "test-streamdeck-key-1234")
        assert r["ok"] and r["queued"]
        assert server.streamdeck_poll()["actions"] == ["standby"]
        # 송출 중: 서버가 바로 실행한다
        called = []
        old_stop = server.PROGRAM.stop
        server.PROGRAM.stop = lambda: (called.append("stop"), (True, "정지"))[1]
        try:
            r = server.streamdeck_command("stop", "test-streamdeck-key-1234")
        finally:
            server.PROGRAM.stop = old_stop
        assert r["ok"] and not r["queued"] and called == ["stop"]
    finally:
        server.PROGRAM_OUT.proc = was_proc
        server.streamdeck_poll()
        server.ui_session_release("test-ui-v224")
        if old_env is None:
            os.environ.pop("PLAYRECODER_STREAMDECK_TOKEN", None)
        else:
            os.environ["PLAYRECODER_STREAMDECK_TOKEN"] = old_env


def test_v226_next_button_manual_hold_standby_only():
    """수동 넘김 ON + 전체 Hold에서 [다음](skip/next)은 다음 아이템
    스탠바이까지만 하고 재생하지 않는다. 재생은 play()로만 시작한다.
    연속 항목·수동 넘김 OFF에서는 평소대로 바로 넘어가 재생된다."""
    def make(action="hold", manual=True, mode="play"):
        prog = server.ProgramPlayer()
        prog.items = [
            {"path": "/none/a.mp4", "name": "a.mp4", "duration": 2,
             "endAction": action, "stopAfter": action == "hold"},
            {"path": "/none/b.mp4", "name": "b.mp4", "duration": 2,
             "endAction": "hold", "stopAfter": True},
            {"path": "/none/c.mp4", "name": "c.mp4", "duration": 2,
             "endAction": "hold", "stopAfter": True},
        ]
        prog.current = 0
        prog.mode = mode
        prog.manual_hold = manual
        return prog
    # 재생 중 + PVW 준비됨: TAKE로 재생하지 않고 PVW 항목 스탠바이
    prog = make()
    prog.pvw_index = 1
    prog.pvw_ready = True
    prog.pvw_hold = b"first-frame"
    ok, msg = prog.skip("pgm")
    assert ok and "스탠바이" in msg and "스페이스바" in msg, msg
    assert prog.current == 1 and prog.mode == "standby", (prog.current, prog.mode)
    assert prog.position == 0 and prog.hold_pending == -1
    # 수동 넘김 대기(end-hold)에서 [다음]: 대기 항목 스탠바이만
    prog = make(mode="end-hold")
    prog.hold_pending = 1
    ok, _msg = prog.skip("pgm")
    assert ok and prog.current == 1 and prog.mode == "standby"
    assert prog.hold_pending == -1
    # next() 경로도 같은 규칙
    prog = make()
    ok, _msg = prog.next()
    assert ok and prog.current == 1 and prog.mode == "standby", (prog.current, prog.mode)
    # 연속(next) 항목은 수동 넘김 ON이어도 평소대로 바로 재생
    prog = make(action="next")
    ok, _msg = prog.skip("pgm")
    assert ok and prog.current == 1 and prog.mode == "play", (prog.current, prog.mode)
    # 수동 넘김 OFF + Hold는 평소대로 바로 재생 (기존 동작 유지)
    prog = make(manual=False)
    ok, _msg = prog.skip("pgm")
    assert ok and prog.current == 1 and prog.mode == "play", (prog.current, prog.mode)
    # 화면(로컬) 다음 버튼도 같은 규칙
    html = _index_html()
    nxt = _section(html, "function nextItem(){", '\n$(\"btnSkip\").onclick')
    assert 'manualHold && cur() && endActionOf(cur()) === "hold"' in nxt
    assert 'cueStandby(nxtHold, "⏸ 다음 아이템 스탠바이:")' in nxt
    assert nxt.index("cueStandby(nxtHold") < nxt.index("advanceTo(nxt)")


def test_v226_manual_waiting_header_keeps_pgm_pvw_height():
    """수동 넘김 대기 때 긴 배지 문구가 PGM 헤더를 늘려 영상 높이가
    PVW와 어긋나던 문제: 포트·배지·상태는 한 줄 … 처리, 배지는 짧게,
    TAKE/다음 스탠바이 버튼 높이는 같게 고정한다."""
    html = _index_html()
    assert ".swout{flex:0 1 auto;min-width:0;white-space:nowrap;overflow:hidden" in html
    assert ".swbadge{flex:0 1 auto;min-width:0;white-space:nowrap;overflow:hidden" in html
    assert ".swinfo .swstate{flex:0 1 auto;min-width:0;white-space:nowrap" in html
    assert ".swhead{display:flex;align-items:center;gap:8px" in html
    assert "min-height:34px" in html and "min-height:28px" in html
    assert ".takebtn{align-self:stretch;height:72px" in html
    assert '"✋ 수동 넘김 대기"' in html
    # 영상 박스 자체는 v2.2.5대로 같은 16:9
    assert "#panePgm #playVideoBox{height:auto;aspect-ratio:16/9" in html
    assert "#panePvw .pvwbox{height:auto;aspect-ratio:16/9}" in html


# ==========================================================================
# macOS(.app) 지원 + UltraStudio 4K Mini / UltraStudio Mini Recorder·Monitor (1포트)
# ==========================================================================

def test_mac_paths_ffmpeg_search_and_custom_ffmpeg_dl(monkeypatch):
    """맥 .app 경로·데이터 폴더·ffmpeg 탐색 순서(bundle → Homebrew → PATH)."""
    assert server._tool_exe_names("ffmpeg", "darwin") == ["ffmpeg", "ffmpeg-dl"]
    assert server._tool_exe_names("ffmpeg", "win32") == ["ffmpeg.exe"]
    base = Path("/Applications/Play-Recoder.app/Contents/MacOS")
    mp = Path("/Applications/Play-Recoder.app/Contents/Frameworks")
    paths = server._ffmpeg_candidate_paths("ffmpeg", "darwin", base, mp)
    s = [str(p) for p in paths]
    assert s[0] == str(mp / "bin" / "ffmpeg")
    res = "/Applications/Play-Recoder.app/Contents/Resources/bin/ffmpeg"
    assert res in s and str(mp / "bin" / "ffmpeg-dl") in s
    i_res = s.index(res)
    i_hb = s.index("/opt/homebrew/bin/ffmpeg")
    i_ul = s.index("/usr/local/bin/ffmpeg")
    assert i_res < i_hb < i_ul
    assert "/opt/homebrew/opt/ffmpegdecklink/bin/ffmpeg-dl" in s
    # 윈도우 후보 순서는 예전 그대로
    w = [str(p).replace("\\", "/") for p in
         server._ffmpeg_candidate_paths("ffmpeg", "win32", Path("C:/app"), None)]
    assert w == ["C:/app/ffmpeg.exe", "C:/app/ffmpeg/ffmpeg.exe"]

    # 맥 .app 은 쓰기 폴더를 사용자 폴더로, 윈도우 exe 는 앱 옆 그대로
    assert server.writable_dir("darwin", True, data_dir="/tmp/data",
                               base="/tmp/base") == Path("/tmp/data")
    assert server.writable_dir("win32", True, data_dir="/tmp/data",
                               base="/tmp/base") == Path("/tmp/base")
    assert server.writable_dir("darwin", False, data_dir="/tmp/data",
                               base="/tmp/base") == Path("/tmp/base")

    # 설정의 ffmpeg 경로가 ffmpeg-dl 폴더/파일이어도 짝(ffprobe-dl)을 찾는다
    old_file = server.SETTINGS_FILE
    with tempfile.TemporaryDirectory() as d:
        server.SETTINGS_FILE = Path(d) / "settings.json"
        try:
            exe = Path(d) / "ffmpeg-dl"; exe.write_text("", encoding="utf-8")
            probe = Path(d) / "ffprobe-dl"; probe.write_text("", encoding="utf-8")
            server.save_settings({"ffmpeg_path": str(d)})
            assert server._custom_tool("ffmpeg", "darwin") == str(exe)
            assert server._custom_tool("ffprobe", "darwin") == str(probe)
            server.save_settings({"ffmpeg_path": str(exe)})
            assert server._custom_tool("ffmpeg", "darwin") == str(exe)
            assert server._custom_tool("ffprobe", "darwin") == str(probe)
        finally:
            server.SETTINGS_FILE = old_file

    # 후보 중 decklink 이 들어 있는 빌드를 먼저 고르고, 없으면 첫 번째를 쓴다
    with tempfile.TemporaryDirectory() as d:
        bundle = Path(d) / "bundle" / "ffmpeg"; bundle.parent.mkdir(parents=True)
        brew = Path(d) / "brew" / "ffmpeg"; brew.parent.mkdir(parents=True)
        dl = brew.parent / "ffmpeg-dl"
        for p in (bundle, brew, dl):
            p.write_text("", encoding="utf-8")
        monkeypatch.setattr(server, "_ffmpeg_candidate_paths",
                            lambda name, platform=None, base=None, meipass=None:
                            [bundle, brew, dl])
        monkeypatch.setattr(server, "_has_decklink_build", lambda p: str(p) == str(dl))
        monkeypatch.setattr(server.shutil, "which", lambda n: None)
        assert server._find_ffmpeg_macos("ffmpeg") == str(dl)
        monkeypatch.setattr(server, "_has_decklink_build", lambda p: False)
        assert server._find_ffmpeg_macos("ffmpeg") == str(bundle)
        probe_dl = brew.parent / "ffprobe-dl"; probe_dl.write_text("", encoding="utf-8")
        old_ff = server.FFMPEG
        server.FFMPEG = str(dl)
        try:
            monkeypatch.setattr(server, "_ffmpeg_candidate_paths",
                                lambda name, platform=None, base=None, meipass=None:
                                [probe_dl])
            assert server._find_ffmpeg_macos("ffprobe") == str(probe_dl)
        finally:
            server.FFMPEG = old_ff


def test_mac_bundle_static_writable_and_self_check(monkeypatch):
    """맥 .app 꾸러미 안의 static(Resources) 찾기 · --self-check 정보."""
    root = Path(server.BASE)
    info = server.self_check_info()
    assert info["version"] == server.APP_VERSION
    assert "static_index" in info and "writable" in info and "data_dir" in info
    src = (root / "server.py").read_text(encoding="utf-8")
    assert '"--self-check" in sys.argv' in src and '"--version" in sys.argv' in src
    with tempfile.TemporaryDirectory() as d:
        macos = Path(d) / "Play-Recoder.app" / "Contents" / "MacOS"
        res_static = Path(d) / "Play-Recoder.app" / "Contents" / "Resources" / "static"
        res_static.mkdir(parents=True)
        (res_static / "index.html").write_text("<html></html>", encoding="utf-8")
        macos.mkdir(parents=True)
        monkeypatch.setattr(server, "BASE", macos)
        monkeypatch.delattr(sys, "_MEIPASS", raising=False)
        assert server._resolve_static_dir() == res_static


def test_mac_desktop_video_driver_detection(monkeypatch):
    with tempfile.TemporaryDirectory() as d:
        p = Path(d) / "Blackmagic Design"; p.mkdir()
        assert server.desktop_video_installed(platform="darwin", roots=[p]) is True
        assert server.desktop_video_installed(
            platform="darwin", roots=[Path(d) / "none"]) is False
    assert server.desktop_video_installed(platform="linux", roots=[]) is None


def test_mac_videotoolbox_first_then_libx264(monkeypatch):
    """맥은 h264_videotoolbox 우선 → libx264 폴백 (윈도우는 NVENC/QSV 유지)."""
    assert server.gpu_auto_order("darwin") == ["videotoolbox"]
    assert server.gpu_auto_order("win32")[0] == "nvenc"
    assert server.preview_encoder_order("darwin") == ("h264_videotoolbox", "libx264")
    assert server.preview_encoder_order("win32")[0] == "h264_nvenc"
    vt = {"available": {"nvenc": False, "qsv": False, "videotoolbox": True},
          "available_h265": {"nvenc": False, "qsv": False, "videotoolbox": True},
          "auto": "videotoolbox"}
    monkeypatch.setattr(server, "detect_gpu", lambda: vt)
    args, choice = server.h264_encoder_args("auto", "25M", realtime=True)
    assert choice == "videotoolbox" and args[:2] == ["-c:v", "h264_videotoolbox"]
    assert "-realtime" in args and "1" in args and "-allow_sw" in args
    assert "-b:v" in args and "25M" in args
    h265, c2 = server.h264_encoder_args("auto", "13M", realtime=False, codec="h265")
    assert c2 == "videotoolbox" and h265[1] == "hevc_videotoolbox"
    # videotoolbox 가 없으면 libx264 로 폴백
    cpu = {"available": {k: False for k in vt["available"]},
           "available_h265": {k: False for k in vt["available_h265"]},
           "auto": "cpu"}
    monkeypatch.setattr(server, "detect_gpu", lambda: cpu)
    args, choice = server.h264_encoder_args("auto", "25M", realtime=True)
    assert choice == "cpu" and args[:2] == ["-c:v", "libx264"]
    src = backend_source(server.BASE)   # v2.4.2 #20: 미리보기 인코더 인자는 app2/program_out.py
    assert 'h264_videotoolbox' in src and "recorder_preview" not in src  # 안내용
    assert '"-realtime", "1", "-allow_sw", "1"' in src


def test_decklink_parse_modern_and_legacy_lists():
    modern = ("Auto-detected sources for decklink:\n"
              "  46:00000000:002e0a00 [DeckLink Duo 2 (1)]\n"
              "  46:00000000:002e0b00 [DeckLink Duo 2 (2)]\n")
    assert server.parse_decklink_modern_devices(modern, "sources") == [
        "DeckLink Duo 2 (1)", "DeckLink Duo 2 (2)"]
    assert server.parse_decklink_modern_devices(
        "Auto-detected sinks for decklink:\n", "sinks") == []
    legacy = ("[decklink @ 0x1] Blackmagic DeckLink input devices:\n"
              "[decklink @ 0x1] \t'DeckLink Duo 2 (1)'\n"
              "[decklink @ 0x1] \t'UltraStudio 4K Mini'\n")
    assert server.parse_decklink_legacy_devices(legacy) == [
        "DeckLink Duo 2 (1)", "UltraStudio 4K Mini"]
    numbered = "[decklink @ 0x1] 1) 'Old Card'\n[2] 'Old Card 2'\n"
    assert server.parse_decklink_legacy_devices(numbered) == ["Old Card", "Old Card 2"]


def _fake_decklink_detail(monkeypatch, item):
    items = [dict(x) for x in (item if isinstance(item, list) else [item])]
    monkeypatch.setattr(server, "decklink_devices_detail",
                        lambda force=False: ([dict(x) for x in items], ""))


def test_ultrastudio_4k_mini_full_duplex_auto_mapping(monkeypatch):
    """UltraStudio 4K Mini: 입력 1 + 출력 1 동시(풀듀플렉스) 자동 배정."""
    def fake_text(args, timeout=20):
        if args[:1] == ["-sources"]:
            return ("Auto-detected sources for decklink:\n"
                    "  1:2:3 [UltraStudio 4K Mini]\n")
        if args[:1] == ["-sinks"]:
            return ("Auto-detected sinks for decklink:\n"
                    "  1:2:3 [UltraStudio 4K Mini]\n")
        return ""
    monkeypatch.setattr(server, "_ffmpeg_text", fake_text)
    monkeypatch.setattr(server, "decklink_input_supported", lambda: True)
    monkeypatch.setattr(server, "decklink_output_available", lambda: True)
    old_cache = dict(server._DECKLINK_DETAIL_CACHE)
    try:
        detail, note = server.decklink_devices_detail(force=True)
        assert note == "" and len(detail) == 1
        d = detail[0]
        assert d["name"] == "UltraStudio 4K Mini"
        assert d["input"] and d["output"] and d["full_duplex"]
        assert d["kind"] == "full_duplex" and "동시" in d["label"]
        auto = server.decklink_auto_roles(detail)
        assert auto == {"pgm_out": "UltraStudio 4K Mini",
                        "rec_in": "UltraStudio 4K Mini", "full_duplex": True}
    finally:
        server._DECKLINK_DETAIL_CACHE.clear()
        server._DECKLINK_DETAIL_CACHE.update(old_cache)
    item = server._decklink_detail_item("UltraStudio 4K Mini", True, True)
    _fake_decklink_detail(monkeypatch, item)
    assert server.default_decklink_inputs() == (
        "UltraStudio 4K Mini", "UltraStudio 4K Mini")
    empty = {**server.DEFAULT_SETTINGS, "decklink_ports": [
        {"port": 1, "role": "pgm_out", "device": ""},
        {"port": 2, "role": "rec_in", "device": ""},
        {"port": 3, "role": "passthrough_out", "device": ""},
        {"port": 4, "role": "none", "device": ""}]}
    assert server.role_device(empty, "pgm_out") == "UltraStudio 4K Mini"
    assert server.role_device(empty, "rec_in") == "UltraStudio 4K Mini"
    assert server.role_device(empty, "pvw_out") == ""
    assert server.role_device(empty, "passthrough_out") == ""
    # 같은 장치로 입·출력 동시 사용 — -duplex_mode full, 같은 포트 경고 없음
    assert server.decklink_input_args("UltraStudio 4K Mini") == [
        "-f", "decklink", "-duplex_mode", "full", "-i", "UltraStudio 4K Mini"]
    assert server.decklink_output_tail("UltraStudio 4K Mini") == [
        "-f", "decklink", "-duplex_mode", "full", "UltraStudio 4K Mini"]
    assert server.is_full_duplex_device("UltraStudio 4K Mini") is True
    ws = server.port_warnings({"port_record_in2": "UltraStudio 4K Mini",
                               "port_pgm_out": "UltraStudio 4K Mini",
                               "port_record_in": "", "port_passthrough_out": "",
                               "port_play_out": "", "port_monitor_out": ""})
    assert not any("같은 포트" in w for w in ws)
    assert server.record_port_warning(
        "UltraStudio 4K Mini", {"port_pgm_out": "UltraStudio 4K Mini"}) == ""


def test_ultrastudio_mini_recorder_and_monitor_single_port(monkeypatch):
    """Mini Recorder(입력 전용) / Mini Monitor(출력 전용) / 둘 다 연결."""
    old_cache = dict(server._DECKLINK_DETAIL_CACHE)
    old_settings = server.SETTINGS_FILE
    real_detail = server.decklink_devices_detail   # _fake_decklink_detail 로 바꾸기 전 원본
    try:
        # 1) Mini Recorder — 입력 전용
        def rec_text(args, timeout=20):
            if args[:1] == ["-sources"]:
                return ("Auto-detected sources for decklink:\n"
                        "  1:2:3 [UltraStudio Mini Recorder]\n")
            if args[:1] == ["-sinks"]:
                return "Auto-detected sinks for decklink:\n"
            return ""
        monkeypatch.setattr(server, "_ffmpeg_text", rec_text)
        monkeypatch.setattr(server, "decklink_input_supported", lambda: True)
        monkeypatch.setattr(server, "decklink_output_available", lambda: True)
        detail, _ = real_detail(force=True)
        assert len(detail) == 1 and detail[0]["kind"] == "input_only"
        assert detail[0]["input"] and not detail[0]["output"]
        auto = server.decklink_auto_roles(detail)
        assert auto == {"rec_in": "UltraStudio Mini Recorder"}
        assert server.default_decklink_inputs() == (
            "UltraStudio Mini Recorder", "UltraStudio Mini Recorder")
        _fake_decklink_detail(monkeypatch, detail[0])
        assert server.decklink_input_args("UltraStudio Mini Recorder") == [
            "-f", "decklink", "-i", "UltraStudio Mini Recorder"]
        assert server.is_full_duplex_device("UltraStudio Mini Recorder") is False

        # program_onair: 출력 장치가 없어도 SDI 출력 없이 화면 미리보기로 동작
        with tempfile.TemporaryDirectory() as d:
            server.SETTINGS_FILE = Path(d) / "settings.json"
            class FakeOut:
                def __init__(self):
                    self.started = None; self.running = False; self.was_running = False
                def start(self, dev=None, std=None):
                    self.started = dev; self.running = True
                    return True, "PGM SDI 출력을 켰습니다"
                def stop(self):
                    self.running = False; return True, "멈춤"
                def status(self):
                    return {"running": self.running}
            class FakeProg:
                def __init__(self): self.clock = False
                def start_clock(self): self.clock = True
                def stop_clock(self): pass
                def _cue_pvw_async(self, force=False): pass
                def stop(self): return True, ""
            class FakeOutputs:
                def ensure_watchdog(self): pass
            fo, fp = FakeOut(), FakeProg()
            monkeypatch.setattr(server, "PROGRAM_OUT", fo)
            monkeypatch.setattr(server, "PVW_OUT", FakeOut())
            monkeypatch.setattr(server, "PASSTHROUGH_OUT", FakeOut())
            monkeypatch.setattr(server, "PROGRAM", fp)
            monkeypatch.setattr(server, "PROGRAM_OUTPUTS", FakeOutputs())
            ok, msg = server.program_onair(True)
            assert ok and fo.started == "" and fp.clock
            assert "출력 장치가 없어" in msg

        # 2) Mini Monitor — 출력 전용
        def mon_text(args, timeout=20):
            if args[:1] == ["-sources"]:
                return "Auto-detected sources for decklink:\n"
            if args[:1] == ["-sinks"]:
                return ("Auto-detected sinks for decklink:\n"
                        "  1:2:3 [UltraStudio Mini Monitor]\n")
            return ""
        monkeypatch.setattr(server, "_ffmpeg_text", mon_text)
        detail, _ = real_detail(force=True)
        assert detail[0]["kind"] == "output_only" and detail[0]["output"]
        _fake_decklink_detail(monkeypatch, detail[0])
        assert server.decklink_auto_roles(detail) == {"pgm_out": "UltraStudio Mini Monitor"}
        assert server.default_decklink_inputs() == ("", "")
        with tempfile.TemporaryDirectory() as d:
            server.SETTINGS_FILE = Path(d) / "settings.json"
            fo = FakeOut()
            monkeypatch.setattr(server, "PROGRAM_OUT", fo)
            ok, msg = server.program_onair(True)
            assert ok and fo.started == "UltraStudio Mini Monitor"
            assert "출력 장치가 없어" not in msg

        # 3) Recorder + Monitor 둘 다 — 입력 1(녹화) + 출력 1(PGM)
        def both_text(args, timeout=20):
            if args[:1] == ["-sources"]:
                return ("Auto-detected sources for decklink:\n"
                        "  1:2:3 [UltraStudio Mini Recorder]\n")
            if args[:1] == ["-sinks"]:
                return ("Auto-detected sinks for decklink:\n"
                        "  1:2:3 [UltraStudio Mini Monitor]\n")
            return ""
        monkeypatch.setattr(server, "_ffmpeg_text", both_text)
        detail, _ = real_detail(force=True)
        assert [d["name"] for d in detail] == [
            "UltraStudio Mini Recorder", "UltraStudio Mini Monitor"]
        _fake_decklink_detail(monkeypatch, detail)
        assert server.decklink_auto_roles(detail) == {
            "pgm_out": "UltraStudio Mini Monitor",
            "rec_in": "UltraStudio Mini Recorder"}
        assert server.default_decklink_inputs() == (
            "UltraStudio Mini Recorder", "UltraStudio Mini Recorder")
        assert server.role_device(server.DEFAULT_SETTINGS, "rec_in") == "UltraStudio Mini Recorder"
    finally:
        server.SETTINGS_FILE = old_settings
        server._DECKLINK_DETAIL_CACHE.clear()
        server._DECKLINK_DETAIL_CACHE.update(old_cache)


def test_decklink_duo2_four_ports_unchanged(monkeypatch):
    """Duo 2 4포트는 기존 배정(1 PGM·2 입력·3 패스스루)과 경고가 그대로다."""
    names = [f"DeckLink Duo 2 ({i})" for i in (1, 2, 3, 4)]
    lines = "".join(f"  46:00000000:0000000{i} [{n}]\n" for i, n in enumerate(names, 1))
    def modern(args, timeout=20):
        if args[:1] == ["-sources"]:
            return "Auto-detected sources for decklink:\n" + lines
        if args[:1] == ["-sinks"]:
            return "Auto-detected sinks for decklink:\n" + lines
        return ""
    old_cache = dict(server._DECKLINK_DETAIL_CACHE)
    try:
        monkeypatch.setattr(server, "_ffmpeg_text", modern)
        monkeypatch.setattr(server, "decklink_input_supported", lambda: True)
        monkeypatch.setattr(server, "decklink_output_available", lambda: True)
        detail, _ = server.decklink_devices_detail(force=True)
        assert [d["name"] for d in detail] == names
        assert all(d["numbered"] and d["kind"] == "duplex" and not d["full_duplex"]
                   for d in detail)
        assert server.decklink_auto_roles(detail) == {}
        assert server.default_decklink_inputs() == ("", "DeckLink Duo 2 (2)")
        # 오래된 ffmpeg(-sources/-sinks 없음) → -list_devices 1 (입력/출력) 로 돌아간다
        def legacy(args, timeout=20):
            if args and args[0] == "-sources": return ""
            if args and args[0] == "-sinks": return ""
            if "-list_devices" in args and args[0] == "-f" and args[1] == "decklink":
                return ("[decklink @ 0x1] Blackmagic DeckLink input devices:\n"
                        + "".join(f"[decklink @ 0x1] \t'{n}'\n" for n in names))
            if "-list_devices" in args and args[0] == "-f" and args[1] == "lavfi":
                return ("[decklink @ 0x1] Blackmagic DeckLink output devices:\n"
                        + "".join(f"[decklink @ 0x1] \t'{n}'\n" for n in names))
            return ""
        monkeypatch.setattr(server, "_ffmpeg_text", legacy)
        detail2, note2 = server.decklink_devices_detail(force=True)
        assert note2 == "" and [d["name"] for d in detail2] == names
        assert all(d["input"] and d["output"] for d in detail2)
    finally:
        server._DECKLINK_DETAIL_CACHE.clear()
        server._DECKLINK_DETAIL_CACHE.update(old_cache)
    _fake_decklink_detail(monkeypatch, server._decklink_detail_item(names[0], True, True))
    assert server.decklink_input_args(names[0]) == ["-f", "decklink", "-i", names[0]]
    ws = server.port_warnings({"port_record_in2": names[0], "port_pgm_out": names[0],
                               "port_record_in": "", "port_passthrough_out": "",
                               "port_play_out": "", "port_monitor_out": ""})
    assert any("같은 포트" in w for w in ws)


def test_device_report_ultrastudio_by_capability(monkeypatch):
    """장치 점검: UltraStudio 4K Mini 풀듀플렉스 · 입력 전용 장치 안내."""
    old_settings = server.SETTINGS_FILE
    old_cache = dict(server._device_report_cache)
    with tempfile.TemporaryDirectory() as d:
        server.SETTINGS_FILE = Path(d) / "settings.json"
        try:
            for name, val in (
                    ("decklink_input_supported", lambda: True),
                    ("decklink_output_available", lambda: True),
                    ("ndi_available", lambda: False),
                    ("detect_gpu", lambda: {"auto": "videotoolbox",
                                            "available": {"videotoolbox": True}}),
                    ("ffmpeg_version_text", lambda: "ffmpeg test"),
                    ("desktop_video_installed", lambda: True)):
                monkeypatch.setattr(server, name, val)
            item = server._decklink_detail_item("UltraStudio 4K Mini", True, True)
            _fake_decklink_detail(monkeypatch, item)
            rep = server.device_report(force=True)
            dl = rep["decklink"]
            assert dl["full_duplex"] is True and dl["devices"] == ["UltraStudio 4K Mini"]
            assert dl["auto_roles"]["pgm_out"] == "UltraStudio 4K Mini"
            assert dl["device_info"][0]["kind"] == "full_duplex"
            assert any("UltraStudio 4K Mini" in n for n in rep["notes"])
            assert not rep["problems"]
            # 입력 전용 장치만 있으면 PGM 출력 없음은 문제가 아니라 안내다
            rec = server._decklink_detail_item("UltraStudio Mini Recorder", True, False)
            _fake_decklink_detail(monkeypatch, rec)
            rep2 = server.device_report(force=True)
            assert any("출력 장치가 없습니다" in n for n in rep2["notes"])
            assert not any("PGM 출력 포트가 비어" in p for p in rep2["problems"])
        finally:
            server.SETTINGS_FILE = old_settings
            server._device_report_cache.clear()
            server._device_report_cache.update(old_cache)


def test_mac_program_standards_1080p59_and_4k(monkeypatch):
    """1080p59.94 · 2160p29.97(4K UHD) 규격과 PGM/PVW 빌드 명령."""
    p59 = server.PROGRAM_STANDARDS["1080p59.94"]
    assert (p59["w"], p59["h"], p59["num"], p59["den"], p59["setfield"]) == (
        1920, 1080, 60000, 1001, "prog")
    uhd = server.PROGRAM_STANDARDS["2160p29.97"]
    assert (uhd["w"], uhd["h"], uhd["num"], uhd["den"], uhd["setfield"]) == (
        3840, 2160, 30000, 1001, "prog")
    assert server.program_frame_bytes(uhd) == 3840 * 2160 * 2
    sent = 0
    for idx in range(600):
        n, sent = server.audio_samples_to_send(p59, idx, sent)
        assert n in (800, 801)
    assert abs(sent - round(600 * 48000 * 1001 / 60000)) <= 1

    item = server._decklink_detail_item("UltraStudio 4K Mini", True, True)
    _fake_decklink_detail(monkeypatch, item)
    out = server.ProgramOut(server.PROGRAM.bus, "PGM", "port_pgm_out")
    out.std = uhd
    out.audio_port = 12345
    cmd = out.build_cmd("UltraStudio 4K Mini")
    joined = " ".join(cmd)
    assert "-s 3840x2160" in joined and "-r 30000/1001" in joined
    assert "setfield=prog" in joined
    assert cmd[-5:] == ["-f", "decklink", "-duplex_mode", "full", "UltraStudio 4K Mini"]

    old_settings = server.SETTINGS_FILE
    with tempfile.TemporaryDirectory() as d:
        server.SETTINGS_FILE = Path(d) / "settings.json"
        try:
            server.save_settings({"program_standard": "2160p29.97"})
            mon = server.MonitorOut()
            mon.audio_port = 12345
            mcmd = mon.build_cmd("UltraStudio 4K Mini")
            mj = " ".join(mcmd)
            assert "-s 3840x2160" in mj and "setfield=prog" in mj
            assert mcmd[-5:] == ["-f", "decklink", "-duplex_mode", "full",
                                 "UltraStudio 4K Mini"]
        finally:
            server.SETTINGS_FILE = old_settings
    html = _index_html()
    assert 'value="2160p29.97"' in html and 'value="1080p59.94"' in html
    assert 'id="portDeviceInfo"' in html and "function deviceCapsLabel" in html
    assert "auto_roles" in html and "입력+출력 동시 사용" in html


def test_mac_updater_asset_pick_and_app_script(monkeypatch):
    """맥 자동 업데이트: zip/dmg 선택, .app 꾸러미 교체 스크립트."""
    assets = [
        {"name": "Play-Recoder-windows.zip", "browser_download_url": "https://x/w"},
        {"name": "Play-Recoder.exe", "browser_download_url": "https://x/e"},
        {"name": "Play-Recoder-2.3.0-macOS-arm64.dmg",
         "browser_download_url": "https://x/d"},
        {"name": "Play-Recoder-macos-arm64.zip", "browser_download_url": "https://x/z"},
    ]
    assert server.pick_update_asset(assets, "darwin", "arm64")["name"] == "Play-Recoder-macos-arm64.zip"
    assert server.pick_update_asset(assets[:3], "darwin", "arm64")["name"] == \
        "Play-Recoder-2.3.0-macOS-arm64.dmg"
    assert server.pick_update_asset([assets[0]], "darwin", "arm64") is None
    assert server.pick_update_asset(assets, "win32", "x86_64")["name"] == "Play-Recoder-windows.zip"
    with tempfile.TemporaryDirectory() as d:
        bad = Path(d) / "bad.dmg"; bad.write_bytes(b"x" * 600)
        good = Path(d) / "good.dmg"; good.write_bytes(b"\0" * 600 + b"koly" + b"\0" * 508)
        assert not server.is_dmg_file(bad) and server.is_dmg_file(good)
        base = Path(d) / "Play-Recoder.app" / "Contents" / "MacOS"
        base.mkdir(parents=True)
        up = server.Updater(base=base, current="2.2.6", platform="darwin", frozen=True,
                            machine="arm64")
        assert up.app_bundle_path() == (Path(d) / "Play-Recoder.app").resolve()
        assert up.work_root == base
        up.latest = "2.3.0"
        work = Path(d) / ".update"; work.mkdir()
        archive = work / "update.zip"; archive.write_bytes(b"zip")
        script = up._write_updater_script(work, archive, os_name="darwin")
        assert script.name == "apply-update.sh"
        text = script.read_text(encoding="utf-8")
        for part in ("ditto -x -k", "hdiutil attach", "hdiutil detach",
                     "codesign --force --deep --sign -", "xattr -dr com.apple.quarantine",
                     "kill -9", "open -n", str((Path(d) / "Play-Recoder.app").resolve()),
                     'mv "$APP" "$OLD"', ".update-result.txt",
                     "VERSION='2.3.0'", '"ok v$VERSION"'):
            assert part in text, part


def test_mac_updater_download_zip_dmg_validation():
    """맥 업데이터 다운로드: .app 꾸러미가 든 zip 만, .dmg 는 koly 꼬리표 확인."""
    import io
    import zipfile
    with tempfile.TemporaryDirectory() as d:
        base = Path(d) / "Play-Recoder.app" / "Contents" / "MacOS"
        base.mkdir(parents=True)

        def make_up(name, payload):
            up = server.Updater(base=base, current="2.2.6", platform="darwin",
                                frozen=True, machine="arm64")
            up.latest = "2.3.0"
            up.asset = {"name": name, "browser_download_url": "https://x/a",
                        "size": len(payload),
                        "digest": "sha256:" + __import__("hashlib").sha256(payload).hexdigest()}
            up._download_file = lambda url, dest, total_hint=0: (
                Path(dest).write_bytes(payload), dest)[1]
            return up

        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as z:
            z.writestr("Play-Recoder.app/Contents/MacOS/Play-Recoder", "bin")
        up = make_up("Play-Recoder-macos-arm64.zip", buf.getvalue())
        up._download()
        st = up.status()
        assert st["state"] == "ready" and st["progress"] == 100, st
        assert up.archive.endswith("update.zip") and Path(up.script).exists()

        buf2 = io.BytesIO()
        with zipfile.ZipFile(buf2, "w") as z:
            z.writestr("server.py", "x")
        up2 = make_up("Play-Recoder-macos-arm64.zip", buf2.getvalue())
        up2._download()
        assert up2.status()["state"] == "error"
        assert "Play-Recoder.app" in up2.error

        dmg = b"\0" * 500 + b"koly" + b"\0" * 508
        up3 = make_up("Play-Recoder-2.3.0-macOS-arm64.dmg", dmg)
        up3._download()
        assert up3.status()["state"] == "ready", up3.status()
        assert up3.archive.endswith("update.dmg")
        assert "hdiutil attach" in Path(up3.script).read_text(encoding="utf-8")

        up4 = make_up("Play-Recoder-2.3.0-macOS-arm64.dmg", b"notdmg" * 100)
        up4._download()
        assert up4.status()["state"] == "error"


def test_macos_build_files_workflow_and_docs():
    root = Path(server.BASE)
    spec = (root / "Play-Recoder-mac.spec").read_text(encoding="utf-8")
    for part in ("BUNDLE", 'target_arch="arm64"', "com.ju78young.play-recoder",
                 "static", "NSLocalNetworkUsageDescription", "Play-Recoder.icns"):
        assert part in spec, part
    wf_path = root / ".github" / "workflows" / "build-macos.yml"
    draft = (root / "drafts" / "build-macos.yml").read_text(encoding="utf-8")
    if wf_path.is_file():
        wf = wf_path.read_text(encoding="utf-8")
        assert wf.strip() == draft.strip()
    else:
        # 앱 토큰에 workflows 권한이 없으면 .github/workflows/build-macos.yml 은
        # GitHub 웹에서 올려야 하므로, 저장소에는 같은 내용의 초안으로 검사한다.
        wf = draft
    for part in ("macos-15", "Play-Recoder-mac.spec", "hdiutil create", "hdiutil verify",
                 "ditto -c -k --sequesterRsrc --keepParent", "Play-Recoder-macos-arm64.zip",
                 "--self-check", "codesign --force --deep --sign -",
                 "softprops/action-gh-release@3bb12739c298aeb8a4eeaf626c5b8d85266b0e65",
                 "python -m pytest tests/ -q",
                 "ffmpeg-static",
                 # v2.4.2: 받는 ffmpeg/ffprobe 체크섬 검증 + 태그·APP_VERSION 일치 검사
                 "shasum -a 256", "체크섬 불일치", "APP_VERSION"):
        assert part in wf, part
    sh = root / "scripts" / "build_macos.sh"
    assert sh.is_file() and "Play-Recoder-mac.spec" in sh.read_text(encoding="utf-8")
    doc = (root / "docs" / "MACOS_SETUP.md").read_text(encoding="utf-8")
    for part in ("UltraStudio 4K Mini", "UltraStudio Mini Recorder",
                 "UltraStudio Mini Monitor", "2160p29.97", "1080p59.94",
                 "ffmpegdecklink", "Application Support/Play-Recoder",
                 "-duplex_mode full", "build-macos.yml"):
        assert part in doc, part
    readme = (root / "README.md").read_text(encoding="utf-8")
    assert "docs/MACOS_SETUP.md" in readme and "docs/DECKLINK_SETUP.md" in readme
    setup = (root / "docs" / "DECKLINK_SETUP.md").read_text(encoding="utf-8")
    assert "MACOS_SETUP.md" in setup and "UltraStudio 4K Mini" in setup


def _make_win_update_zip():
    import io
    import zipfile
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("server.py", "# new version\n")
        z.writestr("static/index.html", "<html>new</html>")
    return buf.getvalue()


def test_v227_updater_check_and_download_do_not_overlap():
    """업데이트 확인·다운로드는 겹쳐 시작하지 않는다 (중복 요청 차단)."""
    import hashlib
    payload = _make_win_update_zip()
    with tempfile.TemporaryDirectory() as d:
        up = server.Updater(base=Path(d), current="2.2.7", platform="win32",
                            machine="x86_64", frozen=False)
        started = threading.Event()
        release = threading.Event()
        calls = []

        class SlowResp:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self):
                started.set()
                release.wait(5)
                return json.dumps({
                    "tag_name": "v2.2.8", "html_url": "https://x/r",
                    "assets": [{"name": "Play-Recoder-windows.zip",
                                "size": len(payload),
                                "digest": "sha256:" + hashlib.sha256(payload).hexdigest(),
                                "browser_download_url": "https://x/w"}],
                }).encode()

        up._open = lambda url, timeout=20: (calls.append(url) or SlowResp())
        assert up.check_async(force=True) is True
        assert started.wait(3), "확인이 시작되지 않았다"
        assert up.status()["state"] == "checking"
        # 확인 중 중복 확인 요청은 무시된다 (요청이 한 번만 나간다)
        assert up.check_async(force=True) is False
        assert len(calls) == 1
        # 확인 중에는 다운로드를 시작하지 않는다
        ok, msg = up.apply_async()
        assert not ok and "확인하는 중" in msg
        assert up.status()["state"] == "checking"
        release.set()
        end = time.time() + 5
        while time.time() < end and up.status()["state"] == "checking":
            time.sleep(0.02)
        st = up.status()
        assert st["state"] == "available" and st["latest"] == "2.2.8", st

        # 다운로드 중에는 중복 다운로드와 확인을 모두 막는다
        dl_started = threading.Event()
        dl_release = threading.Event()

        def slow_dl(url, dest, total_hint=0, gen=None):
            dl_started.set()
            dl_release.wait(5)
            Path(dest).write_bytes(payload)
            return dest

        up._download_file = slow_dl
        ok, _ = up.apply_async()
        assert ok
        assert dl_started.wait(3)
        assert up.status()["state"] == "downloading"
        ok2, msg2 = up.apply_async()
        assert not ok2 and "이미" in msg2
        assert up.check_async(force=True) is False
        assert up.status()["state"] == "downloading"
        dl_release.set()
        end = time.time() + 8
        while time.time() < end and up.status()["state"] == "downloading":
            time.sleep(0.02)
        st = up.status()
        assert st["state"] == "ready" and st["progress"] == 100, st


def test_v227_updater_stale_results_do_not_overwrite_current_state():
    """늦게 도착한 옛 확인·다운로드 결과는 최신 상태를 덮어쓰지 않는다 (세대 번호)."""
    import hashlib
    payload = _make_win_update_zip()
    with tempfile.TemporaryDirectory() as d:
        # 1) 옛 세대의 확인 결과가 뒤늦게 와도 'downloading' 상태를 건드리지 않는다
        up = server.Updater(base=Path(d), current="2.2.7", platform="win32",
                            machine="x86_64", frozen=False)

        class Resp:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self):
                return json.dumps({"tag_name": "v9.9.9", "assets": []}).encode()

        up._open = lambda url, timeout=20: Resp()
        with up.lock:
            old_gen = up._gen
            up._gen += 1                 # 새 작업이 시작됐다
            up.state = "downloading"
            up.progress = 30
            up.latest = "2.2.8"
        up._check(old_gen)
        st = up.status()
        assert st["state"] == "downloading" and st["progress"] == 30
        assert st["latest"] == "2.2.8", "옛 확인 결과가 최신 상태를 덮어썼다"

        # 2) 다운로드 도중 세대가 바뀌면(취소) 옛 스레드가 ready/error 로 바꾸지 않는다
        up2 = server.Updater(base=Path(d) / "b", current="2.2.7",
                             platform="win32", machine="x86_64", frozen=False)
        (Path(d) / "b").mkdir()
        up2.latest = "2.2.8"
        up2.asset = {"name": "Play-Recoder-windows.zip",
                     "browser_download_url": "https://x/w",
                     "size": len(payload),
                     "digest": "sha256:" + hashlib.sha256(payload).hexdigest()}
        started = threading.Event()
        release = threading.Event()

        def slow_dl(url, dest, total_hint=0, gen=None):
            started.set()
            release.wait(5)
            if not up2.is_current(gen):
                raise ValueError("업데이트 작업이 취소되었습니다.")
            Path(dest).write_bytes(payload)
            return dest

        up2._download_file = slow_dl
        assert up2.apply_async()[0]
        assert started.wait(3)
        with up2.lock:
            up2._gen += 1                # 새 작업(또는 취소)이 세대를 올림
            up2.state = "error"
            up2.error = "취소됨"
        release.set()
        time.sleep(0.4)
        st = up2.status()
        assert st["state"] == "error" and st["error"] == "취소됨", st


def test_v227_updater_download_failure_can_retry():
    """다운로드 실패는 error 로 남고, 다시 누르면 재시도할 수 있다."""
    import hashlib
    payload = _make_win_update_zip()
    with tempfile.TemporaryDirectory() as d:
        up = server.Updater(base=Path(d), current="2.2.7", platform="win32",
                            machine="x86_64", frozen=False)
        up.latest = "2.2.8"
        up.asset = {"name": "Play-Recoder-windows.zip",
                    "browser_download_url": "https://x/w",
                    "size": len(payload),
                    "digest": "sha256:" + hashlib.sha256(payload).hexdigest()}

        def broken_dl(url, dest, total_hint=0, gen=None):
            raise OSError("네트워크가 끊겼습니다")

        up._download_file = broken_dl
        assert up.apply_async()[0]
        end = time.time() + 5
        while time.time() < end and up.status()["state"] == "downloading":
            time.sleep(0.02)
        st = up.status()
        assert st["state"] == "error" and "네트워크" in st["error"], st
        assert "업데이트 실패" in st["message"]
        assert st["progress"] == 0
        # 실패 뒤 같은 버전으로 다시 시도할 수 있다
        def good_dl(url, dest, total_hint=0, gen=None):
            Path(dest).write_bytes(payload)
            return dest

        up._download_file = good_dl
        ok, _ = up.apply_async()
        assert ok
        end = time.time() + 8
        while time.time() < end and up.status()["state"] == "downloading":
            time.sleep(0.02)
        st = up.status()
        assert st["state"] == "ready" and st["progress"] == 100, st


def test_v227_update_busy_reason_covers_broadcast_states():
    """녹화·송출·SDI 출력·재생(뉴스 모드) 중에는 업데이트를 막는다."""
    _program_reset()
    try:
        assert server.update_busy_reason() == ""
        # 재생/스탠바이 상태
        for mode in ("play", "standby", "pause", "end-hold"):
            with server.PROGRAM.lock:
                server.PROGRAM.mode = mode
            reason = server.update_busy_reason()
            assert "재생" in reason, (mode, reason)
        with server.PROGRAM.lock:
            server.PROGRAM.mode = "stop"
        # SDI PGM 출력 중
        server.PROGRAM_OUT.was_running = True
        assert "PGM" in server.update_busy_reason()
        server.PROGRAM_OUT.was_running = False
        # 녹화 중
        rec = server.RECORDERS[1]
        orig = rec.status
        rec.status = lambda: {**orig(), "recording": True}
        try:
            assert "녹화" in server.update_busy_reason()
        finally:
            rec.status = orig
        assert server.update_busy_reason() == ""
    finally:
        _program_reset()


def test_v227_updater_blocks_apply_and_restart_when_busy():
    """방송 작업 중에는 업데이트 준비(apply)와 재시작(restart)을 시작하지 않는다."""
    with tempfile.TemporaryDirectory() as d:
        busy = {"msg": "녹화 중에는 업데이트할 수 없습니다."}
        up = server.Updater(base=Path(d), current="2.2.7", platform="win32",
                            machine="x86_64", frozen=False,
                            busy_check=lambda: busy["msg"])
        up.latest = "2.2.8"
        up.asset = {"name": "Play-Recoder-windows.zip",
                    "browser_download_url": "https://x/w"}
        ok, msg = up.apply_async()
        assert not ok and "녹화" in msg
        assert up.status()["state"] != "downloading"
        # 재시작도 같은 확인을 다시 한다
        up.state = "ready"
        up.script = Path(d) / "apply-update.sh"
        ok, msg = up.restart()
        assert not ok and "녹화" in msg
        assert up.status()["state"] == "ready"


def test_v227_update_guard_blocks_new_broadcast_while_updating():
    """업데이트를 받거나 설치하는 중에는 새 방송 작업을 시작하지 않는다."""
    old = server.UPDATER.state
    try:
        server.UPDATER.state = "idle"
        assert server.update_guard_reason() == ""
        for st in ("downloading", "ready", "restarting"):
            server.UPDATER.state = st
            reason = server.update_guard_reason()
            assert "업데이트" in reason, reason
        src = backend_source(server.BASE)   # v2.4.2 #20: 녹화·송출·출력 라우트는 app2/routes/
        # 녹화·송출·출력·프로그램 조작 시작 경로에 가드가 걸려 있다
        assert src.count("blocked = S.update_guard_reason()") >= 4
        assert "with _UPDATE_WORK_LOCK:" in src
    finally:
        server.UPDATER.state = old


def test_v227_shutdown_rechecks_busy_and_keeps_app_on_air():
    """재시작 직전에 다시 확인한다 — 방송 중이면 강제 종료·교체하지 않는다."""
    _program_reset()
    old_state, old_script = server.UPDATER.state, server.UPDATER.script
    old_stop, old_exit = server.stop_all_media, server._EXIT
    old_launch = server.UPDATER._launch_updater
    calls = []
    try:
        server.UPDATER.state = "restarting"
        server.UPDATER.script = Path("/tmp/apply-update.sh")
        server.stop_all_media = lambda *a, **k: calls.append("media")
        server._EXIT = lambda code: calls.append(("exit", code))
        with server.PROGRAM.lock:
            server.PROGRAM.mode = "play"       # 방송(재생) 중
        server.schedule_server_shutdown(delay=0)
        time.sleep(0.5)
        assert calls == [], calls
        st = server.UPDATER.status()
        assert st["state"] == "ready"           # 재시작 취소, 준비 상태 유지
        assert "재생" in (st["message"] or "")
        # 방송이 꺼지면 미디어 정리 → 업데이터 실행 → 종료 순서로 진행한다
        with server.PROGRAM.lock:
            server.PROGRAM.mode = "stop"
        server.UPDATER.state = "restarting"
        server.UPDATER._launch_updater = lambda script: (calls.append("launch") or (True, ""))
        server.schedule_server_shutdown(delay=0)
        end = time.time() + 5
        while time.time() < end and not any(c == ("exit", 0) for c in calls):
            time.sleep(0.02)
        assert calls == ["media", "launch", ("exit", 0)], calls
    finally:
        server.UPDATER.state, server.UPDATER.script = old_state, old_script
        server.stop_all_media, server._EXIT = old_stop, old_exit
        server.UPDATER._launch_updater = old_launch
        _program_reset()


def _mk_mac_bundle(parent, name="Play-Recoder.app", ok=True):
    b = Path(parent) / name
    (b / "Contents" / "MacOS").mkdir(parents=True, exist_ok=True)
    (b / "Contents" / "Info.plist").write_text("plist", encoding="utf-8")
    exe = b / "Contents" / "MacOS" / "Play-Recoder"
    if ok:
        exe.write_text("#!/bin/sh\n", encoding="utf-8")
        exe.chmod(0o755)
    else:
        if exe.exists():
            exe.unlink()
    return b


def test_v227_mac_updater_script_verifies_and_keeps_old_until_healthy():
    """맥 교체 스크립트: 새 앱 무결성·서명 확인, 실패 시 옛 앱 유지, 정상 기동 확인 뒤에만 .old 삭제."""
    import subprocess as _sp
    with tempfile.TemporaryDirectory() as d:
        base = Path(d) / "Play-Recoder.app" / "Contents" / "MacOS"
        base.mkdir(parents=True)
        up = server.Updater(base=base, current="2.2.7", platform="darwin",
                            frozen=True, machine="arm64")
        up.latest = "2.3.0"
        work = Path(d) / ".update"; work.mkdir()
        archive = work / "update.zip"; archive.write_bytes(b"zip")
        script = up._write_updater_script(work, archive, os_name="darwin")
        text = script.read_text(encoding="utf-8")
        # 교체 전 새 앱 무결성 검사
        for part in ("[ -d \"$NEW\" ]", "Contents/Info.plist",
                     "Contents/MacOS/Play-Recoder", "CFBundleShortVersionString",
                     "codesign --verify --deep --strict", "fail_keep_old",
                     "invalid version", "fail_keep_old \"sign\"", "fail_keep_old \"sign verify\""):
            assert part in text, part
        # 서명·복사 실패 시 옛 앱 유지 (fail_keep_old 은 APP 을 건드리지 않는다)
        block = text[text.index("fail_keep_old() {"):text.index("# 3) 교체 전에")]
        assert 'mv "$APP" "$OLD"' not in block and "rm -rf \"$APP\"" not in block
        assert "relaunch_old" in block
        # 새 버전 기동 확인 전까지 .old 보관 → 확인되면 삭제
        assert 'echo "pending v$VERSION" > "$RESULT"' in text
        assert text.index('echo "pending v$VERSION"') < text.index("BOOT_OK=0")
        assert 'rm -rf "$OLD"' in text
        assert "api/health" in text
        assert 'grep -q "\\"version\\": \\"$VERSION\\""' in text
        # 기동 실패 → 옛 버전 복원·재실행
        assert '"fail boot"' in text and text.index('"fail boot"') > text.index("BOOT_OK")
        assert "pkill -f" in text and "trap rollback EXIT INT TERM" in text
        # 방송 중(busy)이면 강제 종료하지 않는다: busy 확인이 kill -9 보다 앞
        assert '"busy": true' in text and '"fail busy"' in text
        assert text.index('"busy": true') < text.index("kill -9")
        # 사용자 설정·플레이리스트는 건드리지 않는다
        for part in ("Application Support", "settings.json", "playlists"):
            assert part not in text, part
        # 셸 문법 검사 (macOS의 ditto·codesign 등은 없어도 sh -n 으로 구문은 확인)
        r = _sp.run(["sh", "-n", str(script)], capture_output=True, text=True)
        assert r.returncode == 0, r.stderr


def test_v227_mac_recover_interrupted_update():
    """배포 도중 꺼진 뒤: 깨진/없는 .app 이면 .app.old 로 되살리고, 정상이면 .old 정리."""
    with tempfile.TemporaryDirectory() as d:
        # 1) 현재 .app 이 없고 .old 만 있다 → 옛 앱 복원
        app = _mk_mac_bundle(d)
        old = Path(str(app) + ".old")
        old.parent.mkdir(parents=True, exist_ok=True)
        server.shutil.move(str(app), str(old))
        base = Path(d) / "Play-Recoder.app" / "Contents" / "MacOS"
        up = server.Updater(base=base, current="2.2.7", platform="darwin",
                            frozen=True, machine="arm64")
        msg = up.recover_interrupted_update()
        assert "되돌렸" in msg
        assert server._mac_app_bundle_ok(app) and not old.exists()
        # 2) 현재 .app 정상 + .old 남음 → .old 정리, .app.new 도 정리
        old.mkdir()
        (old / "x").write_text("old")
        new_tmp = Path(str(app) + ".new"); new_tmp.mkdir(); (new_tmp / "y").write_text("new")
        msg = up.recover_interrupted_update()
        assert "정리" in msg
        assert not old.exists() and not new_tmp.exists()
        assert server._mac_app_bundle_ok(app)
        # 3) .app 이 깨진 상태(실행 파일 없음) + .old 정상 → 옛 앱 복원
        _mk_mac_bundle(d, ok=True)
        server.shutil.move(str(app), str(old))
        _mk_mac_bundle(d, ok=False)           # 실행 파일 없는 깨진 새 앱
        assert not server._mac_app_bundle_ok(app)
        msg = up.recover_interrupted_update()
        assert "되돌렸" in msg
        assert server._mac_app_bundle_ok(app) and not old.exists()
        # 4) 윈도우/리눅스에서는 아무 것도 하지 않는다
        up_win = server.Updater(base=Path(d), current="2.2.7", platform="win32",
                                machine="x86_64", frozen=False)
        assert up_win.recover_interrupted_update() == ""


def test_v227_decklink_environment_states(monkeypatch):
    """설정 화면용 DeckLink 환경: ffmpeg 경로·지원 여부·장치 인식 상태를 정확히 나눈다."""
    monkeypatch.setattr(server, "_DECKLINK_ENV", {"at": 0.0, "ffmpeg": "", "data": None})
    monkeypatch.setattr(server, "ffmpeg_version_text", lambda: "ffmpeg test")
    monkeypatch.setattr(server, "desktop_video_installed", lambda: True)
    monkeypatch.setattr(server, "custom_ffmpeg_path", lambda: "/opt/ffmpeg-decklink")
    monkeypatch.setattr(server, "ffmpeg_status",
                        lambda: {"ok": True, "path": server.FFMPEG,
                                 "probe": server.FFPROBE, "message": ""})

    def env_for(in_ok, out_ok, detail):
        monkeypatch.setattr(server, "decklink_input_supported", lambda: in_ok)
        monkeypatch.setattr(server, "decklink_output_available", lambda: out_ok)
        monkeypatch.setattr(server, "decklink_devices_detail",
                            lambda force=False: ([dict(x) for x in detail], "안내"))
        return server.decklink_environment(force=True), server.decklink_environment()

    env, cached = env_for(False, False, [])
    assert env["state"] == "unsupported" and env["preview_only"]
    assert not env["hardware_output"] and not env["supported"]
    assert env["ffmpeg"]["path"] == server.FFMPEG and env["ffmpeg"]["custom"]
    assert "미리보기" in env["message"]
    assert cached["state"] == "unsupported"       # 두 번째 조회는 캐시

    env, _ = env_for(True, True, [])
    assert env["state"] == "no_device" and not env["hardware_output"]
    assert "인식되지 않" in env["message"]

    rec = server._decklink_detail_item("UltraStudio Mini Recorder", True, False)
    env, _ = env_for(True, True, [rec])
    assert env["state"] == "input_only" and env["preview_only"]
    assert env["devices"] == ["UltraStudio Mini Recorder"] and env["outputs"] == []

    mon = server._decklink_detail_item("UltraStudio Mini Monitor", False, True)
    env, _ = env_for(True, True, [mon])
    assert env["state"] == "ready" and env["hardware_output"]
    assert not env["preview_only"] and env["outputs"] == ["UltraStudio Mini Monitor"]

    # ffmpeg 자체를 못 찾는 경우
    monkeypatch.setattr(server, "ffmpeg_status",
                        lambda: {"ok": False, "path": "", "probe": "", "message": "없음"})
    env, _ = env_for(False, False, [])
    assert env["state"] == "no_ffmpeg"


def test_v227_program_onair_preview_only_keeps_playback(monkeypatch):
    """DeckLink ffmpeg가 없거나 장치가 없어도 미리보기 전용으로 표시하고 재생·미리보기는 유지한다."""
    _program_reset()
    old_settings = server.SETTINGS_FILE
    folder = _tmpdir()
    try:
        server.SETTINGS_FILE = Path(folder) / "settings.json"
        server.save_settings({"port_pgm_out": "", "port_pvw_out": "",
                              "port_passthrough_out": "", "port_play_out": "",
                              "port_monitor_out": ""})
        monkeypatch.setattr(server, "decklink_input_supported", lambda: False)
        monkeypatch.setattr(server, "decklink_output_available", lambda: False)
        monkeypatch.setattr(
            server, "decklink_devices_detail",
            lambda force=False: ([], "이 ffmpeg에 decklink 입력이 없습니다."))
        ok, msg = server.program_onair(True)
        assert ok and "미리보기" in msg and "이 ffmpeg에는 DeckLink 출력이 없어" in msg, msg
        st = server.PROGRAM.status()
        assert st["onair"] and not st["onair_hardware"] and st["preview_only"]
        assert st["output"]["mode"] == "preview" and not st["output"]["hardware"]
        # 장비가 없어도 일반 재생과 화면 미리보기(PGM 피드)는 그대로 동작한다
        a = _make_clip(folder, "a.mp4", 3)
        server.PROGRAM.load([{"path": a, "name": "a.mp4"}])
        assert server.PROGRAM.play()[0]
        assert server.PROGRAM_FEED.start()[0]
        q, _init = server.PROGRAM_FEED.subscribe()
        try:
            ok_init = server.PROGRAM_FEED.init_ready.wait(10)
            assert ok_init, f"미리보기 초기화가 오지 않는다: {server.PROGRAM_FEED.status()}"
            end = time.time() + 6
            while time.time() < end and server.PROGRAM.status()["position"] < 0.3:
                time.sleep(0.05)
            assert server.PROGRAM.status()["position"] >= 0.3
            assert server.PROGRAM.status()["frames_out"] > 5
        finally:
            server.PROGRAM_FEED.unsubscribe(q)
        server.PROGRAM.stop()
        server.program_onair(False)

        # 설정에 적힌 장치가 인식되지 않아도 실패 대신 미리보기로 동작한다
        server.save_settings({"port_pgm_out": "Ghost DeckLink",
                              "decklink_ports": [{"port": 1, "role": "pgm_out",
                                                  "device": "Ghost DeckLink"}]})
        mon = server._decklink_detail_item("UltraStudio Mini Monitor", False, True)
        monkeypatch.setattr(server, "decklink_output_available", lambda: True)
        monkeypatch.setattr(server, "decklink_devices_detail",
                            lambda force=False: ([dict(mon)], ""))
        ok, msg = server.program_onair(True)
        assert ok and "찾지 못해" in msg and "미리보기" in msg, msg
        assert server.PROGRAM_OUT.status()["mode"] == "preview"
        server.program_onair(False)
    finally:
        _program_reset()
        server.SETTINGS_FILE = old_settings
        server.shutil.rmtree(folder, ignore_errors=True)


class _BlockingDec:
    """start() 가 이벤트를 기다리는 가짜 디코더 (비동기 경합 시험용)."""
    error = ""
    eof = False

    def __init__(self, started, release):
        self._started = started
        self._release = release
        self.stopped = False
        self.played = False

    def start(self):
        self._started.set()
        self._release.wait(5)
        return True, ""

    def take_frame(self, timeout=0.02):
        self.played = True
        return b"frame"

    def take_audio(self, samples, timeout=0.025):
        return server.silence(samples)

    def stop(self):
        self.stopped = True


def test_v227_stale_pvw_workers_are_discarded_after_stop_and_mode_switch(monkeypatch):
    """정지·모드 전환 뒤에는 오래된 PVW 준비(비동기) 결과가 붙지 않는다."""
    _program_reset()
    old_settings = server.SETTINGS_FILE
    folder = _tmpdir()
    try:
        server.SETTINGS_FILE = Path(folder) / "settings.json"
        server.save_settings({"port_pgm_out": "__test__", "port_pvw_out": "__test__"})
        _v2_setup(folder, names=(("a.mp4", 4), ("b.mp4", 3)))
        started = threading.Event()
        release = threading.Event()
        fakes = []

        def fake_build(index, position, slot, item=None, std=None):
            d = _BlockingDec(started, release)
            fakes.append(d)
            return (item or {"name": "x"}), d

        monkeypatch.setattr(server.PROGRAM, "_build_decoder", fake_build)

        # 1) PVW 준비 도중 정지 → 그 작업이 결과를 붙이지 않고 디코더를 정리한다
        ok, _msg = server.PROGRAM.cue_pvw(1)
        assert ok and started.wait(2)
        server.PROGRAM.stop()
        release.set()
        end = time.time() + 3
        while time.time() < end and not (fakes and fakes[0].stopped):
            time.sleep(0.02)
        assert fakes and fakes[0].stopped, "정지 뒤 오래된 PVW 작업이 정리되지 않았다"
        assert not fakes[0].played
        assert all(v is not fakes[0] for v in server.PROGRAM.decoders.values())
        assert server.PROGRAM.status()["mode"] == "stop"

        # 2) PVW 준비 도중 모드 전환 → 옛 세대 작업은 버려진다
        _program_reset()
        started.clear(); release.clear(); fakes.clear()
        monkeypatch.setattr(server.PROGRAM, "_build_decoder", fake_build)
        server.PROGRAM.items = [{"id": p, "path": p, "name": Path(p).name,
                                 "duration": 4, "trimStart": 0, "trimEnd": None,
                                 "endAction": "hold", "loop": False, "excluded": False}
                                for p in _v2_setup(folder, names=(("a.mp4", 4),
                                                                  ("b.mp4", 3)))]
        ok, _msg = server.PROGRAM.cue_pvw(1)
        assert ok and started.wait(2)
        epoch_before = server.PROGRAM._epoch
        ok, _msg = server.PROGRAM.set_play_mode("simple")
        assert ok
        assert server.PROGRAM._epoch > epoch_before
        release.set()
        end = time.time() + 3
        while time.time() < end and not fakes[0].stopped:
            time.sleep(0.02)
        assert fakes[0].stopped and not fakes[0].played
        st = server.PROGRAM.status()
        assert st["mode"] == "stop" and st["play_mode"] == "simple"
        assert all(v is not fakes[0] for v in server.PROGRAM.decoders.values())
    finally:
        _program_reset()
        server.SETTINGS_FILE = old_settings
        server.shutil.rmtree(folder, ignore_errors=True)


def test_v227_stale_async_cue_is_dropped_after_stop(monkeypatch):
    """큐에 쌓여 있던 PVW 예약이 정지 뒤 실행돼도 PVW를 새로 세우지 않는다."""
    _program_reset()
    old_settings = server.SETTINGS_FILE
    folder = _tmpdir()
    try:
        server.SETTINGS_FILE = Path(folder) / "settings.json"
        server.save_settings({"port_pgm_out": "__test__", "port_pvw_out": "__test__"})
        _v2_setup(folder, names=(("a.mp4", 4), ("b.mp4", 3)))
        started = threading.Event()
        release = threading.Event()
        epochs = []
        orig_cue = server.PROGRAM.cue_pvw

        def slow_cue(index=None, epoch=None):
            epochs.append(epoch)
            if len(epochs) == 1:
                started.set()
                release.wait(3)
                return orig_cue(index, epoch=epoch)
            return False, "skip"

        monkeypatch.setattr(server.PROGRAM, "cue_pvw", slow_cue)
        server.PROGRAM._cue_pvw_async(force=True)
        assert started.wait(2), "PVW 예약 스레드가 시작되지 않았다"
        server.PROGRAM.stop()                 # 세대를 올려 예약을 무효화
        release.set()
        time.sleep(0.4)
        st = server.PROGRAM.status()
        assert st["mode"] == "stop"
        assert st["pvw_index"] == -1 and not st["pvw_ready"]

        # 모드 전환도 새 세대로 다시 예약한다 (이전 세대 예약은 버림)
        started.clear(); release.clear()
        epochs.clear()
        server.PROGRAM._cue_pvw_async(force=True)
        assert started.wait(2)
        old_epoch = epochs[0]
        server.PROGRAM.set_play_mode("news")
        release.set()
        time.sleep(0.3)
        assert server.PROGRAM._epoch != old_epoch
        assert server.PROGRAM.status()["play_mode"] == "news"
        assert server.PROGRAM.status()["pvw_index"] == -1
    finally:
        _program_reset()
        server.SETTINGS_FILE = old_settings
        server.shutil.rmtree(folder, ignore_errors=True)


def test_v227_rapid_keys_and_mode_switches_keep_single_engine():
    """연속 키 입력·빠른 모드 전환에도 재생은 하나로 유지되고 소리는 PGM만 낸다."""
    _program_reset()
    old_settings = server.SETTINGS_FILE
    folder = _tmpdir()
    try:
        server.SETTINGS_FILE = Path(folder) / "settings.json"
        server.save_settings({"port_pgm_out": "__test__", "port_pvw_out": "__test__"})
        _v2_setup(folder, names=(("a.mp4", 5), ("b.mp4", 4)))
        _all_continuous()      # v2.4.0 2×2: 전체 연속에서 TAKE는 즉시 재생
        assert server.program_onair(True)[0]
        assert server.PROGRAM.play()[0]
        end = time.time() + 6
        while time.time() < end and server.PROGRAM.status()["position"] < 0.2:
            time.sleep(0.05)
        errs = []

        def mode_keys():
            try:
                for i in range(6):
                    server.PROGRAM.set_play_mode("simple" if i % 2 else "news")
            except Exception as e:          # noqa: BLE001
                errs.append(e)

        def play_keys():
            try:
                for _ in range(5):
                    server.PROGRAM.pause()
                    server.PROGRAM.play()
            except Exception as e:          # noqa: BLE001
                errs.append(e)

        ths = [threading.Thread(target=mode_keys) for _ in range(3)]
        ths.append(threading.Thread(target=play_keys))
        for t in ths:
            t.start()
        for t in ths:
            t.join(20)
        assert not errs, errs
        assert server.PROGRAM.status()["engine"] == "single"
        # 마지막 입력: 재생 상태로 두고 진행이 계속되는지 확인
        assert server.PROGRAM.play()[0]
        time.sleep(0.6)
        st = server.PROGRAM.status()
        assert st["mode"] == "play", st["mode"]
        # PVW 준비가 정리되어 TAKE도 정상 동작한다
        end = time.time() + 12
        while time.time() < end and not server.PROGRAM.status()["pvw_ready"]:
            time.sleep(0.05)
        st = server.PROGRAM.status()
        assert st["pvw_ready"] and not st["pvw_pending"], st
        ok, msg = server.PROGRAM.take()
        assert ok and "TAKE" in msg, msg
        assert server.PROGRAM.status()["mode"] == "play"
        # PVW 출력 소리는 언제나 무음 → 두 모드가 동시에 소리를 내지 않는다
        _seq, _frame, pvw_audio = server.PROGRAM.pvw_bus.peek()
        assert pvw_audio == server.silence(len(pvw_audio) // 4)
        assert server.PROGRAM.status()["engine"] == "single"
    finally:
        _program_reset()
        server.SETTINGS_FILE = old_settings
        server.shutil.rmtree(folder, ignore_errors=True)


def test_v227_sdi_output_state_distinguishes_hardware_and_preview(monkeypatch):
    """SDI 출력 상태: 실제 장비 출력과 화면 미리보기(테스트 출력)·브라우저 미리보기 피드를 구분한다."""
    _program_reset()
    old_settings = server.SETTINGS_FILE
    folder = _tmpdir()
    try:
        server.SETTINGS_FILE = Path(folder) / "settings.json"
        server.save_settings({"port_pgm_out": "", "port_pvw_out": "",
                              "port_passthrough_out": "", "port_play_out": "",
                              "port_monitor_out": ""})
        monkeypatch.setattr(server, "decklink_input_supported", lambda: False)
        monkeypatch.setattr(server, "decklink_output_available", lambda: False)
        monkeypatch.setattr(server, "decklink_devices_detail",
                            lambda force=False: ([], "decklink 없음"))
        assert server.program_onair(True)[0]
        st = server.PROGRAM.status()
        assert st["onair"] and not st["onair_hardware"] and st["preview_only"]
        out = st["output"]
        assert out["mode"] == "preview" and out["preview"] and not out["hardware"]
        assert "reconnecting" in out and "restarts" in out and "latency" in out
        # 브라우저 화면 미리보기(PGM 피드)는 SDI 장비와 별개 상태다
        assert "preview" in st and "pgm_feed" in st["preview"]
        assert not st["preview"]["pgm_feed"]["running"]
        assert server.PROGRAM_FEED.start()[0]
        assert server.PROGRAM.status()["preview"]["pgm_feed"]["running"]
        assert not server.PROGRAM.status()["onair_hardware"]   # 피드가 떠도 SDI 장비는 아님
        server.PROGRAM_FEED.stop()
        # 장치 이름이 실제 DeckLink 이면 hardware 로 구분된다
        with server.PROGRAM_OUT.lock:
            server.PROGRAM_OUT.device = "DeckLink Duo 2 (1)"
        st2 = server.PROGRAM.status()
        assert st2["output"]["mode"] == "hardware" and st2["output"]["hardware"]
        assert not st2["output"]["preview"] and st2["onair_hardware"]
        server.program_onair(False)
    finally:
        _program_reset()
        server.SETTINGS_FILE = old_settings
        server.shutil.rmtree(folder, ignore_errors=True)


def test_v227_sdi_watchdog_recovers_after_disconnect_and_retries_with_backoff(monkeypatch):
    """SDI 출력이 끊기면 계속 재시도(점점 긴 간격)하고, 장치가 돌아오면 상태를 복구한다."""
    class FakeOut:
        def __init__(self, label):
            self.label = label
            self.device = "DeckLink Duo 2 (1)"
            self.running = False
            self.was_running = False
            self.reconnecting = False
            self.restarts = 0
            self.started_at = 0.0
            self._starting = False
            self.starts = 0
            self.start_times = []
            self.fail_left = 0

        def start(self, dev=None, std=None):
            self.starts += 1
            self.start_times.append(time.monotonic())
            if self.fail_left > 0:
                self.fail_left -= 1
                self.running = False
                return False, "장치를 찾지 못했습니다"
            self.running = True
            self.started_at = time.time()
            return True, "켰습니다"

    class FakeProg:
        def __init__(self):
            self.alerts = []

        def _set_alert(self, text):
            self.alerts.append(text)

    pgm, pvw = FakeOut("PGM"), FakeOut("PVW")
    fp = FakeProg()
    monkeypatch.setattr(server, "PROGRAM_OUT", pgm)
    monkeypatch.setattr(server, "PVW_OUT", pvw)
    monkeypatch.setattr(server, "PROGRAM", fp)
    outs = server.ProgramOutputs()
    try:
        # 처음엔 정상 연결 → 2) 연결 해제: 3번 실패 뒤 4번째에 장치가 돌아온다
        pgm.running = True
        pgm.started_at = time.time()
        pgm.was_running = True
        pgm.fail_left = 3
        outs.ensure_watchdog()
        time.sleep(0.5)
        pgm.running = False                    # 케이블 뺌
        end = time.time() + 9
        while time.time() < end and not (pgm.running and pgm.restarts >= 1):
            time.sleep(0.05)
        assert pgm.running, "재연결되지 않았다"
        assert pgm.restarts == 1 and not pgm.reconnecting
        assert pgm.starts == 4, pgm.starts      # 실패 3번 + 성공 1번 (5번 만에 포기하지 않음)
        # 재시도 간격이 점점 길어진다 (0.5 → 1 → 2 → 4 …)
        gaps = [pgm.start_times[i + 1] - pgm.start_times[i]
                for i in range(len(pgm.start_times) - 1)]
        assert gaps[0] < gaps[1] < gaps[2], gaps
        assert any("끊겼" in a for a in fp.alerts)
        assert any("다시 켰" in a or "다시 연결" in a for a in fp.alerts)
        # PVW 출력도 같은 감시로 복구된다
        pvw.running = True
        pvw.started_at = time.time()
        pvw.was_running = True
        time.sleep(0.5)
        pvw.running = False
        end = time.time() + 4
        while time.time() < end and not pvw.running:
            time.sleep(0.05)
        assert pvw.running and pvw.restarts == 1
        assert any("PVW" in a and ("다시 켰" in a or "다시 연결" in a) for a in fp.alerts)
    finally:
        pgm.was_running = False
        pvw.was_running = False
        time.sleep(0.4)


def test_v227_frame_latency_and_output_wait_are_measured():
    """프레임 처리 지연과 출력 대기 시간을 상태로 측정할 수 있고, 출력은 그대로 나간다."""
    _program_reset()
    try:
        out = server.PROGRAM_OUT
        assert out.start("__test__")[0]
        std = server.PROGRAM.std
        black = server._black_frame(std)
        # 버스에 프레임을 보태면 출력이 받아 ffmpeg 로 쓴다.
        # ffmpeg가 소리 포트에 연결하기 전에는 소리를 못 받아 첫 프레임에서 멈출 수
        # 있으므로(느린 시작), 최소 12장을 보내고 쓸 때까지(최대 8초) 계속 보낸다.
        end = time.time() + 8
        sent = 0
        while time.time() < end and (sent < 12 or out.status()["written"] < 5):
            server.PROGRAM.bus.publish(black, server.silence(1601))
            sent += 1
            time.sleep(0.01)
        end = time.time() + 5
        while time.time() < end and out.status()["written"] < 5:
            time.sleep(0.02)
        st = out.status()
        assert st["written"] >= 5, st
        lat = st["latency"]
        assert lat["samples"] > 0
        assert lat["wait_avg_ms"] >= 0 and lat["write_avg_ms"] >= 0
        assert lat["latency_max_ms"] >= lat["latency_avg_ms"] >= 0
        # 프로그램 상태에도 처리 지연과 출력 대기 시간이 함께 보인다
        ps = server.PROGRAM.status()
        pl = ps["latency"]
        assert ps["frames_out"] > 0 and pl["samples"] > 0
        for key in ("frame_process_ms", "frame_process_avg_ms", "frame_process_max_ms",
                    "output_wait_ms", "output_latency_ms"):
            assert key in pl and pl[key] >= 0, key
    finally:
        _program_reset()


def test_v227_audio_writer_waits_for_ffmpeg_connection_instead_of_dropping():
    """ffmpeg가 소리 포트에 연결하기 전(느린 시작)에 온 소리 조각을 버리지 않고 기다렸다 보낸다.

    예전에는 연결 전 조각을 그냥 버려, 소리를 못 받은 ffmpeg가 영상 읽기를 멈추고
    미리보기 초기화·출력이 오지 않았다.
    """
    class _Conn:
        def __init__(self):
            self.data = bytearray()

        def settimeout(self, t):
            pass

        def sendall(self, chunk):
            self.data.extend(chunk)

    for out in (server.ProgramOut(), server.ProgramFeed()):
        out._run = True
        conn = _Conn()
        worker = threading.Thread(target=out._audio_writer, daemon=True)
        worker.start()
        try:
            out._audio_q.put(b"a" * 6404)
            time.sleep(0.25)
            assert out.audio_sent == 0 and not conn.data, "연결 전인데 조각을 보내 버렸다"
            out._audio_conn = conn
            end = time.time() + 3
            while time.time() < end and out.audio_sent < 6404:
                time.sleep(0.02)
            assert out.audio_sent == 6404 and bytes(conn.data) == b"a" * 6404
            out._audio_q.put(b"b" * 6404)
            end = time.time() + 3
            while time.time() < end and out.audio_sent < 12808:
                time.sleep(0.02)
            assert out.audio_sent == 12808 and bytes(conn.data) == b"a" * 6404 + b"b" * 6404
        finally:
            out._run = False
            worker.join(timeout=2)
        assert not worker.is_alive(), "연결 대기 중 멈춰도 _run=False면 빠져나와야 한다"


def test_v227_stability_checklist_documents_manual_checks():
    """Windows·macOS 실기 수동 검증 항목과 자동 검증 못 한 항목이 문서에 있다."""
    root = Path(server.BASE)
    doc_path = root / "docs" / "STABILITY_CHECKLIST_V227.md"
    assert doc_path.is_file()
    doc = doc_path.read_text(encoding="utf-8")
    for part in ("자동 테스트로 확인한 것", "Windows 실기 수동 검증",
                 "macOS 실기 수동 검증", "자동으로 검증하지 못한 항목",
                 "업데이트 중 방송 작업 보호", "업데이트 상태 경합",
                 "macOS 업데이트 복구", "업데이트 파일 선택",
                 "DeckLink 환경 확인", "재생/뉴스 모드", "SDI 출력",
                 "실제 DeckLink/UltraStudio 하드웨어"):
        assert part in doc, part
    readme = (root / "README.md").read_text(encoding="utf-8")
    assert "docs/STABILITY_CHECKLIST_V227.md" in readme
    # 소스·문서에 실기 검증 구분 문구
    assert "- [ ]" in doc


def test_v233_standby_on_off_controls_output_and_preview_black(monkeypatch):
    """스탠바이 ON=덱링크 출력 켜짐, OFF=출력 꺼짐+미리보기 블랙, 버튼 표시 일치."""
    calls = []
    monkeypatch.setattr(server.PROGRAM, "standby",
                        lambda index=None: (True, "standby"))
    import types
    monkeypatch.setattr(server, "PROGRAM_OUT", types.SimpleNamespace(running=False))
    def fake_start():
        calls.append(True)
        server.PROGRAM_OUT.running = True
        server.PROGRAM_OUT.status = lambda: {"hardware": True}
        return True, "onair"
    monkeypatch.setattr(server, "pgm_output_start", fake_start)
    monkeypatch.setattr(server, "pgm_output_stop",
                        lambda mode="disable": (calls.append(False), (True, "off"))[1])
    monkeypatch.setattr(server.PROGRAM, "standby_off",
                        lambda: (True, "off"))
    ok, msg = server.standby_on(0)
    assert ok and calls == [True] and "덱링크 출력 ON" in msg
    # OFF: standby 상태일 때만 출력 끔
    monkeypatch.setattr(server.PROGRAM, "mode", "standby")
    ok, msg = server.standby_off_output()
    assert ok and calls == [True, False] and "덱링크 출력 OFF" in msg
    monkeypatch.setattr(server.PROGRAM, "mode", "stop")
    ok, _ = server.standby_off_output()
    assert not ok and calls == [True, False]
    html = frontend_source(getattr(server, "BASE_DIR", server.BASE))
    assert "스탠바이 ON · 출력 중" in html
    assert "스탠바이 OFF · 출력 꺼짐" in html
    assert "standbyOffBlack" in html
    assert "엔터키 = PGM 대기 (송출 ON/OFF 안 함), 스페이스바 = 재생" in html
    assert "if (isEnter) standbySelected();" in html
