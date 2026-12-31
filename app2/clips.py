"""E-VCR 클립 목록·Auto-News 연동 — 클립 탐색/매칭 · evcr-playlist 가져오기 · LAN 읽기 전용 ClipsHandler(8780) · 파일 위치 열기 (v2.4.2 #20: server.py 에서 분리).

설정·플레이리스트 폴더·probe 는 server.py 소유이며 ``S.<이름>`` 으로 호출 시점에 읽는다.
"""
from http.server import BaseHTTPRequestHandler

from ._server_ns import S
EVCR_FORMAT = "evcr-playlist/1.0"


EVCR_CLIPS_PORT = int(S.os.environ.get("PLAYRECODER_EVCR_PORT", "8780"))


CLIP_ID_LEN = 12


_CLIP_PROBE_CACHE = {}


_CLIP_PROBE_LOCK = S.threading.Lock()


EVCR_ITEM_KEYS = ("title", "note", "empty", "slot_status", "evcr_clip",
                  "evcr_order", "evcr_article_id", "evcr_item_type",
                  "evcr_status", "evcr_duration", "title_match_key",
                  "evcr_requested", "suggest_clip", "evcr_missing_reason")


def clip_id_for(path):
    """클립 ID — 파일 경로로 정해지는 안정적인 해시(같은 파일이면 언제나 같은 ID)."""
    key = S.os.path.normcase(S.os.path.abspath(str(path)))
    return "cl_" + S.hashlib.sha1(key.encode("utf-8")).hexdigest()[:S.CLIP_ID_LEN]


def clip_library_dirs(settings=None):
    """클립 목록에 넣을 폴더 — 설정(clip_library_dirs) + 업로드·녹화 폴더."""
    settings = settings if settings is not None else S.load_settings()
    raw = settings.get("clip_library_dirs") or []
    if isinstance(raw, str):
        raw = S.re.split(r"[;\r\n]+", raw)
    dirs, seen = [], set()
    for s in list(raw) + [str(S.UPLOAD_DIR), str(S.APP_DATA / "recordings")]:
        s = str(s or "").strip()
        if not s:
            continue
        try:
            p = S.Path(s).expanduser()
            key = S.os.path.normcase(S.os.path.abspath(str(p)))
        except Exception:
            continue
        if key in seen:
            continue
        seen.add(key)
        dirs.append(p)
    return dirs


def clip_probe_duration(path):
    """클립 길이(초) — 파일 크기·수정 시각이 같으면 이전 결과를 다시 쓴다."""
    try:
        st = S.os.stat(path)
    except OSError:
        return 0.0
    sig = (st.st_mtime_ns, st.st_size)
    key = S.os.path.normcase(S.os.path.abspath(str(path)))
    with S._CLIP_PROBE_LOCK:
        hit = S._CLIP_PROBE_CACHE.get(key)
    if hit and hit[0] == sig:
        return hit[1]
    try:
        info = S.probe(path)
    except Exception:
        info = None
    dur = float((info or {}).get("duration") or 0.0)
    with S._CLIP_PROBE_LOCK:
        S._CLIP_PROBE_CACHE[key] = (sig, dur)
    return dur


def clip_entry(path, name=None):
    p = S.Path(path)
    try:
        size = p.stat().st_size
    except OSError:
        size = 0
    return {"id": S.clip_id_for(p), "name": name or (p.stem or p.name),
            "path": str(p), "duration_s": round(S.clip_probe_duration(p), 3),
            "size": int(size)}


