"""정적 자산 라우트 — 화면(index.html) · 아이콘 · static/js/*.js · /thumbnail (v2.4.2 #20: server.py Handler.do_GET/do_POST 에서 위임).

handler 는 server.Handler 인스턴스다. server.py 전역은 ``S.<이름>`` 으로 호출 시점에 읽는다.
"""
from .._server_ns import S


def handle_get(handler, u, q):
    """GET — 이 모듈 담당 경로면 처리하고 True."""
    if u.path in ("/", "/index.html"):
        data = (S.STATIC / "index.html").read_bytes().replace(
            S.SESSION_TOKEN_PLACEHOLDER.encode(), S.SESSION_TOKEN.encode())
        handler.send_response(200)
        handler.send_header("Content-Type", "text/html; charset=utf-8")
        handler.send_header("Cache-Control", "no-store")
        # 같은 사이트 전용(Strict) 쿠키 — 교차 사이트 <img>/<video> 요청에는
        # 붙지 않는다. /preview 처럼 헤더를 못 붙이는 GET 의 세션 증표다.
        handler.send_header("Set-Cookie",
                         f"{S.SESSION_COOKIE}={S.SESSION_TOKEN}; Path=/; SameSite=Strict")
        handler.send_header("Content-Length", str(len(data)))
        handler.end_headers()
        handler.wfile.write(data)
        return True
    if u.path in ("/icon.png", "/favicon.ico"):
        name = "icon.png" if u.path == "/icon.png" else "favicon.ico"
        f = S.STATIC / name
        if not f.exists():
            handler._json({"error": "아이콘 파일이 없습니다."}, 404)
            return True
        data = f.read_bytes()
        handler.send_response(200)
        handler.send_header(
            "Content-Type",
            "image/png" if name.endswith(".png") else "image/x-icon")
        handler.send_header("Cache-Control", "public, max-age=86400")
        handler.send_header("Content-Length", str(len(data)))
        handler.end_headers()
        handler.wfile.write(data)
        return True
    if u.path.startswith("/static/js/"):
        name = u.path[len("/static/js/"):]
        if not S.re.fullmatch(r"[A-Za-z0-9_.-]+\.js", name):
            handler._json({"error": "not found"}, 404)
            return True
        f = S.STATIC / "js" / name
        if not f.is_file():
            handler._json({"error": "not found"}, 404)
            return True
        data = f.read_bytes()
        handler.send_response(200)
        handler.send_header("Content-Type", "application/javascript; charset=utf-8")
        handler.send_header("Cache-Control", "no-store")
        handler.send_header("Content-Length", str(len(data)))
        handler.end_headers()
        handler.wfile.write(data)
        return True
    return False


def handle_post(handler, u):
    """POST — 이 모듈 담당 경로 없음."""
    return False
