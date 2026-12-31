"""소니 XDCAM 라우트 — /api/xdcam/* (v2.4.2 #20: server.py Handler.do_GET/do_POST 에서 위임).

handler 는 server.Handler 인스턴스다. server.py 전역은 ``S.<이름>`` 으로 호출 시점에 읽는다.
"""
from .._server_ns import S


def handle_get(handler, u, q):
    """GET — 이 모듈 담당 경로면 처리하고 True."""
    if u.path == "/api/xdcam/status":
        handler._json(S.XDCAM.status())
        return True
    if u.path == "/api/xdcam/files":
        ok, msg, files = S.XDCAM.list_files()
        handler._json({"ok": ok, "message": msg, "files": files,
                    **S.XDCAM.status()})
        return True
    return False


def handle_post(handler, u):
    """POST — 이 모듈 담당 경로면 처리하고 True."""
    if u.path == "/api/xdcam/connect":
        d = handler._body_json()
        ok, msg = S.XDCAM.connect(d.get("ip", ""), d.get("model", ""),
                                d.get("user", ""), d.get("password", ""))
        handler._json({"ok": ok, "message": msg, **S.XDCAM.status()})
        return True
    if u.path == "/api/xdcam/disconnect":
        handler._body_json()
        ok, msg = S.XDCAM.disconnect()
        handler._json({"ok": ok, "message": msg, **S.XDCAM.status()})
        return True
    if u.path == "/api/xdcam/download":
        d = handler._body_json()
        folder = (d.get("folder") or "").strip()
        if folder:
            S.save_settings({"xdcam_download_folder": folder})
        ok, msg, job = S.XDCAM.start_download(d.get("name", ""), folder)
        handler._json({"ok": ok, "message": msg, "job": job,
                    **S.XDCAM.status()})
        return True
    if u.path == "/api/xdcam/backup":
        d = handler._body_json()
        folder = (d.get("folder") or "").strip()
        if folder:
            S.save_settings({"xdcam_backup_folder": folder})
        ok, msg, job = S.XDCAM.start_backup(folder)
        handler._json({"ok": ok, "message": msg, "job": job,
                    **S.XDCAM.status()})
        return True
    if u.path == "/api/xdcam/upload":
        d = handler._body_json()
        ok, msg, job = S.XDCAM.start_upload(d.get("path", ""))
        handler._json({"ok": ok, "message": msg, "job": job,
                    **S.XDCAM.status()})
        return True
    return False
