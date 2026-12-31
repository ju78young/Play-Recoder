"""프로그램 재생·미리보기 라우트 — /api/program/* (status·meter·preview·still) · /preview · /stream · POST /api/program/* (v2.4.2 #20: server.py Handler.do_GET/do_POST 에서 위임).

handler 는 server.Handler 인스턴스다. server.py 전역은 ``S.<이름>`` 으로 호출 시점에 읽는다.
"""
from .._server_ns import S


def handle_get(handler, u, q):
    """GET — 이 모듈 담당 경로면 처리하고 True."""
    if u.path == "/api/program/status":
        handler._json(S.PROGRAM.status())
        return True
    if u.path == "/api/program/meter":
        handler._json(S.PROGRAM.meter())
        return True
    if u.path == "/api/program/preview/info":
        handler._program_preview_info(q.get("bus", ["pgm"])[0].lower())
        return True
    if u.path == "/api/program/preview":
        handler._program_preview(q.get("bus", ["pgm"])[0].lower())
        return True
    if u.path == "/api/program/still":
        which = q.get("bus", ["pvw"])[0].lower()
        data = S.program_still("pvw" if which == "pvw" else "pgm")
        if not data:
            handler._json({"error": "화면이 없습니다."}, 404)
            return True
        handler.send_response(200)
        handler.send_header("Content-Type", "image/jpeg")
        handler.send_header("Cache-Control", "no-store")
        handler.send_header("Content-Length", str(len(data)))
        handler.end_headers()
        handler.wfile.write(data)
        return True
    if u.path == "/preview":
        handler._preview(q)
        return True
    if u.path == "/stream":
        handler._stream(q)
        return True
    return False


def handle_post(handler, u):
    """POST — 이 모듈 담당 경로면 처리하고 True."""
    if u.path.startswith("/api/program/"):
        handler._program_post(u.path)
        return True
    return False
