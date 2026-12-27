"""v2.3.11: 엔터(스탠바이) 직후 스페이스(재생)를 빠르게 눌러도 화면이 스탠바이로 덮이지 않는다.

실기·Playwright 재현: 엔터의 스탠바이 응답이 오기 전(≈1초 안, 150ms 간격)에
스페이스를 누르면 서버는 정상적으로 play까지 가지만, 화면은 늦게 도착한
스탠바이 응답 뒤에 `standbySelectedInner`가 standbyIdx를 다시 세워
로컬 <video>가 일시정지된 채 남고 'PGM 대기' 메시지가 그대로 표시됐다.

- 서버: 명령은 COMMAND_GATE로 한 줄 처리되므로 스탠바이 → 재생 순서로 끝나고
  PVW에는 다음 항목이 대기한다(이미 v2.3.10). 이 시험은 그 순서/결과를 고정한다.
- 웹 UI: 새 조작(스페이스 재생·TAKE·정지…)이 나간 뒤 늦게 온 옛 응답(스탠바이·
  상태 폴링)은 화면을 덮지 않는다(playoutIntentSeq). 스탠바이 첫 화면 가드
  (holdStill)는 재생을 시작하면 풀려(_holdKey) 늦게 와도 <video>를 멈추지 않는다.
"""
import subprocess
import sys
import threading
import time
from pathlib import Path

from frontend_bundle import frontend_source
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import server  # noqa: E402

BASE = Path(__file__).resolve().parent.parent


def _html():
    return frontend_source(BASE)


def _reset_state():
    """PROGRAM 전역 상태와 디코더를 비운다(다른 시험 파일의 도우미와 같은 방식)."""
    for stop in (lambda: server.PROGRAM_OUT.stop(), lambda: server.PVW_OUT.stop(),
                 lambda: server.PROGRAM_FEED.stop(), lambda: server.PVW_FEED.stop(),
                 lambda: server.MONITOR.stop(), lambda: server.PROGRAM.stop()):
        try:
            stop()
        except Exception:
            pass
    server.PROGRAM.stop_clock()
    with server.PROGRAM.lock:
        leftover = [(slot, dec) for slot, dec in server.PROGRAM.decoders.items()
                    if dec is not None]
        server.PROGRAM.decoders = {"A": None, "B": None}
    server.PROGRAM._stop_decs(leftover)
    with server.PROGRAM.lock:
        server.PROGRAM.items = []
        server.PROGRAM.mode = "stop"
        server.PROGRAM.current = -1
        server.PROGRAM.position = 0
        server.PROGRAM.active = "A"
        server.PROGRAM._clear_pvw_locked()
        server.PROGRAM.pvw_shown = None
        server.PROGRAM._last_audio = b""
        server.PROGRAM._take_fade = False
        server.PROGRAM._take_pack = None
        server.PROGRAM.preload_idx = -1


def _make_clip(folder, name, seconds, freq=440):
    path = Path(folder) / name
    cmd = [server.FFMPEG, "-hide_banner", "-loglevel", "error", "-y",
           "-f", "lavfi", "-i", "testsrc2=size=1280x720:rate=30000/1001",
           "-f", "lavfi", "-i", f"sine=frequency={freq}:sample_rate=48000",
           "-t", str(seconds), "-c:v", "libx264", "-preset", "ultrafast",
           "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", str(path)]
    subprocess.run(cmd, check=True)
    return str(path)


def _wait(pred, timeout=15.0, step=0.1):
    end = time.time() + timeout
    while time.time() < end:
        if pred():
            return True
        time.sleep(step)
    return False


