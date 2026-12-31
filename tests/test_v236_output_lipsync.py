"""v2.3.6: 스탠바이 ON 후 재생 시 덱링크 송출 립싱크 어긋남 수정.

미리보기는 맞고 송출만 어긋났다. 원인 두 가지:
1) 출력 재시작 때 옛 영상(최대 4)·소리(최대 12) 조각이 큐에 남아
   개수가 달라 새 ffmpeg가 어긋난 쌍부터 받았다.
2) 스탠바이 시계가 도는 중에 출력 ffmpeg가 뜨면 시작 구간에서
   큐가 차 쌍이 깨지고 빚 상한을 넘겼다.
"""
import inspect

import server


from frontend_bundle import frontend_source
from backend_bundle import backend_source
def test_clear_queues_empties_both():
    out = server.ProgramOut(server.ProgramBus(), "PGM", "port_pgm_out")
    for i in range(4):
        out._frame_q.put_nowait((b"f", 0.0))
    for i in range(12):
        out._audio_q.put_nowait(b"a")
    out._clear_queues()
    assert out._frame_q.empty()
    assert out._audio_q.empty()


def test_start_clears_queues_before_threads():
    src = inspect.getsource(server.ProgramOut._start)
    assert src.index("self._clear_queues()") < src.index("threading.Thread")


def test_feed_skips_pairs_while_starting():
    src = inspect.getsource(server.ProgramOut._feed)
    assert "if self._starting:" in src


def test_standby_starts_output_before_standby():
    """v2.4.3: 덱링크 출력 ON 은 SDI 출력만 켜고 재생 엔진 스탠바이를 부르지 않는다."""
    src = inspect.getsource(server.decklink_output_on)
    assert "pgm_output_start()" in src
    assert "PROGRAM.standby" not in src


def test_pgm_output_start_cues_pvw():
    src = inspect.getsource(server.pgm_output_start)
    assert "PROGRAM._cue_pvw_async()" in src


def test_space_is_take_while_onair_playing():
    html = frontend_source(server.BASE)
    # v2.3.13: 덱링크 출력(스탠바이 ON/OFF)이 꺼져 있어도 재생 중 스페이스바는 TAKE다
    # v2.4.0: 스페이스바 동작은 2×2 상태 머신 computeSpaceAction 하나가 정한다 (출력 무관)
    assert "PRSwitcherState.computeSpaceAction(currentSwitchState())" in html
    assert 'if (act.action === "take") doTake();' in html
    assert 'progState.onair && progState.mode === "play"' not in html
    assert "doTake();" in html


def test_quit_endpoint_and_button_exist():
    src = inspect.getsource(server.Handler.do_POST) \
        if hasattr(server.Handler, "do_POST") else ""
    html = open(f"{server.BASE}/static/index.html", encoding="utf-8").read()
    assert 'id="btnQuit"' in html
    assert "/api/quit" in html
    # v2.4.2 #20: 종료 라우트는 app2/routes/update.py 로 옮겼다.
    server_src = backend_source(server.BASE)
    assert '"/api/quit"' in server_src
