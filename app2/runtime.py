"""실행 환경·장치 탐지 런타임 — FFmpeg/FFprobe 경로 탐색 · 이벤트 로그 · 파일 정보(probe)·썸네일 · 폴더 탐색 · DeckLink/NDI 장치·환경 보고 · 디스크/GPU/저장장치 (v2.4.2 #20: server.py 에서 분리).

server.py 는 이 모듈의 이름을 그대로 re-export 하므로 ``server.probe``
·``server.decklink_output_available`` 같은 기존 참조(시험의 monkeypatch 포함)는 그대로 동작한다.
FFMPEG/FFPROBE·로그 경로·캐시 같은 실행 상태는 server.py 가 소유하고, 이 모듈은 ``S.<이름>``
으로 호출 시점에 읽고 쓴다.
"""
from ._server_ns import S
def custom_ffmpeg_path():
    """설정에 저장된 ffmpeg 경로(폴더 또는 실행 파일). 없으면 빈 문자열.

    덱링크는 `--enable-decklink --enable-nonfree`로 직접 빌드한 ffmpeg에만
    들어 있어서(배포 빌드에는 없다) 사용자가 둔 ffmpeg를 골라 쓸 수 있어야 한다.
    재배포 라이선스 문제로 저장소·릴리즈에는 nonfree ffmpeg를 넣지 않는다.
    """
    try:
        # 모듈을 읽는 중(SETTINGS_FILE 정의 전)에도 맥 .app 의 APP_DATA 를 본다
        path_file = (getattr(S, "SETTINGS_FILE", None)
                     or ((getattr(S, "APP_DATA", None) or S.BASE) / "settings.json"))
        data = S.json.loads(S.Path(path_file).read_text(encoding="utf-8"))
    except Exception:
        return ""
    path = str(data.get("ffmpeg_path") or "").strip()
    if not path:
        return ""
    try:
        p = S.Path(path).expanduser()
    except Exception:
        return ""
    if p.is_dir():
        if S.os.name == "nt":
            exe = "ffmpeg.exe"
        elif S.sys.platform == "darwin":
            # Homebrew ffmpegdecklink 은 ffmpeg-dl 로 설치된다
            exe = "ffmpeg" if (p / "ffmpeg").exists() or not (p / "ffmpeg-dl").exists() \
                else "ffmpeg-dl"
        else:
            exe = "ffmpeg"
        cand = p / exe
        return str(cand) if cand.exists() else str(p)
    return str(p) if p.exists() else ""


def _tool_exe_names(name, platform=None, os_name=None):
    """같은 도구의 실행 파일 이름 후보. 맥은 Homebrew ffmpeg-dl/ffprobe-dl 도 찾는다."""
    plat = platform or S.sys.platform
    if plat == "darwin":
        return [name, name + "-dl"]
    if os_name is None:
        os_name = S.os.name
    return [name + ".exe"] if (plat == "win32" or os_name == "nt") else [name]


def _ffmpeg_candidate_paths(name, platform=None, base=None, meipass=None,
                           os_name=None):
    """찾을 순서대로 ffmpeg/ffprobe 실행 파일 경로 후보를 만든다 (존재 확인은 호출부).

    맥: 앱 꾸러미 안(_MEIPASS/bin, .app/Contents/Resources/bin,
    Contents/Frameworks/bin, 실행 파일 옆) → /opt/homebrew/bin → /usr/local/bin.
    윈도우·리눅스: 실행 파일 옆(BASE) → BASE/ffmpeg (예전과 같다).
    """
    plat = platform or S.sys.platform
    base = S.Path(base) if base is not None else S.BASE
    names = S._tool_exe_names(name, plat, os_name)
    dirs = []
    if plat == "darwin":
        mp = meipass if meipass is not None else getattr(S.sys, "_MEIPASS", "")
        if mp:
            mp = S.Path(mp)
            dirs += [mp / "bin", mp / "ffmpeg", mp]
        # .app/Contents/MacOS 밑에서 실행되면 꾸러미의 Resources·Frameworks
        if base.name == "MacOS":
            contents = base.parent
            dirs += [contents / "Resources" / "bin",
                     contents / "Resources" / "ffmpeg",
                     contents / "Resources",
                     contents / "Frameworks" / "bin"]
        # Homebrew 의 keg-only ffmpegdecklink(ffmpeg-dl)은 opt 경로에 들어간다
        dirs += [base, base / "ffmpeg", base / "bin",
                 S.Path("/opt/homebrew/bin"),
                 S.Path("/opt/homebrew/opt/ffmpegdecklink/bin"),
                 S.Path("/opt/homebrew/opt/ffmpeg-ma/bin"),
                 S.Path("/usr/local/bin"),
                 S.Path("/usr/local/opt/ffmpegdecklink/bin")]
    else:
        dirs += [base, base / "ffmpeg"]
    out = []
    for d in dirs:
        for n in names:
            p = d / n
            if p not in out:
                out.append(p)
    return out


def _custom_tool(name, platform=None):
    """설정의 ffmpeg 경로에서 name(ffmpeg/ffprobe) 실행 파일을 찾는다."""
    custom = S.custom_ffmpeg_path()
    if not custom:
        return ""
    plat = platform or S.sys.platform
    p = S.Path(custom)
    names = S._tool_exe_names(name, plat)
    if p.is_dir():
        for n in names:
            for cand in (p / n, p / "bin" / n):
                if cand.exists():
                    return str(cand)
        return ""
    if not p.is_file():
        return ""
    stem = p.stem.lower()
    if name == "ffmpeg":
        if stem in ("ffmpeg", "ffmpeg-dl"):
            return str(p)
    elif name == "ffprobe":
        if stem in ("ffprobe", "ffprobe-dl"):
            return str(p)
        # ffmpeg-dl 을 지정했으면 짝은 ffprobe-dl 이다
        suffix = "-dl" if stem.endswith("-dl") else ""
        for n in ([f"ffprobe{suffix}"] + names):
            cand = p.parent / n
            if cand.exists():
                return str(cand)
        return ""
    # ffmpeg.exe 등 실행 파일을 직접 지정한 경우: 같은 폴더에서 짝을 찾는다
    for n in names:
        cand = p.parent / n
        if cand.exists():
            return str(cand)
    return ""


def _has_decklink_build(path):
    """그 ffmpeg에 decklink 입출력이 들어 있는지 (빠르게 -devices만 본다)."""
    try:
        r = S._run_hidden([str(path), "-hide_banner", "-devices"],
                           capture_output=True, text=True, timeout=10)
    except Exception:
        return False
    text = (r.stdout or "") + (r.stderr or "")
    return bool(S.re.search(r"^\s*\S+\s+decklink\s", text, S.re.M))


