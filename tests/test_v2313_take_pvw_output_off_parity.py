"""v2.3.13: 덱링크 출력(스탠바이 ON/OFF)이 꺼져 있어도 송출 ON과 똑같이
PGM/PVW 스위처·TAKE·다음 항목 PVW 자동 스탠바이가 동작한다.

실기 제보: 「스탠바이 하고 take 치면 자동으로 pvw 창에 스탠바이가 안되는데..
잘 되던 기능인데 뭐가 꼬인것 같아.. 스탠바이 온/오프시 활성화 때문에」
스크린샷: 「⏸ 스탠바이 OFF · 출력 꺼짐」 상태에서 PGM 1번 재생 중·PVW 2번
스탠바이 완료인데 TAKE 버튼이 회색 비활성(disabled). 스페이스바도 TAKE가 아니라
일시정지로 빠졌다.

원인:
- UI `canTake = !!(st.onair && st.pvw_ready)` — 덱링크 출력이 꺼져 있으면 TAKE 불가
- UI 스페이스바 TAKE 조건의 `progState.onair`
- UI progCmd()의 즉시 반영 목록에 `take` 누락 (TAKE 응답이 화면에 바로 안 옴)
- UI TAKE 뒤 로컬 미리보기(<video>)가 새 PGM 항목으로 넘어가지 않음
- 서버 take()의 PVW 예약이 force 없이 불리고, 세대(_epoch)가 바뀌어 예약 스레드가
  취소되면 '준비 중'(pvw_pending)만 켜진 채 PVW가 비어 버림
"""
import subprocess
import tempfile
import threading
import time
from pathlib import Path

import pytest

import server

from frontend_bundle import frontend_source
BASE = Path(server.BASE)


def _html():
    return frontend_source(BASE)


def _tmpdir():
    return tempfile.mkdtemp(prefix="prtest_", dir=str(server.BASE))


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
def clip_items(tmp_path_factory):
    """a · b · c 세 클립 (재생 중에 끝나지 않게 넉넉히 8초)."""
    folder = tmp_path_factory.mktemp("take_off_clips")
    a = _make_clip(folder, "a.mp4", 8, 440)
    b = _make_clip(folder, "b.mp4", 8, 660)
    c = _make_clip(folder, "c.mp4", 8, 880)
    # v2.4.0: 이 시험은 '전체 연속(Hold OFF)'의 TAKE 즉시 재생·PVW 자동 스탠바이를 본다
    # (전체 홀드 Hold ON의 TAKE → 첫 화면 정지는 tests/test_v240_matrix.py 가 본다).
    return [{"path": a, "name": "a.mp4", "endAction": "next", "stopAfter": False},
            {"path": b, "name": "b.mp4", "endAction": "next", "stopAfter": False},
            {"path": c, "name": "c.mp4", "endAction": "next", "stopAfter": False}]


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
        server.PROGRAM.items = []
        server.PROGRAM.mode = "stop"
        server.PROGRAM.play_mode = "news"
        server.PROGRAM.current = -1
        server.PROGRAM.position = 0
        server.PROGRAM.active = "A"
        server.PROGRAM._clear_pvw_locked()
        server.PROGRAM.pvw_shown = None
        server.PROGRAM._last_audio = b""
        server.PROGRAM._take_fade = False
        server.PROGRAM._take_pack = None
        server.PROGRAM.preload_idx = -1
        server.PROGRAM.hold_pending = -1
        server.PROGRAM.pgm_peak_db = [-60.0, -60.0]
        server.PROGRAM.rec_peak_db = [-60.0, -60.0]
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
def off_env(tmp_path):
    """송출 OFF(출력 시작 안 함)·수동 넘김 OFF 설정."""
    _reset()
    old_settings = server.SETTINGS_FILE
    server.SETTINGS_FILE = tmp_path / "settings.json"
    try:
        server.save_settings({"port_pgm_out": "__test__", "port_pvw_out": "__test__",
                              "manual_hold_advance": False})
        yield
    finally:
        _reset()
        server.SETTINGS_FILE = old_settings


@pytest.fixture
def stop_ready(clip_items):
    server.PROGRAM.load(clip_items)
    server.PROGRAM.manual_hold = False
    with server.PROGRAM.lock:
        server.PROGRAM.current = -1
        server.PROGRAM.mode = "stop"
    assert not server.PROGRAM_OUT.running
    return clip_items


