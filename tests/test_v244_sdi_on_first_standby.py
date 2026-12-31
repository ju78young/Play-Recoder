"""v2.4.4: 덱링크 출력 ON → 첫 항목 자동 PVW 스탠바이 회귀 시험.

사용자 요청: "EVCR 덱링크 온 하면 무조건 첫항목이 스탠바이 되게 하면 될듯함"
- 플레이리스트에 항목이 있고 PGM 이 재생 중이 아닌 초기 대기 상태에서
  덱링크 출력 OFF → ON 하면 첫 번째 재생 가능한 항목(인덱스 0, 빈 슬롯·제외 항목 건너뜀)이
  PVW에 스탠바이(첫 화면 준비 완료)된다.
- 빈 플레이리스트는 오류 없이 대기 없음 유지.
- 이미 ON 인 상태의 중복 호출은 기존 PVW 대기를 깨지 않는다.
- OFF → ON 재전환 시에도 다시 첫 항목이 PVW에 선다.
- PGM 재생 중일 때는 다음 항목(기존 규칙)을 유지한다.
"""
import subprocess
import tempfile
import time
from pathlib import Path

import pytest

import server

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
    folder = tmp_path_factory.mktemp("v244_clips")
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
        P.loop = "off"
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
def env(tmp_path):
    """덱링크 출력 OFF · 플레이리스트 로드 직후 초기 대기 상태 (current=-1, mode=stop)."""
    _reset()
    old_settings = server.SETTINGS_FILE
    server.SETTINGS_FILE = tmp_path / "settings.json"
    server.save_settings({"port_pgm_out": "__test__", "port_pvw_out": "__test__",
                          "manual_hold_advance": False})
    try:
        yield
    finally:
        try:
            server.decklink_output_off()
        except Exception:
            pass
        _reset()
        server.SETTINGS_FILE = old_settings


def _load_idle(items):
    """UI 처럼 목록만 올라온 상태 — 서버는 current 없음·stop·PVW 비어 있음."""
    server.PROGRAM.load(items)
    server.PROGRAM.manual_hold = False
    with server.PROGRAM.lock:
        server.PROGRAM.current = -1
        server.PROGRAM.mode = "stop"
        server.PROGRAM._clear_pvw_locked()
    assert not server.PROGRAM_OUT.running


def test_sdi_on_cues_first_item_to_pvw_when_idle(env, clips):
    items = _items(clips)
    _load_idle(items)
    ok, msg = server.decklink_output_on()
    assert ok, msg
    assert _wait(lambda: (server.PROGRAM.status()["pvw_index"] == 0
                          and server.PROGRAM.status()["pvw_ready"])), server.PROGRAM.status()
    st = server.PROGRAM.status()
    assert st["pvw_item"] == "a.mp4"
    assert st["pvw_pending"] is False
    assert st["sdi_on"] is True


def test_sdi_on_skips_empty_and_excluded_for_first_standby(env, clips):
    items = [
        {"path": "", "name": "빈슬롯", "empty": True, "source": "evcr"},
        {"path": clips[1], "name": "b.mp4", "excluded": True},
        {"path": clips[0], "name": "a.mp4", "endAction": "hold", "stopAfter": True},
    ]
    _load_idle(items)
    ok, msg = server.decklink_output_on()
    assert ok, msg
    assert _wait(lambda: (server.PROGRAM.status()["pvw_index"] == 2
                          and server.PROGRAM.status()["pvw_ready"])), server.PROGRAM.status()
    assert server.PROGRAM.status()["pvw_item"] == "a.mp4"


def test_sdi_on_with_empty_playlist_keeps_no_pvw_and_no_error(env):
    ok, msg = server.decklink_output_on()
    assert ok, msg
    time.sleep(0.5)
    st = server.PROGRAM.status()
    assert st["pvw_index"] == -1 and st["pvw_item"] == "" and st["pvw_error"] == ""
    assert st["sdi_on"] is True