def _find_ffmpeg_macos(name, base=None, meipass=None, platform="darwin"):
    """맥에서 ffmpeg/ffprobe를 찾는다.

    후보 순서: 번들 → /opt/homebrew/bin → /usr/local/bin → PATH.
    ffmpeg 는 그중 **덱링크가 들어 있는 빌드**를 먼저 고른다 (앱에 함께 넣는
    일반 ffmpeg는 nonfree 덱링크가 없어서, 사용자가 Homebrew 등으로 따로 둔
    덱링크 ffmpeg·ffmpeg-dl 이 있으면 그쪽을 써야 녹화·송출이 된다).
    “그런 빌드가 없으면 첫 번째로 찾은 ffmpeg를 쓴다.
    ffprobe 는 고른 ffmpeg 와 이름이 맞는 짝(ffprobe / ffprobe-dl)을 고른다.
    """
    paths = [c for c in S._ffmpeg_candidate_paths(name, platform, base, meipass)
             if c.is_file()]
    for n in S._tool_exe_names(name, platform):
        w = S.shutil.which(n)
        if w and S.Path(w) not in paths:
            paths.append(S.Path(w))
    if not paths:
        return name
    if name == "ffmpeg":
        for p in paths:
            if S._has_decklink_build(p):
                return str(p)
        return str(paths[0])
    chosen = str(S.FFMPEG or "")
    if chosen:
        cp = S.Path(chosen)
        for tag in ("-dl", ""):
            cand = cp.with_name(f"ffprobe{tag}")
            if cp.name.lower() in (f"ffmpeg{tag}",) and cand.is_file():
                return str(cand)
    return str(paths[0])


def find_ffmpeg(name):
    """설정에 지정한 ffmpeg → 앱 폴더 → (맥) Homebrew → PATH 순서로 찾는다."""
    custom = S._custom_tool(name)
    if custom:
        return custom
    if S.sys.platform == "darwin":
        return S._find_ffmpeg_macos(name)
    exe = name + (".exe" if S.os.name == "nt" else "")
    for cand in (S.BASE / exe, S.BASE / "ffmpeg" / exe):
        if cand.exists():
            return str(cand)
    return S.shutil.which(name) or name


def refresh_ffmpeg():
    """ffmpeg 경로를 다시 찾고, 그 경로로 조사한 캐시(장치·NDI·GPU)를 비운다."""
    # FFmpeg 경로가 바뀌면 이전 바이너리에서 선택한 미리보기 인코더도 다시 조사한다.
    S._PREVIEW_ENCODER_CHOICE = None
    S.FFMPEG = S.find_ffmpeg("ffmpeg")
    S.FFPROBE = S.find_ffmpeg("ffprobe")
    S._decklink_out_cache = None
    S._decklink_in_cache = None
    S._ndi_cache = None
    S._gpu_cache = None
    try:
        S._DECKLINK_DETAIL_CACHE.update(at=0.0, ffmpeg="", detail=None, note="")
        S._DECKLINK_ENV.update(at=0.0, ffmpeg="", data=None)
        S._FFMPEG_VERSION_CACHE.update(ffmpeg="", version="OK")
    except Exception:
        pass
    return S.FFMPEG, S.FFPROBE


def ffmpeg_status():
    """ffmpeg·ffprobe를 실제로 쓸 수 있는지 (없으면 화면에 그대로 안내한다)."""
    def _found(path):
        if not path:
            return False
        try:
            if S.Path(path).exists():
                return True
        except OSError:
            pass
        return bool(S.shutil.which(path))
    ok = _found(S.FFMPEG) and _found(S.FFPROBE)
    message = ""
    if not ok:
        if S.sys.platform == "darwin":
            message = ("ffmpeg를 찾지 못했습니다. 맥에서는 덱링크용 ffmpeg를 "
                       "Homebrew(/opt/homebrew/bin)나 /usr/local/bin에 두거나 "
                       "설정의 ffmpeg 경로에 지정해 주세요.")
        else:
            message = ("같은 폴더에 ffmpeg.exe가 없습니다. "
                       "앱 폴더(또는 설정의 ffmpeg 경로)에 ffmpeg.exe와 "
                       "ffprobe.exe를 넣어 주세요.")
    return {"ok": ok, "path": S.FFMPEG or "", "probe": S.FFPROBE or "",
            "message": message}


def register_secret(text):
    """로그에 남으면 안 되는 값(스트림 키 등)을 등록한다."""
    text = (text or "").strip()
    if len(text) >= 6:
        S._SECRET_TEXTS.add(text)


def mask_secrets(text):
    """등록된 비밀 값을 ***로 바꾼다 (스트림 키가 로그·화면에 새지 않게)."""
    out = text or ""
    for secret in list(S._SECRET_TEXTS):
        out = out.replace(secret, "***")
    return out


def log_event(tag, message):
    """logs/play-recoder.log 에 한 줄(또는 여러 줄)을 남긴다.

    디스크·권한 문제로 로그를 못 써도 녹화 자체는 계속돼야 하므로
    어떤 예외도 밖으로 던지지 않는다.
    """
    try:
        text = S.mask_secrets(str(message or "")).replace("\r", "")
        stamp = S.time.strftime("%Y-%m-%d %H:%M:%S")
        lines = [f"[{stamp}] [{tag}] {line}" for line in text.split("\n")]
        with S._LOG_LOCK:
            S.LOG_DIR.mkdir(parents=True, exist_ok=True)
            try:
                if S.LOG_FILE.exists() and S.LOG_FILE.stat().st_size > S.LOG_MAX_BYTES:
                    old = S.LOG_FILE.with_suffix(".log.1")
                    if old.exists():
                        old.unlink()
                    S.LOG_FILE.rename(old)
            except OSError:
                pass
            with open(S.LOG_FILE, "a", encoding="utf-8") as f:
                f.write("\n".join(lines) + "\n")
    except Exception:
        pass


def log_tail(count=60):
    """화면의 '로그 보기'용: 최근 로그 몇 줄."""
    try:
        lines = S.LOG_FILE.read_text(encoding="utf-8", errors="replace").splitlines()
        return lines[-count:]
    except Exception:
        return []


