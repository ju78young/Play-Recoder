"""v2.3.10: 송출 OFF에서도 엔터(스탠바이)·스페이스(재생) 뒤 다음 아이템이 PVW에 대기한다.

실기 제보(#69411): "송출은 off한상태에서 엔터키로 스탠바이하고 스페이스바로
재생하잖아 그래도 다음 아이템이 pvw창에서 대기는 해야하잖아"

- v2.3.9에서 덱링크 출력 ON/OFF를 분리하면서 `_cue_pvw_async()`가
  `PROGRAM_OUT.running`(송출 ON)일 때만 PVW를 세우도록 막혀 있었다.
  송출 OFF 흐름(엔터 → 스페이스)에서는 standby/play/자동 넘김이 부르는
  PVW 예약이 모두 건너뛰어졌고, 특히 재생(play)이 세대(_epoch)를 올려
  스탠바이 때 예약한 PVW 준비를 무효화한 뒤 재예약도 막혀 PVW가 비었다.
- 웹 UI의 PVW 창은 `hasvideo` 클래스가 `st.onair`를 요구해 송출 OFF에서는
  정지 화면 위에 "PVW에 세울 다음 항목이 없습니다"가 덮여 보였다.
"""
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

import pytest

import server


from frontend_bundle import frontend_source
def _tmpdir():
    return tempfile.mkdtemp(prefix="prtest_", dir=str(server.BASE))


def _make_clip(folder, name, seconds, freq=440):
    path = Path(folder) / name
    cmd = [server.FFMPEG, "-hide_banner", "-loglevel", "error", "-y",
           "-f", "lavfi", "-i", "testsrc2=size=1280x720:rate=30000/1001",
           "-f", "lavfi", "-i", f"sine=frequency={freq}:sample_rate=48000",
           "-t", str(seconds), "-c:v", "libx264", "-preset", "ultrafast",
           "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", str(path)]
    subprocess.run(cmd, check=True)
    return str(path)


@pytest.fixture(scope="module")
def clip_items(tmp_path_factory):
    """a.mp4 · 빈 슬롯(재생 제외) · b.mp4 — 빈 슬롯은 건너뛰고 b가 PVW에 대야 한다."""
    folder = tmp_path_factory.mktemp("pvw_off_clips")
    a = _make_clip(folder, "a.mp4", 4, 440)
    b = _make_clip(folder, "b.mp4", 3, 660)
    return [
        {"path": a, "name": "a.mp4"},
        {"path": "", "name": "빈 슬롯", "empty": True, "slot_status": "empty"},
        {"path": b, "name": "b.mp4"},
    ]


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
        server.PROGRAM.pgm_peak_db = [-60.0, -60.0]
        server.PROGRAM.rec_peak_db = [-60.0, -60.0]
    server.PROGRAM.alert = {}
    server.PROGRAM._alert_last = None
    server.PROGRAM_OUT.was_running = False
    server.PVW_OUT.was_running = False


def _wait(pred, timeout=15.0, step=0.1):
    end = time.time() + timeout
    while time.time() < end:
        if pred():
            return True
        time.sleep(step)
    return False


def _output_off_env(folder):
    """송출 OFF(출력 시작 안 함)·수동 넘김 OFF 설정으로 바꾸고 이전 설정 경로를 돌려준다."""
    old_settings = server.SETTINGS_FILE
    server.SETTINGS_FILE = Path(folder) / "settings.json"
    server.save_settings({"port_pgm_out": "__test__", "port_pvw_out": "__test__",
                          "manual_hold_advance": False})
    return old_settings


@pytest.fixture
def off_env(tmp_path):
    """시험 하나 전후로 PROGRAM 전역 상태와 설정 파일 경로를 원래대로 돌린다."""
    _reset()
    old_settings = _output_off_env(tmp_path)
    try:
        yield
    finally:
        _reset()
        server.SETTINGS_FILE = old_settings


@pytest.fixture
def stop_ready(clip_items):
    """플레이리스트만 올려 두고 정지 상태(출력 OFF)로 둔다."""
    server.PROGRAM.load(clip_items)
    server.PROGRAM.manual_hold = False
    with server.PROGRAM.lock:
        server.PROGRAM.current = -1
        server.PROGRAM.mode = "stop"
    assert not server.PROGRAM_OUT.running
    return clip_items