def list_clips(settings=None):
    """E-VCR에 보여 줄 클립 목록 — 클립 폴더 + 업로드·녹화 폴더 + 저장된 플레이리스트의 클립.

    영상 파일만 넣고 경로가 같은 파일은 한 번만 센다.
    """
    settings = settings if settings is not None else S.load_settings()
    try:
        S.migrate_legacy_playlists()
    except Exception:
        pass
    paths, seen = [], set()

    def add(p):
        try:
            p = S.Path(p)
            if not p.is_file() or p.suffix.lower() not in S.VIDEO_EXTS:
                return
            key = S.os.path.normcase(S.os.path.abspath(str(p)))
        except OSError:
            return
        if key in seen:
            return
        seen.add(key)
        paths.append(p)

    for d in S.clip_library_dirs(settings):
        try:
            if d.is_dir():
                for f in sorted(d.iterdir()):
                    add(f)
        except OSError:
            continue
    try:
        saved = sorted(S.PLAYLIST_DIR.glob("*.json"))
    except OSError:
        saved = []
    for f in saved:
        try:
            data = S.json.loads(f.read_text(encoding="utf-8"))
        except Exception:
            continue
        for e in (data.get("items") or data.get("paths") or []):
            path = e.get("path") if isinstance(e, dict) else e
            if path:
                add(path)
    clips = [S.clip_entry(p) for p in paths]
    clips.sort(key=lambda c: (str(c["name"]).casefold(), str(c["path"]).casefold()))
    return clips


def _evcr_path_key(path):
    s = str(path or "").strip()
    if not s:
        return ""
    try:
        return S.os.path.normcase(S.os.path.abspath(s))
    except Exception:
        return s.lower()


def _evcr_name_key(name):
    return S.re.sub(r"[\s_\-.]+", "", str(name or "").strip().lower())


def match_evcr_clip(clip, clips):
    """evcr_clip 지정값을 로컬 클립과 맞춘다 — id → path → name 순."""
    if not isinstance(clip, dict):
        return None
    cid = str(clip.get("id") or "").strip()
    if cid:
        for c in clips:
            if c["id"] == cid:
                return c
    cpath = S._evcr_path_key(clip.get("path"))
    if cpath:
        for c in clips:
            if S._evcr_path_key(c["path"]) == cpath:
                return c
    cname = str(clip.get("name") or "").strip()
    if cname:
        keys = {S._evcr_name_key(cname)}
        if S.Path(cname).suffix.lower() in S.VIDEO_EXTS:
            keys.add(S._evcr_name_key(S.Path(cname).stem))
        keys.discard("")
        for c in clips:
            ck = {S._evcr_name_key(c["name"]),
                  S._evcr_name_key(S.Path(c["path"]).stem),
                  S._evcr_name_key(S.Path(c["path"]).name)}
            if keys & ck:
                return c
    return None


def suggest_clip_for(title_key, clips):
    """빈 슬롯의 title_match_key로 같은 이름의 완성 영상을 찾아 '추천'만 한다(자동 배정 안 함)."""
    k = S._evcr_name_key(title_key)
    if not k:
        return None
    exact = [c for c in clips if S._evcr_name_key(c["name"]) == k]
    if len(exact) == 1:
        return dict(exact[0])
    if len(k) >= 4:
        part = [c for c in clips
                if k in S._evcr_name_key(c["name"]) or S._evcr_name_key(c["name"]) in k]
        if len(part) == 1:
            return dict(part[0])
    return None


def _evcr_blank_item(title, extra=None):
    """빈 슬롯(클립 미지정) 항목 — 큐시트 줄·제목·순서는 남기고 영상 파일만 없다."""
    item = {"path": "", "name": title, "title": title, "duration": 0, "size": 0,
            "codec": "", "width": 0, "height": 0, "empty": True,
            "slot_status": "empty", "evcr_clip": None}
    for k, v in (extra or {}).items():
        if v is not None:
            item[k] = v
    return item