# --- UI: 덱링크 출력 OFF여도 TAKE·스페이스·PVW 가 송출 ON과 같다 -------------

def test_ui_take_enabled_without_decklink_output():
    """TAKE 버튼은 덱링크 출력(onair)이 아니라 PVW 준비(pvw_ready)만 본다."""
    html = _html()
    assert "const canTake = !!(st.onair && st.pvw_ready);" not in html
    # v2.4.0: TAKE 가능 여부는 2×2 상태 머신 canTake(출력 무관)가 정한다
    assert "const canTake = PRSwitcherState.canTake({ pvwReady: st.pvw_ready, pvwIndex: pvwIdx });" in html
    assert "PGM SDI 송출을 먼저 켜 주세요" not in html
    # TAKE 버튼이 회색으로 남는 이유였던 onair 요구가 없어야 한다
    start = html.index("function renderSwitcher(st){")
    end = html.index("let lastProgAlertId = 0;", start)
    body = html[start:end]
    assert "st.onair" not in body.split("const canTake")[1].split("if (take){")[0]


def test_ui_space_bar_takes_while_playing_in_output_off():
    """스페이스바 TAKE 조건에서 progState.onair를 뺀다 (재생 중이면 언제나 TAKE).
    v2.4.0: 스페이스바 동작은 2×2 상태 머신 computeSpaceAction 하나가 정한다."""
    html = _html()
    assert "progState.onair && progState.mode === \"play\"" not in html
    key = html.index('document.addEventListener("keydown", e => {', html.index("/* 엔터키 = PGM 대기"))
    block = html[key:html.index("});", key)]
    assert "if (isEnter) standbySelected();" in block
    assert "const act = PRSwitcherState.computeSpaceAction(currentSwitchState());" in block
    assert 'else if (act.action === "take") doTake();' in block
    assert block.index("computeSpaceAction") < block.index("doTake()")


def test_ui_take_response_renders_immediately():
    """progCmd()의 즉시 반영 목록에 take 가 있어 TAKE 응답이 1초 폴링을 기다리지 않는다."""
    html = _html()
    start = html.index("function progCmd(action, body){")
    end = html.index("/* 플레이리스트(경로·구간·멈춤·제외)를 서버에 올린다", start)
    body = html[start:end]
    assert '|| action === "take"' in body
    assert body.index('action === "standby"') < body.index('action === "take"')


def test_ui_take_moves_local_preview_when_output_off():
    """송출 OFF에서 TAKE하면 화면 미리보기(로컬 <video>)도 새 PGM 항목으로 넘어간다.
    v2.4.0 2×2: 홀드면 첫 화면 정지(keepPaused=true), 연속이면 즉시 재생(false)."""
    html = _html()
    start = html.index("async function doTake(){")
    end = html.index("function stopProgPreview(){", start)
    body = html[start:end]
    assert "if (d && d.ok && d.program && !d.program.onair" in body
    assert "const outcome = PRSwitcherState.computeTakeOutcome(currentSwitchState());" in body
    assert 'if (nextMode === "standby") {' in body
    assert "play(idx, trimStart(items[idx]), true, { user:false });" in body
    assert "play(idx, trimStart(items[idx]), false, { user:false });" in body
    # 서버가 이미 PGM을 바꿨으므로 goto를 다시 보내지 않는다 (user:false)
    assert body.index("progCmd(\"take\")") < body.index("play(idx, trimStart(items[idx])")


# --- 서버: 출력 OFF에서도 엔터→재생→TAKE→다음 항목 PVW 자동 스탠바이 -----------