def test_sdi_on_twice_does_not_break_existing_pvw(env, clips):
    items = _items(clips)
    _load_idle(items)
    assert server.PROGRAM.goto(1, 0, True)[0]          # PGM 재생 중 → PVW 는 다음 항목(2)
    assert _wait(lambda: server.PROGRAM.status()["pvw_index"] == 2
                 and server.PROGRAM.status()["pvw_ready"])
    assert server.decklink_output_on()[0]
    # 이미 ON 인데 한 번 더 — PGM 재생 중이므로 PVW 는 다음 항목(2) 그대로
    assert server.decklink_output_on()[0]
    assert _wait(lambda: server.PROGRAM.status()["pvw_index"] == 2
                 and server.PROGRAM.status()["pvw_ready"])
    st = server.PROGRAM.status()
    assert st["mode"] == "play" and st["current"] == 1 and st["pvw_item"] == "c.mp4"


def test_sdi_on_while_playing_keeps_next_item_rule(env, clips):
    items = _items(clips)
    _load_idle(items)
    assert server.PROGRAM.goto(0, 0, True)[0]
    assert _wait(lambda: server.PROGRAM.status()["pvw_index"] == 1
                 and server.PROGRAM.status()["pvw_ready"])
    assert server.decklink_output_on()[0]
    time.sleep(0.5)
    st = server.PROGRAM.status()
    assert st["mode"] == "play" and st["current"] == 0
    assert st["pvw_index"] == 1 and st["pvw_item"] == "b.mp4"


def test_sdi_on_after_stop_at_last_item_cues_first_item(env, clips):
    """마지막 항목을 재생하다 정지한 뒤(current=끝, mode=stop) 덱링크 출력 ON →
    다음 항목이 없어 PVW 가 비어 버리지 않고 첫 항목이 스탠바이된다."""
    items = _items(clips)
    _load_idle(items)
    assert server.PROGRAM.goto(2, 0, True)[0]
    assert _wait(lambda: server.PROGRAM.status()["current"] == 2
                 and server.PROGRAM.status()["mode"] == "play")
    assert server.PROGRAM.stop()[0]
    time.sleep(0.4)
    before = server.PROGRAM.status()
    assert before["mode"] == "stop" and before["current"] == 2
    assert before["pvw_index"] == -1          # 다음 항목이 없어 PVW 비어 있음
    ok, msg = server.decklink_output_on()
    assert ok, msg
    assert _wait(lambda: (server.PROGRAM.status()["pvw_index"] == 0
                          and server.PROGRAM.status()["pvw_ready"])), server.PROGRAM.status()
    st = server.PROGRAM.status()
    assert st["pvw_item"] == "a.mp4" and st["pvw_pending"] is False
    assert st["sdi_on"] is True


def test_sdi_on_after_stop_midway_cues_first_item_not_next(env, clips):
    """첫 항목을 재생하다 정지한 뒤(current=0, mode=stop → PVW 는 1번) 덱링크 출력 ON →
    다음 항목(1번)이 아니라 '무조건 첫 항목'(0번)이 PVW 에 선다."""
    items = _items(clips)
    _load_idle(items)
    assert server.PROGRAM.goto(0, 0, True)[0]
    assert _wait(lambda: server.PROGRAM.status()["pvw_index"] == 1
                 and server.PROGRAM.status()["pvw_ready"])
    assert server.PROGRAM.stop()[0]
    time.sleep(0.3)
    before = server.PROGRAM.status()
    assert before["mode"] == "stop" and before["current"] == 0
    assert before["pvw_index"] == 1
    ok, msg = server.decklink_output_on()
    assert ok, msg
    assert _wait(lambda: (server.PROGRAM.status()["pvw_index"] == 0
                          and server.PROGRAM.status()["pvw_ready"])), server.PROGRAM.status()
    assert server.PROGRAM.status()["pvw_item"] == "a.mp4"


