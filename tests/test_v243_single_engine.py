"""v2.4.3: 단일 엔진 · 덱링크 출력 ON/OFF 게이트 · PVW 경합 근본 수정(F1~F7) 회귀 시험.

- 불일치 load 뒤에도 서버 current · mode · PVW 유지 (F6)
- TAKE → stop(정지) 뒤에도 PVW 스탠바이 유지 (F3)
- pending 중 load 반복에도 고아/빈 PVW 상태 0건 (F1·F2·F4)
- 덱링크 출력 ON/OFF 가 엔진 mode·current·PVW 를 건드리지 않음
- 프런트엔드는 서버 단일 엔진만 쓴다 (onair 분기·로컬 재생·current 전송 없음)
"""
import subprocess
import tempfile
import time
import types
from pathlib import Path

import pytest

import server

from frontend_bundle import frontend_source

BASE = Path(server.BASE)


def _make_clip(folder, name, seconds, freq=440):
    path = Path(folder) / name
    cmd = [server.FFMPEG, "-hide_banner", "-loglevel", "error", "-y",
           "-f", "lavfi", "-i", "testsrc2=size=640x360:rate=30000/1001",
           "-f", "lavfi", "-i", f"sine=frequency={freq}:sample_rate=48000",
           "-t", str(seconds), "-c:v", "libx264", "-preset", "ultrafast",
           "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", str(path)]
    subprocess.run(cmd, check=True)
    return str(path)


@pytest.fixture(scope="module")
def clips(tmp_path_factory):
    folder = tmp_path_factory.mktemp("v243_clips")
    return [_make_clip(folder, "a.mp4", 8, 440),
            _make_clip(folder, "b.mp4", 8, 660),
            _make_clip(folder, "c.mp4", 8, 880)]


def _items(clips):
    return [{"path": p, "name": Path(p).name, "endAction": "hold", "stopAfter": True}
            for p in clips]


def _reset():
    for stop in (lambda: server.PROGRAM_OUT.stop(), lambda: server.PVW_OUT.stop(),
                 lambda: server.PROGRAM_FEED.stop(), lambda: server.PVW_FEED.stop(),
                 lambda: server.MONITOR.stop(), lambda: server.PROGRAM.stop(),
                 lambda: server.PROGRAM.stop_clock()):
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
        P = server.PROGRAM
        P.items = []
        P.mode = "stop"
        P.play_mode = "news"
        P.current = -1
        P.position = 0
        P.active = "A"
        P._clear_pvw_locked()
        P.pvw_shown = None
        P._last_audio = b""
        P._take_fade = False
        P._take_pack = None
        P.preload_idx = -1
        P.hold_pending = -1
        P.pgm_peak_db = [-60.0, -60.0]
        P.rec_peak_db = [-60.0, -60.0]
    server.PROGRAM.alert = {}
    server.PROGRAM._alert_last = None
    server.PROGRAM_OUT.was_running = False
    server.PVW_OUT.was_running = False


def _wait(pred, timeout=15.0, step=0.05):
    end = time.time() + timeout
    while time.time() < end:
        if pred():
            return True
        time.sleep(step)
    return False


@pytest.fixture
def env(tmp_path, clips):
    """덱링크 출력 OFF(출력 시작 안 함) · 수동 넘김 OFF 설정."""
    _reset()
    old_settings = server.SETTINGS_FILE
    server.SETTINGS_FILE = tmp_path / "settings.json"
    server.save_settings({"port_pgm_out": "__test__", "port_pvw_out": "__test__",
                          "manual_hold_advance": False})
    try:
        server.PROGRAM.load(_items(clips))
        server.PROGRAM.manual_hold = False
        with server.PROGRAM.lock:
            server.PROGRAM.current = -1
            server.PROGRAM.mode = "stop"
            server.PROGRAM._clear_pvw_locked()
        assert not server.PROGRAM_OUT.running
        yield _items(clips)
    finally:
        _reset()
        server.SETTINGS_FILE = old_settings


# --- 불일치 load 뒤에도 PVW/mode 유지 (F6) -----------------------------------------

