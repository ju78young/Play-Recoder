"""기타 라우트 — Stream Deck · Broadcast OS 상태 · UI 세션 · 탐색/목록 · DeckLink/NDI/GPU/저장장치 · 로그 · 클립 목록 · 플레이리스트 · E-VCR · 파일 위치 열기 (v2.4.2 #20: server.py Handler.do_GET/do_POST 에서 위임).

handler 는 server.Handler 인스턴스다. server.py 전역은 ``S.<이름>`` 으로 호출 시점에 읽는다.
"""
from .._server_ns import S


def handle_get(handler, u, q):
    """GET — 이 모듈 담당 경로면 처리하고 True."""
    if u.path == "/api/streamdeck/info":
        handler._json(S.streamdeck_info())
        return True
    if u.path == "/api/streamdeck/poll":
        handler._json(S.streamdeck_poll())
        return True
    if u.path.startswith("/api/streamdeck/"):
        action = u.path.rsplit("/", 1)[-1]
        key = (q.get("key") or [""])[0]
        r = S.streamdeck_command(action, key)
        handler._json(r, r.get("status", 200))
        return True
    if u.path == "/api/os/status":
        handler._json(S.broadcast_os_status())
        return True
    if u.path == "/api/ui/status":
        handler._json({"ok": True, "active": S.ui_session_active()})
        return True
    if u.path == "/api/probe":
        path = q.get("path", [""])[0]
        info = S.probe(path) if path and S.Path(path).exists() else None
        handler._json(info or {"error": "파일을 찾을 수 없습니다."}, 200 if info else 404)
        return True
    if u.path == "/api/explore":
        handler._json(S.explore_folder(q.get("folder", [""])[0]))
        return True
    if u.path == "/api/scan":
        folder = q.get("folder", [""])[0]
        p = S.Path(folder).expanduser()
        if not p.is_dir():
            handler._json({"error": "폴더를 찾을 수 없습니다.", "files": []})
            return True
        targets = [f for f in sorted(p.iterdir())
                   if f.is_file() and f.suffix.lower() in S.VIDEO_EXTS]
        # 파일 정보는 한꺼번에 읽는다 (많으면 하나씩 읽는 동안 멈춘 것처럼 보인다)
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=8) as ex:
            files = [info for info in ex.map(S.probe, targets) if info]
        handler._json({"files": files})
        return True
    if u.path == "/api/decklink/status":
        force = q.get("refresh", ["0"])[0] in ("1", "true", "yes")
        handler._json(S.decklink_environment(force=force))
        return True
    if u.path == "/api/decklink/devices":
        refresh = q.get("refresh", ["0"])[0] in ("1", "true", "yes")
        if refresh:
            try:
                S.decklink_environment(force=True)
            except Exception:
                pass
        detail, note = S.decklink_devices_detail(force=refresh)
        devices = [d["name"] for d in detail]
        auto = S.decklink_auto_roles(detail)
        d1, d2 = S.default_decklink_inputs()
        handler._json({"devices": devices, "note": note,
                    "device_info": detail, "auto_roles": auto,
                    "default_inputs": [d1, d2],
                    "port_warnings": S.port_warnings(S.load_settings())})
        return True
    if u.path == "/api/ndi/sources":
        sources, note = S.list_ndi_sources()
        handler._json({"available": S.ndi_available(),
                    "sources": sources, "note": note})
        return True
    if u.path == "/api/gpu":
        handler._json(S.detect_gpu())
        return True
    if u.path == "/api/storage/devices":
        handler._json({"devices": S.list_storage_devices()})
        return True
    if u.path == "/api/devices/check":
        force = q.get("force", ["0"])[0] in ("1", "true", "yes")
        handler._json(S.device_report(force=force))
        return True
    if u.path == "/api/logs":
        handler._json({"files": [str(S.LOG_FILE)], "lines": S.log_tail(120)})
        return True
    if u.path == "/api/clips":
        clips = S.list_clips()
        handler._json({"ok": True, "clips": clips, "count": len(clips)},
                   headers={"Access-Control-Allow-Origin": "*",
                            "Cache-Control": "no-store"})
        return True
    if u.path == "/api/playlist/list":
        S.migrate_legacy_playlists()
        S.PLAYLIST_DIR.mkdir(parents=True, exist_ok=True)
        names = sorted(p.stem for p in S.PLAYLIST_DIR.glob("*.json"))
        handler._json({"playlists": names})
        return True
    if u.path == "/api/playlist/load":
        S.migrate_legacy_playlists()
        name = S.Path(q.get("name", [""])[0]).stem
        f = S.PLAYLIST_DIR / (name + ".json")
        if not f.exists():
            handler._json({"error": "플레이리스트를 찾을 수 없습니다.", "files": []})
            return True
        try:
            data = S.json.loads(f.read_text(encoding="utf-8"))
        except Exception:
            data = {}
        # 항목별 연속/멈춤(items) 우선, 옛 형식(paths)도 그대로 읽는다
        entries = data.get("items") or data.get("paths", [])
        files, missing = [], []
        for e in entries:
            ed = e if isinstance(e, dict) else {}
            path = ed.get("path", "") if ed else e
            info = S.probe(path) if path and S.Path(path).exists() else None
            if info:
                info["stopAfter"] = bool(
                    ed.get("stopAfter"))
                # v2.4.0: 저장한 재생 모드(전체 홀드/전체 연속 endAction)를 그대로 복원한다.
                # 예전에는 endAction 을 안 담아 전체 연속 목록도 불러오면 Hold 가 됐다.
                info["endAction"] = (
                    "next" if str(ed.get("endAction") or "").lower() == "next"
                    and not ed.get("stopAfter") else "hold")
                info["loop"] = bool(
                    ed.get("loop"))
                info["excluded"] = bool(
                    ed.get("excluded"))
                if ed:
                    ts, te = S.clean_trim(ed.get("trimStart"),
                                        ed.get("trimEnd"),
                                        info.get("duration") or 0)
                    info["trimStart"], info["trimEnd"] = ts, te
                    for k in S.EVCR_ITEM_KEYS:
                        if k != "empty" and k in ed:
                            info[k] = ed[k]
                files.append(info)
            elif ed and (ed.get("empty") or not path
                         or ed.get("slot_status") in ("empty", "missing")):
                # v2.3.9: E-VCR 빈 슬롯(클립 미지정)은 자리·제목 그대로 복원한다
                item = S._evcr_blank_item(str(ed.get("title") or ed.get("name")
                                             or "빈 슬롯"))
                for k in S.EVCR_ITEM_KEYS:
                    if k in ed:
                        item[k] = ed[k]
                item["empty"] = True
                item["path"] = ""
                files.append(item)
            else:
                missing.append(path)
        handler._json({"files": files, "missing": missing})
        return True
    if u.path == "/thumbnail":
        data = S.make_thumbnail(q.get("path", [""])[0])
        if not data:
            handler._json({"error": "썸네일을 만들 수 없습니다."}, 404)
            return True
        handler.send_response(200)
        handler.send_header("Content-Type", "image/jpeg")
        handler.send_header("Cache-Control", "private, max-age=3600")
        handler.send_header("Content-Length", str(len(data)))
        handler.end_headers()
        handler.wfile.write(data)
        return True
    return False


