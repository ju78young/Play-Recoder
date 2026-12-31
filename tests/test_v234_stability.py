"""v2.3.4 안정화: 출력 독립성·스탠바이·명령 게이트·상태·단축키.

실제 DeckLink 장비 테스트가 아니다. 모의 객체로 소프트웨어 경로만 검증한다.
"""
import sys
import threading
import time
import types
from pathlib import Path

from frontend_bundle import frontend_source
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import server  # noqa: E402


class FakeOut:
    def __init__(self, label, running=True):
        self.label = label
        self.running = running
        self.was_running = running
        self.reconnecting = False
        self.black_mode = False
        self.device = "__test__"
        self.input_device = "__test__"
        self.started = 0
        self.stopped = 0

    def start(self, *args):
        self.started += 1
        self.running = True
        return True, f"{self.label} 시작"

    def stop(self):
        self.stopped += 1
        self.running = False
        return True, f"{self.label} 정지"

    def status(self):
        return {"running": self.running, "device": self.device,
                "hardware": False, "mode": "preview", "error": "",
                "connected": None, "output_supported": True,
                "process_running": self.running, "healthy": self.running,
                "frames_flowing": self.running, "reconnecting": False,
                "black_mode": self.black_mode}


def _fakes(monkeypatch):
    pgm, pvw, pas = FakeOut("PGM"), FakeOut("PVW"), FakeOut("패스스루")
    monkeypatch.setattr(server, "PROGRAM_OUT", pgm)
    monkeypatch.setattr(server, "PVW_OUT", pvw)
    monkeypatch.setattr(server, "PASSTHROUGH_OUT", pas)
    return pgm, pvw, pas


def test_v234_pgm_stop_keeps_pvw_and_passthrough(monkeypatch):
    pgm, pvw, pas = _fakes(monkeypatch)
    ok, _ = server.pgm_output_stop("disable")
    assert ok and not pgm.running
    assert pvw.running and pas.running
    assert pvw.stopped == 0 and pas.stopped == 0


def test_v234_pvw_and_passthrough_stop_keep_pgm(monkeypatch):
    pgm, pvw, pas = _fakes(monkeypatch)
    assert server.pvw_output_stop()[0]
    assert pgm.running and pas.running
    assert server.passthrough_output_stop()[0]
    assert pgm.running and pgm.stopped == 0


def test_v234_standby_off_only_stops_pgm(monkeypatch):
    pgm, pvw, pas = _fakes(monkeypatch)
    monkeypatch.setattr(server, "load_settings", lambda: {})
    monkeypatch.setattr(server, "role_device", lambda s, r: "")
    engine_calls = []
    monkeypatch.setattr(server.PROGRAM, "stop", lambda: engine_calls.append("stop"))
    monkeypatch.setattr(server.PROGRAM, "standby_off", lambda: engine_calls.append("standby_off"),
                        raising=False)
    feed_stops = []
    monkeypatch.setattr(server.PROGRAM_FEED, "stop", lambda: feed_stops.append("pgm"))
    monkeypatch.setattr(server.PVW_FEED, "stop", lambda: feed_stops.append("pvw"))
    ok, msg = server.decklink_output_off()
    assert ok and "덱링크 출력 OFF" in msg
    assert not pgm.running and pvw.running and pas.running
    assert engine_calls == [] and feed_stops == []   # 재생 엔진·미리보기 피드는 그대로


def test_v234_standby_on_only_starts_pgm(monkeypatch):
    pgm, pvw, pas = _fakes(monkeypatch)
    pgm.running = pvw.running = pas.running = False
    engine_calls = []
    monkeypatch.setattr(server.PROGRAM, "standby",
                        lambda index=None: engine_calls.append("standby"))
    monkeypatch.setattr(server.PROGRAM, "start_clock", lambda: None)
    monkeypatch.setattr(server.PROGRAM, "_cue_pvw_async", lambda *a, **k: None)
    monkeypatch.setattr(server.PROGRAM_OUTPUTS, "ensure_watchdog",
                        lambda: None)
    monkeypatch.setattr(server.PROGRAM_OUTPUTS, "reset_auto_retry",
                        lambda outs=None: None)
    monkeypatch.setattr(server, "load_settings", lambda: {})
    monkeypatch.setattr(server, "role_device", lambda s, r: "")
    monkeypatch.setattr(server, "decklink_devices_detail",
                        lambda force=False: ([], ""))
    monkeypatch.setattr(server, "decklink_output_available", lambda: False)
    ok, msg = server.decklink_output_on()
    assert ok and pgm.running and "덱링크 출력 ON" in msg
    assert not pvw.running and not pas.running   # PVW 포트 미배정 · 패스스루는 기존 상태 유지
    assert engine_calls == []                     # 엔진 스탠바이를 부르지 않는다