def codec_label(codec, path="", width=0, height=0):
    """목록 썸네일에 짧게 보여줄 코덱 이름."""
    codec = (codec or "").lower()
    if codec == "h264":
        return "H.264"
    if codec in ("hevc", "h265"):
        return "H.265"
    if codec == "mpeg2video":
        # 방송용 XDCAM HD422(MXF MPEG-2 4:2:2)는 현장에서 쓰는 이름으로 표시
        if S.Path(path).suffix.lower() == ".mxf" or (width, height) == (1920, 1080):
            return "HD422"
        return "MPEG-2"
    return {
        "prores": "ProRes",
        "dnxhd": "DNxHD",
        "av1": "AV1",
        "vp9": "VP9",
        "mpeg4": "MPEG-4",
        "mjpeg": "MJPEG",
    }.get(codec, codec.upper())


def _ffprobe_json(args, timeout=30):
    """ffprobe 결과를 JSON으로 읽는다.

    출력은 UTF-8인데 윈도우 기본 코드페이지(cp949 등)로 풀면 한글 경로가
    들어 있는 결과에서 UnicodeDecodeError가 나고, 그 파일은 길이·코덱을
    못 읽은 것으로 처리된다(목록에 0:00:00으로 들어가던 원인).
    그래서 인코딩을 항상 UTF-8로 고정한다.
    """
    try:
        out = S._run_hidden(
            [S.FFPROBE, *args], capture_output=True,
            encoding="utf-8", errors="replace", timeout=timeout)
        return S.json.loads((out.stdout or "").strip() or "{}")
    except Exception:
        return {}


def _duration_from_streams(data):
    """스트림 길이·프레임 수로 길이를 계산한다 (format 길이가 없을 때)."""
    best = 0.0
    for s in data.get("streams", []):
        try:
            best = max(best, float(s.get("duration") or 0))
        except (TypeError, ValueError):
            pass
        nb = s.get("nb_frames")
        rate = s.get("avg_frame_rate") or s.get("r_frame_rate") or ""
        try:
            num, _, den = str(rate).partition("/")
            fps = float(num) / float(den or 1)
            if nb and fps > 0:
                best = max(best, float(nb) / fps)
        except (TypeError, ValueError, ZeroDivisionError):
            pass
    return best


def _duration_from_packets(path):
    """길이 정보가 없는 파일(MXF 일부)은 끝부분 패킷 시각으로 길이를 잰다.

    파일 끝 1%만 읽으므로 오래 걸리지 않는다.
    """
    data = S._ffprobe_json(["-v", "quiet", "-select_streams", "v:0",
                          "-read_intervals", "99%",
                          "-show_entries", "packet=pts_time,duration_time",
                          "-of", "json", str(path)], timeout=25)
    last = 0.0
    for p in data.get("packets", []):
        try:
            t = float(p.get("pts_time") or 0) + float(p.get("duration_time") or 0)
        except (TypeError, ValueError):
            continue
        last = max(last, t)
    return last


def probe(path):
    """ffprobe로 길이·코덱·인터레이스 여부를 읽는다."""
    data = S._ffprobe_json(["-v", "quiet", "-print_format", "json",
                          "-show_format", "-show_streams", str(path)])
    if not data:
        return None
    fmt = data.get("format", {})
    v = next((s for s in data.get("streams", []) if s.get("codec_type") == "video"), {})
    a = next((s for s in data.get("streams", []) if s.get("codec_type") == "audio"), {})
    try:
        duration = float(fmt.get("duration") or v.get("duration") or 0)
    except (TypeError, ValueError):
        duration = 0.0
    if duration <= 0:
        # 헤더에 길이가 없는 파일: 스트림 정보 → 파일 끝 패킷 순으로 시도한다
        duration = S._duration_from_streams(data)
    if duration <= 0:
        duration = S._duration_from_packets(path)
    return {
        "path": str(path),
        "name": S.Path(path).name,
        "duration": round(duration, 3),
        "codec": v.get("codec_name", ""),
        "codec_label": S.codec_label(v.get("codec_name", ""), path,
                                   v.get("width", 0), v.get("height", 0)),
        "width": v.get("width", 0),
        "height": v.get("height", 0),
        "field_order": v.get("field_order", ""),
        "fps": v.get("r_frame_rate", ""),
        "audio": a.get("codec_name", ""),
        # MXF는 모노 트랙 여러 개(1=L, 2=R)로 들어오는 경우가 있다
        "audio_tracks": [{"index": t.get("index"),
                          "channels": int(t.get("channels") or 0)}
                         for t in data.get("streams", [])
                         if t.get("codec_type") == "audio"],
        "size": int(fmt.get("size") or 0),
    }


def thumbnail_cmd(path, at=1.0):
    """플레이리스트 썸네일 한 장을 JPEG로 뽑는 ffmpeg 명령."""
    return [S.FFMPEG, "-hide_banner", "-loglevel", "error",
            "-ss", f"{max(0.0, at):.3f}", "-i", str(path),
            "-frames:v", "1", "-an",
            "-vf", "yadif=0:-1:0,scale=320:-2",
            "-f", "image2pipe", "-vcodec", "mjpeg", "-q:v", "4", "pipe:1"]


def make_thumbnail(path):
    """영상 앞부분에서 썸네일 JPEG를 만든다. 짧은 파일은 첫 장면으로 재시도."""
    p = S.Path(path)
    if not p.is_file() or p.suffix.lower() not in S.VIDEO_EXTS:
        return None
    for at in (1.0, 0.0):
        try:
            r = S._run_hidden(S.thumbnail_cmd(p, at), capture_output=True,
                               timeout=20)
        except Exception:
            return None
        if r.returncode == 0 and r.stdout[:2] == b"\xff\xd8":
            return r.stdout
    return None


def explorer_shortcuts():
    """탐색기 바로가기: 경로를 몰라도 눌러서 갈 수 있는 기본 폴더들."""
    home = S.Path.home()
    cand = [("녹화 폴더", S.APP_DATA / "recordings"), ("동영상", home / "Videos")]
    if S.sys.platform == "darwin":
        cand.append(("영화", home / "Movies"))   # 맥은 ~/Movies
    cand += [("다운로드", home / "Downloads"), ("바탕화면", home / "Desktop"),
             ("내 폴더", home)]
    out, seen = [], set()
    for name, path in cand:
        try:
            if path.is_dir() and str(path) not in seen:
                seen.add(str(path)); out.append({"name": name, "path": str(path)})
        except OSError:
            pass
    if S.os.name == "nt":
        for letter in "CDEFGHIJKLMNOPQRSTUVWXYZ":
            path = S.Path(f"{letter}:\\")
            try:
                if path.is_dir():
                    out.append({"name": f"{letter}: 드라이브", "path": str(path)})
            except OSError:
                pass
    return out


