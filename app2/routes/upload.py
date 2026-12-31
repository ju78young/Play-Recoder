"""업로드 라우트 — /api/upload/status · /api/upload · /api/upload/retry (v2.4.2 #20: server.py Handler.do_GET/do_POST 에서 위임).

handler 는 server.Handler 인스턴스다. server.py 전역은 ``S.<이름>`` 으로 호출 시점에 읽는다.
"""
from .._server_ns import S


def handle_get(handler, u, q):
    """GET — 이 모듈 담당 경로면 처리하고 True."""
    if u.path == "/api/upload/status":
        handler._json({"jobs": S.UPLOADER.status(),
                    "rclone": bool(S.shutil.which("rclone"))})
        return True
    return False


def handle_post(handler, u):
    """POST — 이 모듈 담당 경로면 처리하고 True."""
    if u.path == "/api/upload/retry":
        handler._body_json()
        handler._json({"ok": True, "retried": S.UPLOADER.retry_failed()})
        return True
    if u.path == "/api/upload":
        q = S.urllib.parse.parse_qs(u.query)
        name = S.Path(q.get("name", ["upload.mp4"])[0]).name
        if S.Path(name).suffix.lower() not in S.VIDEO_EXTS:
            # 영상만 받는다 (예전에는 ffmpeg.exe 같은 실행 파일도 올라가
            # ffmpeg_path 로 지정되면 원격 코드 실행이 됐다).
            handler._json({"ok": False,
                        "message": "영상 파일만 올릴 수 있습니다 "
                                   "(" + ", ".join(sorted(S.VIDEO_EXTS)) + ")"}, 400)
            return True
        try:
            n = int(handler.headers.get("Content-Length") or 0)
        except ValueError:
            n = 0
        if n <= 0:
            handler._json({"ok": False,
                        "message": "업로드 파일 크기(Content-Length)를 알 수 없습니다."}, 411)
            return True
        S.UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
        tmp = S.UPLOAD_DIR / (".part_" + S.secrets.token_hex(8) + "_" + name)
        received = 0
        dest = None
        try:
            with open(tmp, "wb") as f:
                remaining = n
                while remaining > 0:
                    chunk = handler.rfile.read(min(1 << 20, remaining))
                    if not chunk:
                        break
                    f.write(chunk)
                    remaining -= len(chunk)
                    received += len(chunk)
            if received != n:
                raise IOError(f"받은 크기가 Content-Length 와 다릅니다 "
                              f"({received}/{n}바이트)")
            dest = S._reserve_upload_path(name)
            S.os.replace(tmp, dest)
        except Exception as e:
            try:
                if tmp.exists():
                    tmp.unlink()
            except OSError:
                pass
            if dest is not None:
                try:
                    dest.unlink()
                except OSError:
                    pass
            handler._json({"ok": False,
                        "message": f"업로드를 마치지 못해 저장하지 않았습니다: {e}"}, 400)
            return True
        info = S.probe(dest)
        handler._json({"ok": bool(info), "info": info})
        return True
    return False