def test_output_off_take_auto_cues_next_item_to_pvw(off_env, stop_ready):
    """송출 OFF: 엔터(대기)·스페이스(재생) 뒤 PVW 2번이 준비되고, TAKE하면
    PGM이 2번으로 넘어가면서 3번이 PVW에 자동으로 대기한다."""
    assert server.cue_pgm(0)[0]
    assert server.PROGRAM.play()[0]
    assert _wait(lambda: (server.PROGRAM.status()["pvw_index"] == 1
                          and server.PROGRAM.status()["pvw_ready"])), \
        server.PROGRAM.status()
    st = server.PROGRAM.status()
    assert st["onair"] is False and st["mode"] == "play" and st["pgm_index"] == 0

    ok, msg = server.PROGRAM.take()
    assert ok, msg
    st = server.PROGRAM.status()
    assert st["onair"] is False                      # 덱링크 출력은 여전히 꺼짐
    assert st["mode"] == "play" and st["pgm_index"] == 1
    assert st["pgm_item"] == "b.mp4"
    # TAKE 직후 다음 항목(3번 c.mp4)이 PVW에 자동 스탠바이
    assert _wait(lambda: (server.PROGRAM.status()["pvw_index"] == 2
                          and server.PROGRAM.status()["pvw_ready"])), \
        server.PROGRAM.status()
    st = server.PROGRAM.status()
    assert st["pvw_item"] == "c.mp4"
    assert st["onair"] is False


def test_take_reserves_pvw_with_force(off_env, stop_ready):
    """take()는 cue_pgm()처럼 PVW 예약을 force=True로 부른다 (출력 ON/OFF와 무관)."""
    calls = []
    orig = server.PROGRAM._cue_pvw_async

    def spy(*args, **kwargs):
        calls.append((args, kwargs))
        return orig(*args, **kwargs)

    server.PROGRAM._cue_pvw_async = spy
    try:
        assert server.cue_pgm(0)[0]
        assert server.PROGRAM.play()[0]
        assert _wait(lambda: (server.PROGRAM.status()["pvw_index"] == 1
                              and server.PROGRAM.status()["pvw_ready"])), \
            server.PROGRAM.status()
        calls.clear()
        ok, _ = server.PROGRAM.take()
        assert ok
    finally:
        server.PROGRAM._cue_pvw_async = orig
    assert any(kw.get("force") for _a, kw in calls), calls
    assert _wait(lambda: (server.PROGRAM.status()["pvw_index"] == 2
                          and server.PROGRAM.status()["pvw_ready"])), \
        server.PROGRAM.status()


def test_stale_pvw_cue_after_take_retries_instead_of_sticking(off_env, stop_ready,
                                                              monkeypatch):
    """TAKE 직후 PVW 예약 스레드가 세대(_epoch) 불일치로 취소돼도
    '준비 중'(pvw_pending)만 켜진 채 멈추지 않고 새 세대로 다시 예약한다."""
    assert server.cue_pgm(0)[0]
    assert server.PROGRAM.play()[0]
    assert _wait(lambda: (server.PROGRAM.status()["pvw_index"] == 1
                          and server.PROGRAM.status()["pvw_ready"])), \
        server.PROGRAM.status()

    real_thread = threading.Thread
    grabbed = []

    class _FakeThread:
        def __init__(self, target=None, args=(), kwargs=None, daemon=None, name=None):
            self.target = target
            self.args = args or ()
            self.kwargs = kwargs or {}
            self.name = name or ""

        def start(self):
            if self.name == "pvw-cue-bg":
                grabbed.append(self)       # 일단 멈춰 둔다 (스레드 시작 보류)
            else:
                real_thread(target=self.target, args=self.args,
                            kwargs=self.kwargs, daemon=True).start()

    class _Shim:
        Thread = _FakeThread

        def __getattr__(self, name):
            return getattr(threading, name)

    monkeypatch.setattr(server, "threading", _Shim())
    try:
        ok, _ = server.PROGRAM.take()
        assert ok
    finally:
        monkeypatch.setattr(server, "threading", threading)
    assert grabbed, "TAKE 뒤 PVW 예약 스레드가 만들어지지 않았다"
    st = server.PROGRAM.status()
    assert st["pvw_index"] == -1 and st["pvw_pending"] is True

    # 예약을 걸어 둔 사이 다른 명령이 세대를 올렸다 (같은 조작 세대가 아니다)
    with server.PROGRAM.lock:
        server.PROGRAM._epoch += 1
    for t in grabbed:
        real_thread(target=t.target, args=t.args, kwargs=t.kwargs,
                    daemon=True).start()

    assert _wait(lambda: (server.PROGRAM.status()["pvw_index"] == 2
                          and server.PROGRAM.status()["pvw_ready"])), \
        server.PROGRAM.status()
    st = server.PROGRAM.status()
    assert st["pvw_item"] == "c.mp4" and st["pvw_pending"] is False