def test_output_off_cue_pgm_alone_waits_next_item_in_pvw(off_env, stop_ready):
    """송출 OFF: 엔터(cue_pgm)만 눌러 PGM 대기해도 다음 항목이 PVW에 대기한다."""
    assert server.cue_pgm(0)[0]
    assert _wait(lambda: (server.PROGRAM.status()["pvw_index"] == 2
                          and server.PROGRAM.status()["pvw_ready"])), \
        server.PROGRAM.status()
    st = server.PROGRAM.status()
    assert not st["onair"] and st["mode"] == "standby"
    assert st["pvw_item"] == "b.mp4"                    # 빈 슬롯(1번)은 건너뛴 다음 항목


def test_output_off_idle_stop_does_not_cue_pvw(off_env, stop_ready):
    """송출 OFF + 정지 상태: 아무것도 안 할 때는 PVW 디코더를 미리 열지 않는다."""
    with server.PROGRAM.lock:
        assert server.PROGRAM.mode == "stop"
    server.PROGRAM._cue_pvw_async()
    time.sleep(0.4)
    st = server.PROGRAM.status()
    assert st["pvw_index"] == -1 and not st["pvw_ready"] and not st["pvw_pending"]


def test_output_off_standby_then_play_keeps_next_item_in_pvw(off_env, stop_ready):
    """송출 OFF: 엔터(cue_pgm) 직후 곧바로 스페이스(play)해도 PVW가 다음 항목을 대기한다.

    엔터가 예약한 PVW 준비는 비동기라, 재생을 누르는 순간 세대(_epoch)가
    올라가 취소된다. 그 뒤 다시 예약하지 못하면 PVW가 영영 빈다.
    """
    assert server.cue_pgm(0)[0]                        # 엔터: PGM 대기
    assert server.PROGRAM.play()[0]                    # 스페이스: 재생 (곧바로)
    assert _wait(lambda: (server.PROGRAM.status()["pvw_index"] == 2
                          and server.PROGRAM.status()["pvw_ready"])), \
        server.PROGRAM.status()
    st = server.PROGRAM.status()
    assert not st["onair"]                              # 송출은 여전히 OFF
    assert st["mode"] == "play" and st["pgm_index"] == 0
    assert st["pvw_item"] == "b.mp4"                    # 빈 슬롯(1번)은 건너뛴 다음 항목


def test_output_off_play_cues_next_item_in_pvw(off_env, stop_ready):
    """송출 OFF: 스탠바이 없이 스페이스(play)만 눌러도 다음 항목이 PVW에 대기한다."""
    assert server.PROGRAM.play()[0]                    # 스페이스: 재생
    assert _wait(lambda: (server.PROGRAM.status()["pvw_index"] == 2
                          and server.PROGRAM.status()["pvw_ready"])), \
        server.PROGRAM.status()
    st = server.PROGRAM.status()
    assert not st["onair"]
    assert st["pvw_item"] == "b.mp4"


def test_output_off_still_shows_pvw_frame_on_pvw_bus(off_env, stop_ready):
    """송출 OFF: PVW 버스에도 다음 항목 첫 화면이 실제로 게시돼 창에 스틸이 뜬다."""
    assert server.PROGRAM.play()[0]
    assert _wait(lambda: server.PROGRAM.status()["pvw_ready"])
    # 시계가 도는 동안 PVW 버스에 실제 프레임(블랙 아님)이 올라와야 한다
    black = server._black_frame(server.PROGRAM.std)
    frame = None
    end = time.time() + 8
    while time.time() < end:
        _seq, frame, _audio = server.PROGRAM.pvw_bus.peek()
        if frame is not None and frame != black:
            break
        time.sleep(0.05)
    assert frame is not None and frame != black


def test_ui_pvw_still_not_covered_when_output_off():
    """웹 UI PVW 창: 송출 OFF여도 다음 항목 스틸이 빈 안내문에 덮이지 않는다."""
    html = frontend_source(Path(server.BASE))
    assert 'box.classList.toggle("hasvideo", !!(st.onair && pvwIdx >= 0));' not in html
    # v2.3.14: TAKE 직후 다음 항목 준비 중(pending)에도 방금 스틸을 들고 있으므로 hasvideo 유지
    assert 'box.classList.toggle("hasvideo", pvwIdx >= 0 || !!st.pvw_pending);' in html