def test_mismatched_load_keeps_server_current_mode_and_pvw(env):
    """조작기가 다른 current 를 보내는 load 가 와도 서버 current·mode·PVW 를 유지한다."""
    items = env
    assert server.PROGRAM.goto(0, 0, True)[0]
    assert _wait(lambda: server.PROGRAM.status()["pvw_index"] == 1
                 and server.PROGRAM.status()["pvw_ready"])
    # 로컬 자동 넘김을 모사한 불일치 load — 예전에는 mode=stop + PVW 삭제
    server.PROGRAM.load(items, current=1)
    time.sleep(0.5)
    st = server.PROGRAM.status()
    assert st["mode"] == "play" and st["current"] == 0
    assert st["pvw_index"] == 1 and st["pvw_ready"] and st["pvw_item"] == "b.mp4"
    # 덱링크 출력은 여전히 OFF
    assert not st["sdi_on"] and not st["onair"]


def test_load_follows_shifted_index_without_breaking_playback(env):
    """앞에 항목을 끼워 넣어 자리가 밀리면 같은 파일의 새 자리로 따라가고 재생·PVW 를 유지한다."""
    items = env
    assert server.PROGRAM.goto(1, 0, True)[0]
    assert _wait(lambda: server.PROGRAM.status()["pvw_index"] == 2
                 and server.PROGRAM.status()["pvw_ready"])
    server.PROGRAM.load([items[0]] + items)
    st = server.PROGRAM.status()
    assert st["mode"] == "play" and st["current"] == 2 and st["item"] == "b.mp4"
    assert st["pvw_ready"] and st["pvw_index"] == 3 and st["pvw_item"] == "c.mp4"


# --- TAKE → stop / 덱링크 OFF 에도 PVW 유지 (F3) -----------------------------------

def test_take_then_stop_keeps_pvw_standby(env):
    """TAKE 직후 정지해도 PVW 는 다음 항목을 다시 세운다 (고아 인덱스·빈 PVW 0건)."""
    assert server.PROGRAM.goto(0, 0, True)[0]
    assert _wait(lambda: server.PROGRAM.status()["pvw_ready"])
    ok, msg = server.PROGRAM.take()
    assert ok, msg
    assert server.PROGRAM.status()["current"] == 1
    assert server.PROGRAM.stop()[0]
    assert _wait(lambda: server.PROGRAM.status()["pvw_index"] == 2
                 and server.PROGRAM.status()["pvw_ready"]), server.PROGRAM.status()
    st = server.PROGRAM.status()
    assert st["mode"] == "stop" and st["pvw_item"] == "c.mp4" and st["pvw_pending"] is False


def test_stop_while_pending_re_cues_instead_of_orphan(env):
    """PVW 준비 중(고아 인덱스)에 정지해도 force 재예약으로 PVW 가 끝까지 도달한다."""
    assert server.PROGRAM.goto(0, 0, True)[0]
    assert _wait(lambda: server.PROGRAM.status()["pvw_ready"])
    assert server.PROGRAM.take()[0]
    assert server.PROGRAM.status()["pvw_pending"] is True
    assert server.PROGRAM.stop()[0]
    assert _wait(lambda: server.PROGRAM.status()["pvw_ready"]), server.PROGRAM.status()
    st = server.PROGRAM.status()
    assert st["pvw_index"] == 2 and not st["pvw_pending"] and st["pvw_error"] == ""


# --- pending 중 load 반복 시 고아/빈 상태 0건 -------------------------------------

def test_repeated_load_while_pending_never_leaves_orphan_or_empty_pvw(env):
    items = env
    orphans = 0
    for trial in range(3):
        _reset()
        server.PROGRAM.load(items)
        server.PROGRAM.manual_hold = False
        with server.PROGRAM.lock:
            server.PROGRAM.current = -1
            server.PROGRAM.mode = "stop"
            server.PROGRAM._clear_pvw_locked()
        assert server.PROGRAM.goto(0, 0, True)[0]
        for k in range(12):
            server.PROGRAM.load(items)
            time.sleep(0.01 * (k % 3))
        assert _wait(lambda: (server.PROGRAM.status()["pvw_index"] == 1
                              and server.PROGRAM.status()["pvw_ready"])), \
            server.PROGRAM.status()
        st = server.PROGRAM.status()
        if st["pvw_ready"] is False or st["pvw_pending"] is not False:
            orphans += 1
        # 직후 정지해도 PVW 가 유지된다
        server.PROGRAM.stop()
        time.sleep(0.05)
        st2 = server.PROGRAM.status()
        if not (st2["pvw_ready"] or st2["pvw_pending"] or st2["pvw_error"]):
            orphans += 1
    assert orphans == 0


