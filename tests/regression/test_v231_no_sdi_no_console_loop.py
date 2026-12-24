"""v2.3.1 회귀 시험 — SDI 카드 없는 PC 에서 알람·콘솔 창이 반복되지 않는지.

실제 증상(2026-12-24, Windows 설치형 v2.3.0):
  SDI(DeckLink) 카드가 없는 PC 에서 실행하자 "SDI 카드 없다"는 경고 알람이
  계속 울리고, 검은 콘솔 창(ffmpeg)이 되풀이해서 열렸다.

원인:
  1) PGM 자동 재연결 감시(ProgramOutputs._watch_loop)가 화면 미리보기용
     널 출력(device=__test__)까지 SDI 출력으로 보고, 끊길 때마다 0.5~5초 간격으로
     ffmpeg 를 다시 띄우며 경고를 반복 발송했다.
  2) 콘솔 없는 PyInstaller(console=False) 빌드가 ffmpeg·ffprobe·powershell 을
     부를 때 creationflags=CREATE_NO_WINDOW 없이 불러 콘솔 창이 깜박였다.
  3) DeckLink 가 없다는 결과를 15초마다 다시 조사해 ffmpeg 를 새로 실행했다.
"""
import sys
import time
from pathlib import Path

import pytest

import server


# ---------------------------------------------------------------- 도우미
class _FakeOut:
    """워치독에 넣을 가짜 SDI 출력."""

    def __init__(self, device, label="PGM", ok=False, running=False):
        self.label = label
        self.device = device
        self.was_running = True
        self.running = running
        self.reconnecting = False
        self.restarts = 0
        self.started_at = 0.0
        self._starting = False
        self.auto_retry_paused = False
        self.ok = ok
        self.calls = 0
        self.started = []

    def start(self, device=None):
        self.calls += 1
        self.started.append(device)
        if self.ok:
            self.running = True
            self.started_at = time.time()
            return True, "ok"
        return False, "SDI 장치 없음"


def _reset_alert():
    server.PROGRAM.alert = {}
    server.PROGRAM._alert_last = None
    server.PROGRAM._alert_seq = 0


def _sdi_less_pc(monkeypatch):
    """SDI 카드·DeckLink 지원이 없는 PC 를 흉내 낸다."""
    monkeypatch.setattr(server, "ffmpeg_status",
                        lambda: {"ok": True, "path": "ffmpeg", "probe": "ffprobe",
                                 "message": ""})
    monkeypatch.setattr(server, "ffmpeg_version_text", lambda: "ffmpeg test")
    monkeypatch.setattr(server, "desktop_video_installed", lambda: False)
    monkeypatch.setattr(server, "custom_ffmpeg_path", lambda: "")
    monkeypatch.setattr(server, "decklink_input_supported", lambda: False)
    monkeypatch.setattr(server, "decklink_output_available", lambda: False)


# ---------------------------------------------------------------- 1) 미리보기 출력은 감시 대상이 아니다
@pytest.mark.parametrize("device", ["__test__", "", "file:/tmp/out.mp4"])
def test_v231_preview_or_file_output_not_watched_no_alert(device, monkeypatch):
    """SDI 가 아닌 출력(미리보기 __test__·파일 기록)은 끊겨도 재시도·알람 0건."""
    _reset_alert()
    out = _FakeOut(device, ok=True)
    state = {}
    t0 = time.monotonic()
    for i in range(30):
        server.PROGRAM_OUTPUTS._watch_once([out], state, now=t0 + i, wall=t0 + i)
    assert out.calls == 0, "SDI 가 아닌 출력을 다시 켜려 했다"
    assert not out.reconnecting and out.restarts == 0
    assert server.PROGRAM.alert == {}, "SDI 카드 없는 PC 에서 알람이 생겼다"


