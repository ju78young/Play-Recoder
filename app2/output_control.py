"""출력 제어 — 명령 게이트 · 방송 상태(broadcast_state) · PGM/PVW/모니터/패스스루 출력 시작·정지 · 스탠바이·송출 (v2.4.2 #20: server.py 에서 분리).

PGM·PVW·MONITOR 등 출력 객체와 설정·잠금은 server.py 소유이고, 이 모듈은 ``S.<이름>``
으로 호출 시점에 읽는다(시험의 server.X 교체도 그대로 반영).
"""
from ._server_ns import S
class BroadcastCommandGate:
    """방송 명령을 한 줄로 세워 실행한다 (중복·동시 실행·순서 역전 방지).

    - 같은 스레드의 중첩 호출(스탠바이→PGM 출력 시작)은 그대로 통과한다.
    - 다른 스레드의 명령은 앞 명령이 끝날 때까지 기다린다 → ON/OFF가
      동시에 실행되거나 늦은 응답이 최신 상태를 덮는 일이 없다.
    - 세대 번호(seq)는 명령마다 올라가 UI가 낡은 응답을 버릴 수 있다.
    """

    def __init__(self):
        self._lock = S.threading.RLock()
        self._seq = 0
        self._active = ""
        self._last = ""
        self._last_ok = None

    def execute(self, name, fn):
        with self._lock:
            outer = not self._active
            if outer:
                self._seq += 1
                self._active = str(name or "")
            try:
                result = fn()
            except Exception:
                if outer:
                    self._last, self._last_ok = self._active, False
                    self._active = ""
                raise
            if outer:
                ok = result[0] if isinstance(result, tuple) and result else None
                self._last, self._last_ok = self._active, ok
                self._active = ""
            return result

    def status(self):
        # v2.3.5: 잠금을 잡지 않는다. 상태 조회가 이 잠금을 기다리면
        # PROGRAM.lock을 잡은 채 게이트를 기다리고, 명령 스레드는
        # 게이트를 잡은 채 PROGRAM.lock을 기다려 교착(스탠바이 멈춤)이 된다.
        active = self._active
        return {"seq": self._seq, "active": active,
                "busy": bool(active), "last": self._last,
                "last_ok": self._last_ok}


COMMAND_GATE = BroadcastCommandGate()


def broadcast_state():
    """서버 실제 객체에서 읽은 방송 상태 한 벌 (UI 표시의 기준).

    playback/standby/pgm/pvw/passthrough/audio/decklink를 서로 독립된
    값으로 돌려준다. UI는 이 값을 그대로 표시하고 자기 추측으로
    출력 중이라고 표시하지 않는다.
    """
    with S.PROGRAM.lock:
        mode = S.PROGRAM.mode
        current = S.PROGRAM.current
    pgm = S.PROGRAM_OUT.status()
    pvw = S.PVW_OUT.status()
    passthrough = S.PASSTHROUGH_OUT.status()
    # 오디오 소유자는 하나만: PGM 출력이 살아 있으면 PGM, 아니면 미리보기.
    if mode != "play":
        audio_owner = "none"
    elif pgm["running"]:
        audio_owner = "pgm"
    else:
        audio_owner = "preview"
    return {
        "playback_state": mode,
        "standby_state": "on" if mode == "standby" else "off",
        "standby_index": current if mode == "standby" else -1,
        "pgm_state": ("black" if pgm.get("black_mode") and pgm["running"]
                      else "on" if pgm["running"] else "off"),
        "pvw_state": "on" if pvw["running"] else "off",
        "passthrough_state": "on" if passthrough["running"] else "off",
        "audio_state": {"owner": audio_owner,
                        "audible": audio_owner != "none",
                        "pgm_silent": mode != "play"},
        "decklink_state": {
            "pgm": {k: pgm.get(k) for k in
                    ("connected", "output_supported", "process_running",
                     "healthy", "frames_flowing", "reconnecting", "error")},
            "pvw": {k: pvw.get(k) for k in
                    ("connected", "output_supported", "process_running",
                     "healthy", "frames_flowing", "reconnecting", "error")},
            "passthrough": {k: passthrough.get(k) for k in
                            ("process_running", "healthy", "reconnecting",
                             "error")},
        },
        "command": S.COMMAND_GATE.status(),
    }