# --- 덱링크 출력 ON/OFF 는 엔진 mode·current·PVW 를 건드리지 않는다 ----------------

def _fake_gate_env(monkeypatch):
    calls = []
    state = {"running": False}

    class _Out:
        @property
        def running(self):
            return state["running"]

        def status(self):
            return {"hardware": True}

        def stop(self):
            state["running"] = False
            return True, "off"

    def fake_start():
        calls.append("start")
        state["running"] = True
        return True, "on"

    def fake_stop(mode="disable"):
        calls.append("stop")
        state["running"] = False
        return True, "off"

    prog = types.SimpleNamespace(
        mode="play", current=1, pvw_index=2, pvw_ready=True,
        standby=lambda *a, **k: calls.append("PROGRAM.standby"),
        stop=lambda *a, **k: calls.append("PROGRAM.stop"),
        start_clock=lambda: calls.append("clock"),
        _cue_pvw_async=lambda *a, **k: None)
    monkeypatch.setattr(server, "PROGRAM", prog)
    monkeypatch.setattr(server, "PROGRAM_OUT", _Out())
    monkeypatch.setattr(server, "PVW_OUT", types.SimpleNamespace(running=False, stop=lambda: (True, "")))
    monkeypatch.setattr(server, "pgm_output_start", fake_start)
    monkeypatch.setattr(server, "pgm_output_stop", fake_stop)
    monkeypatch.setattr(server, "load_settings", lambda: {})
    monkeypatch.setattr(server, "role_device", lambda s, r: "")
    return prog, calls


def test_decklink_output_gate_never_touches_engine(monkeypatch):
    prog, calls = _fake_gate_env(monkeypatch)
    assert server.decklink_output_on()[0]
    assert (prog.mode, prog.current, prog.pvw_index, prog.pvw_ready) == ("play", 1, 2, True)
    assert server.decklink_output_off()[0]
    assert (prog.mode, prog.current, prog.pvw_index, prog.pvw_ready) == ("play", 1, 2, True)
    assert "PROGRAM.standby" not in calls and "PROGRAM.stop" not in calls
    assert calls.count("start") == 1 and calls.count("stop") == 1


# --- 프런트엔드 단일 엔진 규약 ----------------------------------------------------

def test_frontend_uses_server_single_engine_only():
    html = frontend_source(BASE)
    # onair 분기·로컬 재생·current 전송이 없다
    assert "progState.onair" not in html
    assert "st.onair)" not in html
    assert "cueStandby" not in html and "advanceTo" not in html
    assert "preloadNext" not in html and "swapToElement" not in html
    assert 'id="video"' not in html and 'id="videoB"' not in html
    assert "sendProgSync" in html
    sync = html[html.index("function sendProgSync(){"):html.index("/* 아직 안 올라간 목록", html.index("function sendProgSync(){"))]
    assert "current }" not in sync and "{ items:" in sync
    # 목록 구조 서명이 바뀔 때만 load 를 보낸다
    assert "function progSyncSig(){" in html
    assert "if (!items.length || sig === progSyncSigSent) return;" in html
    # 덱링크 출력 ON/OFF UI
    assert "덱링크 출력 OFF (준비 중)" in html
    assert "덱링크 출력 ON (SDI 송출 중)" in html
    assert "미리보기 전용" in html
    assert 'class="previewonlytag" id="previewOnlyTag">미리보기 전용' in html
    assert 'id="onairTag">ON AIR' in html
    assert "confirm(\"덱링크 출력을 켤까요?" in html
    assert "function toggleDecklinkOutput(){" in html
    assert "function sdiIsOn(st){" in html
    # 서버 상태 필드 sdi_on
    assert "sdi_on" in html