def evcr_import_items(payload, clips=None, source="file"):
    """evcr-playlist/1.0 → Play-Recoder 플레이리스트 항목 목록.

    - slot_status=assigned + evcr_clip → 로컬 클립과 id→path→name 순으로 맞춰 자동 연결.
      디스크에 없으면 slot_status=missing 으로 알리고 빈 슬롯처럼 교체할 수 있게 둔다.
    - slot_status=empty 또는 evcr_clip=null → 버리지 않고 빈 슬롯으로 그대로 추가.
    """
    if not isinstance(payload, dict):
        raise ValueError("evcr-playlist JSON 객체가 아닙니다.")
    fmt = str(payload.get("format") or "").strip()
    if fmt and fmt != S.EVCR_FORMAT:
        raise ValueError(f"지원하지 않는 형식입니다: {fmt} (evcr-playlist/1.0만 지원)")
    raw_items = payload.get("items")
    if not isinstance(raw_items, list):
        raise ValueError("evcr-playlist에 items 목록이 없습니다.")
    clips = S.list_clips() if clips is None else clips
    out = []
    counts = {"assigned": 0, "matched": 0, "missing": 0, "empty": 0}
    for pos, raw in enumerate(raw_items):
        if not isinstance(raw, dict):
            continue
        try:
            order = int(raw.get("order"))
        except (TypeError, ValueError):
            order = pos + 1
        title = str(raw.get("title") or "").strip() or f"{order}번 항목"
        base = {"title": title,
                "note": str(raw.get("note") or raw.get("memo") or "").strip(),
                "evcr_order": order,
                "evcr_article_id": str(raw.get("article_id") or ""),
                "evcr_item_type": str(raw.get("item_type") or raw.get("fmt") or ""),
                "evcr_status": str(raw.get("status") or ""),
                "evcr_duration": float(raw.get("duration_sec") or raw.get("duration") or 0),
                "title_match_key": str(raw.get("title_match_key") or "")}
        clip = raw.get("evcr_clip") if isinstance(raw.get("evcr_clip"), dict) else None
        slot = str(raw.get("slot_status") or "").strip().lower()
        clip_filled = bool(clip and (str(clip.get("id") or "").strip()
                                     or str(clip.get("path") or "").strip()
                                     or str(clip.get("name") or "").strip()))
        if slot == "empty" or not clip_filled:
            counts["empty"] += 1
            sug = S.suggest_clip_for(base["title_match_key"], clips)
            extra = {**base, "slot_status": "empty"}
            if sug:
                extra["suggest_clip"] = sug
            out.append(S._evcr_blank_item(title, extra))
            continue
        counts["assigned"] += 1
        hit = S.match_evcr_clip(clip, clips)
        if hit is not None:
            info = S.probe(hit["path"]) or {}
            item = dict(info) if info else {
                "path": hit["path"], "name": S.Path(hit["path"]).name,
                "duration": float(hit.get("duration_s") or 0), "codec": "",
                "width": 0, "height": 0, "size": int(hit.get("size") or 0)}
            item.update(base)
            item.update({"empty": False, "slot_status": "assigned",
                         "clip_id": hit["id"],
                         "evcr_clip": {k: v for k, v in clip.items() if v is not None}})
            counts["matched"] += 1
            out.append(item)
        else:
            counts["missing"] += 1
            name = str(clip.get("name") or clip.get("path") or title)
            out.append(S._evcr_blank_item(title, {**base, "name": name,
                                                "slot_status": "missing",
                                                "evcr_clip": dict(clip),
                                                "evcr_requested": dict(clip),
                                                "evcr_missing_reason":
                                                    "지정된 클립을 이 PC에서 찾지 못했습니다."}))
    return {"ok": True, "format": S.EVCR_FORMAT,
            "date": str(payload.get("date") or ""),
            "news_id": str(payload.get("news_id") or ""),
            "news_name": str(payload.get("news_name") or ""),
            "title": str(payload.get("title") or ""),
            "status": str(payload.get("status") or ""),
            "generated_at": str(payload.get("generated_at") or ""),
            "source": source, "count": len(out),
            "summary": {"total": len(out), **counts}, "files": out}


def evcr_normalize_url(url):
    url = str(url or "").strip().rstrip("/")
    if url and "://" not in url:
        url = "http://" + url
    return url