# ---------------------------------------------------------------- 2) SDI 하드웨어는 다시 연결하되 알람은 한 번만·끝내 멈춘다
def test_v231_hardware_watchdog_backoff_single_alert_then_pause(monkeypatch):
    _reset_alert()
    out = _FakeOut("DeckLink Duo 2 (1)", ok=False)   # 끊긴 뒤 재연결 계속 실패
    state = {}
    now = 100.0
    alerts = []
    orig_set_alert = server.PROGRAM._set_alert

    def spy(text):
        alerts.append(text)
        orig_set_alert(text)
        return len(alerts)

    monkeypatch.setattr(server.PROGRAM, "_set_alert", spy)
    # 1초 간격으로 60초 동안 감시 루프를 돌린다
    for step in range(60):
        before = out.calls
        server.PROGRAM_OUTPUTS._watch_once([out], state, now=now, wall=now)
        if out.calls > before and not out.auto_retry_paused:
            # 다음 재시도 예약 간격이 최대 30초를 넘지 않는다
            nxt = state["PGM"]["next"]
            assert 0 < nxt - now <= server.WATCHDOG_MAX_BACKOFF + 0.01
        now += 1.0
    assert out.calls == server.WATCHDOG_MAX_FAILS, out.calls
    assert len(alerts) == 1, f"알람이 반복됐다: {alerts}"
    assert "끊" in alerts[0] and "SDI" in alerts[0]
    assert out.auto_retry_paused is True

    # [SDI 재검색]·송출 켜기 → 다시 시도할 수 있게 풀린다
    server.PROGRAM_OUTPUTS.reset_auto_retry([out])
    assert out.auto_retry_paused is False
    server.PROGRAM_OUTPUTS._watch_once([out], state, now=now + 100, wall=now + 100)
    assert out.calls == server.WATCHDOG_MAX_FAILS + 1


def test_v231_reconnect_alert_not_repeated_until_stable(monkeypatch):
    """다시 켜졌다가 곧 또 끊겨도 같은 에피소드에서는 알람을 또 내지 않는다."""
    _reset_alert()
    out = _FakeOut("DeckLink Duo 2 (1)", ok=True)
    state = {}
    now = 100.0
    server.PROGRAM_OUTPUTS._watch_once([out], state, now=now, wall=now)
    assert out.calls == 1 and out.running
    first_id = server.PROGRAM.alert.get("id", 0)
    assert first_id > 0
    # 곧바로(안정 10초 전) 또 끊김 → 다시 켜되 새 알람은 없다
    now += 2.0
    out.running = False
    server.PROGRAM_OUTPUTS._watch_once([out], state, now=now, wall=now)
    assert out.calls == 2
    assert server.PROGRAM.alert.get("id", 0) == first_id
    # 10초 넘게 안정적으로 돌면 에피소드가 끝나 다음 끊김은 다시 알린다
    state["PGM"].update(fails=0, next=0.0, alerted=False)


# ---------------------------------------------------------------- 3) SDI 없는 PC 기동: 조용히 미리보기 전용
def test_v231_no_sdi_startup_one_probe_and_quiet_preview(monkeypatch):
    """SDI 카드 없음: 한 번만 조사하고, 상태 로그도 한 번만, 재조회 없음."""
    _sdi_less_pc(monkeypatch)
    calls = {"n": 0}

    def fake_text(args, timeout=20):
        calls["n"] += 1
        return ""

    logs = []
    orig_log = server.log_event
    monkeypatch.setattr(server, "_ffmpeg_text", fake_text)
    monkeypatch.setattr(server, "log_event",
                        lambda tag, msg: (logs.append((tag, msg)), orig_log(tag, msg)))
    old_detail = dict(server._DECKLINK_DETAIL_CACHE)
    old_env = dict(server._DECKLINK_ENV)
    try:
        server._DECKLINK_DETAIL_CACHE.update(at=0.0, ffmpeg="", detail=None, note="")
        server._DECKLINK_ENV.update(at=0.0, ffmpeg="", data=None)
        env = server.decklink_environment(force=True)
        assert env["state"] == "unsupported" and env["preview_only"]
        first = calls["n"]
        assert first >= 1
        # 이후 30번을 다시 물어도 ffmpeg 를 다시 띄우지 않는다 (빈 결과 5분 캐시)
        for _ in range(30):
            env2 = server.decklink_environment()
            server.decklink_devices_detail()
            assert env2["state"] == "unsupported"
        assert calls["n"] == first, f"SDI 없는 카드를 다시 조사했다 ({calls['n']})"
        deck_logs = [m for t, m in logs if t == "decklink"]
        assert len(deck_logs) == 1, deck_logs
    finally:
        server._DECKLINK_DETAIL_CACHE.clear()
        server._DECKLINK_DETAIL_CACHE.update(old_detail)
        server._DECKLINK_ENV.clear()
        server._DECKLINK_ENV.update(old_env)