def _has_video(path):
    try:
        return any(f.is_file() and f.suffix.lower() in S.VIDEO_EXTS
                   for f in path.iterdir())
    except OSError:
        return False


def default_explore_folder():
    """처음 열 때 보여줄 폴더: 영상 있는 곳을 먼저 고른다."""
    rec = S.APP_DATA / "recordings"
    try:
        rec.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass
    home = S.Path.home()
    videos = [home / "Videos"]
    if S.sys.platform == "darwin":
        videos.append(home / "Movies")
    for path in (rec, *videos, home / "Downloads",
                 home / "Desktop", home, S.APP_DATA):
        try:
            if path.is_dir() and S._has_video(path):
                return path
        except OSError:
            continue
    for path in (rec, *videos, home, S.APP_DATA):
        if path.is_dir():
            return path
    return S.APP_DATA


def explore_folder(folder=""):
    """탐색기용 폴더 목록: 하위 폴더 + 영상 파일(프로브 없이 빠르게)."""
    if folder:
        p = S.Path(folder).expanduser()
        if not p.is_absolute():
            p = S.APP_DATA / p
    else:
        p = S.default_explore_folder()
    if not p.is_dir():
        return {"error": "폴더를 찾을 수 없습니다.", "folder": str(p),
                "parent": "", "dirs": [], "files": [],
                "shortcuts": S.explorer_shortcuts()}
    dirs, files = [], []
    try:
        entries = sorted(p.iterdir(), key=lambda x: x.name.casefold())
    except OSError as e:
        return {"error": f"폴더를 읽을 수 없습니다: {e}", "folder": str(p),
                "parent": "", "dirs": [], "files": [],
                "shortcuts": S.explorer_shortcuts()}
    for f in entries:
        try:
            if f.is_dir():
                dirs.append({"name": f.name, "path": str(f)})
            elif f.is_file() and f.suffix.lower() in S.VIDEO_EXTS:
                st = f.stat()
                files.append({"name": f.name, "path": str(f),
                              "size": st.st_size, "modified": st.st_mtime,
                              "ext": f.suffix.lower().lstrip(".").upper()})
        except OSError:
            continue
    parent = str(p.parent) if p.parent != p else ""
    return {"folder": str(p), "parent": parent, "dirs": dirs, "files": files,
            "shortcuts": S.explorer_shortcuts()}


def ffmpeg_version_text():
    """ffmpeg 첫 줄(버전·빌드). 장치 점검에 그대로 보여 준다.

    v2.3.1: 같은 ffmpeg 경로면 한 번만 조사해 캐시한다. 상태 조회가 반복될
    때마다 ffmpeg -version 을 새로 띄워 콘솔 창이 깜빡이던 문제를 막는다.
    (refresh_ffmpeg() 가 경로를 다시 찾을 때 함께 비운다.)
    """
    cache = S._FFMPEG_VERSION_CACHE
    if cache.get("ffmpeg") == S.FFMPEG and cache.get("version") != "OK":
        return cache["version"]
    try:
        r = S._run_hidden([S.FFMPEG, "-hide_banner", "-version"],
                        capture_output=True, text=True, timeout=20)
        lines = (r.stdout or "").splitlines()
        text = lines[0].strip() if lines else ""
    except Exception as e:
        text = f"확인 실패: {e}"
    cache.update(ffmpeg=S.FFMPEG, version=text)
    return text


def decklink_input_supported():
    """ffmpeg 빌드에 decklink 입력(-devices)이 있는지 (경로당 한 번만 확인해 캐시)."""
    if S._decklink_in_cache is None:
        try:
            r = S._run_hidden([S.FFMPEG, "-hide_banner", "-devices"],
                               capture_output=True, text=True, timeout=20)
            text = (r.stdout or "") + (r.stderr or "")
            S._decklink_in_cache = bool(S.re.search(r"^\s*\S+\s+decklink\s", text, S.re.M))
        except Exception:
            S._decklink_in_cache = False
    return S._decklink_in_cache


def desktop_video_installed(platform=None, roots=None):
    """Blackmagic Desktop Video(드라이버)가 설치돼 있는지 (알 수 없으면 None).

    윈도우: Program Files 의 Blackmagic Design 폴더.
    맥: /Library/Application Support/Blackmagic Design 또는
        /Applications 의 Desktop Video Setup 앱.
    """
    plat = platform or S.sys.platform
    if plat == "darwin":
        if roots is not None:
            cands = [S.Path(r) for r in roots]
        else:
            apps = S.Path("/Applications")
            cands = [S.Path("/Library/Application Support/Blackmagic Design"),
                     apps / "Blackmagic Desktop Video Setup.app",
                     apps / "Desktop Video Setup.app"]
            try:
                if apps.is_dir():
                    cands += sorted(apps.glob("*Desktop Video*.app"))
            except OSError:
                pass
        for c in cands:
            try:
                if c.exists():
                    return True
            except OSError:
                pass
        return False
    if S.os.name != "nt" and platform is None:
        return None
    if plat not in ("win32", "nt") and platform is not None:
        return None
    roots = roots if roots is not None else [
        S.os.environ.get("ProgramFiles"), S.os.environ.get("ProgramFiles(x86)")]
    for root in roots:
        if not root:
            continue
        try:
            if (S.Path(root) / "Blackmagic Design").is_dir():
                return True
        except OSError:
            pass
    return False


def parse_decklink_modern_devices(text, kind="sources"):
    """`ffmpeg -sources/-sinks decklink` 목록에서 장치 표시 이름을 뽑는다.

    출력 예:
        Auto-detected sources for decklink:
          46:00000000:002e0a00 [DeckLink SDI (1)]
    """
    marker = f"auto-detected {kind} for decklink"
    names, in_list = [], False
    for raw in (text or "").splitlines():
        line = raw.strip()
        if marker in line.lower():
            in_list = True
            continue
        if not in_list or not line:
            continue
        m = S.re.search(r"\[([^\]]+)\]\s*$", line)
        if m:
            name = m.group(1).strip()
            if name and name not in names:
                names.append(name)
    return names