def test_v234_black_is_not_disable(monkeypatch):
    pgm, pvw, pas = _fakes(monkeypatch)
    monkeypatch.setattr(server.PROGRAM, "stop", lambda: (True, "stop"))
    monkeypatch.setattr(server.PROGRAM, "start_clock", lambda: None)
    ok, msg = server.pgm_output_stop("black")
    assert ok and "블랙 송출" in msg
    assert pgm.running and pgm.black_mode and pgm.stopped == 0
    assert pvw.running and pas.running
    ok, _ = server.pgm_output_stop("disable")
    assert ok and not pgm.running and not pgm.black_mode


def test_v234_command_gate_serializes_and_generations():
    gate = server.BroadcastCommandGate()
    order = []

    def slow():
        order.append("slow-start")
        time.sleep(0.15)
        order.append("slow-end")
        return True, "slow"

    def fast():
        order.append("fast")
        return True, "fast"

    t1 = threading.Thread(target=lambda: gate.execute("slow", slow))
    t1.start()
    time.sleep(0.03)
    t2 = threading.Thread(target=lambda: gate.execute("fast", fast))
    t2.start()
    t1.join(); t2.join()
    assert order == ["slow-start", "slow-end", "fast"]
    st = gate.status()
    assert st["seq"] == 2 and st["last"] == "fast" and not st["busy"]


def test_v234_broadcast_state_independent_fields(monkeypatch):
    pgm, pvw, pas = _fakes(monkeypatch)
    pvw.running = False
    monkeypatch.setattr(server.PROGRAM, "mode", "standby")
    monkeypatch.setattr(server.PROGRAM, "current", 2)
    st = server.broadcast_state()
    assert st["playback_state"] == "standby"
    assert st["standby_state"] == "on" and st["standby_index"] == 2
    assert st["pgm_state"] == "on" and st["pvw_state"] == "off"
    assert st["passthrough_state"] == "on"
    assert st["audio_state"]["owner"] == "none"   # 스탠바이 = 무음
    assert set(st["decklink_state"]) == {"pgm", "pvw", "passthrough"}
    assert "seq" in st["command"]


def test_v234_audio_owner_single_and_silent_when_not_playing(monkeypatch):
    pgm, pvw, pas = _fakes(monkeypatch)
    monkeypatch.setattr(server.PROGRAM, "current", 0)
    monkeypatch.setattr(server.PROGRAM, "mode", "play")
    assert server.broadcast_state()["audio_state"]["owner"] == "pgm"
    pgm.running = False
    assert server.broadcast_state()["audio_state"]["owner"] == "preview"
    monkeypatch.setattr(server.PROGRAM, "mode", "pause")
    audio = server.broadcast_state()["audio_state"]
    assert audio["owner"] == "none" and audio["pgm_silent"]


def test_v234_decklink_status_distinguishes_process_and_frames():
    out = server.ProgramOut.__new__(server.ProgramOut)
    out.lock = threading.Lock()
    out.device = "DeckLink Duo 2 (1)"
    out.proc = types.SimpleNamespace(poll=lambda: None)
    out.reconnecting = False
    out.auto_retry_paused = False
    out.restarts = 0
    out.written = 0
    out.dropped = 0
    out._pair_state = {}
    out._lat = {}
    out.error = ""
    out.started_at = time.time() - 10
    out.last_frame_at = 0.0
    out.black_mode = False
    out.was_running = True
    st = out.status()
    assert st["process_running"] and st["running"]
    assert st["frames_flowing"] is False      # 프로세스만으로 정상 단정 안 함
    assert st["healthy"] is False
    assert "connected" in st and "output_supported" in st


def test_v234_passthrough_watchdog_reconnects(monkeypatch):
    pas = FakeOut("패스스루", running=False)
    pas.was_running = True
    pas.device = "DeckLink Duo 2 (3)"
    pas.input_device = "DeckLink Duo 2 (2)"
    monkeypatch.setattr(server.PROGRAM, "_set_alert", lambda text: None)
    outs = server.ProgramOutputs()
    state = {}
    outs._watch_once((pas,), state, now=100.0, wall=100.0)
    assert pas.started == 1 and pas.running


def test_v234_keyboard_and_duplicate_guards_in_html():
    html = frontend_source(Path(server.BASE))
    assert "if (e.repeat) return;" in html
    assert "document.hidden" in html
    assert 't.closest("#ctxMenu, #exDrawer")' in html
    assert "progCmdInFlight" in html
    assert "progCmdRenderedSeq" in html
    assert "standbyBusy" in html
    assert "refreshPvwStill(st);" in html
    assert "엔터키 = PGM 대기 (송출 ON/OFF 안 함), 스페이스바 = 재생, 송출 중 재생 중에는 TAKE" in html


def test_v234_version_unified():
    assert server.APP_VERSION == "2.4.2"
    root = Path(server.BASE)
    for rel in ("app/application.py", "app/bootstrap.py",
                "installer/Play-Recoder.iss"):
        assert "2.4.2" in (root / rel).read_text(encoding="utf-8"), rel
