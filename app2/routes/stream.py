"""유튜브 송출·OAuth 라우트 — /api/stream/* · /api/oauth/* · /oauth/callback (v2.4.2 #20: server.py Handler.do_GET/do_POST 에서 위임).

handler 는 server.Handler 인스턴스다. server.py 전역은 ``S.<이름>`` 으로 호출 시점에 읽는다.
"""
from .._server_ns import S


def handle_get(handler, u, q):
    """GET — 이 모듈 담당 경로면 처리하고 True."""
    if u.path == "/api/stream/status":
        handler._json(S.STREAMER.status())
        return True
    if u.path == "/oauth/callback":
        code = q.get("code", [""])[0]
        state = q.get("state", [""])[0]
        if not code or state not in S._OAUTH_STATES:
            text = "구글 로그인이 취소됐거나 상태가 맞지 않습니다. 창을 닫고 다시 시도해 주세요."
        else:
            S._OAUTH_STATES.discard(state)
            try:
                S.oauth_exchange_code(code)
                ok, text = S.oauth_fetch_stream_key()
                if ok:
                    text = ("구글 로그인 완료. 유튜브 스트림 키를 가져와 "
                            "저장했습니다. 이 창을 닫고 프로그램으로 돌아가세요.")
            except Exception as e:
                text = f"구글 로그인 처리 실패: {e}"
        data = ("<!DOCTYPE html><html lang=\"ko\"><meta charset=\"utf-8\">"
                "<title>유튜브 로그인</title>"
                "<body style=\"font-family:sans-serif;padding:40px;"
                "font-size:20px;line-height:1.6\"><h1>유튜브 로그인</h1><p>"
                + text + "</p></body></html>").encode("utf-8")
        handler.send_response(200)
        handler.send_header("Content-Type", "text/html; charset=utf-8")
        handler.send_header("Content-Length", str(len(data)))
        handler.end_headers()
        handler.wfile.write(data)
        return True
    return False


def handle_post(handler, u):
    """POST — 이 모듈 담당 경로면 처리하고 True."""
    if u.path == "/api/stream/start":
        d = handler._body_json()
        st = S.load_settings()
        ch = d.get("channel", 1)
        with S._UPDATE_WORK_LOCK:
            blocked = S.update_guard_reason()
            if blocked:
                handler._json({"ok": False, "message": blocked,
                            "stream": S.STREAMER.status()})
                return True
            ok, msg = S.STREAMER.start(
                ch, d.get("stream_key", ""), bool(d.get("save_key")),
                d.get("bitrate_kbps", 6000), d.get("gpu", st["gpu"]))
        if ok:
            S.save_settings({"stream_channel": ch,
                           "stream_bitrate": S.STREAMER.bitrate_kbps})
        handler._json({"ok": ok, "message": msg,
                    "stream": S.STREAMER.status()})
        return True
    if u.path == "/api/stream/stop":
        handler._body_json()
        ok, msg = S.STREAMER.stop()
        handler._json({"ok": ok, "message": msg,
                    "stream": S.STREAMER.status()})
        return True
    if u.path == "/api/stream/key":
        d = handler._body_json()
        if d.get("action") == "delete":
            S.clear_saved_stream_key()
            handler._json({"ok": True, "message": "저장된 스트림 키를 삭제했습니다.",
                        "stream": S.STREAMER.status()})
        else:
            key = (d.get("stream_key") or "").strip()
            if not key:
                handler._json({"ok": False, "message": "스트림 키를 넣어 주세요.",
                            "stream": S.STREAMER.status()})
            else:
                S.save_stream_key(key)
                handler._json({"ok": True,
                            "message": "스트림 키를 저장했습니다. (••••••••)",
                            "stream": S.STREAMER.status()})
        return True
    if u.path == "/api/oauth/client":
        d = handler._body_json()
        if d.get("action") == "delete":
            for f in (S.OAUTH_CLIENT_FILE, S.OAUTH_TOKEN_FILE):
                try:
                    f.unlink()
                except OSError:
                    pass
            handler._json({"ok": True, "message": "OAuth 설정과 로그인을 지웠습니다.",
                        "stream": S.STREAMER.status()})
        else:
            cid = (d.get("client_id") or "").strip()
            secret = (d.get("client_secret") or "").strip()
            if not cid or not secret:
                handler._json({"ok": False,
                            "message": "OAuth 클라이언트 ID와 시크릿을 넣어 주세요.",
                            "stream": S.STREAMER.status()})
            else:
                S._save_private_json(S.OAUTH_CLIENT_FILE,
                                   {"client_id": cid,
                                    "client_secret": secret})
                handler._json({"ok": True, "message": "OAuth 클라이언트를 저장했습니다.",
                            "stream": S.STREAMER.status()})
        return True
    if u.path == "/api/oauth/start":
        handler._body_json()
        url = S.oauth_auth_url()
        if not url:
            handler._json({"ok": False,
                        "message": "먼저 OAuth 클라이언트 ID와 시크릿을 저장해 주세요. "
                                   "안 되면 스트림 키 직접 입력을 쓰세요.",
                        "stream": S.STREAMER.status()})
        else:
            handler._json({"ok": True, "auth_url": url,
                        "stream": S.STREAMER.status()})
        return True
    if u.path == "/api/oauth/fetch":
        handler._body_json()
        ok, msg = S.oauth_fetch_stream_key()
        handler._json({"ok": ok, "message": msg,
                    "stream": S.STREAMER.status()})
        return True
    if u.path == "/api/oauth/disconnect":
        handler._body_json()
        try:
            S.OAUTH_TOKEN_FILE.unlink()
        except OSError:
            pass
        handler._json({"ok": True, "message": "구글 로그인을 해제했습니다.",
                    "stream": S.STREAMER.status()})
        return True
    return False