def parse_decklink_legacy_devices(text):
    """`-list_devices 1`(입력/출력) 출력에서 장치 이름을 뽑는다.

    출력 예:
        [decklink @ 0x...] Blackmagic DeckLink input devices:
        [decklink @ 0x...] \t'DeckLink Duo 2 (1)'
        (또는 [1] 'Name' / 1) 'Name')
    """
    devices = []
    for line in (text or "").splitlines():
        m = S.re.search(r"^\s*\[decklink[^\]]*\]\s+(?:\d+[\]\)]\s*)?'([^']+)'", line)
        if not m:
            m = S.re.search(r"^\s*(?:\[\d+\]|\d+\))\s+'([^']+)'", line)
        if m and m.group(1) not in devices:
            devices.append(m.group(1))
    return devices


def decklink_caps_from_name(name):
    """입출력 목록을 못 얻을 때 이름으로 추정 (UltraStudio Mini Recorder/Monitor)."""
    low = (name or "").lower()
    if "monitor" in low and "recorder" not in low:
        return False, True
    if "recorder" in low or "capture" in low:
        return True, False
    return True, True


def _decklink_detail_item(name, can_in, can_out):
    numbered = bool(S.re.search(r"\(\d+\)\s*$", name or ""))
    if can_in and can_out:
        # 번호가 붙은 Duo 2 포트는 한 번에 입 또는 출 중 하나 (half-duplex 겸용).
        # UltraStudio 4K Mini·Intensity 처럼 장치 하나가 입·출력을 동시에
        # 처리하는 장치는 번호가 없고 full_duplex 로 구분한다.
        full = not numbered
        kind = "full_duplex" if full else "duplex"
        label = ("입력+출력 동시 사용 (풀 듀플렉스)" if full
                 else "입력/출력 겸용 (한 포트는 한 번에 하나)")
    elif can_in:
        kind, full, label = "input_only", False, "입력 전용 (녹화)"
    elif can_out:
        kind, full, label = "output_only", False, "출력 전용 (PGM 송출)"
    else:
        kind, full, label = "unknown", False, "입출력 정보 없음"
    return {"name": name, "input": bool(can_in), "output": bool(can_out),
            "kind": kind, "label": label, "full_duplex": full,
            "numbered": numbered}


def _ffmpeg_text(args, timeout=20):
    """ffmpeg를 짧게 돌려 stdout+stderr를 돌려준다. 실패하면 빈 문자열."""
    try:
        r = S._run_hidden([S.FFMPEG, "-hide_banner", *args],
                           capture_output=True, text=True, timeout=timeout)
        return (r.stdout or "") + (r.stderr or "")
    except Exception:
        return ""


def decklink_devices_detail(force=False):
    """덱링크 장치와 입력/출력 지원 여부: (목록, 안내문).

    최신 ffmpeg는 `-sources decklink`(입력 장치) / `-sinks decklink`(출력 장치)로
    방향별 목록을 알려준다. 이걸로 UltraStudio Mini Recorder(입력 전용),
    Mini Monitor(출력 전용), UltraStudio 4K Mini(같은 이름으로 입·출력 동시)를
    구분한다. 오래된 ffmpeg는 `-list_devices 1`(입력/출력)로 돌아가고,
    한쪽 목록만 얻으면 이름(Recorder/Monitor)으로 방향을 보충한다.
    """
    now = S.time.time()
    cache = S._DECKLINK_DETAIL_CACHE
    if (not force and cache["detail"] is not None
            and cache["ffmpeg"] == S.FFMPEG
            and now - cache["at"] < (S.DECKLINK_DETAIL_TTL if cache["detail"]
                                      else S.DECKLINK_EMPTY_TTL)):
        return [dict(d) for d in cache["detail"]], cache["note"]
    sources_text = S._ffmpeg_text(["-sources", "decklink"])
    sinks_text = S._ffmpeg_text(["-sinks", "decklink"])
    modern_src = "auto-detected sources for decklink" in sources_text.lower()
    modern_sink = "auto-detected sinks for decklink" in sinks_text.lower()
    legacy_in_valid = legacy_out_valid = False
    inputs, outputs = [], []
    if modern_src or modern_sink:
        inputs = S.parse_decklink_modern_devices(sources_text, "sources")
        outputs = S.parse_decklink_modern_devices(sinks_text, "sinks")
    else:
        legacy_in = S._ffmpeg_text(["-f", "decklink", "-list_devices", "1", "-i", "dummy"])
        legacy_out = S._ffmpeg_text([
            "-f", "lavfi", "-i", "nullsrc=s=64x64:d=0.1", "-frames:v", "1",
            "-f", "decklink", "-list_devices", "1", "dummy"])
        legacy_in_valid = "blackmagic decklink input devices" in legacy_in.lower()
        legacy_out_valid = "blackmagic decklink output devices" in legacy_out.lower()
        inputs = S.parse_decklink_legacy_devices(legacy_in)
        outputs = S.parse_decklink_legacy_devices(legacy_out)
    names = []
    for n in inputs + outputs:
        if n not in names:
            names.append(n)
    in_list_ok = modern_src or legacy_in_valid
    out_list_ok = modern_sink or legacy_out_valid
    in_supported = True if in_list_ok else S.decklink_input_supported()
    out_supported = True if out_list_ok else S.decklink_output_available()
    detail = []
    for name in names:
        hint_in, hint_out = S.decklink_caps_from_name(name)
        if in_list_ok:
            can_in = name in inputs
        else:
            can_in = hint_in and in_supported
        if out_list_ok:
            can_out = name in outputs
        else:
            can_out = hint_out and out_supported
        detail.append(S._decklink_detail_item(name, can_in, can_out))
    note = ""
    if not detail:
        if not (in_supported or out_supported):
            note = ("이 ffmpeg에 decklink 입력이 없습니다. 덱링크용 ffmpeg"
                    "(Blackmagic Desktop Video 설치 + decklink 포함 빌드)가 필요합니다.")
        else:
            note = "덱링크 장치가 보이지 않습니다. 카드와 드라이버(Desktop Video)를 확인하세요."
    cache.update(at=now, ffmpeg=S.FFMPEG, detail=[dict(d) for d in detail], note=note)
    try:
        S._sync_decklink_registry(detail)
    except Exception:
        pass
    return detail, note


def list_decklink_devices():
    """ffmpeg decklink 장치 이름 목록(입력·출력 합침). 없으면 빈 목록 + 사유."""
    detail, note = S.decklink_devices_detail()
    return [d["name"] for d in detail], note