def handle_post(handler, u):
    """POST — 이 모듈 담당 경로면 처리하고 True."""
    if u.path == "/api/ui/claim":
        d = handler._body_json()
        handler._json(S.ui_session_claim(d.get("client"),
                                     bool(d.get("takeover"))))
        return True
    if u.path == "/api/ui/release":
        d = handler._body_json()
        handler._json({"ok": S.ui_session_release(d.get("client"))})
        return True
    if u.path == "/api/playlist/save":
        d = handler._body_json()
        name = S.re.sub(r'[\\/:*?"<>|]', "_", (d.get("name") or "").strip())
        if not name:
            handler._json({"ok": False, "message": "이름을 넣어 주세요."})
            return True
        S.migrate_legacy_playlists()
        S.PLAYLIST_DIR.mkdir(parents=True, exist_ok=True)
        (S.PLAYLIST_DIR / (name + ".json")).write_text(
            S.json.dumps({"name": name, "paths": d.get("paths", []),
                        "items": d.get("items", [])},
                       ensure_ascii=False, indent=2), encoding="utf-8")
        handler._json({"ok": True, "message": f"'{name}' 플레이리스트를 저장했습니다."})
        return True
    if u.path == "/api/evcr/import":
        d = handler._body_json()
        payload = d.get("playlist") if isinstance(d.get("playlist"), dict) else d
        try:
            res = S.evcr_import_items(payload, source=str(d.get("source") or "file"))
        except ValueError as e:
            handler._json({"ok": False, "message": str(e)})
            return True
        handler._json(res)
        return True
    if u.path == "/api/evcr/fetch":
        d = handler._body_json()
        res = S.evcr_fetch_remote(d.get("url") or S.load_settings().get("evcr_autonews_url") or "",
                                date=str(d.get("date") or ""),
                                news=str(d.get("news") or ""),
                                token=str(d.get("token") or ""))
        handler._json(res)
        return True
    if u.path == "/api/reveal":
        d = handler._body_json()
        ok, message = S.reveal_in_file_manager(str(d.get("path") or ""))
        handler._json({"ok": ok, "message": message})
        return True
    return False