def test_rapid_standby_then_play_serializes_to_play(tmp_path):
    """엔터(cue_pgm)가 도는 중에 스페이스(play)가 들어와도 게이트가 순서대로 처리해
    최종 상태는 재생(play)이고 PVW에는 다음 항목이 대기한다."""
    _reset_state()
    old_settings = server.SETTINGS_FILE
    server.SETTINGS_FILE = tmp_path / "settings.json"
    try:
        server.save_settings({"port_pgm_out": "__test__", "port_pvw_out": "__test__",
                              "manual_hold_advance": False})
        clips = [{"path": _make_clip(tmp_path, "a.mp4", 4, 440), "name": "a.mp4"},
                 {"path": _make_clip(tmp_path, "b.mp4", 3, 660), "name": "b.mp4"}]
        server.PROGRAM.load(clips)
        server.PROGRAM.manual_hold = False
        with server.PROGRAM.lock:
            server.PROGRAM.current = -1
            server.PROGRAM.mode = "stop"

        out = {}

        def do_standby():
            out["standby"] = server.cue_pgm(0)

        t = threading.Thread(target=do_standby, daemon=True)
        t.start()
        time.sleep(0.15)   # 엔터 후 150ms 만에 스페이스
        out["play"] = server.COMMAND_GATE.execute(
            "program:play", lambda: server._program_command("play", server.PROGRAM.play))
        t.join(15)
        assert not t.is_alive()
        assert out["standby"][0] is True        # 스탠바이가 먼저 정상 완료
        assert out["play"][0] is True           # 이어서 재생이 정상 시작
        st = server.PROGRAM.status()
        assert not st["onair"]
        assert st["mode"] == "play" and st["pgm_index"] == 0
        assert _wait(lambda: (server.PROGRAM.status()["pvw_index"] == 1
                              and server.PROGRAM.status()["pvw_ready"])), \
            server.PROGRAM.status()
        assert server.PROGRAM.status()["pvw_item"] == "b.mp4"
    finally:
        _reset_state()
        server.SETTINGS_FILE = old_settings


def test_standby_response_does_not_override_newer_play_ui():
    """UI: 스탠바이 응답이 돌아오기 전에 새 조작(재생/TAKE)이 나갔으면
    standbySelectedInner는 standbyIdx·메시지를 되돌리지 않고, progCmd도 옛 응답을 그리지 않는다."""
    html = _html()
    assert "let playoutIntentSeq = 0;" in html
    assert 'const intent = (action === "load") ? playoutIntentSeq : ++playoutIntentSeq;' in html
    assert "if (intent === playoutIntentSeq && seq >= progCmdRenderedSeq) {" in html

    start = html.index("async function standbySelectedInner(){")
    end = html.index("function standbyTarget(){", start)
    body = html[start:end]
    assert "const intent = playoutIntentSeq;" in body
    guard = "if (intent !== playoutIntentSeq) return;"
    assert guard in body
    assert body.index(guard) < body.index("standbyIdx = i; current = i; render();")
    assert body.index("const r = await req;") < body.index(guard)
    # 감시 폴링도 응답을 받는 사이 새 조작이 나갔으면 옛 스냅샷을 버린다
    assert "if (intent === playoutIntentSeq) renderProgState(st);" in html


def test_local_play_releases_standby_hold_guard():
    """UI: 스페이스로 로컬 재생을 시작하면 스탠바이 첫 화면 가드(holdStill)가 풀려
    늦게 standbyIdx가 다시 세워져도 <video>를 일시정지하지 않는다."""
    html = _html()
    assert "let holdSeq = 0;" in html
    assert "const holdKey = ++holdSeq;" in html
    assert "video._holdKey === holdKey" in html
    assert "standbyIdx = -1; video._holdKey = 0; applyPreviewAudio(); video.play();" in html
    # 일반 재생(keepPaused=false)도 옛 가드를 푼다
    assert "  } else {\n    video._holdKey = 0;\n    video.play().catch(()=>{});" in html


def test_local_play_pause_shows_server_message():
    """UI: 송출 OFF 로컬 재생/일시정지도 서버 응답 메시지('재생: …'/'일시정지: …')로
    문구를 맞춰, 늦게 온 스탠바이 응답의 'PGM 대기' 문구가 남지 않는다."""
    html = _html()
    assert 'progCmd("pause").then(d => {\n      if (d && d.message) msg(d.message);' in html
    assert 'progCmd("play").then(d => {\n      if (d && d.message) msg(d.message);' in html


def test_v2311_version_unified():
    assert server.APP_VERSION == "2.3.14"
    root = Path(server.BASE)
    for rel in ("app/application.py", "app/bootstrap.py",
                "installer/Play-Recoder.iss"):
        assert "2.3.14" in (root / rel).read_text(encoding="utf-8"), rel