def decklink_environment(force=False):
    """현재 FFmpeg 경로와 DeckLink 입출력 지원·장치 인식 상태 (설정 화면 표시용).

    FFmpeg가 decklink를 지원하지 않거나 장치가 없으면 SDI 장비 출력이
    가능한 것처럼 보이지 않도록 state·preview_only 로 명확히 나눈다.
    장치가 없어도 일반 재생·화면 미리보기는 그대로 동작한다.
    """
    now = S.time.time()
    cache = S._DECKLINK_ENV
    cached_data = cache["data"]
    ttl = (S._DECKLINK_ENV_TTL if (cached_data or {}).get("state") == "ready"
           else S.DECKLINK_EMPTY_TTL)
    if (not force and cached_data is not None and cache["ffmpeg"] == S.FFMPEG
            and now - cache["at"] < ttl):
        return dict(cached_data)
    if force:
        # 사용자가 [장치 다시 찾기]를 눌렀다 — SDI 자동 재연결도 다시 시도하게 둔다
        try:
            _po = S.PROGRAM_OUTPUTS
            if _po is not None:
                _po.reset_auto_retry()
        except Exception:
            pass
    prev_state = (cached_data or {}).get("state")
    detail, note = S.decklink_devices_detail(force=force)
    in_ok = bool(S.decklink_input_supported())
    out_ok = bool(S.decklink_output_available())
    devices = [d["name"] for d in detail]
    outputs = [d["name"] for d in detail if d.get("output")]
    inputs = [d["name"] for d in detail if d.get("input")]
    driver = S.desktop_video_installed()
    ff_ok = S.ffmpeg_status()
    supported = bool(in_ok or out_ok)
    hardware_output = bool(out_ok and outputs)
    if not ff_ok["ok"]:
        state = "no_ffmpeg"
        message = "ffmpeg를 찾지 못했습니다. 일반 재생과 미리보기도 동작하지 않습니다."
    elif not supported:
        state = "unsupported"
        message = ("이 ffmpeg에는 DeckLink 입출력이 없습니다. SDI 송출·녹화 없이 "
                   "일반 재생과 화면 미리보기만 동작합니다.")
    elif not devices:
        state = "no_device"
        message = ("DeckLink 입출력은 지원하지만 장치가 인식되지 않습니다. "
                   "장치·드라이버(Desktop Video)를 확인하세요. 일반 재생과 "
                   "화면 미리보기는 그대로 동작합니다.")
    elif not hardware_output:
        state = "input_only"
        message = "DeckLink 출력 장치가 없어 SDI 송출 없이 화면 미리보기로 동작합니다."
    else:
        state = "ready"
        message = "DeckLink SDI 출력 준비됨."
    data = {
        "ffmpeg": {"path": S.FFMPEG, "probe": S.FFPROBE, "found": ff_ok["ok"],
                   "version": S.ffmpeg_version_text(),
                   "custom": bool(S.custom_ffmpeg_path())},
        "input": in_ok, "output": out_ok, "supported": supported,
        "hardware_output": hardware_output, "preview_only": not hardware_output,
        "devices": devices, "inputs": inputs, "outputs": outputs,
        "device_info": detail, "note": note, "driver": driver,
        "state": state, "message": message,
        "checked_at": now, "platform": S.sys.platform,
    }
    cache.update(at=now, ffmpeg=S.FFMPEG, data=data)
    if state != prev_state:
        # SDI 상태가 바뀔 때만 한 번 기록한다(없는 카드를 몇 초마다 다시 찾지 않는다)
        try:
            S.log_event("decklink", f"SDI 상태: {state} — {message}")
        except Exception:
            pass
    return dict(data)


def decklink_auto_roles(detail=None):
    """1포트 UltraStudio 계열처럼 장치가 하나뿐일 때 역할별 자동 배정.

    Duo 2 4포트(이름 끝 (1)~(4))처럼 여러 포트 장치는 예전 기본 배정을 그대로 둔다.
    """
    if detail is None:
        detail, _ = S.decklink_devices_detail()
    if not detail or len(detail) > 2:
        return {}
    if any(d.get("numbered") for d in detail):
        return {}
    ins = [d["name"] for d in detail if d.get("input")]
    outs = [d["name"] for d in detail if d.get("output")]
    duplex = [d["name"] for d in detail if d.get("input") and d.get("output")]
    roles = {}
    if len(detail) == 1:
        if duplex:
            roles = {"pgm_out": duplex[0], "rec_in": duplex[0],
                     "full_duplex": True}
        elif ins:
            roles = {"rec_in": ins[0]}
        elif outs:
            roles = {"pgm_out": outs[0]}
    elif len(detail) == 2 and len(duplex) == 2:
        # 풀듀플렉스 두 대: 하나는 PGM, 하나는 녹화 입력으로 나눈다
        roles = {"pgm_out": detail[0]["name"], "rec_in": detail[1]["name"]}
    else:
        if outs:
            roles["pgm_out"] = outs[0]
        if ins:
            roles["rec_in"] = ins[0]
    return roles


def is_full_duplex_device(name):
    """같은 장치를 입력·출력에 동시에 쓸 수 있는 장치인가 (UltraStudio 4K Mini 등)."""
    name = (name or "").strip()
    if not name or name == "__test__" or name.startswith("file:"):
        return False
    # Duo 2 포트 이름 (1)~(4) 는 입·출력을 동시에 못 한다 (기존 동작 유지)
    if S.re.search(r"\(\d+\)\s*$", name):
        return False
    detail, _ = S.decklink_devices_detail()
    for d in detail:
        if d["name"] == name:
            return bool(d.get("full_duplex"))
    return False


def decklink_input_args(device):
    """decklink 입력 인자. 풀듀플렉스 장치는 -duplex_mode full 로 연다."""
    args = ["-f", "decklink"]
    if S.is_full_duplex_device(device):
        args += ["-duplex_mode", "full"]
    return args + ["-i", device]


def decklink_output_tail(device):
    """decklink 출력의 마지막 인자 부분 (-f decklink ... 장치이름)."""
    tail = ["-f", "decklink"]
    if S.is_full_duplex_device(device):
        tail += ["-duplex_mode", "full"]
    return tail + [device]