def evcr_fetch_remote(base_url, date="", news="", token="", timeout=5.0):
    """Auto-News 서버의 GET /api/hooks/evcr?date=&news= 를 불러와 플레이리스트 항목으로 바꾼다.

    오프라인·미인증·응답 오류에도 예외를 던지지 않고 안내용 JSON을 돌려준다.
    토큰은 이 요청에만 쓰고 저장·로그하지 않는다.
    """
    base = S.evcr_normalize_url(base_url)
    if not base:
        return {"ok": False, "status": "unconfigured",
                "message": "Auto-News 서버 주소를 넣어 주세요."}
    parts = S.urllib.parse.urlparse(base)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        return {"ok": False, "status": "invalid",
                "message": "Auto-News 주소가 올바르지 않습니다. 예: http://192.168.0.10:8780"}
    qs = {}
    if date:
        qs["date"] = date
    if news:
        qs["news"] = news
    url = base + "/api/hooks/evcr" + (("?" + S.urllib.parse.urlencode(qs)) if qs else "")
    headers = {"Accept": "application/json"}
    if token:
        headers["Authorization"] = "Bearer " + token
    try:
        req = S.urllib.request.Request(url, headers=headers)
        with S.urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read()
    except S.urllib.error.HTTPError as e:
        if e.code in (401, 403):
            return {"ok": False, "status": "unauthorized",
                    "message": f"Auto-News 로그인이 필요합니다 (HTTP {e.code}). "
                               "로그인 토큰을 넣거나 Auto-News에서 내보낸 JSON 파일을 가져오세요."}
        return {"ok": False, "status": "offline",
                "message": f"Auto-News가 응답하지 않았습니다 (HTTP {e.code})."}
    except Exception as e:
        return {"ok": False, "status": "offline",
                "message": f"Auto-News 서버에 연결할 수 없습니다: {e}"}
    try:
        payload = S.json.loads(raw.decode("utf-8-sig"))
    except Exception:
        return {"ok": False, "status": "bad_response",
                "message": "Auto-News 응답이 JSON이 아닙니다."}
    try:
        res = S.evcr_import_items(payload, source="autonews")
    except ValueError as e:
        return {"ok": False, "status": "bad_response", "message": str(e)}
    res["status"] = "connected"
    res["server_url"] = base
    return res


def reveal_in_file_manager(path, platform=None, popen=None):
    """파일 위치 열기 — 윈도우는 탐색기에서 선택, 맥은 Finder에서 보기."""
    p = S.Path(str(path or ""))
    if not str(path or "").strip() or not p.exists():
        return False, "파일을 찾을 수 없습니다."
    plat = platform or S.sys.platform
    run = popen or S._popen_hidden
    try:
        if plat == "darwin":
            argv = ["open", "-R", str(p)]
        elif plat.startswith("win") or S.os.name == "nt":
            argv = ["explorer", "/select," + str(p)]
        else:
            argv = ["xdg-open", str(p.parent)]
        run(argv, stdin=S.subprocess.DEVNULL,
            stdout=S.subprocess.DEVNULL, stderr=S.subprocess.DEVNULL)
    except Exception as e:
        return False, f"파일 위치를 열지 못했습니다: {e}"
    return True, "파일 위치를 열었습니다."


class ClipsHandler(S.BaseHTTPRequestHandler):
    """E-VCR 클립 목록 전용 읽기 전용 서버 (LAN 공개 · 0.0.0.0:8780).

    Auto-News 서버가 GET /api/clips 로 클립 목록을 조회한다.
    읽기 외의 어떤 요청도 받지 않는다 (파일 쓰기·설정 변경·재생 조작 없음).
    """
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def _send_json(self, obj, code=200):
        body = S.json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self):
        u = S.urllib.parse.urlparse(self.path)
        if u.path == "/api/clips":
            clips = S.list_clips()
            self._send_json({"ok": True, "clips": clips, "count": len(clips)})
        elif u.path == "/api/health":
            self._send_json({"ok": True, "app": "play-recoder",
                             "version": S.APP_VERSION})
        else:
            self._send_json({"ok": False, "message": "이 포트는 클립 목록(/api/clips)만 제공합니다."}, 404)

    def do_POST(self):
        self._send_json({"ok": False, "message": "읽기 전용 포트입니다."}, 405)