def test_sdi_on_keeps_pvw_when_already_on_and_pvw_manually_cued(env, clips):
    """이미 ON 인 상태의 중복 ON 호출은 PGM 재생 중의 다음 항목 PVW 를 그대로 둔다."""
    items = _items(clips)
    _load_idle(items)
    assert server.decklink_output_on()[0]
    assert _wait(lambda: server.PROGRAM.status()["pvw_index"] == 0
                 and server.PROGRAM.status()["pvw_ready"])
    assert server.PROGRAM.goto(0, 0, True)[0]
    assert _wait(lambda: server.PROGRAM.status()["pvw_index"] == 1
                 and server.PROGRAM.status()["pvw_ready"])
    ok, msg = server.decklink_output_on()       # 이미 ON
    assert ok, msg
    time.sleep(0.4)
    st = server.PROGRAM.status()
    assert st["mode"] == "play" and st["current"] == 0
    assert st["pvw_index"] == 1 and st["pvw_item"] == "b.mp4"
    assert st["sdi_on"] is True


def test_sdi_on_recues_first_item_after_off_on_when_stopped(env, clips):
    """OFF → ON 재전환 때도 정지 상태(current 남아 있음)면 첫 항목이 PVW 에 선다."""
    items = _items(clips)
    _load_idle(items)
    assert server.decklink_output_on()[0]
    assert _wait(lambda: server.PROGRAM.status()["pvw_index"] == 0
                 and server.PROGRAM.status()["pvw_ready"])
    assert server.PROGRAM.goto(1, 0, True)[0]
    assert _wait(lambda: server.PROGRAM.status()["pvw_index"] == 2
                 and server.PROGRAM.status()["pvw_ready"])
    assert server.decklink_output_off()[0]
    assert server.PROGRAM.stop()[0]
    time.sleep(0.3)
    st = server.PROGRAM.status()
    assert st["mode"] == "stop" and st["current"] == 1 and st["sdi_on"] is False
    assert server.decklink_output_on()[0]
    assert _wait(lambda: (server.PROGRAM.status()["pvw_index"] == 0
                          and server.PROGRAM.status()["pvw_ready"])), server.PROGRAM.status()
    assert server.PROGRAM.status()["pvw_item"] == "a.mp4"


def test_sdi_on_all_excluded_leaves_no_pvw_without_error(env, clips):
    """모든 항목이 제외돼 재생 가능한 항목이 없으면 오류 없이 PVW 대기 없음."""
    items = [{"path": p, "name": Path(p).name, "excluded": True} for p in clips]
    _load_idle(items)
    ok, msg = server.decklink_output_on()
    assert ok, msg
    time.sleep(0.5)
    st = server.PROGRAM.status()
    assert st["pvw_index"] == -1 and st["pvw_item"] == ""
    assert st["pvw_pending"] is False and st["pvw_error"] == ""


def test_sdi_off_then_on_recues_first_item(env, clips):
    items = _items(clips)
    _load_idle(items)
    assert server.decklink_output_on()[0]
    assert _wait(lambda: server.PROGRAM.status()["pvw_index"] == 0
                 and server.PROGRAM.status()["pvw_ready"]), server.PROGRAM.status()
    assert server.decklink_output_off()[0]
    # OFF 상태에서도 엔진·PVW 는 유지 (기존 규약)
    st = server.PROGRAM.status()
    assert st["pvw_index"] == 0 and st["pvw_ready"] is True and st["sdi_on"] is False
    # 엔진을 초기 대기로 되돌린 뒤(앱 재시작·정지 직후 등) 다시 ON
    with server.PROGRAM.lock:
        server.PROGRAM.current = -1
        server.PROGRAM.mode = "stop"
        server.PROGRAM._clear_pvw_locked()
    assert server.decklink_output_on()[0]
    assert _wait(lambda: server.PROGRAM.status()["pvw_index"] == 0
                 and server.PROGRAM.status()["pvw_ready"]), server.PROGRAM.status()
    assert server.PROGRAM.status()["pvw_item"] == "a.mp4"