def device_report(force=False):
    """⚙ 설정 > 장치 점검: ffmpeg·덱링크 입출력·드라이버·포트·GPU를 한 번에 본다.

    네트워크·장치 조회가 무거우므로 30초 동안 결과를 재사용한다.
    """
    if not force and S._device_report_cache["data"] \
            and S.time.time() - S._device_report_cache["at"] < 30:
        return S._device_report_cache["data"]
    settings = S.load_settings()
    detail, device_note = S.decklink_devices_detail(force=True)
    devices = [d["name"] for d in detail]
    auto_roles = S.decklink_auto_roles(detail)
    out_ok = S.decklink_output_available()
    in_ok = S.decklink_input_supported()
    driver = S.desktop_video_installed()
    custom = S.custom_ffmpeg_path()
    problems, notes = [], []
    if not in_ok or not out_ok:
        problems.append(
            "이 ffmpeg에는 덱링크 입출력이 없습니다. 덱링크용으로 직접 빌드한 "
            "ffmpeg(--enable-decklink --enable-nonfree)를 위 'ffmpeg 경로'에 "
            "지정하면 녹화·송출이 됩니다. (배포용 일반 ffmpeg에는 넣을 수 없습니다)")
    elif not devices:
        problems.append(
            "ffmpeg는 덱링크를 지원하지만 장치가 보이지 않습니다. "
            "Blackmagic Desktop Video 설치와 카드 장착을 확인한 뒤 "
            "'장치 다시 찾기'를 눌러 주세요.")
    ports = {"port_pgm_out": (settings.get("port_pgm_out")
                              or settings.get("port_play_out", "")),
             "port_record_in2": settings.get("port_record_in2", ""),
             "port_passthrough_out": (settings.get("port_passthrough_out")
                                      or settings.get("port_monitor_out", "")),
             "port_spare": settings.get("port_spare", ""),
             "port_pvw_out": settings.get("port_pvw_out", ""),
             "port_monitor_out": settings.get("port_monitor_out", ""),
             "port_record_in": settings.get("port_record_in", "")}
    port_problem = S.validate_ports(settings)
    if port_problem:
        problems.append(port_problem)
    problems.extend(S.port_warnings(settings))
    pgm_dev = S.role_device(settings, "pgm_out") or settings.get("port_play_out", "")
    has_out_device = any(d.get("output") for d in detail)
    has_in_device = any(d.get("input") for d in detail)
    if not pgm_dev:
        if has_out_device:
            problems.append("PGM 출력 포트가 비어 있습니다. 설정에서 역할과 장치를 골라 주세요.")
        elif detail and not has_out_device:
            notes.append("출력 장치가 없습니다(입력 전용 장비). SDI PGM 송출 없이 "
                         "화면 미리보기로 재생·녹화합니다.")
    if detail and has_out_device and not has_in_device:
        notes.append("입력 장치가 없습니다(출력 전용 장비). 녹화 없이 PGM 송출과 "
                     "파일 재생만 사용합니다.")
    if auto_roles.get("full_duplex"):
        notes.append(
            f"{auto_roles['pgm_out']}: 입력 1·출력 1을 동시에 쓰는 풀듀플렉스 장치입니다 — "
            "PGM 출력과 녹화 입력을 같은 장치로 자동 배정하고, 물리 PVW 출력 없이 "
            "화면 PVW 미리보기로 동작합니다.")
    data = {
        "ffmpeg": {"path": S.FFMPEG, "custom": bool(custom),
                   "version": S.ffmpeg_version_text()},
        "decklink": {"input": in_ok, "output": out_ok,
                     "devices": devices, "note": device_note,
                     "driver": driver, "device_info": detail,
                     "auto_roles": auto_roles,
                     "full_duplex": bool(auto_roles.get("full_duplex"))},
        "environment": S.decklink_environment(force=force),
        "ndi": {"supported": False,
                "note": ("NDI(libndi_newtek)는 FFmpeg 4.2(2019년)에서 완전히 "
                         "제거되어 어떤 최신 빌드에도 없습니다. NDI 입력이 "
                         "필요하면 NDI→SDI 변환기를 쓰거나 별도 프로그램을 "
                         "이용해야 합니다."),
                "available": S.ndi_available()},
        "ports": {**ports, "decklink_ports": S.normalize_decklink_ports(settings)},
        "gpu": S.detect_gpu(),
        "problems": problems,
        "notes": notes,
        "checked_at": S.time.time(),
    }
    S._device_report_cache.update(at=S.time.time(), data=data)
    return data


def decklink_output_available():
    """ffmpeg에 decklink 출력(muxer)이 있는지 확인한다 (결과 캐시)."""
    if S._decklink_out_cache is None:
        try:
            r = S._run_hidden([S.FFMPEG, "-hide_banner", "-muxers"],
                               capture_output=True, text=True, timeout=20)
            S._decklink_out_cache = bool(
                S.re.search(r"^\s*\S+\s+decklink\s", r.stdout, S.re.M))
        except Exception:
            S._decklink_out_cache = False
    return S._decklink_out_cache


def _decklink_cached_output_names():
    """캐시된 DeckLink 출력 장치 이름만 돌려준다 (없으면 None, 새로 조사 안 함)."""
    cache = S._DECKLINK_DETAIL_CACHE or {}
    detail = cache.get("detail")
    if detail is None:
        return None
    return {d.get("name") for d in detail if d.get("output")}


def ndi_available():
    """ffmpeg 빌드에 libndi_newtek 입력이 있는지 확인한다 (결과 캐시)."""
    if S._ndi_cache is None:
        try:
            r = S._run_hidden([S.FFMPEG, "-hide_banner", "-formats"],
                               capture_output=True, text=True, timeout=20)
            S._ndi_cache = "libndi_newtek" in (r.stdout + r.stderr)
        except Exception:
            S._ndi_cache = False
    return S._ndi_cache


NDI_UNAVAILABLE_MSG = ("이 ffmpeg에 NDI(libndi) 입력이 없습니다. "
                       "libndi가 포함된 ffmpeg 빌드와 NDI Tools/런타임이 필요합니다.")


def list_ndi_sources():
    """NDI 소스 목록. libndi가 없으면 빈 목록 + 안내."""
    if not S.ndi_available():
        return [], S.NDI_UNAVAILABLE_MSG
    try:
        r = S._run_hidden(
            [S.FFMPEG, "-hide_banner", "-f", "libndi_newtek",
             "-find_sources", "1", "-i", "dummy"],
            capture_output=True, text=True, timeout=20)
        text = r.stderr + r.stdout
    except Exception as e:
        return [], f"NDI 소스 조회 실패: {e}"
    sources = []
    for line in text.splitlines():
        m = S.re.search(r"'([^']+\([^']+\))'", line)
        if m and m.group(1) not in sources:
            sources.append(m.group(1))
    if not sources:
        return [], "보이는 NDI 소스가 없습니다. 같은 네트워크에서 NDI 송출이 켜져 있는지 확인하세요."
    return sources, ""


