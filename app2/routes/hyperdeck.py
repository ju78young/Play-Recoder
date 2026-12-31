"""HyperDeck 라우트 — /api/hyperdeck/* (v2.4.2 #20: server.py Handler.do_GET/do_POST 에서 위임).

handler 는 server.Handler 인스턴스다. server.py 전역은 ``S.<이름>`` 으로 호출 시점에 읽는다.
"""
from .._server_ns import S


def handle_get(handler, u, q):
    """GET — 이 모듈 담당 경로면 처리하고 True."""
    if u.path == "/api/hyperdeck/status":
        handler._json(S.HYPERDECKS.status())
        return True
    if u.path == "/api/hyperdeck/files":
        try:
            deck = int(q.get("deck", ["1"])[0])
        except ValueError:
            deck = 1
        ok, msg, files = S.HYPERDECKS.list_files(deck)
        handler._json({"ok": ok, "message": msg, "files": files})
        return True
    return False


def handle_post(handler, u):
    """POST — 이 모듈 담당 경로면 처리하고 True."""
    if u.path == "/api/hyperdeck/connect":
        d = handler._body_json()
        deck = d.get("deck", 1)
        ip = (d.get("ip") or "").strip()
        if deck not in (1, 2) or not ip:
            handler._json({"ok": False, "message": "하이퍼덱 번호와 IP를 넣어 주세요.",
                        **S.HYPERDECKS.status()})
            return True
        S.save_settings({f"hyperdeck{deck}_ip": ip})
        ok, msg = S.HYPERDECKS.connect(deck, ip)
        S._sync_hyperdeck_registry()
        handler._json({"ok": ok, "message": msg, **S.HYPERDECKS.status()})
        return True
    if u.path == "/api/hyperdeck/disconnect":
        d = handler._body_json()
        ok, msg = S.HYPERDECKS.disconnect(d.get("deck", 1))
        S._sync_hyperdeck_registry()
        handler._json({"ok": ok, "message": msg, **S.HYPERDECKS.status()})
        return True
    if u.path == "/api/hyperdeck/command":
        d = handler._body_json()
        deck_no = d.get("deck", 1)
        ok, msg = S.HYPERDECKS.command(deck_no, d.get("action", ""))
        conflict = (None if ok else S._lock_conflict_dict(
            S.HYPERDECKS.last_lock_conflict(deck_no)))
        payload = {"ok": ok, "message": msg, **S.HYPERDECKS.status(),
                   "confirmation": S.HYPERDECKS.confirmation(deck_no)}
        if conflict is not None:
            handler._json(S._with_lock_conflict(payload, conflict), 409)
        else:
            handler._json(payload)
        return True
    if u.path == "/api/hyperdeck/play-clip":
        d = handler._body_json()
        deck_no = d.get("deck", 1)
        ok, msg = S.HYPERDECKS.play_clip(deck_no, d.get("clip", ""))
        conflict = (None if ok else S._lock_conflict_dict(
            S.HYPERDECKS.last_lock_conflict(deck_no)))
        payload = {"ok": ok, "message": msg, **S.HYPERDECKS.status(),
                   "confirmation": S.HYPERDECKS.confirmation(deck_no)}
        if conflict is not None:
            handler._json(S._with_lock_conflict(payload, conflict), 409)
        else:
            handler._json(payload)
        return True
    if u.path == "/api/hyperdeck/cue-clip":
        d = handler._body_json()
        deck_no = d.get("deck", 1)
        ok, msg = S.HYPERDECKS.cue_for_preview(deck_no,
                                             d.get("clip", ""))
        conflict = (None if ok else S._lock_conflict_dict(
            S.HYPERDECKS.last_lock_conflict(deck_no)))
        payload = {"ok": ok, "message": msg, **S.HYPERDECKS.status(),
                   "confirmation": S.HYPERDECKS.confirmation(deck_no)}
        if conflict is not None:
            handler._json(S._with_lock_conflict(payload, conflict), 409)
        else:
            handler._json(payload)
        return True
    if u.path == "/api/hyperdeck/upload":
        d = handler._body_json()
        ok, msg, job = S.HYPERDECKS.start_upload(
            d.get("deck", 1), d.get("path", ""))
        handler._json({"ok": ok, "message": msg, "job": job,
                    **S.HYPERDECKS.status()})
        return True
    if u.path == "/api/hyperdeck/download":
        d = handler._body_json()
        folder = (d.get("folder") or "").strip()
        if folder:
            S.save_settings({"hyperdeck_download_folder": folder})
        ok, msg, job = S.HYPERDECKS.start_download(
            d.get("deck", 1), d.get("name", ""), folder)
        handler._json({"ok": ok, "message": msg, "job": job,
                    **S.HYPERDECKS.status()})
        return True
    return False