# ---------------------------------------------------------------- 4) Windows 콘솔 창 안 뜨게
def test_v231_hidden_subprocess_adds_create_no_window_on_windows(monkeypatch):
    seen = []

    class _Res:
        returncode = 0
        stdout = ""
        stderr = ""

    def fake_run(cmd, **kwargs):
        seen.append(("run", list(cmd), dict(kwargs)))
        return _Res()

    def fake_popen(cmd, **kwargs):
        seen.append(("popen", list(cmd), dict(kwargs)))
        return object()

    monkeypatch.setattr(server.subprocess, "run", fake_run)
    monkeypatch.setattr(server.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(server, "_CREATE_NO_WINDOW", 0x08000000)
    server._run_hidden(["ffmpeg", "-version"], capture_output=True)
    server._popen_hidden(["ffmpeg", "-i", "x"])
    assert seen[0][2].get("creationflags") == 0x08000000
    assert seen[1][2].get("creationflags") == 0x08000000
    # 이미 준 creationflags 는 바꾸지 않는다
    server._popen_hidden(["x"], creationflags=0x00000010)
    assert seen[2][2].get("creationflags") == 0x00000010

    # Windows 가 아니면 아무것도 붙이지 않는다
    seen.clear()
    monkeypatch.setattr(server, "_CREATE_NO_WINDOW", 0)
    server._run_hidden(["ffmpeg"])
    assert "creationflags" not in seen[0][2]


def test_v231_all_subprocess_calls_go_through_hidden_helpers():
    """server.py·app 이 subprocess.run/Popen 을 직접 부르지 않고 헬퍼를 쓴다."""
    root = Path(server.BASE)
    src = (root / "server.py").read_text(encoding="utf-8")
    assert "subprocess.run(" not in src
    assert "subprocess.Popen(" not in src
    assert 'getattr(subprocess, "run")' in src
    assert 'getattr(subprocess, "Popen")' in src
    assert "CREATE_NO_WINDOW" in src
    rm = (root / "app" / "core" / "resource_manager.py").read_text(encoding="utf-8")
    assert "CREATE_NO_WINDOW" in rm
    # 스펙: 콘솔 없는 onedir + app/ 패키지 전체 포함
    spec = (root / "Play-Recoder-windows.spec").read_text(encoding="utf-8")
    assert "console=False" in spec
    assert 'collect_submodules("app")' in spec
    assert "hiddenimports=hiddenimports" in spec


# ---------------------------------------------------------------- 5) 알람 중복·기동 로그
def test_v231_program_alert_dedupes_same_text_within_cooldown():
    _reset_alert()
    server.PROGRAM._set_alert("PGM SDI 출력 연결이 끊겼습니다.")
    first = server.PROGRAM.alert["id"]
    server.PROGRAM._set_alert("PGM SDI 출력 연결이 끊겼습니다.")
    assert server.PROGRAM.alert["id"] == first, "같은 경고가 10초 안에 또 울렸다"
    server.PROGRAM._set_alert("다른 경고")
    assert server.PROGRAM.alert["id"] == first + 1
    _reset_alert()


def test_v231_crash_logging_writes_to_log_file(monkeypatch, tmp_path):
    """console=False 빌드에서 처리되지 않은 예외가 로그 파일에 남는다."""
    monkeypatch.setattr(server, "LOG_DIR", tmp_path)
    monkeypatch.setattr(server, "LOG_FILE", tmp_path / "play-recoder.log")
    old_hook = sys.excepthook
    stream = server._startup_log_stream()
    assert stream is not None
    stream.close()
    try:
        server._install_crash_logging()
        try:
            raise RuntimeError("기동 실패 시험")
        except RuntimeError:
            sys.excepthook(*sys.exc_info())
    finally:
        sys.excepthook = old_hook
    text = (tmp_path / "play-recoder.log").read_text(encoding="utf-8")
    assert "[crash]" in text and "기동 실패 시험" in text