def disk_guard(codec, resolution, folder):
    """녹화 시작 전 저장 공간 점검. (막을 사유, 경고 문구) 반환.

    막을 사유가 있으면 시작하지 않고, 경고만 있으면 시작하되 화면에 알린다.
    """
    cap = S.record_capacity(codec, resolution, folder)
    free = cap.get("disk_free") or 0
    if not free:
        return "", ""          # 디스크 정보를 못 읽으면 막지 않는다 (녹화가 우선)
    if free < S.DISK_BLOCK_BYTES:
        return (f"저장 공간이 부족합니다 (남은 {free / 1e9:.1f}GB). "
                "공간을 비우거나 다른 저장 장치를 고른 뒤 다시 시작하세요."), ""
    if free < S.DISK_WARN_BYTES:
        bps = (cap.get("total_mbps") or 25.192) * 1e6 / 8 * 2
        minutes = int(free / bps / 60) if bps else 0
        return "", (f"저장 공간이 얼마 남지 않았습니다 (남은 {free / 1e9:.1f}GB, "
                    f"2채널 기준 약 {minutes}분). 녹화 도중 공간이 차면 멈춥니다.")
    return "", ""


def record_capacity(codec, resolution, folder):
    """선택한 코덱·해상도의 시간당 용량과 저장 폴더 기준 녹화 가능 시간."""
    codec = codec if codec in S.CODEC_VIDEO_MBPS else "h264"
    resolution = resolution if resolution in S.RESOLUTIONS else "hd"
    video_mbps = S.CODEC_VIDEO_MBPS[codec][resolution]
    audio_mbps = S.CODEC_AUDIO_MBPS[codec]
    total_mbps = video_mbps + audio_mbps
    bytes_per_hour = total_mbps * 1_000_000 / 8 * 3600
    folder_p = S.Path(folder or "recordings").expanduser()
    if not folder_p.is_absolute():
        folder_p = S.APP_DATA / folder_p
    # 폴더가 아직 없으면 가장 가까운 기존 상위 폴더의 디스크로 계산
    probe_p = folder_p
    while not probe_p.exists() and probe_p.parent != probe_p:
        probe_p = probe_p.parent
    try:
        usage = S.shutil.disk_usage(probe_p)
        free, total = usage.free, usage.total
        error = ""
    except Exception as e:
        free, total, error = 0, 0, f"디스크 용량을 확인할 수 없습니다: {e}"
    bps = total_mbps * 1_000_000 / 8
    return {
        "codec": codec, "resolution": resolution,
        "video_mbps": video_mbps, "audio_mbps": audio_mbps,
        "total_mbps": round(total_mbps, 3),
        "bytes_per_hour": int(bytes_per_hour),
        "folder": str(folder_p),
        "disk_free": free, "disk_total": total,
        "seconds_1ch": int(free / bps) if bps else 0,
        "seconds_2ch": int(free / (bps * 2)) if bps else 0,
        "error": error,
    }


def detect_gpu():
    """ffmpeg 인코더 목록에서 GPU 가속 가능 여부를 감지한다."""
    if S._gpu_cache is not None:
        return S._gpu_cache
    try:
        r = S._run_hidden([S.FFMPEG, "-hide_banner", "-encoders"],
                           capture_output=True, text=True, timeout=20)
        text = r.stdout + r.stderr
    except Exception:
        text = ""
    def _test(enc):
        if enc not in text:
            return False
        # 목록에 있어도 실제 GPU가 없으면 실패하므로 짧게 시험 인코딩
        try:
            r = S._run_hidden(
                [S.FFMPEG, "-hide_banner", "-loglevel", "error", "-f", "lavfi",
                 "-i", "testsrc2=size=640x360:rate=30", "-t", "0.2",
                 "-c:v", enc, "-pix_fmt", "yuv420p", "-f", "null", "-"],
                capture_output=True, text=True, timeout=25)
            return r.returncode == 0
        except Exception:
            return False
    if S.sys.platform == "darwin":
        # 맥은 하드웨어 인코더가 VideoToolbox 하나뿐이다 (NVENC·QSV 시험은 건너뜀)
        found = {k: (_test(v) if k == "videotoolbox" else False)
                 for k, v in S.GPU_ENCODERS.items()}
    else:
        found = {k: _test(v) for k, v in S.GPU_ENCODERS.items()}
    found_h265 = {k: (_test(S.GPU_ENCODERS_H265[k]) if found.get(k) else False)
                  for k in S.GPU_ENCODERS}
    # 플랫폼 기본값: 맥은 VideoToolbox > libx264 폴백, 그 외는 NVENC > QuickSync 순
    order = S.gpu_auto_order(S.sys.platform)
    auto = next((k for k in order if found.get(k)), "cpu")
    S._gpu_cache = {"available": found, "available_h265": found_h265,
                  "auto": auto}
    return S._gpu_cache


def gpu_auto_order(platform=None):
    """GPU 인코더 자동 우선순위. 맥은 h264_videotoolbox 우선 → libx264 폴백,
    윈도우·리눅스는 기존처럼 NVENC > QuickSync > VideoToolbox."""
    plat = platform or S.sys.platform
    if plat == "darwin":
        return ["videotoolbox"]
    return ["nvenc", "qsv", "videotoolbox"]


def list_storage_devices():
    """녹화 저장 장치 목록: 내장 디스크 + 외장 하드/SSD.

    윈도우는 드라이브 문자, 맥은 /Volumes, 리눅스는 /media·/mnt 마운트를
    찾는다. 같은 장치(st_dev)는 한 번만 보여준다.
    """
    cands = []  # (경로, 이름)
    if S.os.name == "nt":
        import string
        for letter in string.ascii_uppercase:
            root = f"{letter}:\\"
            if S.os.path.exists(root):
                cands.append((root, f"{letter}: 드라이브"))
    elif S.sys.platform == "darwin":
        cands.append(("/", "내장 디스크"))
        vols = S.Path("/Volumes")
        if vols.is_dir():
            for v in sorted(vols.iterdir()):
                cands.append((str(v), v.name))
    else:
        cands.append(("/", "내장 디스크"))
        for base in ("/media", "/mnt", "/run/media"):
            bp = S.Path(base)
            if not bp.is_dir():
                continue
            for v in sorted(bp.rglob("*")):
                if v.is_dir() and len(v.parts) <= len(bp.parts) + 2:
                    cands.append((str(v), v.name))
    devices, seen = [], set()
    for path, label in cands:
        try:
            dev = S.os.stat(path).st_dev
            usage = S.shutil.disk_usage(path)
        except OSError:
            continue
        if dev in seen and path != "/":
            continue
        seen.add(dev)
        devices.append({"path": path, "label": label,
                        "free": usage.free, "total": usage.total})
    return devices