def _output_device_or_preview(settings, role, fallback_key=""):
    """설정 장치·ffmpeg 지원·인식 여부를 보고 실제 장치 또는 미리보기로 정한다."""
    dev = S.role_device(settings, role) or (
        settings.get(fallback_key, "") if fallback_key else "")
    detail, _note = S.decklink_devices_detail()
    out_supported = S.decklink_output_available()
    out_names = [d["name"] for d in detail if d.get("output")]
    note = ""
    if dev == "__test__":
        pass
    elif not dev:
        if detail and not out_names:
            note = "출력 장치가 없어 SDI 송출 없이 화면 미리보기로 동작합니다."
        elif not out_supported:
            note = "이 ffmpeg에는 DeckLink 출력이 없어 SDI 송출 없이 화면 미리보기로 동작합니다."
        elif not detail:
            note = "DeckLink 장치가 인식되지 않아 SDI 송출 없이 화면 미리보기로 동작합니다."
    elif not out_supported:
        note = "이 ffmpeg에는 DeckLink 출력이 없어 SDI 송출 없이 화면 미리보기로 동작합니다."
        dev = ""
    elif dev not in out_names:
        note = f"설정한 DeckLink 출력 장치({dev})를 찾지 못해 SDI 송출 없이 화면 미리보기로 동작합니다."
        dev = ""
    return dev, note, out_supported, detail, out_names


def _reset_auto_retry(outs):
    fn = getattr(S.PROGRAM_OUTPUTS, "reset_auto_retry", None)
    if callable(fn):
        fn(outs)


def _ensure_watchdog():
    fn = getattr(S.PROGRAM_OUTPUTS, "ensure_watchdog", None)
    if callable(fn):
        fn()


def pgm_output_start():
    """PGM 출력만 켠다. PVW·패스스루·재생 상태는 건드리지 않는다."""
    def _run():
        S._reset_auto_retry((S.PROGRAM_OUT,))
        S._ensure_watchdog()
        if S.PROGRAM_OUT.running:
            S.PROGRAM_OUT.was_running = True
            S.PROGRAM._cue_pvw_async()
            return True, "PGM 출력 중입니다."
        settings = S.load_settings()
        pgm_dev, preview_note, _sup, _detail, _names = \
            S._output_device_or_preview(settings, "pgm_out", "port_play_out")
        if preview_note:
            preview_note = preview_note.replace("화면 미리보기로",
                                                "화면 미리보기(PGM)로")
        ok, msg = S.PROGRAM_OUT.start(pgm_dev)
        if not ok and pgm_dev:
            fail_msg = msg
            ok2, msg2 = S.PROGRAM_OUT.start("")
            if ok2:
                ok, msg = ok2, msg2
                preview_note = (f"SDI 출력을 시작하지 못해({fail_msg}) "
                                "SDI 송출 없이 화면 미리보기(PGM)로 동작합니다.")
        if ok:
            S.PROGRAM_OUT.was_running = True
            S.PROGRAM_OUT.black_mode = False
            S.PROGRAM.start_clock()
            # v2.3.6: 출력이 켜진 뒤 PVW 다음 항목을 세운다. 스탠바이를
            # 먼저 하면 출력 꺼짐 상태라 PVW 준비가 건너뛰어져 대기가 없었다.
            S.PROGRAM._cue_pvw_async()
            if preview_note:
                msg += " · " + preview_note
        return ok, msg
    return S.COMMAND_GATE.execute("pgm_output_start", _run)


def pgm_output_stop(mode="disable"):
    """PGM 출력만 끈다. PVW·패스스루는 계속 작동한다.

    mode="disable": DeckLink 출력 자체를 중지한다(신호 없음, 기본).
    mode="black": SDI 연결은 유지하고 검은 화면+무음을 송출한다.
    """
    def _run():
        if mode == "black":
            S.PROGRAM.stop()          # PGM 버스 = 블랙+무음, PVW 대기는 유지
            if not S.PROGRAM_OUT.running:
                ok, msg = S.pgm_output_start()
                if not ok:
                    return ok, msg
            S.PROGRAM_OUT.black_mode = True
            S.PROGRAM.start_clock()
            return True, "PGM 블랙 송출 중입니다 (SDI 연결 유지)."
        S.PROGRAM_OUT.was_running = False
        S.PROGRAM_OUT.reconnecting = False
        S.PROGRAM_OUT.black_mode = False
        return S.PROGRAM_OUT.stop()
    return S.COMMAND_GATE.execute("pgm_output_stop", _run)


