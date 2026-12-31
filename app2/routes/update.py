"""업데이트·종료 라우트 — /api/health · /api/update/* · /api/quit (v2.4.2 #20: server.py Handler.do_GET/do_POST 에서 위임).

handler 는 server.Handler 인스턴스다. server.py 전역은 ``S.<이름>`` 으로 호출 시점에 읽는다.
"""
from .._server_ns import S


def handle_get(handler, u, q):
    """GET — 이 모듈 담당 경로면 처리하고 True."""
    if u.path == "/api/health":
        busy = S.update_busy_reason()
        handler._json({"ok": True, "app": "play-recoder",
                    "version": S.APP_VERSION, "pid": S.os.getpid(),
                    "busy": bool(busy), "busy_reason": busy,
                    "evcr_clips_port": S.EVCR_CLIPS_PORT})
        return True
    if u.path == "/api/update/status":
        S.UPDATER.ensure_checked()
        handler._json(S.UPDATER.status())
        return True
    return False


def handle_post(handler, u):
    """POST — 이 모듈 담당 경로면 처리하고 True."""
    if u.path == "/api/update/check":
        handler._body_json()
        S.UPDATER.check_async(force=True)
        handler._json({**S.UPDATER.status(), "ok": True})
        return True
    if u.path == "/api/update/apply":
        handler._body_json()
        with S._UPDATE_WORK_LOCK:
            busy = S.update_busy_reason()
            if busy:
                handler._json({**S.UPDATER.status(), "ok": False, "message": busy})
                return True
            ok, msg = S.UPDATER.apply_async()
        handler._json({**S.UPDATER.status(), "ok": ok, "message": msg})
        return True
    if u.path == "/api/update/restart":
        handler._body_json()
        with S._UPDATE_WORK_LOCK:
            busy = S.update_busy_reason()
            if busy:
                handler._json({**S.UPDATER.status(), "ok": False, "message": busy})
                return True
            ok, msg = S.UPDATER.restart()
        handler._json({**S.UPDATER.status(), "ok": ok, "message": msg})
        if ok:
            S.schedule_server_shutdown()
        return True
    if u.path == "/api/quit":
        handler._body_json()
        rec_states = []
        for r in S.RECORDERS.values():
            try:
                st = r.status()
            except Exception:
                continue
            if st.get("recording") or st.get("saving"):
                rec_states.append(st.get("state") or "recording")
        message = "Play-Recoder를 종료합니다."
        if rec_states:
            message = ("녹화를 멈추고 파일 저장(마무리)이 끝난 뒤 종료합니다…")
        handler._json({"ok": True, "message": message,
                    "recording": any(s in ("recording", "starting")
                                     for s in rec_states),
                    "saving": bool(rec_states)})
        S.schedule_server_shutdown()
        return True
    return False
