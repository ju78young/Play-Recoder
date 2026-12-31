"""Stream Deck 명령 큐 — 버튼(SD)이 화면 없이도 방송을 조작하는 경로 (v2.4.2 #20: server.py 에서 분리).

실행 화면(활성 UI 세션) 확인·명령 실행은 server.py 쪽 함수를 ``S.<이름>`` 으로 부른다.
"""
from ._server_ns import S
STREAMDECK_ACTIONS = (
    {"id": "prev", "label": "⏮ 이전 아이템", "hotkey": "Ctrl+Alt+1"},
    {"id": "playpause", "label": "▶ 재생/일시정지", "hotkey": "Ctrl+Alt+2"},
    {"id": "next", "label": "⏭ 다음 아이템", "hotkey": "Ctrl+Alt+3"},
    {"id": "stop", "label": "■ 정지", "hotkey": "Ctrl+Alt+4"},
    {"id": "next-standby", "label": "⏸ 다음 아이템 스탠바이", "hotkey": "Ctrl+Alt+5"},
    {"id": "take", "label": "⇄ TAKE", "hotkey": "Ctrl+Alt+6"},
    {"id": "manual-hold", "label": "✋ 수동 넘김 ON/OFF", "hotkey": "Ctrl+Alt+7"},
    {"id": "standby", "label": "⏸ 스탠바이 ON/OFF", "hotkey": "Ctrl+Alt+8"},
)


_STREAMDECK_IDS = {a["id"] for a in STREAMDECK_ACTIONS}


_sd_queue = []        # [(action, time.monotonic())] — 오래된 명령은 poll 에서 버린다


_sd_lock = S.threading.Lock()


_sd_token_cache = ""


SD_COMMAND_TTL = 2.0  # 화면이 가져가지 않은 스트림덱 명령이 유효한 시간(초)


def streamdeck_token():
    """스트림덱 주소에 붙는 열쇠. 없으면 만들어 사용자 폴더에 보관한다."""
    env = S.os.environ.get("PLAYRECODER_STREAMDECK_TOKEN", "").strip()
    if env:
        return env
    if S._sd_token_cache:
        return S._sd_token_cache
    f = S.DATA_DIR / "streamdeck_token.txt"
    try:
        tok = f.read_text(encoding="utf-8").strip()
    except Exception:
        tok = ""
    if len(tok) < 16:
        tok = S.secrets.token_urlsafe(18)
        try:
            S.DATA_DIR.mkdir(parents=True, exist_ok=True)
            f.write_text(tok, encoding="utf-8")
            try:
                S.os.chmod(f, 0o600)
            except OSError:
                pass
        except Exception:
            pass
    S._sd_token_cache = tok
    S.register_secret(tok)
    return tok


def streamdeck_info():
    tok = S.streamdeck_token()
    return {"ok": True, "actions": [
        {**a, "url": f"http://127.0.0.1:{S.PORT}/api/streamdeck/{a['id']}?key={tok}"}
        for a in S.STREAMDECK_ACTIONS]}


def streamdeck_poll(now=None):
    """화면 창이 가져갈 대기 명령. 가져간 것은 비운다 (한 번만 실행).

    v2.4.2: 밀려 있던 명령이 한참 뒤에 실행되지 않도록 SD_COMMAND_TTL(2초)을
    지난 명령은 버린다.
    """
    now = S.time.monotonic() if now is None else now
    with S._sd_lock:
        fresh = [a for a, ts in S._sd_queue if now - ts <= S.SD_COMMAND_TTL]
        dropped = len(S._sd_queue) - len(fresh)
        S._sd_queue.clear()
    out = {"ok": True, "actions": fresh}
    if dropped:
        out["dropped"] = dropped
    return out


def streamdeck_command(action, key):
    """스트림덱 버튼 하나를 실행한다.

    송출 중이면 서버가 바로 실행한다 (화면이 닫혀 있어도 PGM은 동작).
    송출이 꺼진 로컬 재생과, 선택 항목을 아는 화면이 필요한 스탠바이는
    화면 창 대기열에 넣어 화면 버튼과 똑같이 실행한다.
    """
    action = str(action or "").strip().lower()
    if action not in S._STREAMDECK_IDS:
        return {"ok": False, "status": 404, "message": "알 수 없는 스트림덱 명령입니다."}
    if not S.secrets.compare_digest(str(key or ""), S.streamdeck_token()):
        return {"ok": False, "status": 403, "message": "스트림덱 열쇠가 맞지 않습니다. "
                                        "설정 탭에서 주소를 다시 복사해 주세요."}
    label = next(a["label"] for a in S.STREAMDECK_ACTIONS if a["id"] == action)
    if action != "standby" and S.PROGRAM_OUT.running:
        return S.COMMAND_GATE.execute(
            "streamdeck:" + action,
            lambda: _streamdeck_direct(action, label))
    # v2.4.2: 화면 창이 실행해야 하는 명령은 활성 화면이 없으면 거부한다
    # (열려 있는 화면이 없으면 대기열에 쌓인 채 아무 일도 일어나지 않는다).
    if not S.ui_session_active():
        return {"ok": False, "status": 409, "action": action, "queued": False,
                "message": "화면이 열려 있지 않아 실행할 수 없습니다. "
                           "Play-Recoder 화면을 연 뒤 다시 눌러 주세요."}
    with S._sd_lock:
        S._sd_queue.append((action, S.time.monotonic()))
    return {"ok": True, "action": action, "queued": True,
            "message": f"스트림덱: {label}"}


def _streamdeck_direct(action, label):
    if True:
        try:
            if action == "playpause":
                with S.PROGRAM.lock:
                    playing = S.PROGRAM.mode == "play"
                ok, msg = S.PROGRAM.pause() if playing else S.PROGRAM.play()
            elif action == "next-standby":
                ok, msg = S.PROGRAM.manual_advance()
            elif action == "take":
                ok, msg = S.PROGRAM.take()
            elif action == "stop":
                ok, msg = S.PROGRAM.stop()
            elif action == "prev":
                ok, msg = S.PROGRAM.prev()
            elif action == "next":
                # 화면 경로(btnSkip 클릭)와 같은 동작: PVW를 TAKE한다
                ok, msg = S.PROGRAM.skip("pgm")
            elif action == "manual-hold":
                ok, msg = S.PROGRAM.set_manual_hold(
                    not S.PROGRAM._manual_hold_enabled())
            else:
                ok, msg = False, "알 수 없는 스트림덱 명령입니다."
        except Exception as e:
            ok, msg = False, f"스트림덱 명령 실패: {e}"
        return {"ok": ok, "message": msg, "action": action, "queued": False}