def pvw_output_start():
    """PVW 출력만 켠다. PGM·패스스루는 건드리지 않는다."""
    def _run():
        S._reset_auto_retry((S.PVW_OUT,))
        S._ensure_watchdog()
        if S.PVW_OUT.running:
            S.PVW_OUT.was_running = True
            return True, "PVW 출력 중입니다."
        settings = S.load_settings()
        pvw_dev = S.role_device(settings, "pvw_out")
        if not pvw_dev:
            return False, "PVW 출력 포트가 배정되지 않았습니다."
        _dev, _note, out_supported, detail, out_names = \
            S._output_device_or_preview(settings, "pvw_out")
        if pvw_dev != "__test__" and (not out_supported
                                      or (detail and pvw_dev not in out_names)):
            return False, "PVW 출력 장치를 찾지 못했습니다."
        ok, msg = S.PVW_OUT.start(pvw_dev)
        S.PVW_OUT.was_running = ok
        if ok:
            S.PROGRAM.start_clock()
            S.PROGRAM._cue_pvw_async(force=True)
        return ok, msg
    return S.COMMAND_GATE.execute("pvw_output_start", _run)


def pvw_output_stop():
    """PVW 출력만 끈다. PGM 재생·출력에 영향을 주지 않는다."""
    def _run():
        S.PVW_OUT.was_running = False
        S.PVW_OUT.reconnecting = False
        return S.PVW_OUT.stop()
    return S.COMMAND_GATE.execute("pvw_output_stop", _run)


def passthrough_output_start():
    """패스스루 출력만 켠다. PGM 재생에 영향을 주지 않는다."""
    def _run():
        S._reset_auto_retry((S.PASSTHROUGH_OUT,))
        S._ensure_watchdog()
        if S.PASSTHROUGH_OUT.running:
            S.PASSTHROUGH_OUT.was_running = True
            return True, "패스스루 출력 중입니다."
        settings = S.load_settings()
        pass_dev = S.role_device(settings, "passthrough_out")
        pass_in = S.role_device(settings, "rec_in")
        if not pass_dev or not pass_in:
            return False, "하이퍼덱 입력 또는 패스스루 출력 포트가 비어 있습니다."
        if not (S.decklink_output_available()
                or "__test__" in (pass_dev, pass_in)):
            return False, "이 ffmpeg에는 DeckLink 출력이 없습니다."
        ok, msg = S.PASSTHROUGH_OUT.start(pass_in, pass_dev)
        S.PASSTHROUGH_OUT.was_running = ok
        return ok, msg
    return S.COMMAND_GATE.execute("passthrough_output_start", _run)


def passthrough_output_stop():
    """패스스루 출력만 끈다. PGM 재생에 영향을 주지 않는다."""
    def _run():
        S.PASSTHROUGH_OUT.was_running = False
        S.PASSTHROUGH_OUT.reconnecting = False
        return S.PASSTHROUGH_OUT.stop()
    return S.COMMAND_GATE.execute("passthrough_output_stop", _run)


def program_onair(on=True):
    """전체 출력 켜기/끄기 (옛 /api/output/start·stop 호환).

    v2.3.4: 개별 출력은 pgm/pvw/passthrough_output_start/stop으로
    독립 제어하고, 이 함수는 '전체' 명령일 때만 모든 출력을 다룬다.
    스탠바이 ON/OFF는 이 함수를 쓰지 않는다.
    """
    def _run():
        if on:
            ok, msg = S.pgm_output_start()
            if not ok:
                return ok, msg
            settings = S.load_settings()
            if S.role_device(settings, "pvw_out"):
                pvw_ok, pvw_msg = S.pvw_output_start()
                msg += (f" · {S.role_port(settings, 'pvw_out')}번 PVW 출력도 켰습니다."
                        if pvw_ok else
                        " · PVW 출력은 시작하지 못했습니다: " + pvw_msg)
            if S.role_device(settings, "passthrough_out") and \
                    S.role_device(settings, "rec_in"):
                pass_ok, pass_msg = S.passthrough_output_start()
                msg += " · " + pass_msg if pass_ok else \
                    " · 패스스루 출력은 시작하지 못했습니다: " + pass_msg
            S.PROGRAM._cue_pvw_async(force=True)
            return ok, msg
        # 전체 종료: 모든 출력 + 재생 엔진 + 미리보기 피드 + 시계
        S.pvw_output_stop()
        S.passthrough_output_stop()
        ok, msg = S.pgm_output_stop("disable")
        st = S.MONITOR.status()
        if st["running"] and st["source"] == "program":
            S.MONITOR.stop()
            msg += " · 모니터 출력(프로그램)도 멈췄습니다."
        S.PROGRAM.stop()
        try:
            S.PROGRAM_FEED.stop()
            S.PVW_FEED.stop()
        except Exception:
            pass
        S.PROGRAM.stop_clock()
        return ok, msg
    return S.COMMAND_GATE.execute("program_onair", _run)


def decklink_output_on():
    """덱링크 출력 ON — DeckLink SDI 송출(PGM + 배정돼 있으면 PVW)만 켠다.

    v2.4.3 단일 엔진: 재생 엔진(mode·current·PVW)은 절대 건드리지 않는다
    (스탠바이·재생은 Enter/Space·재생 버튼이 따로 한다). 실패하면 켠 출력을 되돌린다.

    v2.4.4: OFF→ON 으로 켜는 순간 PGM 이 비어 있는 초기 대기 상태면 첫 번째
    재생 가능한 항목을 PVW 에 스탠바이한다(기존 상태가 남아 current 가 있어도
    '무조건 첫 항목'). PGM 이 이미 항목을 들고 있으면(재생·스탠바이·일시정지·홀드)
    기존 '다음 항목' 규칙을 지킨다. 이미 ON 인 중복 호출은 예전 그대로 둔다.
    """
    def _run():
        was_running = S.PROGRAM_OUT.running
        ok, msg = S.pgm_output_start()
        if not ok or not S.PROGRAM_OUT.running:
            if not was_running:
                S.pgm_output_stop("disable")
            return False, f"덱링크 출력을 켜지 못했습니다 ({msg})"
        settings = S.load_settings()
        if S.role_device(settings, "pvw_out"):
            pvw_ok, pvw_msg = S.pvw_output_start()
            msg += (f" · {S.role_port(settings, 'pvw_out')}번 PVW 출력도 켰습니다."
                    if pvw_ok else
                    " · PVW 출력은 시작하지 못했습니다: " + pvw_msg)
        S.PROGRAM.start_clock()
        # v2.4.4: OFF→ON 순간이면 먼저 '무조건 첫 항목' PVW 를 동기로 건다.
        # (위 pgm/pvw_output_start 가 띄운 비동기 force 예약은 이 세대 올림에 무효화된다.)
        first_cued = False
        if not was_running:
            cue_first = getattr(S.PROGRAM, "cue_first_pvw_if_idle", None)
            if callable(cue_first):
                first_cued = bool(cue_first())
        if not first_cued:
            S.PROGRAM._cue_pvw_async(force=True)
        if S.PROGRAM_OUT.status().get("hardware"):
            return True, "덱링크 출력 ON · SDI 송출 중"
        return True, "덱링크 출력 ON · SDI 장치 없이 화면 미리보기"
    return S.COMMAND_GATE.execute("decklink_output_on", _run)


def decklink_output_off():
    """덱링크 출력 OFF — SDI 송출(PGM, 켜져 있으면 PVW)만 끈다.

    재생 엔진(mode·current·PVW)과 미리보기 피드는 그대로 둔다.
    """
    def _run():
        settings = S.load_settings()
        if S.role_device(settings, "pvw_out") and S.PVW_OUT.running:
            S.pvw_output_stop()
        ok, msg = S.pgm_output_stop("disable")
        if not ok:
            return ok, msg
        return True, "덱링크 출력 OFF · 미리보기 전용 (재생 엔진·PVW 유지)"
    return S.COMMAND_GATE.execute("decklink_output_off", _run)


def cue_pgm(index=None):
    """PGM 대기만 한다. 덱링크 출력 ON/OFF는 건드리지 않는다."""
    def _run():
        ok, msg = S.PROGRAM.standby(index)
        if ok:
            S.PROGRAM._cue_pvw_async(force=True)   # 다음 항목을 PVW에 대기
        return ok, msg
    return S.COMMAND_GATE.execute("cue_pgm", _run)
