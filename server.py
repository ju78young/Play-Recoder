#!/usr/bin/env python3
"""플레이리스트 플레이어 + 덱링크 녹화 서버.

Python 표준 라이브러리만 사용한다. 재생/녹화는 ffmpeg가 담당한다.
- 재생: XDCAM HD422(MXF MPEG-2 4:2:2) 등을 ffmpeg으로 실시간 변환해
  조각난 MP4(fMP4)로 브라우저 <video>에 흘려보낸다. 시간 이동은
  시작 지점을 바꿔 스트림을 다시 여는 방식이다.
- 녹화: ffmpeg decklink 입력 장치로 SDI를 받아 H.264 MP4 또는
  XDCAM HD422 MXF로 저장한다. 덱링크가 없으면 안내만 하고 죽지 않는다.
"""
import collections
import ftplib
import hashlib
import json
import os
import platform as platform_mod
import queue
import re
import socket
import shutil
import subprocess
import sys
import threading
import time
import secrets
import urllib.error
import urllib.parse
import urllib.request
import traceback
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from app.bootstrap import init_application as _init_broadcast_os
# v2.4.1: 실장비 자원 잠금·임대(우선순위 보호) + 포트 역할 단일 원천
from app.core.hardware_lock import (
    LEASE_MISMATCH,
    PRIORITY_MONITORING,
    PRIORITY_PGM,
    PRIORITY_PREVIEW,
    PRIORITY_RECORD,
    RESOURCE_LOCKED,
)
from app.output.device_manager import (
    DEFAULT_PORT_ROLES as _DECKLINK_DEFAULT_PORT_ROLES,
    PORT_ROLES as _DECKLINK_PORT_ROLES,
    ROLE_ALIASES as _DECKLINK_ROLE_ALIASES,
)

if getattr(sys, "frozen", False):
    BASE = Path(sys.executable).resolve().parent
else:
    BASE = Path(__file__).resolve().parent


# --- Windows GUI(console=False) 빌드의 콘솔 창 깜빡임 방지 (v2.3.1) ---------
# 콘솔 없는 PyInstaller 앱은 ffmpeg·ffprobe·powershell 같은 콘솔 프로그램을
# 부를 때마다 새 검은 창이 잠깐 열린다. subprocess 에 CREATE_NO_WINDOW 를 주면
# 창 없이 돌아간다(Windows 전용 — 다른 OS 에서는 아무것도 바꾸지 않는다).
_CREATE_NO_WINDOW = int(getattr(subprocess, "CREATE_NO_WINDOW", 0)) if os.name == "nt" else 0


def _hidden_subprocess_kwargs(kwargs):
    """Windows 에서 콘솔 창이 뜨지 않게 creationflags 를 채운다 (이미 준 값은 존중)."""
    if _CREATE_NO_WINDOW and not kwargs.get("creationflags"):
        kwargs["creationflags"] = _CREATE_NO_WINDOW
    return kwargs


def _run_hidden(args, **kwargs):
    """subprocess.run — Windows 에서는 콘솔 창 없이 실행한다."""
    return getattr(subprocess, "run")(args, **_hidden_subprocess_kwargs(kwargs))


def _popen_hidden(args, **kwargs):
    """subprocess.Popen — Windows 에서는 콘솔 창 없이 실행한다."""
    return getattr(subprocess, "Popen")(args, **_hidden_subprocess_kwargs(kwargs))


def _resolve_static_dir():
    """화면(static) 폴더를 찾는다.

    윈도우 onefile 은 _MEIPASS/static, 맥 .app(PyInstaller 6)은
    Contents/Frameworks/static 또는 Contents/Resources/static 에 놓인다.
    """
    cands = []
    meipass = getattr(sys, "_MEIPASS", "")
    if meipass:
        cands.append(Path(meipass) / "static")
    cands.append(BASE / "static")
    cands += [BASE.parent / "Resources" / "static",
              BASE.parent / "Frameworks" / "static",
              BASE / "_internal" / "static"]
    for c in cands:
        try:
            if c.is_dir():
                return c
        except OSError:
            pass
    return cands[0] if cands else BASE / "static"


STATIC = _resolve_static_dir()


def user_data_dir():
    """업데이트해도 남는 사용자 데이터 폴더.

    예전에는 저장한 플레이리스트가 exe 옆 playlists 폴더에 있어,
    새 버전을 새 폴더에 풀어 실행하면 저장 목록이 사라진 것처럼 보였다.
    실행 파일(frozen)일 때는 OS 사용자 폴더에 둬서 어느 폴더에서
    실행해도 같은 목록을 본다. 개발·시험(비 frozen)은 기존처럼 BASE.
    """
    override = os.environ.get("PLAYRECODER_DATA_DIR")
    if override:
        return Path(override).expanduser()
    if not getattr(sys, "frozen", False):
        return BASE
    if os.name == "nt":
        root = os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
        return Path(root) / "Play-Recoder"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "Play-Recoder"
    root = os.environ.get("XDG_DATA_HOME") or str(Path.home() / ".local" / "share")
    return Path(root) / "Play-Recoder"


DATA_DIR = user_data_dir()


def writable_dir(platform=None, frozen=None, data_dir=None, base=None):
    """프로그램이 설정·로그·녹화를 쓰는 폴더.

    macOS .app 의 실행 파일은 꾸러미 안(Contents/MacOS)이라 거기에 쓰면 안 되므로
    ~/Library/Application Support/Play-Recoder 를 쓴다. 윈도우 exe·개발 실행은
    예전처럼 BASE(실행 파일 옆)다.
    """
    plat = platform or sys.platform
    frz = getattr(sys, "frozen", False) if frozen is None else frozen
    if frz and plat == "darwin":
        return Path(data_dir) if data_dir is not None else DATA_DIR
    return Path(base) if base is not None else BASE


APP_DATA = writable_dir()
UPLOAD_DIR = APP_DATA / "uploads"

# Windows 설치형(Setup.exe) 표식 — Inno Setup 이 설치 폴더에 남긴다.
INSTALLER_MARKER = ".installed-by-setup"


def is_installed_build(base=None, platform=None, frozen=None):
    """Windows 설치형(Setup.exe)으로 설치된 빌드인가.

    Inno Setup 이 설치 폴더에 ``.installed-by-setup`` 표식(또는 unins000.exe)을
    남긴다. 설치형은 PyInstaller onedir(Play-Recoder.exe + _internal)이라
    기존 앱 안 업데이트(단일 exe zip 덮어쓰기)와 맞지 않으므로, 이때는 앱이
    새 Setup.exe 를 안내하도록 Updater 가 구분한다.
    """
    b = Path(base) if base is not None else BASE
    plat = sys.platform if platform is None else platform
    frz = bool(getattr(sys, "frozen", False)) if frozen is None else bool(frozen)
    if not frz or not str(plat or "").startswith("win"):
        return False
    try:
        return ((b / INSTALLER_MARKER).is_file()
                or (b / "unins000.exe").is_file())
    except OSError:
        return False
VIDEO_EXTS = {".mxf", ".mp4", ".mov", ".mkv", ".ts", ".m2ts", ".avi", ".wmv", ".mpg", ".mpeg"}
PORT = int(os.environ.get("PLAYLIST_PORT", "8090"))
# v2.4.2: 화면 세션 토큰 — 실행마다 새로 만든다. 서버가 내려 주는 화면(/)에만
# 심고, 모든 POST 와 부작용 있는 GET 은 이 토큰(헤더 X-Session-Token 또는
# 같은 사이트 전용 쿠키)이 있어야 실행한다. 외부 웹페이지는 이 값을 읽을 수 없다.
SESSION_TOKEN = secrets.token_urlsafe(32)
SESSION_COOKIE = "pr_session"
SESSION_TOKEN_PLACEHOLDER = "__PR_SESSION_TOKEN__"
# 헤더를 못 붙이는 <video>/<img> 로도 부르지만 부작용이 있는 GET 경로
SESSION_GET_PATHS = ("/preview", "/stream", "/api/streamdeck/poll",
                     "/api/program/preview", "/api/program/preview/info",
                     "/api/program/still")
# v2.4.2: /preview 가 잡는 입력 장치 잠금의 소유자 이름 (녹화 시작이 선점해 거둬 간다)
PREVIEW_LOCK_OWNER = "input_preview"
PREVIEW_LEASE_CHECK_SEC = 0.5


_UPLOAD_NAME_LOCK = threading.Lock()


def _reserve_upload_path(name):
    """업로드 파일 이름이 겹치지 않게 빈 자리를 먼저 잡는다 (동시 같은 이름 방지).

    UPLOAD_DIR 안에 O_EXCL 로 빈 파일을 만들어 이름을 예약한다. 동시에 같은
    이름을 올려도 서로 다른 이름(x.mp4 / x (2).mp4)을 받는다.
    """
    stem, suffix = Path(name).stem, Path(name).suffix
    with _UPLOAD_NAME_LOCK:
        dest = Path(UPLOAD_DIR) / name
        counter = 2
        while True:
            try:
                fd = os.open(str(dest), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                os.close(fd)
                return dest
            except FileExistsError:
                dest = Path(UPLOAD_DIR) / f"{stem} ({counter}){suffix}"
                counter += 1


def _path_inside_uploads(path):
    """경로가 업로드 폴더(UPLOAD_DIR) 안을 가리키는지 (심볼릭 링크 포함)."""
    try:
        target = Path(str(path)).expanduser().resolve()
        uploads = Path(UPLOAD_DIR).expanduser().resolve()
        return target == uploads or uploads in target.parents
    except (OSError, RuntimeError, ValueError):
        return False
# 자동 업데이트: 릴리즈할 때 이 버전과 GitHub 태그를 같이 올린다.
APP_VERSION = os.environ.get("PLAYRECODER_VERSION", "2.4.1")
UPDATE_API_URL = os.environ.get(
    "PLAYRECODER_UPDATE_API_URL",
    "https://api.github.com/repos/ju78young/Play-Recoder/releases/latest")
UPDATE_PAGE_URL = "https://github.com/ju78young/Play-Recoder/releases/latest"

# --- 화면 창 하나만 쓰기 (v2.2.1) ---
# 웹 방식이라 창(탭)이 2~3개 열리면 창마다 미리보기 소리가 나서 같은
# 소리가 겹쳐 울렸다. 서버가 화면 창 하나만 주인으로 인정하고, 나머지
# 창은 '이미 열려 있습니다' 화면으로 막아 음소거한다. 주인은 2초마다
# 심장박동(claim)을 보내고, TTL 동안 소식이 없으면 다음 창이 가져간다.
UI_SESSION_TTL = 15.0
_ui_session = {"client": None, "seen": 0.0}
_ui_session_lock = threading.Lock()


def ui_session_claim(client, takeover=False, now=None):
    """화면 창 주인 자리를 달라고 한다. 주인인 창만 조작·소리가 된다."""
    client = str(client or "").strip()
    if not client:
        return {"ok": False, "owner": False, "active": False,
                "message": "창 식별자가 없습니다."}
    now = time.monotonic() if now is None else now
    with _ui_session_lock:
        owner = _ui_session["client"]
        fresh = bool(owner) and (now - _ui_session["seen"] <= UI_SESSION_TTL)
        if not fresh or owner == client or takeover:
            _ui_session["client"] = client
            _ui_session["seen"] = now
            return {"ok": True, "owner": True, "active": True,
                    "message": "이 창이 화면 창입니다."}
        return {"ok": False, "owner": False, "active": True,
                "message": "이미 다른 창에서 열려 있습니다."}


def ui_session_release(client):
    """주인 창이 닫힐 때 자리를 비운다 (다른 창이 바로 쓸 수 있게)."""
    client = str(client or "").strip()
    with _ui_session_lock:
        if client and _ui_session["client"] == client:
            _ui_session["client"] = None
            _ui_session["seen"] = 0.0
            return True
        return False


def ui_session_active(now=None):
    """지금 살아 있는 화면 창이 있는지 (exe를 또 눌렀을 때 새 탭 방지)."""
    now = time.monotonic() if now is None else now
    with _ui_session_lock:
        return bool(_ui_session["client"]) and (
            now - _ui_session["seen"] <= UI_SESSION_TTL)
# 채널별 모니터 피드 로컬 포트: 녹화 피드 수신 19101/19102,
# 모니터 출력 프로세스 연결 19201/19202 (둘 다 127.0.0.1 전용)
MONITOR_FEED_BASE = 19100
MONITOR_OUT_BASE = 19200
# 유튜브 RTMP 송출 주소. 시험 때는 환경변수로 null/파일 출력으로 바꿀 수 있다.
STREAM_RTMP_BASE = os.environ.get(
    "PLAYRECODER_STREAM_RTMP", "rtmp://a.rtmp.youtube.com/live2")
STREAM_KEY_FILE = APP_DATA / "stream_key.txt"  # 설정 파일과 분리, 권한 600으로 저장
OAUTH_CLIENT_FILE = APP_DATA / "oauth_client.json"  # 사용자가 넣는 OAuth 클라이언트, 권한 600
OAUTH_TOKEN_FILE = APP_DATA / "oauth_token.json"    # 구글 로그인 토큰, 권한 600
OAUTH_SCOPE = "https://www.googleapis.com/auth/youtube.readonly"
STREAM_BITRATES_KBPS = (3000, 4500, 6000, 9000, 12000)


def custom_ffmpeg_path():
    """설정에 저장된 ffmpeg 경로(폴더 또는 실행 파일). 없으면 빈 문자열.

    덱링크는 `--enable-decklink --enable-nonfree`로 직접 빌드한 ffmpeg에만
    들어 있어서(배포 빌드에는 없다) 사용자가 둔 ffmpeg를 골라 쓸 수 있어야 한다.
    재배포 라이선스 문제로 저장소·릴리즈에는 nonfree ffmpeg를 넣지 않는다.
    """
    try:
        # 모듈을 읽는 중(SETTINGS_FILE 정의 전)에도 맥 .app 의 APP_DATA 를 본다
        path_file = (globals().get("SETTINGS_FILE")
                     or ((globals().get("APP_DATA") or BASE) / "settings.json"))
        data = json.loads(Path(path_file).read_text(encoding="utf-8"))
    except Exception:
        return ""
    path = str(data.get("ffmpeg_path") or "").strip()
    if not path:
        return ""
    try:
        p = Path(path).expanduser()
    except Exception:
        return ""
    if p.is_dir():
        if os.name == "nt":
            exe = "ffmpeg.exe"
        elif sys.platform == "darwin":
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
    plat = platform or sys.platform
    if plat == "darwin":
        return [name, name + "-dl"]
    if os_name is None:
        os_name = os.name
    return [name + ".exe"] if (plat == "win32" or os_name == "nt") else [name]


def _ffmpeg_candidate_paths(name, platform=None, base=None, meipass=None,
                           os_name=None):
    """찾을 순서대로 ffmpeg/ffprobe 실행 파일 경로 후보를 만든다 (존재 확인은 호출부).

    맥: 앱 꾸러미 안(_MEIPASS/bin, .app/Contents/Resources/bin,
    Contents/Frameworks/bin, 실행 파일 옆) → /opt/homebrew/bin → /usr/local/bin.
    윈도우·리눅스: 실행 파일 옆(BASE) → BASE/ffmpeg (예전과 같다).
    """
    plat = platform or sys.platform
    base = Path(base) if base is not None else BASE
    names = _tool_exe_names(name, plat, os_name)
    dirs = []
    if plat == "darwin":
        mp = meipass if meipass is not None else getattr(sys, "_MEIPASS", "")
        if mp:
            mp = Path(mp)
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
                 Path("/opt/homebrew/bin"),
                 Path("/opt/homebrew/opt/ffmpegdecklink/bin"),
                 Path("/opt/homebrew/opt/ffmpeg-ma/bin"),
                 Path("/usr/local/bin"),
                 Path("/usr/local/opt/ffmpegdecklink/bin")]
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
    custom = custom_ffmpeg_path()
    if not custom:
        return ""
    plat = platform or sys.platform
    p = Path(custom)
    names = _tool_exe_names(name, plat)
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
        r = _run_hidden([str(path), "-hide_banner", "-devices"],
                           capture_output=True, text=True, timeout=10)
    except Exception:
        return False
    text = (r.stdout or "") + (r.stderr or "")
    return bool(re.search(r"^\s*\S+\s+decklink\s", text, re.M))


def _find_ffmpeg_macos(name, base=None, meipass=None, platform="darwin"):
    """맥에서 ffmpeg/ffprobe를 찾는다.

    후보 순서: 번들 → /opt/homebrew/bin → /usr/local/bin → PATH.
    ffmpeg 는 그중 **덱링크가 들어 있는 빌드**를 먼저 고른다 (앱에 함께 넣는
    일반 ffmpeg는 nonfree 덱링크가 없어서, 사용자가 Homebrew 등으로 따로 둔
    덱링크 ffmpeg·ffmpeg-dl 이 있으면 그쪽을 써야 녹화·송출이 된다).
    “그런 빌드가 없으면 첫 번째로 찾은 ffmpeg를 쓴다.
    ffprobe 는 고른 ffmpeg 와 이름이 맞는 짝(ffprobe / ffprobe-dl)을 고른다.
    """
    paths = [c for c in _ffmpeg_candidate_paths(name, platform, base, meipass)
             if c.is_file()]
    for n in _tool_exe_names(name, platform):
        w = shutil.which(n)
        if w and Path(w) not in paths:
            paths.append(Path(w))
    if not paths:
        return name
    if name == "ffmpeg":
        for p in paths:
            if _has_decklink_build(p):
                return str(p)
        return str(paths[0])
    chosen = str(globals().get("FFMPEG") or "")
    if chosen:
        cp = Path(chosen)
        for tag in ("-dl", ""):
            cand = cp.with_name(f"ffprobe{tag}")
            if cp.name.lower() in (f"ffmpeg{tag}",) and cand.is_file():
                return str(cand)
    return str(paths[0])


def find_ffmpeg(name):
    """설정에 지정한 ffmpeg → 앱 폴더 → (맥) Homebrew → PATH 순서로 찾는다."""
    custom = _custom_tool(name)
    if custom:
        return custom
    if sys.platform == "darwin":
        return _find_ffmpeg_macos(name)
    exe = name + (".exe" if os.name == "nt" else "")
    for cand in (BASE / exe, BASE / "ffmpeg" / exe):
        if cand.exists():
            return str(cand)
    return shutil.which(name) or name


FFMPEG = find_ffmpeg("ffmpeg")
FFPROBE = find_ffmpeg("ffprobe")


def refresh_ffmpeg():
    """ffmpeg 경로를 다시 찾고, 그 경로로 조사한 캐시(장치·NDI·GPU)를 비운다."""
    global FFMPEG, FFPROBE, _decklink_out_cache, _ndi_cache, _gpu_cache
    global _decklink_in_cache
    # FFmpeg 경로가 바뀌면 이전 바이너리에서 선택한 미리보기 인코더도 다시 조사한다.
    global _PREVIEW_ENCODER_CHOICE
    _PREVIEW_ENCODER_CHOICE = None
    FFMPEG = find_ffmpeg("ffmpeg")
    FFPROBE = find_ffmpeg("ffprobe")
    _decklink_out_cache = None
    _decklink_in_cache = None
    _ndi_cache = None
    _gpu_cache = None
    try:
        _DECKLINK_DETAIL_CACHE.update(at=0.0, ffmpeg="", detail=None, note="")
        _DECKLINK_ENV.update(at=0.0, ffmpeg="", data=None)
        _FFMPEG_VERSION_CACHE.update(ffmpeg="", version="OK")
    except Exception:
        pass
    return FFMPEG, FFPROBE


def ffmpeg_status():
    """ffmpeg·ffprobe를 실제로 쓸 수 있는지 (없으면 화면에 그대로 안내한다)."""
    def _found(path):
        if not path:
            return False
        try:
            if Path(path).exists():
                return True
        except OSError:
            pass
        return bool(shutil.which(path))
    ok = _found(FFMPEG) and _found(FFPROBE)
    message = ""
    if not ok:
        if sys.platform == "darwin":
            message = ("ffmpeg를 찾지 못했습니다. 맥에서는 덱링크용 ffmpeg를 "
                       "Homebrew(/opt/homebrew/bin)나 /usr/local/bin에 두거나 "
                       "설정의 ffmpeg 경로에 지정해 주세요.")
        else:
            message = ("같은 폴더에 ffmpeg.exe가 없습니다. "
                       "앱 폴더(또는 설정의 ffmpeg 경로)에 ffmpeg.exe와 "
                       "ffprobe.exe를 넣어 주세요.")
    return {"ok": ok, "path": FFMPEG or "", "probe": FFPROBE or "",
            "message": message}

# --- 로그 파일 -------------------------------------------------------------
# ffmpeg 오류 원문이 남아야 "왜 녹화가 멈췄는지"를 나중에 확인할 수 있다.
# 화면에는 마지막 한 줄만 보이고, 전체는 logs/ 에 쌓는다 (5MB마다 한 번 돌린다).
LOG_DIR = APP_DATA / "logs"
LOG_FILE = LOG_DIR / "play-recoder.log"
LOG_MAX_BYTES = 5 * 1024 * 1024
_LOG_LOCK = threading.Lock()
_SECRET_TEXTS = set()


def register_secret(text):
    """로그에 남으면 안 되는 값(스트림 키 등)을 등록한다."""
    text = (text or "").strip()
    if len(text) >= 6:
        _SECRET_TEXTS.add(text)


def mask_secrets(text):
    """등록된 비밀 값을 ***로 바꾼다 (스트림 키가 로그·화면에 새지 않게)."""
    out = text or ""
    for secret in list(_SECRET_TEXTS):
        out = out.replace(secret, "***")
    return out


def log_event(tag, message):
    """logs/play-recoder.log 에 한 줄(또는 여러 줄)을 남긴다.

    디스크·권한 문제로 로그를 못 써도 녹화 자체는 계속돼야 하므로
    어떤 예외도 밖으로 던지지 않는다.
    """
    try:
        text = mask_secrets(str(message or "")).replace("\r", "")
        stamp = time.strftime("%Y-%m-%d %H:%M:%S")
        lines = [f"[{stamp}] [{tag}] {line}" for line in text.split("\n")]
        with _LOG_LOCK:
            LOG_DIR.mkdir(parents=True, exist_ok=True)
            try:
                if LOG_FILE.exists() and LOG_FILE.stat().st_size > LOG_MAX_BYTES:
                    old = LOG_FILE.with_suffix(".log.1")
                    if old.exists():
                        old.unlink()
                    LOG_FILE.rename(old)
            except OSError:
                pass
            with open(LOG_FILE, "a", encoding="utf-8") as f:
                f.write("\n".join(lines) + "\n")
    except Exception:
        pass


def log_tail(count=60):
    """화면의 '로그 보기'용: 최근 로그 몇 줄."""
    try:
        lines = LOG_FILE.read_text(encoding="utf-8", errors="replace").splitlines()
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
        if Path(path).suffix.lower() == ".mxf" or (width, height) == (1920, 1080):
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
        out = _run_hidden(
            [FFPROBE, *args], capture_output=True,
            encoding="utf-8", errors="replace", timeout=timeout)
        return json.loads((out.stdout or "").strip() or "{}")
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
    data = _ffprobe_json(["-v", "quiet", "-select_streams", "v:0",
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
    data = _ffprobe_json(["-v", "quiet", "-print_format", "json",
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
        duration = _duration_from_streams(data)
    if duration <= 0:
        duration = _duration_from_packets(path)
    return {
        "path": str(path),
        "name": Path(path).name,
        "duration": round(duration, 3),
        "codec": v.get("codec_name", ""),
        "codec_label": codec_label(v.get("codec_name", ""), path,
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
    return [FFMPEG, "-hide_banner", "-loglevel", "error",
            "-ss", f"{max(0.0, at):.3f}", "-i", str(path),
            "-frames:v", "1", "-an",
            "-vf", "yadif=0:-1:0,scale=320:-2",
            "-f", "image2pipe", "-vcodec", "mjpeg", "-q:v", "4", "pipe:1"]


def make_thumbnail(path):
    """영상 앞부분에서 썸네일 JPEG를 만든다. 짧은 파일은 첫 장면으로 재시도."""
    p = Path(path)
    if not p.is_file() or p.suffix.lower() not in VIDEO_EXTS:
        return None
    for at in (1.0, 0.0):
        try:
            r = _run_hidden(thumbnail_cmd(p, at), capture_output=True,
                               timeout=20)
        except Exception:
            return None
        if r.returncode == 0 and r.stdout[:2] == b"\xff\xd8":
            return r.stdout
    return None


def explorer_shortcuts():
    """탐색기 바로가기: 경로를 몰라도 눌러서 갈 수 있는 기본 폴더들."""
    home = Path.home()
    cand = [("녹화 폴더", APP_DATA / "recordings"), ("동영상", home / "Videos")]
    if sys.platform == "darwin":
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
    if os.name == "nt":
        for letter in "CDEFGHIJKLMNOPQRSTUVWXYZ":
            path = Path(f"{letter}:\\")
            try:
                if path.is_dir():
                    out.append({"name": f"{letter}: 드라이브", "path": str(path)})
            except OSError:
                pass
    return out


def _has_video(path):
    try:
        return any(f.is_file() and f.suffix.lower() in VIDEO_EXTS
                   for f in path.iterdir())
    except OSError:
        return False


def default_explore_folder():
    """처음 열 때 보여줄 폴더: 영상 있는 곳을 먼저 고른다."""
    rec = APP_DATA / "recordings"
    try:
        rec.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass
    home = Path.home()
    videos = [home / "Videos"]
    if sys.platform == "darwin":
        videos.append(home / "Movies")
    for path in (rec, *videos, home / "Downloads",
                 home / "Desktop", home, APP_DATA):
        try:
            if path.is_dir() and _has_video(path):
                return path
        except OSError:
            continue
    for path in (rec, *videos, home, APP_DATA):
        if path.is_dir():
            return path
    return APP_DATA


def explore_folder(folder=""):
    """탐색기용 폴더 목록: 하위 폴더 + 영상 파일(프로브 없이 빠르게)."""
    if folder:
        p = Path(folder).expanduser()
        if not p.is_absolute():
            p = APP_DATA / p
    else:
        p = default_explore_folder()
    if not p.is_dir():
        return {"error": "폴더를 찾을 수 없습니다.", "folder": str(p),
                "parent": "", "dirs": [], "files": [],
                "shortcuts": explorer_shortcuts()}
    dirs, files = [], []
    try:
        entries = sorted(p.iterdir(), key=lambda x: x.name.casefold())
    except OSError as e:
        return {"error": f"폴더를 읽을 수 없습니다: {e}", "folder": str(p),
                "parent": "", "dirs": [], "files": [],
                "shortcuts": explorer_shortcuts()}
    for f in entries:
        try:
            if f.is_dir():
                dirs.append({"name": f.name, "path": str(f)})
            elif f.is_file() and f.suffix.lower() in VIDEO_EXTS:
                st = f.stat()
                files.append({"name": f.name, "path": str(f),
                              "size": st.st_size, "modified": st.st_mtime,
                              "ext": f.suffix.lower().lstrip(".").upper()})
        except OSError:
            continue
    parent = str(p.parent) if p.parent != p else ""
    return {"folder": str(p), "parent": parent, "dirs": dirs, "files": files,
            "shortcuts": explorer_shortcuts()}

_FFMPEG_VERSION_CACHE = {"ffmpeg": "", "version": "OK"}


def ffmpeg_version_text():
    """ffmpeg 첫 줄(버전·빌드). 장치 점검에 그대로 보여 준다.

    v2.3.1: 같은 ffmpeg 경로면 한 번만 조사해 캐시한다. 상태 조회가 반복될
    때마다 ffmpeg -version 을 새로 띄워 콘솔 창이 깜빡이던 문제를 막는다.
    (refresh_ffmpeg() 가 경로를 다시 찾을 때 함께 비운다.)
    """
    cache = _FFMPEG_VERSION_CACHE
    if cache.get("ffmpeg") == FFMPEG and cache.get("version") != "OK":
        return cache["version"]
    try:
        r = _run_hidden([FFMPEG, "-hide_banner", "-version"],
                        capture_output=True, text=True, timeout=20)
        lines = (r.stdout or "").splitlines()
        text = lines[0].strip() if lines else ""
    except Exception as e:
        text = f"확인 실패: {e}"
    cache.update(ffmpeg=FFMPEG, version=text)
    return text


_decklink_in_cache = None


def decklink_input_supported():
    """ffmpeg 빌드에 decklink 입력(-devices)이 있는지 (경로당 한 번만 확인해 캐시)."""
    global _decklink_in_cache
    if _decklink_in_cache is None:
        try:
            r = _run_hidden([FFMPEG, "-hide_banner", "-devices"],
                               capture_output=True, text=True, timeout=20)
            text = (r.stdout or "") + (r.stderr or "")
            _decklink_in_cache = bool(re.search(r"^\s*\S+\s+decklink\s", text, re.M))
        except Exception:
            _decklink_in_cache = False
    return _decklink_in_cache


def desktop_video_installed(platform=None, roots=None):
    """Blackmagic Desktop Video(드라이버)가 설치돼 있는지 (알 수 없으면 None).

    윈도우: Program Files 의 Blackmagic Design 폴더.
    맥: /Library/Application Support/Blackmagic Design 또는
        /Applications 의 Desktop Video Setup 앱.
    """
    plat = platform or sys.platform
    if plat == "darwin":
        if roots is not None:
            cands = [Path(r) for r in roots]
        else:
            apps = Path("/Applications")
            cands = [Path("/Library/Application Support/Blackmagic Design"),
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
    if os.name != "nt" and platform is None:
        return None
    if plat not in ("win32", "nt") and platform is not None:
        return None
    roots = roots if roots is not None else [
        os.environ.get("ProgramFiles"), os.environ.get("ProgramFiles(x86)")]
    for root in roots:
        if not root:
            continue
        try:
            if (Path(root) / "Blackmagic Design").is_dir():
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
        m = re.search(r"\[([^\]]+)\]\s*$", line)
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
        m = re.search(r"^\s*\[decklink[^\]]*\]\s+(?:\d+[\]\)]\s*)?'([^']+)'", line)
        if not m:
            m = re.search(r"^\s*(?:\[\d+\]|\d+\))\s+'([^']+)'", line)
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
    numbered = bool(re.search(r"\(\d+\)\s*$", name or ""))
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
        r = _run_hidden([FFMPEG, "-hide_banner", *args],
                           capture_output=True, text=True, timeout=timeout)
        return (r.stdout or "") + (r.stderr or "")
    except Exception:
        return ""


_DECKLINK_DETAIL_CACHE = {"at": 0.0, "ffmpeg": "", "detail": None, "note": ""}
DECKLINK_DETAIL_TTL = 15.0
# v2.3.1: 장치가 하나도 없거나 ffmpeg 에 DeckLink 지원이 없으면 5분 동안은
# 다시 조사하지 않는다. (없는 SDI 카드를 몇 초마다 다시 찾아 ffmpeg 를 띄우며
# 콘솔 창이 깜박이던 문제) — [장치 다시 찾기]/?refresh=1 이면 즉시 다시 본다.
DECKLINK_EMPTY_TTL = 300.0


def decklink_devices_detail(force=False):
    """덱링크 장치와 입력/출력 지원 여부: (목록, 안내문).

    최신 ffmpeg는 `-sources decklink`(입력 장치) / `-sinks decklink`(출력 장치)로
    방향별 목록을 알려준다. 이걸로 UltraStudio Mini Recorder(입력 전용),
    Mini Monitor(출력 전용), UltraStudio 4K Mini(같은 이름으로 입·출력 동시)를
    구분한다. 오래된 ffmpeg는 `-list_devices 1`(입력/출력)로 돌아가고,
    한쪽 목록만 얻으면 이름(Recorder/Monitor)으로 방향을 보충한다.
    """
    now = time.time()
    cache = _DECKLINK_DETAIL_CACHE
    if (not force and cache["detail"] is not None
            and cache["ffmpeg"] == FFMPEG
            and now - cache["at"] < (DECKLINK_DETAIL_TTL if cache["detail"]
                                      else DECKLINK_EMPTY_TTL)):
        return [dict(d) for d in cache["detail"]], cache["note"]
    sources_text = _ffmpeg_text(["-sources", "decklink"])
    sinks_text = _ffmpeg_text(["-sinks", "decklink"])
    modern_src = "auto-detected sources for decklink" in sources_text.lower()
    modern_sink = "auto-detected sinks for decklink" in sinks_text.lower()
    legacy_in_valid = legacy_out_valid = False
    inputs, outputs = [], []
    if modern_src or modern_sink:
        inputs = parse_decklink_modern_devices(sources_text, "sources")
        outputs = parse_decklink_modern_devices(sinks_text, "sinks")
    else:
        legacy_in = _ffmpeg_text(["-f", "decklink", "-list_devices", "1", "-i", "dummy"])
        legacy_out = _ffmpeg_text([
            "-f", "lavfi", "-i", "nullsrc=s=64x64:d=0.1", "-frames:v", "1",
            "-f", "decklink", "-list_devices", "1", "dummy"])
        legacy_in_valid = "blackmagic decklink input devices" in legacy_in.lower()
        legacy_out_valid = "blackmagic decklink output devices" in legacy_out.lower()
        inputs = parse_decklink_legacy_devices(legacy_in)
        outputs = parse_decklink_legacy_devices(legacy_out)
    names = []
    for n in inputs + outputs:
        if n not in names:
            names.append(n)
    in_list_ok = modern_src or legacy_in_valid
    out_list_ok = modern_sink or legacy_out_valid
    in_supported = True if in_list_ok else decklink_input_supported()
    out_supported = True if out_list_ok else decklink_output_available()
    detail = []
    for name in names:
        hint_in, hint_out = decklink_caps_from_name(name)
        if in_list_ok:
            can_in = name in inputs
        else:
            can_in = hint_in and in_supported
        if out_list_ok:
            can_out = name in outputs
        else:
            can_out = hint_out and out_supported
        detail.append(_decklink_detail_item(name, can_in, can_out))
    note = ""
    if not detail:
        if not (in_supported or out_supported):
            note = ("이 ffmpeg에 decklink 입력이 없습니다. 덱링크용 ffmpeg"
                    "(Blackmagic Desktop Video 설치 + decklink 포함 빌드)가 필요합니다.")
        else:
            note = "덱링크 장치가 보이지 않습니다. 카드와 드라이버(Desktop Video)를 확인하세요."
    cache.update(at=now, ffmpeg=FFMPEG, detail=[dict(d) for d in detail], note=note)
    try:
        _sync_decklink_registry(detail)
    except Exception:
        pass
    return detail, note


def list_decklink_devices():
    """ffmpeg decklink 장치 이름 목록(입력·출력 합침). 없으면 빈 목록 + 사유."""
    detail, note = decklink_devices_detail()
    return [d["name"] for d in detail], note


_DECKLINK_ENV = {"at": 0.0, "ffmpeg": "", "data": None}
_DECKLINK_ENV_TTL = 15.0


def decklink_environment(force=False):
    """현재 FFmpeg 경로와 DeckLink 입출력 지원·장치 인식 상태 (설정 화면 표시용).

    FFmpeg가 decklink를 지원하지 않거나 장치가 없으면 SDI 장비 출력이
    가능한 것처럼 보이지 않도록 state·preview_only 로 명확히 나눈다.
    장치가 없어도 일반 재생·화면 미리보기는 그대로 동작한다.
    """
    now = time.time()
    cache = _DECKLINK_ENV
    cached_data = cache["data"]
    ttl = (_DECKLINK_ENV_TTL if (cached_data or {}).get("state") == "ready"
           else DECKLINK_EMPTY_TTL)
    if (not force and cached_data is not None and cache["ffmpeg"] == FFMPEG
            and now - cache["at"] < ttl):
        return dict(cached_data)
    if force:
        # 사용자가 [장치 다시 찾기]를 눌렀다 — SDI 자동 재연결도 다시 시도하게 둔다
        try:
            _po = globals().get("PROGRAM_OUTPUTS")
            if _po is not None:
                _po.reset_auto_retry()
        except Exception:
            pass
    prev_state = (cached_data or {}).get("state")
    detail, note = decklink_devices_detail(force=force)
    in_ok = bool(decklink_input_supported())
    out_ok = bool(decklink_output_available())
    devices = [d["name"] for d in detail]
    outputs = [d["name"] for d in detail if d.get("output")]
    inputs = [d["name"] for d in detail if d.get("input")]
    driver = desktop_video_installed()
    ff_ok = ffmpeg_status()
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
        "ffmpeg": {"path": FFMPEG, "probe": FFPROBE, "found": ff_ok["ok"],
                   "version": ffmpeg_version_text(),
                   "custom": bool(custom_ffmpeg_path())},
        "input": in_ok, "output": out_ok, "supported": supported,
        "hardware_output": hardware_output, "preview_only": not hardware_output,
        "devices": devices, "inputs": inputs, "outputs": outputs,
        "device_info": detail, "note": note, "driver": driver,
        "state": state, "message": message,
        "checked_at": now, "platform": sys.platform,
    }
    cache.update(at=now, ffmpeg=FFMPEG, data=data)
    if state != prev_state:
        # SDI 상태가 바뀔 때만 한 번 기록한다(없는 카드를 몇 초마다 다시 찾지 않는다)
        try:
            log_event("decklink", f"SDI 상태: {state} — {message}")
        except Exception:
            pass
    return dict(data)


def decklink_auto_roles(detail=None):
    """1포트 UltraStudio 계열처럼 장치가 하나뿐일 때 역할별 자동 배정.

    Duo 2 4포트(이름 끝 (1)~(4))처럼 여러 포트 장치는 예전 기본 배정을 그대로 둔다.
    """
    if detail is None:
        detail, _ = decklink_devices_detail()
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
    if re.search(r"\(\d+\)\s*$", name):
        return False
    detail, _ = decklink_devices_detail()
    for d in detail:
        if d["name"] == name:
            return bool(d.get("full_duplex"))
    return False


def decklink_input_args(device):
    """decklink 입력 인자. 풀듀플렉스 장치는 -duplex_mode full 로 연다."""
    args = ["-f", "decklink"]
    if is_full_duplex_device(device):
        args += ["-duplex_mode", "full"]
    return args + ["-i", device]


def decklink_output_tail(device):
    """decklink 출력의 마지막 인자 부분 (-f decklink ... 장치이름)."""
    tail = ["-f", "decklink"]
    if is_full_duplex_device(device):
        tail += ["-duplex_mode", "full"]
    return tail + [device]


_device_report_cache = {"at": 0.0, "data": None}


def device_report(force=False):
    """⚙ 설정 > 장치 점검: ffmpeg·덱링크 입출력·드라이버·포트·GPU를 한 번에 본다.

    네트워크·장치 조회가 무거우므로 30초 동안 결과를 재사용한다.
    """
    if not force and _device_report_cache["data"] \
            and time.time() - _device_report_cache["at"] < 30:
        return _device_report_cache["data"]
    settings = load_settings()
    detail, device_note = decklink_devices_detail(force=True)
    devices = [d["name"] for d in detail]
    auto_roles = decklink_auto_roles(detail)
    out_ok = decklink_output_available()
    in_ok = decklink_input_supported()
    driver = desktop_video_installed()
    custom = custom_ffmpeg_path()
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
    port_problem = validate_ports(settings)
    if port_problem:
        problems.append(port_problem)
    problems.extend(port_warnings(settings))
    pgm_dev = role_device(settings, "pgm_out") or settings.get("port_play_out", "")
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
        "ffmpeg": {"path": FFMPEG, "custom": bool(custom),
                   "version": ffmpeg_version_text()},
        "decklink": {"input": in_ok, "output": out_ok,
                     "devices": devices, "note": device_note,
                     "driver": driver, "device_info": detail,
                     "auto_roles": auto_roles,
                     "full_duplex": bool(auto_roles.get("full_duplex"))},
        "environment": decklink_environment(force=force),
        "ndi": {"supported": False,
                "note": ("NDI(libndi_newtek)는 FFmpeg 4.2(2019년)에서 완전히 "
                         "제거되어 어떤 최신 빌드에도 없습니다. NDI 입력이 "
                         "필요하면 NDI→SDI 변환기를 쓰거나 별도 프로그램을 "
                         "이용해야 합니다."),
                "available": ndi_available()},
        "ports": {**ports, "decklink_ports": normalize_decklink_ports(settings)},
        "gpu": detect_gpu(),
        "problems": problems,
        "notes": notes,
        "checked_at": time.time(),
    }
    _device_report_cache.update(at=time.time(), data=data)
    return data


_decklink_out_cache = None


def decklink_output_available():
    """ffmpeg에 decklink 출력(muxer)이 있는지 확인한다 (결과 캐시)."""
    global _decklink_out_cache
    if _decklink_out_cache is None:
        try:
            r = _run_hidden([FFMPEG, "-hide_banner", "-muxers"],
                               capture_output=True, text=True, timeout=20)
            _decklink_out_cache = bool(
                re.search(r"^\s*\S+\s+decklink\s", r.stdout, re.M))
        except Exception:
            _decklink_out_cache = False
    return _decklink_out_cache


def _decklink_cached_output_names():
    """캐시된 DeckLink 출력 장치 이름만 돌려준다 (없으면 None, 새로 조사 안 함)."""
    cache = globals().get("_DECKLINK_DETAIL_CACHE") or {}
    detail = cache.get("detail")
    if detail is None:
        return None
    return {d.get("name") for d in detail if d.get("output")}


_ndi_cache = None


def ndi_available():
    """ffmpeg 빌드에 libndi_newtek 입력이 있는지 확인한다 (결과 캐시)."""
    global _ndi_cache
    if _ndi_cache is None:
        try:
            r = _run_hidden([FFMPEG, "-hide_banner", "-formats"],
                               capture_output=True, text=True, timeout=20)
            _ndi_cache = "libndi_newtek" in (r.stdout + r.stderr)
        except Exception:
            _ndi_cache = False
    return _ndi_cache


NDI_UNAVAILABLE_MSG = ("이 ffmpeg에 NDI(libndi) 입력이 없습니다. "
                       "libndi가 포함된 ffmpeg 빌드와 NDI Tools/런타임이 필요합니다.")


def list_ndi_sources():
    """NDI 소스 목록. libndi가 없으면 빈 목록 + 안내."""
    if not ndi_available():
        return [], NDI_UNAVAILABLE_MSG
    try:
        r = _run_hidden(
            [FFMPEG, "-hide_banner", "-f", "libndi_newtek",
             "-find_sources", "1", "-i", "dummy"],
            capture_output=True, text=True, timeout=20)
        text = r.stderr + r.stdout
    except Exception as e:
        return [], f"NDI 소스 조회 실패: {e}"
    sources = []
    for line in text.splitlines():
        m = re.search(r"'([^']+\([^']+\))'", line)
        if m and m.group(1) not in sources:
            sources.append(m.group(1))
    if not sources:
        return [], "보이는 NDI 소스가 없습니다. 같은 네트워크에서 NDI 송출이 켜져 있는지 확인하세요."
    return sources, ""


from app2.media_args import (  # noqa: E402
    SOURCE_KINDS,
    URL_SCHEMES,
    source_input_args,
    RESOLUTIONS,
    GPU_ENCODERS,
    GPU_ENCODERS_H265,
    CODEC_VIDEO_MBPS,
    CODEC_AUDIO_MBPS,
    NVENC_LIMIT_HINTS,
    encoder_limit_error,
    h264_encoder_args,
    AUDIO_TRACK_MODES,
    audio_filter_chain,
    stream_cmd,
    clean_trim,
    AUDIO_RATE,
    AUDIO_DELAY_LIMIT_MS,
    AUDIO_BYTES_PER_SAMPLE,
    LIVE_SOURCES,
    clamp_audio_delay_ms,
    current_audio_delay_ms,
    is_live_item,
    PROGRAM_STANDARDS,
    DEFAULT_STANDARD,
    PROGRAM_PREVIEW_W,
    PROGRAM_PREVIEW_H,
    BLACK_YUV,
    INTERLACED_FIELD_ORDERS,
    BFF_FIELD_ORDERS,
    parse_frame_rate,
    is_interlaced_info,
    is_interlaced_passthrough,
    should_deinterlace_source,
    program_standard,
    program_frame_bytes,
    program_samples,
    audio_samples_to_send,
    audio_peak_dbfs,
    silence,
    audio_peak,
    crossfade_audio,
    _black_frame,
    program_still,
)





# 코덱·해상도별 영상 비트레이트(Mbps). 녹화 인코딩과 용량 계산이 같은 값을 쓴다.






DISK_BLOCK_BYTES = 200 * 1024 * 1024        # 이보다 적으면 녹화를 시작하지 않는다
DISK_WARN_BYTES = 2 * 1024 * 1024 * 1024    # 이보다 적으면 경고만 하고 시작한다


def disk_guard(codec, resolution, folder):
    """녹화 시작 전 저장 공간 점검. (막을 사유, 경고 문구) 반환.

    막을 사유가 있으면 시작하지 않고, 경고만 있으면 시작하되 화면에 알린다.
    """
    cap = record_capacity(codec, resolution, folder)
    free = cap.get("disk_free") or 0
    if not free:
        return "", ""          # 디스크 정보를 못 읽으면 막지 않는다 (녹화가 우선)
    if free < DISK_BLOCK_BYTES:
        return (f"저장 공간이 부족합니다 (남은 {free / 1e9:.1f}GB). "
                "공간을 비우거나 다른 저장 장치를 고른 뒤 다시 시작하세요."), ""
    if free < DISK_WARN_BYTES:
        bps = (cap.get("total_mbps") or 25.192) * 1e6 / 8 * 2
        minutes = int(free / bps / 60) if bps else 0
        return "", (f"저장 공간이 얼마 남지 않았습니다 (남은 {free / 1e9:.1f}GB, "
                    f"2채널 기준 약 {minutes}분). 녹화 도중 공간이 차면 멈춥니다.")
    return "", ""


def record_capacity(codec, resolution, folder):
    """선택한 코덱·해상도의 시간당 용량과 저장 폴더 기준 녹화 가능 시간."""
    codec = codec if codec in CODEC_VIDEO_MBPS else "h264"
    resolution = resolution if resolution in RESOLUTIONS else "hd"
    video_mbps = CODEC_VIDEO_MBPS[codec][resolution]
    audio_mbps = CODEC_AUDIO_MBPS[codec]
    total_mbps = video_mbps + audio_mbps
    bytes_per_hour = total_mbps * 1_000_000 / 8 * 3600
    folder_p = Path(folder or "recordings").expanduser()
    if not folder_p.is_absolute():
        folder_p = APP_DATA / folder_p
    # 폴더가 아직 없으면 가장 가까운 기존 상위 폴더의 디스크로 계산
    probe_p = folder_p
    while not probe_p.exists() and probe_p.parent != probe_p:
        probe_p = probe_p.parent
    try:
        usage = shutil.disk_usage(probe_p)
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
_gpu_cache = None


def detect_gpu():
    """ffmpeg 인코더 목록에서 GPU 가속 가능 여부를 감지한다."""
    global _gpu_cache
    if _gpu_cache is not None:
        return _gpu_cache
    try:
        r = _run_hidden([FFMPEG, "-hide_banner", "-encoders"],
                           capture_output=True, text=True, timeout=20)
        text = r.stdout + r.stderr
    except Exception:
        text = ""
    def _test(enc):
        if enc not in text:
            return False
        # 목록에 있어도 실제 GPU가 없으면 실패하므로 짧게 시험 인코딩
        try:
            r = _run_hidden(
                [FFMPEG, "-hide_banner", "-loglevel", "error", "-f", "lavfi",
                 "-i", "testsrc2=size=640x360:rate=30", "-t", "0.2",
                 "-c:v", enc, "-pix_fmt", "yuv420p", "-f", "null", "-"],
                capture_output=True, text=True, timeout=25)
            return r.returncode == 0
        except Exception:
            return False
    if sys.platform == "darwin":
        # 맥은 하드웨어 인코더가 VideoToolbox 하나뿐이다 (NVENC·QSV 시험은 건너뜀)
        found = {k: (_test(v) if k == "videotoolbox" else False)
                 for k, v in GPU_ENCODERS.items()}
    else:
        found = {k: _test(v) for k, v in GPU_ENCODERS.items()}
    found_h265 = {k: (_test(GPU_ENCODERS_H265[k]) if found.get(k) else False)
                  for k in GPU_ENCODERS}
    # 플랫폼 기본값: 맥은 VideoToolbox > libx264 폴백, 그 외는 NVENC > QuickSync 순
    order = gpu_auto_order(sys.platform)
    auto = next((k for k in order if found.get(k)), "cpu")
    _gpu_cache = {"available": found, "available_h265": found_h265,
                  "auto": auto}
    return _gpu_cache


def gpu_auto_order(platform=None):
    """GPU 인코더 자동 우선순위. 맥은 h264_videotoolbox 우선 → libx264 폴백,
    윈도우·리눅스는 기존처럼 NVENC > QuickSync > VideoToolbox."""
    plat = platform or sys.platform
    if plat == "darwin":
        return ["videotoolbox"]
    return ["nvenc", "qsv", "videotoolbox"]




def list_storage_devices():
    """녹화 저장 장치 목록: 내장 디스크 + 외장 하드/SSD.

    윈도우는 드라이브 문자, 맥은 /Volumes, 리눅스는 /media·/mnt 마운트를
    찾는다. 같은 장치(st_dev)는 한 번만 보여준다.
    """
    cands = []  # (경로, 이름)
    if os.name == "nt":
        import string
        for letter in string.ascii_uppercase:
            root = f"{letter}:\\"
            if os.path.exists(root):
                cands.append((root, f"{letter}: 드라이브"))
    elif sys.platform == "darwin":
        cands.append(("/", "내장 디스크"))
        vols = Path("/Volumes")
        if vols.is_dir():
            for v in sorted(vols.iterdir()):
                cands.append((str(v), v.name))
    else:
        cands.append(("/", "내장 디스크"))
        for base in ("/media", "/mnt", "/run/media"):
            bp = Path(base)
            if not bp.is_dir():
                continue
            for v in sorted(bp.rglob("*")):
                if v.is_dir() and len(v.parts) <= len(bp.parts) + 2:
                    cands.append((str(v), v.name))
    devices, seen = [], set()
    for path, label in cands:
        try:
            dev = os.stat(path).st_dev
            usage = shutil.disk_usage(path)
        except OSError:
            continue
        if dev in seen and path != "/":
            continue
        seen.add(dev)
        devices.append({"path": path, "label": label,
                        "free": usage.free, "total": usage.total})
    return devices


from app2.recorder import (  # noqa: E402
    pump_fmp4,
    _unique_recording_outfile,
    _remux_duration_ok,
    Recorder,
    RECORDERS,
    RECORDER,
    FeedBroker,
    FEED_BROKERS,
)
















def load_saved_stream_key():
    try:
        return STREAM_KEY_FILE.read_text(encoding="utf-8").strip()
    except Exception:
        return ""


def save_stream_key(key):
    """스트림 키는 설정 파일에 넣지 않고 별도 파일에 권한 600으로 저장한다."""
    STREAM_KEY_FILE.write_text(key.strip() + "\n", encoding="utf-8")
    try:
        os.chmod(STREAM_KEY_FILE, 0o600)
    except OSError:
        pass


def clear_saved_stream_key():
    try:
        STREAM_KEY_FILE.unlink()
    except OSError:
        pass


def _save_private_json(path, data):
    path.write_text(json.dumps(data), encoding="utf-8")
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def _load_private_json(path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}


def oauth_redirect_uri():
    return f"http://127.0.0.1:{PORT}/oauth/callback"


def oauth_status():
    """자격증명 값은 절대 내보내지 않고 설정 여부만 알린다."""
    client = _load_private_json(OAUTH_CLIENT_FILE)
    token = _load_private_json(OAUTH_TOKEN_FILE)
    return {"has_client": bool(client.get("client_id")
                               and client.get("client_secret")),
            "connected": bool(token.get("refresh_token")
                              or token.get("access_token")),
            "redirect_uri": oauth_redirect_uri()}


_OAUTH_STATES = set()


def oauth_auth_url():
    client = _load_private_json(OAUTH_CLIENT_FILE)
    if not client.get("client_id") or not client.get("client_secret"):
        return ""
    state = secrets.token_urlsafe(24)
    _OAUTH_STATES.add(state)
    q = urllib.parse.urlencode({
        "client_id": client["client_id"],
        "redirect_uri": oauth_redirect_uri(),
        "response_type": "code",
        "scope": OAUTH_SCOPE,
        "access_type": "offline",
        "prompt": "consent",
        "state": state})
    return "https://accounts.google.com/o/oauth2/v2/auth?" + q


def _oauth_token_request(form):
    data = urllib.parse.urlencode(form).encode()
    req = urllib.request.Request(
        "https://oauth2.googleapis.com/token", data=data,
        headers={"Content-Type": "application/x-www-form-urlencoded"})
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.loads(r.read().decode("utf-8"))


def oauth_exchange_code(code):
    client = _load_private_json(OAUTH_CLIENT_FILE)
    token = _oauth_token_request({
        "code": code, "client_id": client.get("client_id", ""),
        "client_secret": client.get("client_secret", ""),
        "redirect_uri": oauth_redirect_uri(),
        "grant_type": "authorization_code"})
    old = _load_private_json(OAUTH_TOKEN_FILE)
    if not token.get("refresh_token") and old.get("refresh_token"):
        token["refresh_token"] = old["refresh_token"]
    _save_private_json(OAUTH_TOKEN_FILE, token)
    return token


def oauth_access_token():
    token = _load_private_json(OAUTH_TOKEN_FILE)
    if token.get("access_token") and token.get("expires_at", 0) > time.time() + 60:
        return token["access_token"]
    if not token.get("refresh_token"):
        return token.get("access_token", "")
    client = _load_private_json(OAUTH_CLIENT_FILE)
    fresh = _oauth_token_request({
        "refresh_token": token["refresh_token"],
        "client_id": client.get("client_id", ""),
        "client_secret": client.get("client_secret", ""),
        "grant_type": "refresh_token"})
    token.update(fresh)
    token["expires_at"] = time.time() + int(fresh.get("expires_in", 3600))
    _save_private_json(OAUTH_TOKEN_FILE, token)
    return token.get("access_token", "")


def oauth_fetch_stream_key():
    """유튜브 liveStreams에서 스트림 키를 가져와 저장한다. 키 값은 반환하지 않는다."""
    access = oauth_access_token()
    if not access:
        return False, "구글 로그인이 필요합니다."
    q = urllib.parse.urlencode(
        {"part": "cdn,snippet,status", "mine": "true"})
    req = urllib.request.Request(
        "https://www.googleapis.com/youtube/v3/liveStreams?" + q,
        headers={"Authorization": "Bearer " + access})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            data = json.loads(r.read().decode("utf-8"))
    except Exception as e:
        return False, f"스트림 키를 가져오지 못했습니다: {e}"
    for item in data.get("items", []):
        key = (item.get("cdn", {}).get("ingestionInfo", {})
               .get("streamName", "")).strip()
        if key:
            save_stream_key(key)
            return True, "유튜브 스트림 키를 가져와 저장했습니다. (••••••••)"
    return False, ("유튜브 채널에 스트림이 없습니다. 유튜브 스튜디오에서 "
                   "라이브 스트림을 먼저 만들어 주세요.")


class StreamManager:
    """OBS처럼 녹화 중인 채널 신호를 나눠 유튜브로 RTMP 송출한다.

    입력을 다시 열지 않고 녹화 파이프라인 피드(FeedBroker)를 받아
    GPU 가속 H.264로 인코딩해 보낸다. 녹화 파일 인코딩과 분리돼 있어
    송출을 켜고 꺼도 녹화는 끊기지 않는다.
    스트림 키는 메모리에만 두고 상태·오류 메시지에 절대 내보내지 않는다.
    """

    def __init__(self):
        self.proc = None
        self.channel = 0
        self.bitrate_kbps = 6000
        self.started = 0.0
        self.error = ""
        self._key = ""
        self._starting = False
        self.lock = threading.Lock()

    def status(self):
        with self.lock:
            running = self.proc is not None and self.proc.poll() is None
            return {"streaming": running,
                    "channel": self.channel if running else 0,
                    "elapsed": (time.time() - self.started) if running else 0,
                    "bitrate_kbps": self.bitrate_kbps,
                    "has_saved_key": bool(load_saved_stream_key()),
                    "oauth": oauth_status(),
                    "error": self.error}

    def _sanitize(self, text):
        text = mask_secrets(text or "")
        if self._key:
            text = text.replace(self._key, "***")
        return text

    def start(self, channel, stream_key="", save_key=False,
              bitrate_kbps=6000, gpu="auto"):
        """송출을 시작한다.

        lock을 잡은 채 기다리지 않는다. 예전에는 1초 자는 동안 lock을 쥐고
        있어서 그 사이 상태 조회가 막히고, 실패 사유도 늘 비어 있었다.
        """
        with self.lock:
            if self.proc is not None and self.proc.poll() is None:
                return False, f"이미 채널 {self.channel} 송출 중입니다."
            if self._starting:
                return False, "송출을 시작하는 중입니다. 잠시 뒤 다시 눌러 주세요."
            self._starting = True
            self.error = ""
        try:
            ok, msg = self._start(channel, stream_key, save_key,
                                  bitrate_kbps, gpu)
        finally:
            with self.lock:
                self._starting = False
        return ok, msg

    def _start(self, channel, stream_key, save_key, bitrate_kbps, gpu):
        try:
            bitrate_kbps = int(bitrate_kbps)
        except (TypeError, ValueError):
            bitrate_kbps = 6000
        if channel not in RECORDERS:
            return False, "채널은 1 또는 2입니다."
        if bitrate_kbps not in STREAM_BITRATES_KBPS:
            return False, "송출 비트레이트를 목록에서 골라 주세요."
        rec = RECORDERS[channel]
        if not rec.status()["recording"]:
            return False, (f"채널 {channel} 녹화를 먼저 시작하세요. "
                           "녹화 중인 신호를 나눠 송출합니다.")
        if not rec.monitor_feed:
            return False, "송출 피드가 없습니다. 녹화를 다시 시작해 주세요."
        key = (stream_key or "").strip() or load_saved_stream_key()
        if not key:
            return False, "유튜브 스트림 키를 넣어 주세요."
        register_secret(key)     # 로그·화면에 키가 남지 않게
        if save_key:
            save_stream_key(key)
        else:
            clear_saved_stream_key()
        venc, _used = h264_encoder_args(
            gpu, f"{bitrate_kbps}k", realtime=True)
        src = ["-fflags", "nobuffer", "-flags", "low_delay",
               "-probesize", "1000000", "-analyzeduration", "1000000",
               "-i", f"tcp://127.0.0.1:{MONITOR_OUT_BASE + channel}"]
        base = STREAM_RTMP_BASE.strip()
        if base == "null":
            dest = ["-f", "null", "-"]          # 시험용 널 출력
        elif base.startswith("file:"):
            dest = ["-f", "flv", base[5:]]       # 시험용 파일 출력
        else:
            dest = ["-f", "flv", "-flvflags", "no_duration_filesize",
                    base.rstrip("/") + "/" + key]
        cmd = [FFMPEG, "-hide_banner", "-loglevel", "error", *src,
               *venc, "-g", "60", "-keyint_min", "60",
               "-sc_threshold", "0",
               "-c:a", "aac", "-b:a", "160k", "-ar", "48000", "-ac", "2",
               *dest]
        try:
            proc = _popen_hidden(cmd, stdin=subprocess.PIPE,
                                    stdout=subprocess.DEVNULL,
                                    stderr=subprocess.PIPE)
        except Exception as e:
            return False, f"ffmpeg 실행 실패: {e}"
        with self.lock:
            self.proc = proc
            self.channel = channel
            self.bitrate_kbps = bitrate_kbps
            self.started = time.time()
            self._key = key
            self.error = ""
        threading.Thread(target=self._watch, args=(proc,),
                         daemon=True).start()
        # lock 없이 바로 죽었는지 확인한다 (실패 사유를 읽을 시간을 준다)
        end = time.time() + 1.2
        while time.time() < end and proc.poll() is None:
            time.sleep(0.05)
        if proc.poll() is not None:
            with self.lock:
                err = self._sanitize(self.error).strip().splitlines()
                self.proc = None
                self.channel = 0
                self._key = ""
            return False, ("송출 시작 실패: "
                           + (err[-1] if err else
                              "스트림 키와 인터넷 연결을 확인하세요."))
        return True, f"채널 {channel} 유튜브 송출을 시작했습니다."

    def stop(self, reason=""):
        with self.lock:
            proc, self.proc = self.proc, None
            channel, self.channel = self.channel, 0
            self._key = ""
        if proc is None or proc.poll() is not None:
            return False, "송출 중이 아닙니다."
        # lock 없이 기다린다 (상태 조회가 막히지 않게)
        try:
            proc.stdin.write(b"q")
            proc.stdin.flush()
            proc.wait(timeout=8)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
        return True, reason or f"채널 {channel} 송출을 멈췄습니다."

    def on_record_stop(self, channel):
        st = self.status()
        if st["streaming"] and st["channel"] == channel:
            return self.stop(f"채널 {channel} 녹화가 끝나 송출도 멈췄습니다.")
        return False, ""

    def _watch(self, proc):
        tail = []
        try:
            for line in proc.stderr:
                tail.append(self._sanitize(
                    line.decode("utf-8", "replace")).rstrip())
                tail = tail[-10:]
        except Exception:
            pass
        with self.lock:
            if tail and self.proc is proc:
                self.error = "\n".join(tail)
        if tail:
            log_event("stream", "\n".join(tail[-3:]))


STREAMER = StreamManager()









# ==========================================================================
# 2단계: SDI 출력 재설계 — 서버가 재생 상태를 소유하고, 덱링크 프로세스는
#        세션 내내 살아 있게 해서 클립을 바꿔도 신호가 끊기지 않게 한다.
#
#   ProgramPlayer (타임라인·시계) → ProgramBus (프레임 배포)
#        ├→ ProgramOut  : 상시 ffmpeg → 1번 SDI (프로그램)
#        ├→ ProgramFeed : H.264 960x540(CPU) → 브라우저 미리보기
#        └→ MonitorOut  : 상시 ffmpeg → 2번 SDI (프로그램/CH1/CH2 전환)
#   클립 디코더 A/B 는 다음 클립을 미리 받아 두어 전환 때 검은 화면이 없다.
# ==========================================================================

# v2.3.12: 오디오 딜레이 수동 보정(±ms)·립싱크 계측
_LIVE_AUDIO_DELAY_MS = 0        # load_settings()/save_settings()가 갱신하는 현재 설정값
# 하이퍼덱 1은 PC로 복사하지 않고 2번 SDI 입력(덱링크)을 그대로 받아 쓴다.






# 방송 표준: 해상도·프레임레이트·필드 순서를 한 곳에서 정한다.
# 필드 표시 순서가 아래쪽 먼저(BFF)인 경우. tb/bb 둘 다 BFF로 본다.




























_STILL_CACHE = {"key": None, "data": b""}




_STILL_CACHE_LOCK = threading.Lock()


def _close_conn(obj):
    """소켓을 확실히 닫는다 (FIN을 먼저 보낸다).

    close()만 하면 다른 스레드가 recv로 붙잡고 있어 커널이 FIN을 보내지 않고,
    ffmpeg는 입력이 끝난 것을 몰라 스스로 종료하지 못한다(그래서 강제 종료되고
    파일이 마감되지 않았다). shutdown으로 먼저 끊어야 EOF가 전달된다.
    """
    if obj is None:
        return
    try:
        obj.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass
    try:
        obj.close()
    except OSError:
        pass


def _listen_local():
    """127.0.0.1 전용 임시 포트. (소켓, 포트) 반환 — 포트 충돌이 없다."""
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.bind(("127.0.0.1", 0))
    s.listen(1)
    s.settimeout(10)
    return s, s.getsockname()[1]


from app2.program_bus import (  # noqa: E402
    ProgramBus,
    RawDecoder,
    clip_decoder_args,
    _decoder_audio_stats,
)








from app2.program_player import (  # noqa: E402
    ProgramPlayer,
    PROGRAM_BLACK,
    fmt_seconds,
    put_paired,
)









from app2.program_out import (  # noqa: E402
    ProgramOut,
    _PREVIEW_ENCODERS,
    _PREVIEW_ENCODERS_MACOS,
    preview_encoder_order,
    ffmpeg_encoder_names,
    preview_encoder_args,
    ProgramFeed,
    MonitorOut,
    PassthroughOut,
    WATCHDOG_TICK,
    WATCHDOG_STABLE_SECONDS,
    WATCHDOG_MAX_BACKOFF,
    WATCHDOG_MAX_FAILS,
    _is_hardware_output_device,
    ProgramOutputs,
)


# 맥: h264_videotoolbox 우선 → libx264 폴백 (배포용 ffmpeg가 libx264 없이
# videotoolbox만 있는 빌드여도 미리보기가 돕는다)
_ENCODER_NAMES = None
_PREVIEW_ENCODER_CHOICE = None















# SDI 자동 재연결 정책 (v2.3.1)






PROGRAM = ProgramPlayer()
PROGRAM_OUT = ProgramOut(PROGRAM.bus, "PGM", "port_pgm_out")
PROGRAM_OUT.was_running = False
PVW_OUT = ProgramOut(PROGRAM.pvw_bus, "PVW", "port_pvw_out", silent=True)
PVW_OUT.was_running = False
PROGRAM_FEED = ProgramFeed(PROGRAM.bus, "PGM")
PVW_FEED = ProgramFeed(PROGRAM.pvw_bus, "PVW")
MONITOR = MonitorOut()
PASSTHROUGH_OUT = PassthroughOut()
PROGRAM_OUTPUTS = ProgramOutputs()


# --- 엘가토 스트림덱 버튼 (v2.2.4) ---------------------------------------
# 스트림덱 앱의 [시스템 > 웹사이트] 액션에 아래 주소를 넣고
# '백그라운드에서 GET 요청'을 켜면, 버튼 한 번이 명령 하나가 된다.
# 주소에는 이 PC에서만 만든 열쇠(key)가 붙는다: 외부 웹페이지가
# <img src="http://127.0.0.1:8090/api/streamdeck/stop"> 같은 식으로
# 몰래 정지를 거는 일을 막기 위해서다. 열쇠는 사용자 데이터 폴더에
# 보관돼 업데이트해도 스트림덱 설정을 다시 할 필요가 없다.
STREAMDECK_ACTIONS = (
    {"id": "prev", "label": "⏮ 이전 아이템", "hotkey": "Ctrl+Alt+1"},
    {"id": "playpause", "label": "▶ 재생/일시정지", "hotkey": "Ctrl+Alt+2"},
    {"id": "next", "label": "⏭ 다음 아이템", "hotkey": "Ctrl+Alt+3"},
    {"id": "stop", "label": "■ 정지", "hotkey": "Ctrl+Alt+4"},
    {"id": "next-standby", "label": "⏸ 다음 아이템 스탠바이", "hotkey": "Ctrl+Alt+5"},
    {"id": "take", "label": "⇄ TAKE", "hotkey": "Ctrl+Alt+6"},
    {"id": "manual-hold", "label": "✋ 수동 넘김 ON/OFF", "hotkey": "Ctrl+Alt+7"},
    {"id": "standby", "label": "⏸ 스탠바이 ON/OFF", "hotkey": "Ctrl+Alt+8"},
)
_STREAMDECK_IDS = {a["id"] for a in STREAMDECK_ACTIONS}
_sd_queue = []        # [(action, time.monotonic())] — 오래된 명령은 poll 에서 버린다
_sd_lock = threading.Lock()
_sd_token_cache = ""
SD_COMMAND_TTL = 2.0  # 화면이 가져가지 않은 스트림덱 명령이 유효한 시간(초)


def streamdeck_token():
    """스트림덱 주소에 붙는 열쇠. 없으면 만들어 사용자 폴더에 보관한다."""
    global _sd_token_cache
    env = os.environ.get("PLAYRECODER_STREAMDECK_TOKEN", "").strip()
    if env:
        return env
    if _sd_token_cache:
        return _sd_token_cache
    f = DATA_DIR / "streamdeck_token.txt"
    try:
        tok = f.read_text(encoding="utf-8").strip()
    except Exception:
        tok = ""
    if len(tok) < 16:
        tok = secrets.token_urlsafe(18)
        try:
            DATA_DIR.mkdir(parents=True, exist_ok=True)
            f.write_text(tok, encoding="utf-8")
            try:
                os.chmod(f, 0o600)
            except OSError:
                pass
        except Exception:
            pass
    _sd_token_cache = tok
    register_secret(tok)
    return tok


def streamdeck_info():
    tok = streamdeck_token()
    return {"ok": True, "actions": [
        {**a, "url": f"http://127.0.0.1:{PORT}/api/streamdeck/{a['id']}?key={tok}"}
        for a in STREAMDECK_ACTIONS]}


def streamdeck_poll(now=None):
    """화면 창이 가져갈 대기 명령. 가져간 것은 비운다 (한 번만 실행).

    v2.4.2: 밀려 있던 명령이 한참 뒤에 실행되지 않도록 SD_COMMAND_TTL(2초)을
    지난 명령은 버린다.
    """
    now = time.monotonic() if now is None else now
    with _sd_lock:
        fresh = [a for a, ts in _sd_queue if now - ts <= SD_COMMAND_TTL]
        dropped = len(_sd_queue) - len(fresh)
        _sd_queue.clear()
    out = {"ok": True, "actions": fresh}
    if dropped:
        out["dropped"] = dropped
    return out


def streamdeck_command(action, key):
    """스트림덱 버튼 하나를 실행한다.

    송출 중이면 서버가 바로 실행한다 (화면이 닫혀 있어도 PGM은 동작).
    송출이 꺼진 로컬 재생과, 선택 항목을 아는 화면이 필요한 스탠바이는
    화면 창 대기열에 넣어 화면 버튼과 똑같이 실행한다.
    """
    action = str(action or "").strip().lower()
    if action not in _STREAMDECK_IDS:
        return {"ok": False, "status": 404, "message": "알 수 없는 스트림덱 명령입니다."}
    if not secrets.compare_digest(str(key or ""), streamdeck_token()):
        return {"ok": False, "status": 403, "message": "스트림덱 열쇠가 맞지 않습니다. "
                                        "설정 탭에서 주소를 다시 복사해 주세요."}
    label = next(a["label"] for a in STREAMDECK_ACTIONS if a["id"] == action)
    if action != "standby" and PROGRAM_OUT.running:
        return COMMAND_GATE.execute(
            "streamdeck:" + action,
            lambda: _streamdeck_direct(action, label))
    # v2.4.2: 화면 창이 실행해야 하는 명령은 활성 화면이 없으면 거부한다
    # (열려 있는 화면이 없으면 대기열에 쌓인 채 아무 일도 일어나지 않는다).
    if not ui_session_active():
        return {"ok": False, "status": 409, "action": action, "queued": False,
                "message": "화면이 열려 있지 않아 실행할 수 없습니다. "
                           "Play-Recoder 화면을 연 뒤 다시 눌러 주세요."}
    with _sd_lock:
        _sd_queue.append((action, time.monotonic()))
    return {"ok": True, "action": action, "queued": True,
            "message": f"스트림덱: {label}"}


def _streamdeck_direct(action, label):
    if True:
        try:
            if action == "playpause":
                with PROGRAM.lock:
                    playing = PROGRAM.mode == "play"
                ok, msg = PROGRAM.pause() if playing else PROGRAM.play()
            elif action == "next-standby":
                ok, msg = PROGRAM.manual_advance()
            elif action == "take":
                ok, msg = PROGRAM.take()
            elif action == "stop":
                ok, msg = PROGRAM.stop()
            elif action == "prev":
                ok, msg = PROGRAM.prev()
            elif action == "next":
                # 화면 경로(btnSkip 클릭)와 같은 동작: PVW를 TAKE한다
                ok, msg = PROGRAM.skip("pgm")
            elif action == "manual-hold":
                ok, msg = PROGRAM.set_manual_hold(
                    not PROGRAM._manual_hold_enabled())
            else:
                ok, msg = False, "알 수 없는 스트림덱 명령입니다."
        except Exception as e:
            ok, msg = False, f"스트림덱 명령 실패: {e}"
        return {"ok": ok, "message": msg, "action": action, "queued": False}


# --- v2.3.4 방송 상태·명령 중앙 관리 --------------------------------------
class BroadcastCommandGate:
    """방송 명령을 한 줄로 세워 실행한다 (중복·동시 실행·순서 역전 방지).

    - 같은 스레드의 중첩 호출(스탠바이→PGM 출력 시작)은 그대로 통과한다.
    - 다른 스레드의 명령은 앞 명령이 끝날 때까지 기다린다 → ON/OFF가
      동시에 실행되거나 늦은 응답이 최신 상태를 덮는 일이 없다.
    - 세대 번호(seq)는 명령마다 올라가 UI가 낡은 응답을 버릴 수 있다.
    """

    def __init__(self):
        self._lock = threading.RLock()
        self._seq = 0
        self._active = ""
        self._last = ""
        self._last_ok = None

    def execute(self, name, fn):
        with self._lock:
            outer = not self._active
            if outer:
                self._seq += 1
                self._active = str(name or "")
            try:
                result = fn()
            except Exception:
                if outer:
                    self._last, self._last_ok = self._active, False
                    self._active = ""
                raise
            if outer:
                ok = result[0] if isinstance(result, tuple) and result else None
                self._last, self._last_ok = self._active, ok
                self._active = ""
            return result

    def status(self):
        # v2.3.5: 잠금을 잡지 않는다. 상태 조회가 이 잠금을 기다리면
        # PROGRAM.lock을 잡은 채 게이트를 기다리고, 명령 스레드는
        # 게이트를 잡은 채 PROGRAM.lock을 기다려 교착(스탠바이 멈춤)이 된다.
        active = self._active
        return {"seq": self._seq, "active": active,
                "busy": bool(active), "last": self._last,
                "last_ok": self._last_ok}


COMMAND_GATE = BroadcastCommandGate()


def broadcast_state():
    """서버 실제 객체에서 읽은 방송 상태 한 벌 (UI 표시의 기준).

    playback/standby/pgm/pvw/passthrough/audio/decklink를 서로 독립된
    값으로 돌려준다. UI는 이 값을 그대로 표시하고 자기 추측으로
    출력 중이라고 표시하지 않는다.
    """
    with PROGRAM.lock:
        mode = PROGRAM.mode
        current = PROGRAM.current
    pgm = PROGRAM_OUT.status()
    pvw = PVW_OUT.status()
    passthrough = PASSTHROUGH_OUT.status()
    # 오디오 소유자는 하나만: PGM 출력이 살아 있으면 PGM, 아니면 미리보기.
    if mode != "play":
        audio_owner = "none"
    elif pgm["running"]:
        audio_owner = "pgm"
    else:
        audio_owner = "preview"
    return {
        "playback_state": mode,
        "standby_state": "on" if mode == "standby" else "off",
        "standby_index": current if mode == "standby" else -1,
        "pgm_state": ("black" if pgm.get("black_mode") and pgm["running"]
                      else "on" if pgm["running"] else "off"),
        "pvw_state": "on" if pvw["running"] else "off",
        "passthrough_state": "on" if passthrough["running"] else "off",
        "audio_state": {"owner": audio_owner,
                        "audible": audio_owner != "none",
                        "pgm_silent": mode != "play"},
        "decklink_state": {
            "pgm": {k: pgm.get(k) for k in
                    ("connected", "output_supported", "process_running",
                     "healthy", "frames_flowing", "reconnecting", "error")},
            "pvw": {k: pvw.get(k) for k in
                    ("connected", "output_supported", "process_running",
                     "healthy", "frames_flowing", "reconnecting", "error")},
            "passthrough": {k: passthrough.get(k) for k in
                            ("process_running", "healthy", "reconnecting",
                             "error")},
        },
        "command": COMMAND_GATE.status(),
    }


def _output_device_or_preview(settings, role, fallback_key=""):
    """설정 장치·ffmpeg 지원·인식 여부를 보고 실제 장치 또는 미리보기로 정한다."""
    dev = role_device(settings, role) or (
        settings.get(fallback_key, "") if fallback_key else "")
    detail, _note = decklink_devices_detail()
    out_supported = decklink_output_available()
    out_names = [d["name"] for d in detail if d.get("output")]
    note = ""
    if dev == "__test__":
        pass
    elif not dev:
        if detail and not out_names:
            note = "출력 장치가 없어 SDI 송출 없이 화면 미리보기로 동작합니다."
        elif not out_supported:
            note = "이 ffmpeg에는 DeckLink 출력이 없어 SDI 송출 없이 화면 미리보기로 동작합니다."
        elif not detail:
            note = "DeckLink 장치가 인식되지 않아 SDI 송출 없이 화면 미리보기로 동작합니다."
    elif not out_supported:
        note = "이 ffmpeg에는 DeckLink 출력이 없어 SDI 송출 없이 화면 미리보기로 동작합니다."
        dev = ""
    elif dev not in out_names:
        note = f"설정한 DeckLink 출력 장치({dev})를 찾지 못해 SDI 송출 없이 화면 미리보기로 동작합니다."
        dev = ""
    return dev, note, out_supported, detail, out_names


def _reset_auto_retry(outs):
    fn = getattr(PROGRAM_OUTPUTS, "reset_auto_retry", None)
    if callable(fn):
        fn(outs)


def _ensure_watchdog():
    fn = getattr(PROGRAM_OUTPUTS, "ensure_watchdog", None)
    if callable(fn):
        fn()


def pgm_output_start():
    """PGM 출력만 켠다. PVW·패스스루·재생 상태는 건드리지 않는다."""
    def _run():
        _reset_auto_retry((PROGRAM_OUT,))
        _ensure_watchdog()
        if PROGRAM_OUT.running:
            PROGRAM_OUT.was_running = True
            PROGRAM._cue_pvw_async()
            return True, "PGM 출력 중입니다."
        settings = load_settings()
        pgm_dev, preview_note, _sup, _detail, _names = \
            _output_device_or_preview(settings, "pgm_out", "port_play_out")
        if preview_note:
            preview_note = preview_note.replace("화면 미리보기로",
                                                "화면 미리보기(PGM)로")
        ok, msg = PROGRAM_OUT.start(pgm_dev)
        if not ok and pgm_dev:
            fail_msg = msg
            ok2, msg2 = PROGRAM_OUT.start("")
            if ok2:
                ok, msg = ok2, msg2
                preview_note = (f"SDI 출력을 시작하지 못해({fail_msg}) "
                                "SDI 송출 없이 화면 미리보기(PGM)로 동작합니다.")
        if ok:
            PROGRAM_OUT.was_running = True
            PROGRAM_OUT.black_mode = False
            PROGRAM.start_clock()
            # v2.3.6: 출력이 켜진 뒤 PVW 다음 항목을 세운다. 스탠바이를
            # 먼저 하면 출력 꺼짐 상태라 PVW 준비가 건너뛰어져 대기가 없었다.
            PROGRAM._cue_pvw_async()
            if preview_note:
                msg += " · " + preview_note
        return ok, msg
    return COMMAND_GATE.execute("pgm_output_start", _run)


def pgm_output_stop(mode="disable"):
    """PGM 출력만 끈다. PVW·패스스루는 계속 작동한다.

    mode="disable": DeckLink 출력 자체를 중지한다(신호 없음, 기본).
    mode="black": SDI 연결은 유지하고 검은 화면+무음을 송출한다.
    """
    def _run():
        if mode == "black":
            PROGRAM.stop()          # PGM 버스 = 블랙+무음, PVW 대기는 유지
            if not PROGRAM_OUT.running:
                ok, msg = pgm_output_start()
                if not ok:
                    return ok, msg
            PROGRAM_OUT.black_mode = True
            PROGRAM.start_clock()
            return True, "PGM 블랙 송출 중입니다 (SDI 연결 유지)."
        PROGRAM_OUT.was_running = False
        PROGRAM_OUT.reconnecting = False
        PROGRAM_OUT.black_mode = False
        return PROGRAM_OUT.stop()
    return COMMAND_GATE.execute("pgm_output_stop", _run)


def pvw_output_start():
    """PVW 출력만 켠다. PGM·패스스루는 건드리지 않는다."""
    def _run():
        _reset_auto_retry((PVW_OUT,))
        _ensure_watchdog()
        if PVW_OUT.running:
            PVW_OUT.was_running = True
            return True, "PVW 출력 중입니다."
        settings = load_settings()
        pvw_dev = role_device(settings, "pvw_out")
        if not pvw_dev:
            return False, "PVW 출력 포트가 배정되지 않았습니다."
        _dev, _note, out_supported, detail, out_names = \
            _output_device_or_preview(settings, "pvw_out")
        if pvw_dev != "__test__" and (not out_supported
                                      or (detail and pvw_dev not in out_names)):
            return False, "PVW 출력 장치를 찾지 못했습니다."
        ok, msg = PVW_OUT.start(pvw_dev)
        PVW_OUT.was_running = ok
        if ok:
            PROGRAM.start_clock()
            PROGRAM._cue_pvw_async(force=True)
        return ok, msg
    return COMMAND_GATE.execute("pvw_output_start", _run)


def pvw_output_stop():
    """PVW 출력만 끈다. PGM 재생·출력에 영향을 주지 않는다."""
    def _run():
        PVW_OUT.was_running = False
        PVW_OUT.reconnecting = False
        return PVW_OUT.stop()
    return COMMAND_GATE.execute("pvw_output_stop", _run)


def passthrough_output_start():
    """패스스루 출력만 켠다. PGM 재생에 영향을 주지 않는다."""
    def _run():
        _reset_auto_retry((PASSTHROUGH_OUT,))
        _ensure_watchdog()
        if PASSTHROUGH_OUT.running:
            PASSTHROUGH_OUT.was_running = True
            return True, "패스스루 출력 중입니다."
        settings = load_settings()
        pass_dev = role_device(settings, "passthrough_out")
        pass_in = role_device(settings, "rec_in")
        if not pass_dev or not pass_in:
            return False, "하이퍼덱 입력 또는 패스스루 출력 포트가 비어 있습니다."
        if not (decklink_output_available()
                or "__test__" in (pass_dev, pass_in)):
            return False, "이 ffmpeg에는 DeckLink 출력이 없습니다."
        ok, msg = PASSTHROUGH_OUT.start(pass_in, pass_dev)
        PASSTHROUGH_OUT.was_running = ok
        return ok, msg
    return COMMAND_GATE.execute("passthrough_output_start", _run)


def passthrough_output_stop():
    """패스스루 출력만 끈다. PGM 재생에 영향을 주지 않는다."""
    def _run():
        PASSTHROUGH_OUT.was_running = False
        PASSTHROUGH_OUT.reconnecting = False
        return PASSTHROUGH_OUT.stop()
    return COMMAND_GATE.execute("passthrough_output_stop", _run)


def program_onair(on=True):
    """전체 출력 켜기/끄기 (옛 /api/output/start·stop 호환).

    v2.3.4: 개별 출력은 pgm/pvw/passthrough_output_start/stop으로
    독립 제어하고, 이 함수는 '전체' 명령일 때만 모든 출력을 다룬다.
    스탠바이 ON/OFF는 이 함수를 쓰지 않는다.
    """
    def _run():
        if on:
            ok, msg = pgm_output_start()
            if not ok:
                return ok, msg
            settings = load_settings()
            if role_device(settings, "pvw_out"):
                pvw_ok, pvw_msg = pvw_output_start()
                msg += (f" · {role_port(settings, 'pvw_out')}번 PVW 출력도 켰습니다."
                        if pvw_ok else
                        " · PVW 출력은 시작하지 못했습니다: " + pvw_msg)
            if role_device(settings, "passthrough_out") and \
                    role_device(settings, "rec_in"):
                pass_ok, pass_msg = passthrough_output_start()
                msg += " · " + pass_msg if pass_ok else \
                    " · 패스스루 출력은 시작하지 못했습니다: " + pass_msg
            PROGRAM._cue_pvw_async(force=True)
            return ok, msg
        # 전체 종료: 모든 출력 + 재생 엔진 + 미리보기 피드 + 시계
        pvw_output_stop()
        passthrough_output_stop()
        ok, msg = pgm_output_stop("disable")
        st = MONITOR.status()
        if st["running"] and st["source"] == "program":
            MONITOR.stop()
            msg += " · 모니터 출력(프로그램)도 멈췄습니다."
        PROGRAM.stop()
        try:
            PROGRAM_FEED.stop()
            PVW_FEED.stop()
        except Exception:
            pass
        PROGRAM.stop_clock()
        return ok, msg
    return COMMAND_GATE.execute("program_onair", _run)


def standby_on(index=None):
    """스탠바이 ON: PGM 첫 화면 대기 + DeckLink PGM 출력만 켠다.

    PVW·패스스루는 기존 상태를 유지한다. 실제 출력 시작 여부를
    확인해 실패하면 스탠바이를 되돌린다.
    """
    def _run():
        # v2.3.6: 덱링크 출력을 먼저 켜고 그 다음 첫 화면을 댄다.
        # 반대 순서면 스탠바이 시계가 도는 중에 출력 ffmpeg가 떠서
        # 시작 구간 쌍이 깨져 재생 때 송출 립싱크만 어긋났다.
        was_running = PROGRAM_OUT.running
        if not was_running:
            ok2, msg2 = pgm_output_start()
            if not ok2 or not PROGRAM_OUT.running:
                return False, f"스탠바이를 켜지 못했습니다 (덱링크 출력 시작 실패: {msg2})"
        else:
            PROGRAM_OUT.black_mode = False
        ok, msg = PROGRAM.standby(index)
        if not ok:
            if not was_running:
                pgm_output_stop("disable")
            return ok, msg
        if not was_running:
            msg += " · 덱링크 출력 ON"
            if not PROGRAM_OUT.status().get("hardware"):
                msg += " (SDI 장치 없이 화면 미리보기)"
        return True, msg
    return COMMAND_GATE.execute("standby_on", _run)


def standby_off_output():
    """스탠바이 OFF: PGM 출력만 비활성화한다 (블랙 신호도 내보내지 않음).

    PVW·패스스루·미리보기 피드·재생 엔진 전체는 끄지 않는다.
    PGM 미리보기는 블랙 프레임이 계속 게시돼 검게 보인다.
    """
    def _run():
        with PROGRAM.lock:
            if PROGRAM.mode != "standby":
                return False, "스탠바이 상태가 아닙니다."
            item = PROGRAM.current_item()
        ok, _msg = PROGRAM.standby_off()   # PVW 대기 유지, PGM 블랙 게시
        if not ok:
            return ok, _msg
        ok, msg = pgm_output_stop("disable")
        name = (item or {}).get("name", "")
        if not ok:
            return ok, msg
        return True, f"⏸ 스탠바이 OFF: {name} 대기를 취소했습니다 (덱링크 출력 OFF · 미리보기 블랙)."
    return COMMAND_GATE.execute("standby_off", _run)


def cue_pgm(index=None):
    """PGM 대기만 한다. 덱링크 출력 ON/OFF는 건드리지 않는다."""
    def _run():
        ok, msg = PROGRAM.standby(index)
        if ok:
            PROGRAM._cue_pvw_async(force=True)   # 다음 항목을 PVW에 대기
        return ok, msg
    return COMMAND_GATE.execute("cue_pgm", _run)


def output_off():
    """스탠바이 버튼 OFF: 재생 중이어도 정지하고 덱링크 출력을 끈다."""
    def _run():
        with PROGRAM.lock:
            mode = PROGRAM.mode
        if mode == "standby":
            return standby_off_output()
        PROGRAM.stop()
        ok, msg = pgm_output_stop("disable")
        return ok, ("덱링크 출력 OFF" if ok else msg)
    return COMMAND_GATE.execute("standby_off", _run)


# --- v2.3.9: E-VCR(Auto-News) 연동 ------------------------------------------
# Auto-News(뉴스데스크)의 evcr-playlist/1.0 큐시트를 Play-Recoder 플레이리스트로
# 불러온다. 규약 문서: Auto-News docs/EVCR_BRIDGE.md
#   GET  {E-VCR}/api/clips        → { ok, clips:[{id,name,path,duration_s,size}], count }
#   evcr-playlist/1.0             → 슬롯별 지정(evcr_clip) / 빈 슬롯(slot_status=empty)
EVCR_FORMAT = "evcr-playlist/1.0"
EVCR_CLIPS_PORT = int(os.environ.get("PLAYRECODER_EVCR_PORT", "8780"))
CLIP_ID_LEN = 12
_CLIP_PROBE_CACHE = {}
_CLIP_PROBE_LOCK = threading.Lock()
# 플레이리스트 저장·불러오기에서 그대로 보존할 E-VCR 항목 속성
EVCR_ITEM_KEYS = ("title", "note", "empty", "slot_status", "evcr_clip",
                  "evcr_order", "evcr_article_id", "evcr_item_type",
                  "evcr_status", "evcr_duration", "title_match_key",
                  "evcr_requested", "suggest_clip", "evcr_missing_reason")


def clip_id_for(path):
    """클립 ID — 파일 경로로 정해지는 안정적인 해시(같은 파일이면 언제나 같은 ID)."""
    key = os.path.normcase(os.path.abspath(str(path)))
    return "cl_" + hashlib.sha1(key.encode("utf-8")).hexdigest()[:CLIP_ID_LEN]


def clip_library_dirs(settings=None):
    """클립 목록에 넣을 폴더 — 설정(clip_library_dirs) + 업로드·녹화 폴더."""
    settings = settings if settings is not None else load_settings()
    raw = settings.get("clip_library_dirs") or []
    if isinstance(raw, str):
        raw = re.split(r"[;\r\n]+", raw)
    dirs, seen = [], set()
    for s in list(raw) + [str(UPLOAD_DIR), str(APP_DATA / "recordings")]:
        s = str(s or "").strip()
        if not s:
            continue
        try:
            p = Path(s).expanduser()
            key = os.path.normcase(os.path.abspath(str(p)))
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
        st = os.stat(path)
    except OSError:
        return 0.0
    sig = (st.st_mtime_ns, st.st_size)
    key = os.path.normcase(os.path.abspath(str(path)))
    with _CLIP_PROBE_LOCK:
        hit = _CLIP_PROBE_CACHE.get(key)
    if hit and hit[0] == sig:
        return hit[1]
    try:
        info = probe(path)
    except Exception:
        info = None
    dur = float((info or {}).get("duration") or 0.0)
    with _CLIP_PROBE_LOCK:
        _CLIP_PROBE_CACHE[key] = (sig, dur)
    return dur


def clip_entry(path, name=None):
    p = Path(path)
    try:
        size = p.stat().st_size
    except OSError:
        size = 0
    return {"id": clip_id_for(p), "name": name or (p.stem or p.name),
            "path": str(p), "duration_s": round(clip_probe_duration(p), 3),
            "size": int(size)}


def list_clips(settings=None):
    """E-VCR에 보여 줄 클립 목록 — 클립 폴더 + 업로드·녹화 폴더 + 저장된 플레이리스트의 클립.

    영상 파일만 넣고 경로가 같은 파일은 한 번만 센다.
    """
    settings = settings if settings is not None else load_settings()
    try:
        migrate_legacy_playlists()
    except Exception:
        pass
    paths, seen = [], set()

    def add(p):
        try:
            p = Path(p)
            if not p.is_file() or p.suffix.lower() not in VIDEO_EXTS:
                return
            key = os.path.normcase(os.path.abspath(str(p)))
        except OSError:
            return
        if key in seen:
            return
        seen.add(key)
        paths.append(p)

    for d in clip_library_dirs(settings):
        try:
            if d.is_dir():
                for f in sorted(d.iterdir()):
                    add(f)
        except OSError:
            continue
    try:
        saved = sorted(PLAYLIST_DIR.glob("*.json"))
    except OSError:
        saved = []
    for f in saved:
        try:
            data = json.loads(f.read_text(encoding="utf-8"))
        except Exception:
            continue
        for e in (data.get("items") or data.get("paths") or []):
            path = e.get("path") if isinstance(e, dict) else e
            if path:
                add(path)
    clips = [clip_entry(p) for p in paths]
    clips.sort(key=lambda c: (str(c["name"]).casefold(), str(c["path"]).casefold()))
    return clips


def _evcr_path_key(path):
    s = str(path or "").strip()
    if not s:
        return ""
    try:
        return os.path.normcase(os.path.abspath(s))
    except Exception:
        return s.lower()


def _evcr_name_key(name):
    return re.sub(r"[\s_\-.]+", "", str(name or "").strip().lower())


def match_evcr_clip(clip, clips):
    """evcr_clip 지정값을 로컬 클립과 맞춘다 — id → path → name 순."""
    if not isinstance(clip, dict):
        return None
    cid = str(clip.get("id") or "").strip()
    if cid:
        for c in clips:
            if c["id"] == cid:
                return c
    cpath = _evcr_path_key(clip.get("path"))
    if cpath:
        for c in clips:
            if _evcr_path_key(c["path"]) == cpath:
                return c
    cname = str(clip.get("name") or "").strip()
    if cname:
        keys = {_evcr_name_key(cname)}
        if Path(cname).suffix.lower() in VIDEO_EXTS:
            keys.add(_evcr_name_key(Path(cname).stem))
        keys.discard("")
        for c in clips:
            ck = {_evcr_name_key(c["name"]),
                  _evcr_name_key(Path(c["path"]).stem),
                  _evcr_name_key(Path(c["path"]).name)}
            if keys & ck:
                return c
    return None


def suggest_clip_for(title_key, clips):
    """빈 슬롯의 title_match_key로 같은 이름의 완성 영상을 찾아 '추천'만 한다(자동 배정 안 함)."""
    k = _evcr_name_key(title_key)
    if not k:
        return None
    exact = [c for c in clips if _evcr_name_key(c["name"]) == k]
    if len(exact) == 1:
        return dict(exact[0])
    if len(k) >= 4:
        part = [c for c in clips
                if k in _evcr_name_key(c["name"]) or _evcr_name_key(c["name"]) in k]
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
    if fmt and fmt != EVCR_FORMAT:
        raise ValueError(f"지원하지 않는 형식입니다: {fmt} (evcr-playlist/1.0만 지원)")
    raw_items = payload.get("items")
    if not isinstance(raw_items, list):
        raise ValueError("evcr-playlist에 items 목록이 없습니다.")
    clips = list_clips() if clips is None else clips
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
            sug = suggest_clip_for(base["title_match_key"], clips)
            extra = {**base, "slot_status": "empty"}
            if sug:
                extra["suggest_clip"] = sug
            out.append(_evcr_blank_item(title, extra))
            continue
        counts["assigned"] += 1
        hit = match_evcr_clip(clip, clips)
        if hit is not None:
            info = probe(hit["path"]) or {}
            item = dict(info) if info else {
                "path": hit["path"], "name": Path(hit["path"]).name,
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
            out.append(_evcr_blank_item(title, {**base, "name": name,
                                                "slot_status": "missing",
                                                "evcr_clip": dict(clip),
                                                "evcr_requested": dict(clip),
                                                "evcr_missing_reason":
                                                    "지정된 클립을 이 PC에서 찾지 못했습니다."}))
    return {"ok": True, "format": EVCR_FORMAT,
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
    base = evcr_normalize_url(base_url)
    if not base:
        return {"ok": False, "status": "unconfigured",
                "message": "Auto-News 서버 주소를 넣어 주세요."}
    parts = urllib.parse.urlparse(base)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        return {"ok": False, "status": "invalid",
                "message": "Auto-News 주소가 올바르지 않습니다. 예: http://192.168.0.10:8780"}
    qs = {}
    if date:
        qs["date"] = date
    if news:
        qs["news"] = news
    url = base + "/api/hooks/evcr" + (("?" + urllib.parse.urlencode(qs)) if qs else "")
    headers = {"Accept": "application/json"}
    if token:
        headers["Authorization"] = "Bearer " + token
    try:
        req = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read()
    except urllib.error.HTTPError as e:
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
        payload = json.loads(raw.decode("utf-8-sig"))
    except Exception:
        return {"ok": False, "status": "bad_response",
                "message": "Auto-News 응답이 JSON이 아닙니다."}
    try:
        res = evcr_import_items(payload, source="autonews")
    except ValueError as e:
        return {"ok": False, "status": "bad_response", "message": str(e)}
    res["status"] = "connected"
    res["server_url"] = base
    return res


def reveal_in_file_manager(path, platform=None, popen=None):
    """파일 위치 열기 — 윈도우는 탐색기에서 선택, 맥은 Finder에서 보기."""
    p = Path(str(path or ""))
    if not str(path or "").strip() or not p.exists():
        return False, "파일을 찾을 수 없습니다."
    plat = platform or sys.platform
    run = popen or _popen_hidden
    try:
        if plat == "darwin":
            argv = ["open", "-R", str(p)]
        elif plat.startswith("win") or os.name == "nt":
            argv = ["explorer", "/select," + str(p)]
        else:
            argv = ["xdg-open", str(p.parent)]
        run(argv, stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception as e:
        return False, f"파일 위치를 열지 못했습니다: {e}"
    return True, "파일 위치를 열었습니다."


class ClipsHandler(BaseHTTPRequestHandler):
    """E-VCR 클립 목록 전용 읽기 전용 서버 (LAN 공개 · 0.0.0.0:8780).

    Auto-News 서버가 GET /api/clips 로 클립 목록을 조회한다.
    읽기 외의 어떤 요청도 받지 않는다 (파일 쓰기·설정 변경·재생 조작 없음).
    """
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def _send_json(self, obj, code=200):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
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
        u = urllib.parse.urlparse(self.path)
        if u.path == "/api/clips":
            clips = list_clips()
            self._send_json({"ok": True, "clips": clips, "count": len(clips)})
        elif u.path == "/api/health":
            self._send_json({"ok": True, "app": "play-recoder",
                             "version": APP_VERSION})
        else:
            self._send_json({"ok": False, "message": "이 포트는 클립 목록(/api/clips)만 제공합니다."}, 404)

    def do_POST(self):
        self._send_json({"ok": False, "message": "읽기 전용 포트입니다."}, 405)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def _json(self, obj, code=200, headers=None):
        body = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _program_post(self, path):
        """프로그램 재생 조작 API (브라우저는 조작기, 상태는 서버가 갖는다)."""
        d = self._body_json()
        action = path.rsplit("/", 1)[-1]
        with _UPDATE_WORK_LOCK:
            blocked = update_guard_reason()
            starts = (action in ("play", "take", "next", "prev", "goto",
                                 "seek", "seekrel", "standby", "outputon", "skip")
                      or (action == "output" and bool(d.get("on", True))))
            if blocked and starts:
                self._json({"ok": False, "message": blocked,
                            "program": PROGRAM.status()})
                return
            COMMAND_GATE.execute("program:" + action,
                                 lambda: self._program_post_locked(path, d, action))

    def _program_post_locked(self, path, d, action):
        try:
            if action == "load":
                n = PROGRAM.load(d.get("items") or [], d.get("current"))
                ok, msg = True, f"재생 목록 {n}개를 서버에 올렸습니다."
            elif action == "play":
                ok, msg = _program_command("play", PROGRAM.play)
            elif action == "pause":
                ok, msg = _program_command("pause", PROGRAM.pause)
            elif action == "stop":
                ok, msg = _program_command("stop", PROGRAM.stop)
            elif action == "standby":
                ok, msg = cue_pgm(d.get("index"))
            elif action == "outputon":
                ok, msg = standby_on(d.get("index"))
            elif action == "standbyoff":
                ok, msg = output_off()
            elif action == "manualhold":
                ok, msg = PROGRAM.set_manual_hold(bool(d.get("on")))
            elif action == "manualadvance":
                ok, msg = PROGRAM.manual_advance()
            elif action == "take":
                ok, msg = _program_command("take", PROGRAM.take)
            elif action == "playmode":
                ok, msg = PROGRAM.set_play_mode(d.get("mode") or "")
            elif action == "pvw":
                ok, msg = PROGRAM.cue_pvw(d.get("index"))
            elif action == "skip":
                ok, msg = PROGRAM.skip(d.get("target") or "pgm")
            elif action == "seekrel":
                ok, msg = PROGRAM.seek_rel(d.get("delta") or 0)
            elif action == "length":
                ok, msg = PROGRAM.adjust_length(int(d.get("index", -1)),
                                                d.get("delta") or 0)
            elif action == "next":
                ok, msg = PROGRAM.next()
            elif action == "prev":
                ok, msg = PROGRAM.prev()
            elif action == "goto":
                ok, msg = PROGRAM.goto(int(d.get("index", -1)),
                                       d.get("t") or 0,
                                       bool(d.get("play", True)))
            elif action == "seek":
                ok, msg = PROGRAM.seek(d.get("t") or 0)
            elif action == "trim":
                ok, msg = PROGRAM.trim(int(d.get("index", -1)),
                                       d.get("trimStart"), d.get("trimEnd"))
            elif action == "loop":
                ok, msg = PROGRAM.set_loop(d.get("mode") or "off")
                save_settings({"program_loop": d.get("mode") or "off"})
            elif action == "output":
                ok, msg = False, "덱링크 출력은 스탠바이 ON/OFF로만 켜고 끕니다."
            elif action == "monitor":
                src = d.get("source") or "program"
                ok, msg = MONITOR.set_source(src)
                if ok and not MONITOR.status()["running"]:
                    ok, msg = MONITOR.start(None, load_settings().get(
                        "port_monitor_out", ""))
                save_settings({"monitor_source": src})
            else:
                ok, msg = False, "알 수 없는 프로그램 명령입니다."
        except Exception as e:
            ok, msg = False, f"프로그램 명령 실패: {e}"
        self._json({"ok": ok, "message": msg, "program": PROGRAM.status()})

    def _origin_ok(self):
        """이 요청이 우리 화면(127.0.0.1)에서 온 것인지 확인한다.

        서버는 127.0.0.1에만 열려 있지만, 외부 웹페이지가
        <form action="http://127.0.0.1:8090/api/record/stop"> 로 POST하면
        녹화를 멈출 수 있다(CSRF). Host(도메인 고정 공격)와 Origin(교차 사이트)을
        본다. OAuth 콜백(/oauth/callback)은 브라우저 주소 이동(GET)이라
        Origin이 없고 Host는 127.0.0.1 이므로 그대로 통과한다.

        v2.4.2: Origin: null(샌드박스 iframe·data: URL 등)은 거부한다.
        Origin 이 붙지 않는 교차 사이트 GET(<img>, <video>, <script>)은
        Sec-Fetch-Site 로 막는다 (cross-site / same-site 거부).
        """
        allowed = {f"127.0.0.1:{PORT}", f"localhost:{PORT}", f"[::1]:{PORT}"}
        host = (self.headers.get("Host") or "").strip().lower()
        if host and host not in allowed:
            return False
        site = (self.headers.get("Sec-Fetch-Site") or "").strip().lower()
        if site and site not in ("same-origin", "none"):
            return False
        origin = (self.headers.get("Origin") or "").strip().lower()
        if origin:
            if origin == "null" or origin not in {f"http://{h}" for h in allowed}:
                return False
        return True

    def _reject_origin(self):
        self._json({"ok": False,
                    "message": "이 프로그램 화면(http://127.0.0.1:"
                               f"{PORT})에서만 조작할 수 있습니다."}, 403)

    def _cookie_session_token(self):
        raw = self.headers.get("Cookie") or ""
        for part in raw.split(";"):
            k, sep, v = part.strip().partition("=")
            if sep and k == SESSION_COOKIE:
                return v.strip()
        return ""

    def _session_header_ok(self):
        """POST 용: 화면이 보낸 X-Session-Token 헤더가 이 실행의 토큰인지."""
        tok = (self.headers.get("X-Session-Token") or "").strip()
        return bool(tok) and secrets.compare_digest(tok, SESSION_TOKEN)

    def _session_ok(self):
        """부작용 있는 GET 용: 헤더 또는 SameSite=Strict 쿠키의 세션 토큰."""
        if self._session_header_ok():
            return True
        tok = self._cookie_session_token()
        return bool(tok) and secrets.compare_digest(tok, SESSION_TOKEN)

    def _reject_session(self):
        self._json({"ok": False,
                    "message": "화면 세션이 맞지 않습니다. 화면을 새로고침한 뒤 다시 시도해 주세요."},
                   403)

    def _body_json(self):
        n = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(n) if n else b"{}"
        try:
            return json.loads(raw.decode("utf-8"))
        except Exception:
            return {}

    def do_OPTIONS(self):
        # v2.3.9: /api/clips 만 CORS 프리플라이트를 허용한다 (읽기 전용)
        u = urllib.parse.urlparse(self.path)
        if u.path == "/api/clips":
            self.send_response(204)
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Methods", "GET, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type")
            self.send_header("Content-Length", "0")
            self.end_headers()
        else:
            self.send_response(204)
            self.send_header("Content-Length", "0")
            self.end_headers()

    def do_GET(self):
        if not self._origin_ok():
            self._reject_origin()
            return
        u = urllib.parse.urlparse(self.path)
        q = urllib.parse.parse_qs(u.query)
        # 부작용 있는 GET(미리보기 ffmpeg 시작·스트림 소비·인코더 시작)은
        # 화면 세션(헤더 또는 SameSite=Strict 쿠키)이 있어야 한다.
        # OAuth 콜백·Stream Deck(자체 key)·E-VCR 읽기 포트는 여기 해당 없다.
        if u.path in SESSION_GET_PATHS and not self._session_ok():
            self._reject_session()
            return
        if u.path in ("/", "/index.html"):
            data = (STATIC / "index.html").read_bytes().replace(
                SESSION_TOKEN_PLACEHOLDER.encode(), SESSION_TOKEN.encode())
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            # 같은 사이트 전용(Strict) 쿠키 — 교차 사이트 <img>/<video> 요청에는
            # 붙지 않는다. /preview 처럼 헤더를 못 붙이는 GET 의 세션 증표다.
            self.send_header("Set-Cookie",
                             f"{SESSION_COOKIE}={SESSION_TOKEN}; Path=/; SameSite=Strict")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        elif u.path in ("/icon.png", "/favicon.ico"):
            # 앱 아이콘(UBC E-VCR): 화면 상단 표시 + 브라우저 탭 아이콘
            name = "icon.png" if u.path == "/icon.png" else "favicon.ico"
            f = STATIC / name
            if not f.exists():
                self._json({"error": "아이콘 파일이 없습니다."}, 404)
                return
            data = f.read_bytes()
            self.send_response(200)
            self.send_header(
                "Content-Type",
                "image/png" if name.endswith(".png") else "image/x-icon")
            self.send_header("Cache-Control", "public, max-age=86400")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        elif u.path.startswith("/static/js/"):
            # v2.4.0: 프론트엔드 핵심 로직 모듈(static/js/*.js) — 빌드 없이 그대로 서빙한다.
            # 파일 이름만 허용(경로 탈출 금지)하고, 캐시는 막아 새 버전이 바로 반영되게 한다.
            name = u.path[len("/static/js/"):]
            if not re.fullmatch(r"[A-Za-z0-9_.-]+\.js", name):
                self._json({"error": "not found"}, 404)
                return
            f = STATIC / "js" / name
            if not f.is_file():
                self._json({"error": "not found"}, 404)
                return
            data = f.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "application/javascript; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        elif u.path == "/api/streamdeck/info":
            self._json(streamdeck_info())
        elif u.path == "/api/streamdeck/poll":
            self._json(streamdeck_poll())
        elif u.path.startswith("/api/streamdeck/"):
            action = u.path.rsplit("/", 1)[-1]
            key = (q.get("key") or [""])[0]
            r = streamdeck_command(action, key)
            self._json(r, r.get("status", 200))
        elif u.path == "/api/health":
            # 새 버전이 다시 켜졌는지 브라우저가 확인하는 곳 (업데이트 재시작 뒤 자동 새로고침)
            busy = update_busy_reason()
            self._json({"ok": True, "app": "play-recoder",
                        "version": APP_VERSION, "pid": os.getpid(),
                        "busy": bool(busy), "busy_reason": busy,
                        "evcr_clips_port": EVCR_CLIPS_PORT})
        elif u.path == "/api/os/status":
            # Broadcast OS Phase 2 Core 읽기 전용 상태 (기존 API·동작과 무관)
            self._json(broadcast_os_status())
        elif u.path == "/api/ui/status":
            self._json({"ok": True, "active": ui_session_active()})
        elif u.path == "/api/probe":
            path = q.get("path", [""])[0]
            info = probe(path) if path and Path(path).exists() else None
            self._json(info or {"error": "파일을 찾을 수 없습니다."}, 200 if info else 404)
        elif u.path == "/api/explore":
            self._json(explore_folder(q.get("folder", [""])[0]))
        elif u.path == "/api/scan":
            folder = q.get("folder", [""])[0]
            p = Path(folder).expanduser()
            if not p.is_dir():
                self._json({"error": "폴더를 찾을 수 없습니다.", "files": []})
                return
            targets = [f for f in sorted(p.iterdir())
                       if f.is_file() and f.suffix.lower() in VIDEO_EXTS]
            # 파일 정보는 한꺼번에 읽는다 (많으면 하나씩 읽는 동안 멈춘 것처럼 보인다)
            from concurrent.futures import ThreadPoolExecutor
            with ThreadPoolExecutor(max_workers=8) as ex:
                files = [info for info in ex.map(probe, targets) if info]
            self._json({"files": files})
        elif u.path == "/api/decklink/status":
            force = q.get("refresh", ["0"])[0] in ("1", "true", "yes")
            self._json(decklink_environment(force=force))
        elif u.path == "/api/decklink/devices":
            refresh = q.get("refresh", ["0"])[0] in ("1", "true", "yes")
            if refresh:
                try:
                    decklink_environment(force=True)
                except Exception:
                    pass
            detail, note = decklink_devices_detail(force=refresh)
            devices = [d["name"] for d in detail]
            auto = decklink_auto_roles(detail)
            d1, d2 = default_decklink_inputs()
            self._json({"devices": devices, "note": note,
                        "device_info": detail, "auto_roles": auto,
                        "default_inputs": [d1, d2],
                        "port_warnings": port_warnings(load_settings())})
        elif u.path == "/api/ndi/sources":
            sources, note = list_ndi_sources()
            self._json({"available": ndi_available(),
                        "sources": sources, "note": note})
        elif u.path == "/api/gpu":
            self._json(detect_gpu())
        elif u.path == "/api/storage/devices":
            self._json({"devices": list_storage_devices()})
        elif u.path == "/api/record/capacity":
            self._json(record_capacity(q.get("codec", ["h264"])[0],
                                       q.get("resolution", ["hd"])[0],
                                       q.get("folder", [""])[0]))
        elif u.path == "/api/record/status":
            channels = {str(ch): r.status() for ch, r in RECORDERS.items()}
            running = [c for c in channels.values() if c["recording"]]
            alerts = [c["alert"] for c in channels.values() if c.get("alert")]
            self._json({
                "channels": channels,
                "recording": bool(running),
                "saving": any(c["saving"] for c in channels.values()),
                "elapsed": max((c["elapsed"] for c in running), default=0),
                # 녹화 중 ffmpeg가 멈추면 화면에 띄우고 소리로 알린다 (1단계)
                "alerts": alerts,
                "hyperdecks": hyperdeck_summary(),
                "monitor": MONITOR.status(),
                "stream": STREAMER.status(),
            })
        elif u.path == "/api/devices/check":
            force = q.get("force", ["0"])[0] in ("1", "true", "yes")
            self._json(device_report(force=force))
        elif u.path == "/api/program/status":
            self._json(PROGRAM.status())
        elif u.path == "/api/program/meter":
            self._json(PROGRAM.meter())
        elif u.path == "/api/program/preview/info":
            self._program_preview_info(q.get("bus", ["pgm"])[0].lower())
        elif u.path == "/api/program/preview":
            self._program_preview(q.get("bus", ["pgm"])[0].lower())
        elif u.path == "/api/program/still":
            which = q.get("bus", ["pvw"])[0].lower()
            data = program_still("pvw" if which == "pvw" else "pgm")
            if not data:
                self._json({"error": "화면이 없습니다."}, 404)
                return
            self.send_response(200)
            self.send_header("Content-Type", "image/jpeg")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        elif u.path == "/api/logs":
            self._json({"files": [str(LOG_FILE)], "lines": log_tail(120)})
        elif u.path == "/api/settings":
            self._json(load_settings())
        elif u.path == "/api/update/status":
            UPDATER.ensure_checked()
            self._json(UPDATER.status())
        elif u.path == "/api/hyperdeck/status":
            self._json(HYPERDECKS.status())
        elif u.path == "/api/xdcam/status":
            self._json(XDCAM.status())
        elif u.path == "/api/xdcam/files":
            ok, msg, files = XDCAM.list_files()
            self._json({"ok": ok, "message": msg, "files": files,
                        **XDCAM.status()})
        elif u.path == "/api/hyperdeck/files":
            try:
                deck = int(q.get("deck", ["1"])[0])
            except ValueError:
                deck = 1
            ok, msg, files = HYPERDECKS.list_files(deck)
            self._json({"ok": ok, "message": msg, "files": files})
        elif u.path == "/api/stream/status":
            self._json(STREAMER.status())
        elif u.path == "/oauth/callback":
            code = q.get("code", [""])[0]
            state = q.get("state", [""])[0]
            if not code or state not in _OAUTH_STATES:
                text = "구글 로그인이 취소됐거나 상태가 맞지 않습니다. 창을 닫고 다시 시도해 주세요."
            else:
                _OAUTH_STATES.discard(state)
                try:
                    oauth_exchange_code(code)
                    ok, text = oauth_fetch_stream_key()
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
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        elif u.path == "/api/output/status":
            status = OUTPUTTER.status()
            mon = MONITOR.status()
            status["monitor"] = {
                "running": mon["running"], "device": mon["device"],
                "source": mon["source"], "channel": mon["channel"],
                "error": mon["error"]}
            status["program"] = PROGRAM_OUT.status()
            status["pvw"] = PVW_OUT.status()
            status["passthrough"] = PASSTHROUGH_OUT.status()
            status["broadcast"] = broadcast_state()
            self._json(status)
        elif u.path == "/api/upload/status":
            self._json({"jobs": UPLOADER.status(),
                        "rclone": bool(shutil.which("rclone"))})
        elif u.path == "/api/clips":
            # v2.3.9: E-VCR(Auto-News) 클립 목록 — 읽기 전용, CORS 허용 (토큰·파일 쓰기 없음)
            clips = list_clips()
            self._json({"ok": True, "clips": clips, "count": len(clips)},
                       headers={"Access-Control-Allow-Origin": "*",
                                "Cache-Control": "no-store"})
        elif u.path == "/api/playlist/list":
            migrate_legacy_playlists()
            PLAYLIST_DIR.mkdir(parents=True, exist_ok=True)
            names = sorted(p.stem for p in PLAYLIST_DIR.glob("*.json"))
            self._json({"playlists": names})
        elif u.path == "/api/playlist/load":
            migrate_legacy_playlists()
            name = Path(q.get("name", [""])[0]).stem
            f = PLAYLIST_DIR / (name + ".json")
            if not f.exists():
                self._json({"error": "플레이리스트를 찾을 수 없습니다.", "files": []})
                return
            try:
                data = json.loads(f.read_text(encoding="utf-8"))
            except Exception:
                data = {}
            # 항목별 연속/멈춤(items) 우선, 옛 형식(paths)도 그대로 읽는다
            entries = data.get("items") or data.get("paths", [])
            files, missing = [], []
            for e in entries:
                ed = e if isinstance(e, dict) else {}
                path = ed.get("path", "") if ed else e
                info = probe(path) if path and Path(path).exists() else None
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
                        ts, te = clean_trim(ed.get("trimStart"),
                                            ed.get("trimEnd"),
                                            info.get("duration") or 0)
                        info["trimStart"], info["trimEnd"] = ts, te
                        for k in EVCR_ITEM_KEYS:
                            if k != "empty" and k in ed:
                                info[k] = ed[k]
                    files.append(info)
                elif ed and (ed.get("empty") or not path
                             or ed.get("slot_status") in ("empty", "missing")):
                    # v2.3.9: E-VCR 빈 슬롯(클립 미지정)은 자리·제목 그대로 복원한다
                    item = _evcr_blank_item(str(ed.get("title") or ed.get("name")
                                                 or "빈 슬롯"))
                    for k in EVCR_ITEM_KEYS:
                        if k in ed:
                            item[k] = ed[k]
                    item["empty"] = True
                    item["path"] = ""
                    files.append(item)
                else:
                    missing.append(path)
            self._json({"files": files, "missing": missing})
        elif u.path == "/thumbnail":
            data = make_thumbnail(q.get("path", [""])[0])
            if not data:
                self._json({"error": "썸네일을 만들 수 없습니다."}, 404)
                return
            self.send_response(200)
            self.send_header("Content-Type", "image/jpeg")
            self.send_header("Cache-Control", "private, max-age=3600")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        elif u.path == "/preview":
            self._preview(q)
        elif u.path == "/stream":
            self._stream(q)
        else:
            self._json({"error": "not found"}, 404)

    def _stream(self, q):
        path = q.get("path", [""])[0]
        try:
            start = max(0.0, float(q.get("t", ["0"])[0]))
        except ValueError:
            start = 0.0
        try:
            end = float(q.get("end", [""])[0])
            if end <= start:
                end = None
        except ValueError:
            end = None
        if not path or not Path(path).exists():
            self._json({"error": "파일을 찾을 수 없습니다."}, 404)
            return
        st = load_settings()
        proc = _popen_hidden(stream_cmd(path, start, st["resolution"], st["gpu"], end=end),
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        try:
            self.send_response(200)
            self.send_header("Content-Type", "video/mp4")
            self.send_header("Cache-Control", "no-store")
            # 파일이 끝나면 연결을 닫아야 브라우저가 재생 종료(ended)를 안다
            self.send_header("Connection", "close")
            self.close_connection = True
            self.end_headers()
            while True:
                chunk = proc.stdout.read(65536)
                if not chunk:
                    break
                self.wfile.write(chunk)
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            try:
                proc.kill()
            except Exception:
                pass

    def _preview_from_recorder(self, rec):
        """녹화 중인 채널의 미리보기 스트림을 브라우저로 흘려보낸다.

        녹화가 멈추면 응답이 끝나야 브라우저가 EOF를 알고 재생을 정리한다
        (Content-Length·chunked가 없어 연결을 닫는 것으로 끝을 알린다).
        """
        q, init = rec.subscribe_preview()
        try:
            self.send_response(200)
            self.send_header("Content-Type", "video/mp4")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            self.close_connection = True
            self.end_headers()
            if not init:
                rec._init_ready.wait(timeout=10)
                with rec._subs_lock:
                    init = rec._init_seg
            if init:
                self.wfile.write(init)
            while True:
                try:
                    chunk = q.get(timeout=5)
                except queue.Empty:
                    if rec.proc is None or rec.proc.poll() is not None:
                        break
                    continue
                if chunk is None:
                    break
                self.wfile.write(chunk)
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            rec.unsubscribe_preview(q)

    def _program_preview_info(self, which="pgm"):
        """미리보기를 어떤 방식(fMP4/MJPEG)으로 보낼 수 있는지 알려 준다.

        브라우저는 이 답을 보고 <video> 또는 <img>를 고르고, 실패했을 때는
        이유를 화면에 띄운 뒤 다시 시도한다.
        """
        feed = PVW_FEED if which == "pvw" else PROGRAM_FEED
        ok, err = feed.start()
        if ok:
            PROGRAM.start_clock()
        st = feed.status()
        self._json({"ok": bool(ok), "message": err or "",
                    "mode": st["mode"], "encoder": st["encoder"],
                    "running": st["running"], "clients": st["clients"],
                    "restarts": st["restarts"], "error": st["error"]})

    def _program_preview(self, which="pgm"):
        """방송에 나가는 화면 그대로를 브라우저에 보여 준다.

        미리보기는 ProgramFeed를 거치므로, 브라우저가 끊겨도 SDI 송출은
        영향을 받지 않는다. which=pvw면 PVW 미리보기 화면을 보낸다.

        - H.264 인코더가 있는 ffmpeg → fMP4(video/mp4)  `<video>`
        - 없으면 MJPEG(multipart/x-mixed-replace)       `<img>`
        어느 쪽인지는 /api/program/preview/info 로 먼저 확인한다.
        """
        feed = PVW_FEED if which == "pvw" else PROGRAM_FEED
        ok, err = feed.start()
        if not ok:
            # 빈 200을 보내면 브라우저 <video>가 검은 화면으로 굳는다.
            # 이유를 JSON으로 알려 화면에 띄우고 다시 시도하게 한다.
            self._json({"ok": False, "error": err or "미리보기를 켜지 못했습니다."},
                       503)
            return
        PROGRAM.start_clock()
        mjpeg = (feed.mode == "mjpeg")
        if not mjpeg:
            # 초기화 조각(ftyp+moov)이 준비되기 전에 붙으면 브라우저가 그릴 수
            # 없다. 먼저 기다린 뒤에 응답을 시작한다 (예전엔 10초를 기다린 뒤
            # 비어 있으면 moov 없는 조각만 보내 검은 화면이 됐다).
            if not feed.init_seg:
                feed.init_ready.wait(timeout=3.0)
            if not feed.init_seg:
                st = feed.status()
                self._json({"ok": False,
                            "error": (st.get("error")
                                      or "미리보기 화면이 아직 준비되지 않았습니다.")},
                           503)
                return
        q, init = feed.subscribe()
        try:
            if mjpeg:
                self.send_response(200)
                self.send_header("Content-Type",
                                 "multipart/x-mixed-replace; boundary=frame")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Connection", "close")
                self.close_connection = True
                self.end_headers()
                while True:
                    try:
                        chunk = q.get(timeout=5)
                    except queue.Empty:
                        if not feed.status()["running"]:
                            break
                        continue
                    if chunk is None:
                        break
                    self.wfile.write(b"--frame\r\nContent-Type: image/jpeg\r\n"
                                     b"Content-Length: "
                                     + str(len(chunk)).encode() + b"\r\n\r\n"
                                     + chunk)
                return
            self.send_response(200)
            self.send_header("Content-Type", "video/mp4")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            self.close_connection = True
            self.end_headers()
            if init:
                self.wfile.write(init)
            while True:
                try:
                    chunk = q.get(timeout=5)
                except queue.Empty:
                    if not feed.status()["running"]:
                        break
                    continue
                if chunk is None:
                    break
                self.wfile.write(chunk)
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            feed.unsubscribe(q)

    def _preview(self, q):
        device = q.get("device", ["__test__"])[0]
        kind = q.get("kind", ["decklink"])[0]
        url = q.get("url", [""])[0]
        try:
            channel = int(q.get("channel", ["1"])[0])
        except ValueError:
            channel = 1
        rec = RECORDERS.get(channel)
        if rec is not None and rec.proc is not None \
                and rec.proc.poll() is None:
            # 녹화 중: 입력을 또 열지 않고 녹화 파이프라인의 미리보기를 받는다
            self._preview_from_recorder(rec)
            return
        src, src_err = source_input_args(kind, device, url, channel,
                                         preview=True)
        if src_err:
            self._json({"ok": False, "message": src_err}, 400)
            return
        # v2.4.2: 입력 장치(rec_in)를 낮은 우선순위(P4 미리보기)로 잠근다.
        # 녹화(P2)가 시작되면 Recorder 가 이 잠금을 거둬 가 선점하고, 이 미리보기는
        # 잠금이 사라진 것을 보고 ffmpeg 를 멈춘 뒤 연결을 닫는다.
        lm = _hardware_locks()
        resource = ""
        lease_id = None
        if (lm is not None and kind == "decklink" and device
                and device != "__test__"):
            resource = _decklink_lock_resource("rec_in", device, "in")
            res = lm.acquire(resource, PREVIEW_LOCK_OWNER,
                             priority=PRIORITY_PREVIEW, ttl=None,
                             engine="preview",
                             meta={"role": "rec_in", "device": device,
                                   "source": "/preview", "channel": channel})
            if not res.get("ok"):
                self._json({"ok": False,
                            "message": "입력 장치를 미리보기할 수 없습니다: "
                                       + str(res.get("message")
                                             or res.get("reason") or "사용 중")},
                           409)
                return
            lease_id = res.get("lease_id")
        try:
            st = load_settings()
            venc, _u = h264_encoder_args(st["gpu"], "8M", realtime=True)
            cmd = [FFMPEG, "-hide_banner", "-loglevel", "error", *src,
                   "-vf", "scale='min(1280,iw)':-2", *venc, "-g", "50",
                   "-c:a", "aac", "-b:a", "128k", "-ar", "48000", "-ac", "2",
                   "-f", "mp4",
                   "-movflags", "frag_keyframe+empty_moov+default_base_moof+faststart",
                   "pipe:1"]
            proc = _popen_hidden(cmd, stdout=subprocess.PIPE,
                                    stderr=subprocess.DEVNULL)
            try:
                self.send_response(200)
                self.send_header("Content-Type", "video/mp4")
                self.send_header("Cache-Control", "no-store")
                # ffmpeg 가 끝나면 연결을 닫아 브라우저가 끝을 알게 한다
                self.send_header("Connection", "close")
                self.close_connection = True
                self.end_headers()
                while True:
                    chunk = proc.stdout.read(65536)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    if lease_id and not _preview_lease_still_held(lm, resource, lease_id):
                        # 녹화 시작이 잠금을 선점했다 → 미리보기를 멈춘다
                        break
            except (BrokenPipeError, ConnectionResetError):
                pass
            finally:
                try:
                    proc.kill()
                except Exception:
                    pass
        finally:
            if lease_id:
                try:
                    lm.release(resource, owner=PREVIEW_LOCK_OWNER,
                               lease_id=lease_id, reason="preview_ended")
                except Exception:
                    pass

    def do_POST(self):
        if not self._origin_ok():
            self._reject_origin()
            return
        if not self._session_header_ok():
            self._reject_session()
            return
        u = urllib.parse.urlparse(self.path)
        if u.path == "/api/ui/claim":
            d = self._body_json()
            self._json(ui_session_claim(d.get("client"),
                                         bool(d.get("takeover"))))
        elif u.path == "/api/ui/release":
            d = self._body_json()
            self._json({"ok": ui_session_release(d.get("client"))})
        elif u.path.startswith("/api/program/"):
            self._program_post(u.path)
        elif u.path == "/api/record/start":
            d = self._body_json()
            st = load_settings()
            ch = d.get("channel", 1)
            rec = RECORDERS.get(ch)
            if rec is None:
                self._json({"ok": False, "message": "채널은 1 또는 2입니다."})
                return
            # 입력 포트가 비어 있으면 기본 배정을 쓴다 (1번 PGM, 2번 하이퍼덱 입력, 3번 패스스루, 4번 예비)
            device = d.get("device", "")
            if not device and (d.get("source_kind", "decklink") == "decklink"):
                defaults = load_settings()
                device = (defaults.get("port_record_in") if ch == 1
                          else defaults.get("port_record_in2")) or ""
                if not device:
                    d1, d2 = default_decklink_inputs()
                    device = d1 if ch == 1 else d2
            ok, msg = False, ""
            with _UPDATE_WORK_LOCK:
                blocked = update_guard_reason()
                if blocked:
                    self._json({"ok": False, "message": blocked, "channel": ch})
                    return
                ok, msg = rec.start(device, d.get("codec", "h264"),
                                    d.get("folder", ""), d.get("name", ""),
                                    d.get("resolution", st["resolution"]),
                                    d.get("gpu", st["gpu"]),
                                    d.get("source_kind", "decklink"),
                                    d.get("source_url", ""),
                                    monitor_device=st.get("port_monitor_out", ""))
            mon_ok, mon_msg = (False, "")
            hd_ok, hd_msg = (True, "")
            together = d.get("hyperdeck_together")
            if together is None:
                together = st.get(f"hyperdeck{ch}_record_together", False)
            if ok:
                OUTPUTTER.stop("monitor")  # 수동 모니터와 포트 충돌 방지
                mon_ok, mon_msg = MONITOR.on_record_start(
                    ch, st.get("port_monitor_out", ""))
                save_settings({"monitor_channel": MONITOR.selected,
                               f"hyperdeck{ch}_record_together": bool(together)})
                if together:
                    # 같은 번호 하이퍼덱(CH1→하이퍼덱 1)도 같이 녹화
                    hd_ok, hd_msg = HYPERDECKS.record_together(ch)
            mon = MONITOR.status()
            payload = {"ok": ok, "message": msg, "channel": ch,
                       "outfile": rec.outfile if ok else "",
                       "device": device,
                       "port_warning": record_port_warning(device, st),
                       "monitor_active": mon["running"],
                       "monitor_channel": mon["channel"],
                       "monitor_device": mon["device"],
                       "monitor_error": "" if mon_ok else mon_msg,
                       "hyperdeck_ok": hd_ok,
                       "hyperdeck_message": hd_msg}
            conflict = (None if ok else
                        _lock_conflict_dict(getattr(rec, "last_lock_conflict", None)))
            if conflict is not None:
                self._json(_with_lock_conflict(payload, conflict), 409)
            else:
                self._json(payload)
        elif u.path == "/api/record/stop":
            d = self._body_json()
            ch = d.get("channel", 1)
            rec = RECORDERS.get(ch)
            if rec is None:
                self._json({"ok": False, "message": "채널은 1 또는 2입니다."})
                return
            ok, msg, outfile = rec.stop()
            hd_ok, hd_msg = (True, "")
            if ok:
                hd_ok, hd_msg = HYPERDECKS.stop_together(ch)
                STREAMER.on_record_stop(ch)
                # 모니터로 나가던 채널이면 다른 채널로 넘기거나 출력 정지
                MONITOR.on_record_stop(
                    ch, load_settings().get("port_monitor_out", ""))
                save_settings({"monitor_channel": MONITOR.selected})
            info = probe(outfile) if ok and outfile and Path(outfile).exists() else None
            if info:
                info["channel"] = ch
            uploaded = False
            if ok and outfile and load_settings()["drive_enabled"]:
                UPLOADER.enqueue(outfile)
                uploaded = True
            self._json({"ok": ok, "message": msg, "channel": ch,
                        "outfile": outfile,
                        "info": info, "upload_queued": uploaded,
                        "hyperdeck_ok": hd_ok,
                        "hyperdeck_message": hd_msg})
        elif u.path == "/api/stream/start":
            d = self._body_json()
            st = load_settings()
            ch = d.get("channel", 1)
            with _UPDATE_WORK_LOCK:
                blocked = update_guard_reason()
                if blocked:
                    self._json({"ok": False, "message": blocked,
                                "stream": STREAMER.status()})
                    return
                ok, msg = STREAMER.start(
                    ch, d.get("stream_key", ""), bool(d.get("save_key")),
                    d.get("bitrate_kbps", 6000), d.get("gpu", st["gpu"]))
            if ok:
                save_settings({"stream_channel": ch,
                               "stream_bitrate": STREAMER.bitrate_kbps})
            self._json({"ok": ok, "message": msg,
                        "stream": STREAMER.status()})
        elif u.path == "/api/stream/stop":
            self._body_json()
            ok, msg = STREAMER.stop()
            self._json({"ok": ok, "message": msg,
                        "stream": STREAMER.status()})
        elif u.path == "/api/stream/key":
            d = self._body_json()
            if d.get("action") == "delete":
                clear_saved_stream_key()
                self._json({"ok": True, "message": "저장된 스트림 키를 삭제했습니다.",
                            "stream": STREAMER.status()})
            else:
                key = (d.get("stream_key") or "").strip()
                if not key:
                    self._json({"ok": False, "message": "스트림 키를 넣어 주세요.",
                                "stream": STREAMER.status()})
                else:
                    save_stream_key(key)
                    self._json({"ok": True,
                                "message": "스트림 키를 저장했습니다. (••••••••)",
                                "stream": STREAMER.status()})
        elif u.path == "/api/oauth/client":
            d = self._body_json()
            if d.get("action") == "delete":
                for f in (OAUTH_CLIENT_FILE, OAUTH_TOKEN_FILE):
                    try:
                        f.unlink()
                    except OSError:
                        pass
                self._json({"ok": True, "message": "OAuth 설정과 로그인을 지웠습니다.",
                            "stream": STREAMER.status()})
            else:
                cid = (d.get("client_id") or "").strip()
                secret = (d.get("client_secret") or "").strip()
                if not cid or not secret:
                    self._json({"ok": False,
                                "message": "OAuth 클라이언트 ID와 시크릿을 넣어 주세요.",
                                "stream": STREAMER.status()})
                else:
                    _save_private_json(OAUTH_CLIENT_FILE,
                                       {"client_id": cid,
                                        "client_secret": secret})
                    self._json({"ok": True, "message": "OAuth 클라이언트를 저장했습니다.",
                                "stream": STREAMER.status()})
        elif u.path == "/api/oauth/start":
            self._body_json()
            url = oauth_auth_url()
            if not url:
                self._json({"ok": False,
                            "message": "먼저 OAuth 클라이언트 ID와 시크릿을 저장해 주세요. "
                                       "안 되면 스트림 키 직접 입력을 쓰세요.",
                            "stream": STREAMER.status()})
            else:
                self._json({"ok": True, "auth_url": url,
                            "stream": STREAMER.status()})
        elif u.path == "/api/oauth/fetch":
            self._body_json()
            ok, msg = oauth_fetch_stream_key()
            self._json({"ok": ok, "message": msg,
                        "stream": STREAMER.status()})
        elif u.path == "/api/oauth/disconnect":
            self._body_json()
            try:
                OAUTH_TOKEN_FILE.unlink()
            except OSError:
                pass
            self._json({"ok": True, "message": "구글 로그인을 해제했습니다.",
                        "stream": STREAMER.status()})
        elif u.path == "/api/settings":
            d = self._body_json()
            allowed = {k: d[k] for k in DEFAULT_SETTINGS if k in d}
            ffmpeg_changed = False
            if "audio_delay_ms" in allowed:
                allowed["audio_delay_ms"] = clamp_audio_delay_ms(allowed["audio_delay_ms"])
            if "ffmpeg_path" in allowed:
                path = str(allowed["ffmpeg_path"] or "").strip()
                if path and not Path(path).expanduser().exists():
                    self._json({"ok": False,
                                "message": f"ffmpeg 경로를 찾을 수 없습니다: {path}",
                                **load_settings()})
                    return
                if path and _path_inside_uploads(path):
                    # 업로드 폴더에 올린 임의 파일을 ffmpeg 로 지정하면 원격 코드
                    # 실행 통로가 된다 → 업로드 폴더 안은 ffmpeg 경로로 거부한다.
                    self._json({"ok": False,
                                "message": "업로드 폴더 안의 파일은 ffmpeg 경로로 "
                                           "지정할 수 없습니다. 별도 폴더의 ffmpeg를 "
                                           "골라 주세요.",
                                **load_settings()})
                    return
                old_path = str(load_settings().get("ffmpeg_path") or "")
                allowed["ffmpeg_path"] = path
                ffmpeg_changed = path != old_path
            merged = {**load_settings(), **allowed}
            problem = validate_ports(merged)
            if problem:
                self._json({"ok": False, "message": problem, **load_settings()})
                return
            warnings = port_warnings(merged)
            # v2.4.2: ffmpeg 경로는 먼저 저장한 뒤에 다시 찾는다 (저장 전에 부르면
            # 아직 옛 설정을 읽어 새 경로가 바로 적용되지 않는다).
            saved = save_settings(allowed)
            if ffmpeg_changed:
                refresh_ffmpeg()
            self._json({"ok": True, **saved,
                        "warnings": warnings,
                        "warning": " ".join(warnings)})
        elif u.path == "/api/monitor/select":
            d = self._body_json()
            ch = d.get("channel", 1)
            if ch not in RECORDERS:
                self._json({"ok": False, "message": "채널은 1 또는 2입니다.",
                            "monitor": MONITOR.status()})
                return
            with _UPDATE_WORK_LOCK:
                blocked = update_guard_reason()
                if blocked:
                    self._json({"ok": False, "message": blocked,
                                "monitor": MONITOR.status()})
                    return
                save_settings({"monitor_channel": ch})
                OUTPUTTER.stop("monitor")
                ok, msg = MONITOR.start(
                    ch, load_settings().get("port_monitor_out", ""))
            mon_conflict = (None if ok else
                            _lock_conflict_dict(getattr(MONITOR, "last_lock_conflict", None)))
            mon_payload = {"ok": ok, "message": msg, "monitor": MONITOR.status()}
            if mon_conflict is not None:
                self._json(_with_lock_conflict(mon_payload, mon_conflict), 409)
            else:
                self._json(mon_payload)
        elif u.path == "/api/output/start":
            d = self._body_json()
            settings = load_settings()
            kind = d.get("kind", "play")
            with _UPDATE_WORK_LOCK:
                blocked = update_guard_reason()
                if blocked:
                    self._json({"ok": False, "message": blocked})
                    return
                if kind == "monitor":
                    # 녹화 중이면 모니터 출력이 이미 나가고 있다 (같은 포트 중복 방지)
                    mon = MONITOR.status()
                    if mon["running"]:
                        self._json({"ok": True, "message":
                                    f"{mon['source']} 신호가 모니터 출력 "
                                    f"({mon['device']})으로 나가고 있습니다. "
                                    "소스 전환은 재생 탭에서 하세요."})
                        return
                    ok, msg = MONITOR.start(None, settings["port_monitor_out"])
                    mon_conflict = (None if ok else _lock_conflict_dict(
                        getattr(MONITOR, "last_lock_conflict", None)))
                    if mon_conflict is not None:
                        self._json(_with_lock_conflict({"ok": ok, "message": msg},
                                                       mon_conflict), 409)
                    else:
                        self._json({"ok": ok, "message": msg})
                    return
                # v2.3.4: 출력별 독립 시작. kind=play/all은 옛 전체 켜기 호환.
                starters = {"pgm": pgm_output_start, "pvw": pvw_output_start,
                            "passthrough": passthrough_output_start}
                if kind in starters:
                    ok, msg = starters[kind]()
                elif kind in ("play", "all"):
                    ok, msg = program_onair(True)
                else:
                    ok, msg = False, "알 수 없는 출력 종류입니다."
            conflict = None
            if not ok:
                target = {"pgm": PROGRAM_OUT, "pvw": PVW_OUT,
                          "passthrough": PASSTHROUGH_OUT,
                          "play": PROGRAM_OUT, "all": PROGRAM_OUT}.get(kind)
                if target is not None:
                    conflict = _lock_conflict_dict(
                        getattr(target, "last_lock_conflict", None))
            out_payload = {"ok": ok, "message": msg,
                           "broadcast": broadcast_state()}
            if conflict is not None:
                self._json(_with_lock_conflict(out_payload, conflict), 409)
            else:
                self._json(out_payload)
        elif u.path == "/api/output/stop":
            d = self._body_json()
            kind = d.get("kind", "play")
            if kind == "monitor":
                ok, msg = MONITOR.stop()
            elif kind == "pgm":
                ok, msg = pgm_output_stop(d.get("mode") or "disable")
            elif kind == "pvw":
                ok, msg = pvw_output_stop()
            elif kind == "passthrough":
                ok, msg = passthrough_output_stop()
            elif kind in ("play", "all"):
                ok, msg = program_onair(False)
            else:
                ok, msg = False, "알 수 없는 출력 종류입니다."
            self._json({"ok": ok, "message": msg,
                        "broadcast": broadcast_state()})
        elif u.path == "/api/hyperdeck/connect":
            d = self._body_json()
            deck = d.get("deck", 1)
            ip = (d.get("ip") or "").strip()
            if deck not in (1, 2) or not ip:
                self._json({"ok": False, "message": "하이퍼덱 번호와 IP를 넣어 주세요.",
                            **HYPERDECKS.status()})
                return
            save_settings({f"hyperdeck{deck}_ip": ip})
            ok, msg = HYPERDECKS.connect(deck, ip)
            _sync_hyperdeck_registry()
            self._json({"ok": ok, "message": msg, **HYPERDECKS.status()})
        elif u.path == "/api/hyperdeck/disconnect":
            d = self._body_json()
            ok, msg = HYPERDECKS.disconnect(d.get("deck", 1))
            _sync_hyperdeck_registry()
            self._json({"ok": ok, "message": msg, **HYPERDECKS.status()})
        elif u.path == "/api/hyperdeck/command":
            d = self._body_json()
            deck_no = d.get("deck", 1)
            ok, msg = HYPERDECKS.command(deck_no, d.get("action", ""))
            conflict = (None if ok else _lock_conflict_dict(
                HYPERDECKS.last_lock_conflict(deck_no)))
            payload = {"ok": ok, "message": msg, **HYPERDECKS.status(),
                       "confirmation": HYPERDECKS.confirmation(deck_no)}
            if conflict is not None:
                self._json(_with_lock_conflict(payload, conflict), 409)
            else:
                self._json(payload)
        elif u.path == "/api/hyperdeck/play-clip":
            d = self._body_json()
            deck_no = d.get("deck", 1)
            ok, msg = HYPERDECKS.play_clip(deck_no, d.get("clip", ""))
            conflict = (None if ok else _lock_conflict_dict(
                HYPERDECKS.last_lock_conflict(deck_no)))
            payload = {"ok": ok, "message": msg, **HYPERDECKS.status(),
                       "confirmation": HYPERDECKS.confirmation(deck_no)}
            if conflict is not None:
                self._json(_with_lock_conflict(payload, conflict), 409)
            else:
                self._json(payload)
        elif u.path == "/api/hyperdeck/cue-clip":
            d = self._body_json()
            deck_no = d.get("deck", 1)
            ok, msg = HYPERDECKS.cue_for_preview(deck_no,
                                                 d.get("clip", ""))
            conflict = (None if ok else _lock_conflict_dict(
                HYPERDECKS.last_lock_conflict(deck_no)))
            payload = {"ok": ok, "message": msg, **HYPERDECKS.status(),
                       "confirmation": HYPERDECKS.confirmation(deck_no)}
            if conflict is not None:
                self._json(_with_lock_conflict(payload, conflict), 409)
            else:
                self._json(payload)
        elif u.path == "/api/hyperdeck/upload":
            d = self._body_json()
            ok, msg, job = HYPERDECKS.start_upload(
                d.get("deck", 1), d.get("path", ""))
            self._json({"ok": ok, "message": msg, "job": job,
                        **HYPERDECKS.status()})
        elif u.path == "/api/hyperdeck/download":
            d = self._body_json()
            folder = (d.get("folder") or "").strip()
            if folder:
                save_settings({"hyperdeck_download_folder": folder})
            ok, msg, job = HYPERDECKS.start_download(
                d.get("deck", 1), d.get("name", ""), folder)
            self._json({"ok": ok, "message": msg, "job": job,
                        **HYPERDECKS.status()})
        elif u.path == "/api/xdcam/connect":
            d = self._body_json()
            ok, msg = XDCAM.connect(d.get("ip", ""), d.get("model", ""),
                                    d.get("user", ""), d.get("password", ""))
            self._json({"ok": ok, "message": msg, **XDCAM.status()})
        elif u.path == "/api/xdcam/disconnect":
            self._body_json()
            ok, msg = XDCAM.disconnect()
            self._json({"ok": ok, "message": msg, **XDCAM.status()})
        elif u.path == "/api/xdcam/download":
            d = self._body_json()
            folder = (d.get("folder") or "").strip()
            if folder:
                save_settings({"xdcam_download_folder": folder})
            ok, msg, job = XDCAM.start_download(d.get("name", ""), folder)
            self._json({"ok": ok, "message": msg, "job": job,
                        **XDCAM.status()})
        elif u.path == "/api/xdcam/backup":
            d = self._body_json()
            folder = (d.get("folder") or "").strip()
            if folder:
                save_settings({"xdcam_backup_folder": folder})
            ok, msg, job = XDCAM.start_backup(folder)
            self._json({"ok": ok, "message": msg, "job": job,
                        **XDCAM.status()})
        elif u.path == "/api/xdcam/upload":
            d = self._body_json()
            ok, msg, job = XDCAM.start_upload(d.get("path", ""))
            self._json({"ok": ok, "message": msg, "job": job,
                        **XDCAM.status()})
        elif u.path == "/api/update/check":
            self._body_json()
            UPDATER.check_async(force=True)
            self._json({**UPDATER.status(), "ok": True})
        elif u.path == "/api/update/apply":
            self._body_json()
            with _UPDATE_WORK_LOCK:
                busy = update_busy_reason()
                if busy:
                    self._json({**UPDATER.status(), "ok": False, "message": busy})
                    return
                ok, msg = UPDATER.apply_async()
            self._json({**UPDATER.status(), "ok": ok, "message": msg})
        elif u.path == "/api/update/restart":
            self._body_json()
            with _UPDATE_WORK_LOCK:
                busy = update_busy_reason()
                if busy:
                    self._json({**UPDATER.status(), "ok": False, "message": busy})
                    return
                ok, msg = UPDATER.restart()
            self._json({**UPDATER.status(), "ok": ok, "message": msg})
            if ok:
                schedule_server_shutdown()
        elif u.path == "/api/quit":
            # v2.3.6: 화면 [종료] 버튼. 창만 닫으면 서버가 백그라운드에
            # 남아 작업관리자에 계속 보이므로, 미디어를 정리하고
            # 프로세스까지 완전히 끝낸다.
            # v2.4.2: 녹화 중·저장 중(마무리) 모두 확인해, 녹화를 멈추고
            # 파일 저장이 끝난 뒤 종료한다 (stop_all_media 가 마무리까지 대기).
            self._body_json()
            rec_states = []
            for r in RECORDERS.values():
                try:
                    st = r.status()
                except Exception:
                    continue
                if st.get("recording") or st.get("saving"):
                    rec_states.append(st.get("state") or "recording")
            message = "Play-Recoder를 종료합니다."
            if rec_states:
                message = ("녹화를 멈추고 파일 저장(마무리)이 끝난 뒤 종료합니다…")
            self._json({"ok": True, "message": message,
                        "recording": any(s in ("recording", "starting")
                                         for s in rec_states),
                        "saving": bool(rec_states)})
            schedule_server_shutdown()
        elif u.path == "/api/upload/retry":
            self._body_json()
            self._json({"ok": True, "retried": UPLOADER.retry_failed()})
        elif u.path == "/api/playlist/save":
            d = self._body_json()
            name = re.sub(r'[\\/:*?"<>|]', "_", (d.get("name") or "").strip())
            if not name:
                self._json({"ok": False, "message": "이름을 넣어 주세요."})
                return
            migrate_legacy_playlists()
            PLAYLIST_DIR.mkdir(parents=True, exist_ok=True)
            (PLAYLIST_DIR / (name + ".json")).write_text(
                json.dumps({"name": name, "paths": d.get("paths", []),
                            "items": d.get("items", [])},
                           ensure_ascii=False, indent=2), encoding="utf-8")
            self._json({"ok": True, "message": f"'{name}' 플레이리스트를 저장했습니다."})
        elif u.path == "/api/evcr/import":
            # v2.3.9: Auto-News evcr-playlist/1.0 JSON 파일을 플레이리스트 항목으로
            d = self._body_json()
            payload = d.get("playlist") if isinstance(d.get("playlist"), dict) else d
            try:
                res = evcr_import_items(payload, source=str(d.get("source") or "file"))
            except ValueError as e:
                self._json({"ok": False, "message": str(e)})
                return
            self._json(res)
        elif u.path == "/api/evcr/fetch":
            # v2.3.9: Auto-News 서버의 GET /api/hooks/evcr?date=&news= 를 대신 불러온다
            d = self._body_json()
            res = evcr_fetch_remote(d.get("url") or load_settings().get("evcr_autonews_url") or "",
                                    date=str(d.get("date") or ""),
                                    news=str(d.get("news") or ""),
                                    token=str(d.get("token") or ""))
            self._json(res)
        elif u.path == "/api/reveal":
            # v2.3.9: 우클릭 메뉴 '파일 위치 열기' — 탐색기·Finder에서 그 파일을 고른다
            d = self._body_json()
            ok, message = reveal_in_file_manager(str(d.get("path") or ""))
            self._json({"ok": ok, "message": message})
        elif u.path == "/api/upload":
            # 윈도우 탐색기에서 끌어다 놓은 파일 복사본을 받는다.
            # 같은 이름이 이미 있으면 덮어쓰지 않고 번호를 붙인다
            # (목록에 이미 들어간 같은 이름 파일이 바뀌면 안 된다).
            # v2.4.2: 임시 파일에 받아 Content-Length 와 받은 바이트가 같을
            # 때만 최종 이름으로 바꾼다 (잘린 업로드를 성공 처리하지 않음).
            q = urllib.parse.parse_qs(u.query)
            name = Path(q.get("name", ["upload.mp4"])[0]).name
            if Path(name).suffix.lower() not in VIDEO_EXTS:
                # 영상만 받는다 (예전에는 ffmpeg.exe 같은 실행 파일도 올라가
                # ffmpeg_path 로 지정되면 원격 코드 실행이 됐다).
                self._json({"ok": False,
                            "message": "영상 파일만 올릴 수 있습니다 "
                                       "(" + ", ".join(sorted(VIDEO_EXTS)) + ")"}, 400)
                return
            try:
                n = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                n = 0
            if n <= 0:
                self._json({"ok": False,
                            "message": "업로드 파일 크기(Content-Length)를 알 수 없습니다."}, 411)
                return
            UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
            tmp = UPLOAD_DIR / (".part_" + secrets.token_hex(8) + "_" + name)
            received = 0
            dest = None
            try:
                with open(tmp, "wb") as f:
                    remaining = n
                    while remaining > 0:
                        chunk = self.rfile.read(min(1 << 20, remaining))
                        if not chunk:
                            break
                        f.write(chunk)
                        remaining -= len(chunk)
                        received += len(chunk)
                if received != n:
                    raise IOError(f"받은 크기가 Content-Length 와 다릅니다 "
                                  f"({received}/{n}바이트)")
                dest = _reserve_upload_path(name)
                os.replace(tmp, dest)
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
                self._json({"ok": False,
                            "message": f"업로드를 마치지 못해 저장하지 않았습니다: {e}"}, 400)
                return
            info = probe(dest)
            self._json({"ok": bool(info), "info": info})
        else:
            self._json({"error": "not found"}, 404)


SERVER = None  # 자동 업데이트 재시작 때 종료시키기 위해 보관
_EXIT = os._exit  # 시험에서 바꿔 끼울 수 있게 (프로세스를 실제로 끝내지 않고 확인)


# --- Broadcast OS Core (Phase 2) 비침습 브리지 --------------------------
# 기존 재생·녹화·송출 흐름은 그대로 두고, 읽기 전용 상태 조회(GET /api/os/status)
# 용도로 app.bootstrap → app.application 의 Core 인스턴스만 조립한다.
_BROADCAST_OS = None
_BROADCAST_OS_ERROR = ""


def broadcast_os():
    """Broadcast OS Core 인스턴스를 반환한다 (실패해도 기존 기능에는 영향 없음)."""
    global _BROADCAST_OS, _BROADCAST_OS_ERROR
    if _BROADCAST_OS is None:
        try:
            _BROADCAST_OS = _init_broadcast_os(app_version=APP_VERSION)
        except Exception as e:  # 방어용: Core 초기화 실패가 서버를 막지 않는다
            _BROADCAST_OS_ERROR = str(e)
    if _BROADCAST_OS is not None:
        try:
            _attach_program_adapter(_BROADCAST_OS)
        except Exception:
            pass
        try:
            _attach_media_observer(_BROADCAST_OS)
        except Exception:
            pass
        try:
            _attach_hardware_wiring(_BROADCAST_OS)
        except Exception:
            pass
    return _BROADCAST_OS


# --- Broadcast OS v2.4.1: 실경로 HardwareLockManager·장치 레지스트리 연결 ---
# server.py 의 실제 출력·녹화·HyperDeck 명령 경로가 이 잠금을 먼저 얻는다.
_DL_OWNERSHIP_CHANNELS = {
    "pgm_out": (("pgm_video", "pgm_audio"), "playout"),
    "pvw_out": (("pvw_video", "pvw_audio"), "preview_engine"),
}


def _hardware_locks():
    """현재 Broadcast OS 앱의 HardwareLockManager (초기화 실패 시 None)."""
    try:
        app = broadcast_os()
    except Exception:
        app = None
    return getattr(app, "hardware_locks", None) if app is not None else None


def _output_ownership():
    try:
        app = broadcast_os()
    except Exception:
        app = None
    return getattr(app, "output_ownership", None) if app is not None else None


def _decklink_lock_resource(role, device, direction="out"):
    """역할·장치 → 실장비 잠금 자원 ID.

    실제 DeckLink/UltraStudio 장치는 물리 포트 자원 ``decklink.device:<장치>``.
    UltraStudio 4K Mini 같은 풀듀플렉스 장치는 방향을 나눠 ``:out``/``:in``
    으로 입력·출력 동시 사용을 허용한다. __test__·파일 출력은 역할 자원
    ``decklink.role:<역할>`` 을 쓴다.
    """
    dev = str(device or "").strip()
    if dev and dev != "__test__" and not dev.startswith("file:"):
        if is_full_duplex_device(dev):
            return f"decklink.device:{dev}:{direction}"
        return f"decklink.device:{dev}"
    return f"decklink.role:{role}"


def _preview_lease_still_held(lm, resource, lease_id):
    """미리보기가 잡은 입력 잠금이 아직 그대로인지 (녹화가 선점하면 False)."""
    try:
        held = lm.owner_of(resource)
    except Exception:
        return False
    return bool(held and held.get("owner") == PREVIEW_LOCK_OWNER
                and held.get("lease_id") == lease_id)


def _lock_conflict_dict(res):
    """HardwareLockManager 실패 결과를 일관된 충돌 응답 dict 로 정리한다."""
    if not isinstance(res, dict) or res.get("ok"):
        return None
    out = dict(res)
    out.setdefault("code", RESOURCE_LOCKED)
    if not out.get("message"):
        out["message"] = (f"{out['code']}: {out.get('resource', '')} 자원을 "
                          f"사용할 수 없습니다.")
    return out


def _with_lock_conflict(payload, conflict):
    """응답에 RESOURCE_LOCKED 구조 필드를 붙인다(409 응답용)."""
    conflict = _lock_conflict_dict(conflict)
    if conflict is None:
        return dict(payload)
    out = dict(payload)
    out["ok"] = False
    out["code"] = conflict.get("code", RESOURCE_LOCKED)
    out["owner"] = conflict.get("owner")
    out["resource"] = conflict.get("resource")
    out["reason"] = conflict.get("reason")
    out["conflict"] = conflict
    if not out.get("message"):
        out["message"] = conflict.get("message", "")
    return out


def _acquire_ownership_channels(role, owner, item_id=""):
    """OutputOwnership 의 PGM/PVW 채널 소유권을 1:1 로 함께 잡는다(fail-closed).

    반환: ``(conflict_or_None, newly_acquired_channels)`` — 이미 같은 소유자
    (PlayoutEngine 등)가 갖고 있던 채널은 새로 얻은 것이 아니므로 해제 대상에서 뺀다.
    """
    spec = _DL_OWNERSHIP_CHANNELS.get(role)
    oo = _output_ownership()
    if spec is None or oo is None:
        return None, []
    channels, engine = spec
    newly = []
    for ch in channels:
        try:
            res = oo.acquire(ch, owner, engine=engine, item_id=str(item_id or ""))
        except Exception as exc:
            res = {"ok": False, "reason": f"ownership_error: {exc}"}
        if not res.get("ok") and res.get("reason") != "already_owner":
            for done in newly:
                try:
                    oo.release(done, owner, reason="acquire_rollback")
                except Exception:
                    pass
            cur = None
            try:
                cur = oo.owner(ch)
            except Exception:
                cur = None
            return {
                "ok": False, "code": RESOURCE_LOCKED,
                "reason": str(res.get("reason") or "ownership_conflict"),
                "resource": str(ch),
                "owner": (cur or {}).get("consumer_id"),
                "message": (f"RESOURCE_LOCKED: {ch} 출력 채널은 "
                            f"{(cur or {}).get('consumer_id') or '다른 소유자'} "
                            f"이(가) 사용 중입니다 "
                            f"({res.get('reason', 'ownership_conflict')})."),
                "conflict": True,
            }, newly
        if res.get("reason") == "acquired":
            newly.append(ch)
    return None, newly


def _release_ownership_channels(channels, owner, reason="released"):
    oo = _output_ownership()
    if oo is None:
        return
    for ch in (channels or []):
        try:
            oo.release(ch, owner, reason=reason)
        except Exception:
            pass


def _attach_hardware_wiring(app):
    """Broadcast OS 앱의 DeviceManager 를 서버 실장비 목록·HyperDeck 레지스트리에 연결."""
    dm = getattr(app, "device_manager", None)
    if dm is not None and not getattr(dm, "_server_wired", False):
        try:
            dm.set_probes(probe=_cached_decklink_probe, gpu_probe=detect_gpu)
            dm._server_wired = True
        except Exception:
            pass
    _sync_hyperdeck_registry(app)


def _cached_decklink_probe(force=False):
    """서버 DeckLink 장치 캐시만 돌려준다 (상태 조회가 ffmpeg 를 새로 띄우지 않게)."""
    if force:
        detail, _note = decklink_devices_detail(force=True)
        return detail
    cache = _DECKLINK_DETAIL_CACHE
    if cache.get("detail") is not None:
        return [dict(d) for d in cache["detail"]]
    return []


def _hyperdeck_registry_entries():
    entries = []
    try:
        settings = load_settings()
    except Exception:
        settings = {}
    for idx, deck in sorted(getattr(HYPERDECKS, "decks", {}).items()):
        try:
            st = deck.status(refresh=False)
        except Exception:
            st = {"connected": False, "state": "연결 안 됨"}
        ip_text = (getattr(deck, "ip_text", "") or
                   str(settings.get(f"hyperdeck{idx}_ip", "") or ""))
        host, port = parse_hyperdeck_host(ip_text)
        connected = bool(st.get("connected"))
        entries.append({
            "device_id": f"hyperdeck:{idx}",
            "device_type": "hyperdeck",
            "name": f"HyperDeck {idx}",
            "model": str(st.get("model") or getattr(deck, "model", "") or ""),
            "host": host, "port": port,
            "input_channels": 0, "output_channels": 1, "audio_channels": 2,
            "capabilities": ["playback", "record"],
            "resources": [f"hyperdeck:{idx}"],
            "status": "online" if connected else "offline",
            "device_status": ("connect" if connected else "offline"),
            "connected": connected,
            "current_mode": str(st.get("raw_status") or st.get("state") or ""),
            "hardware_required": not connected,
            "metadata": {
                "state": st.get("state", ""),
                "raw_status": st.get("raw_status", ""),
                "timecode": st.get("timecode", ""),
                "remaining": st.get("remaining"),
                "slot_status": st.get("slot_status", ""),
                "volume": st.get("volume", ""),
                "video_format": st.get("video_format", ""),
                "clip_name": st.get("clip_name", ""),
                "error": st.get("error", ""),
                "control_protocol": "tcp",
                "last_command": dict(getattr(deck, "last_command", {}) or {}),
            },
        })
    return entries


def _sync_hyperdeck_registry(app=None):
    app = app if app is not None else globals().get("_BROADCAST_OS")
    if app is None:
        return
    dm = getattr(app, "device_manager", None)
    if dm is None:
        return
    try:
        for entry in _hyperdeck_registry_entries():
            dm.register_device(entry)
    except Exception:
        pass


def _sync_decklink_registry(detail=None):
    """DeckLink 상세 목록을 이미 떠 있는 Broadcast OS 레지스트리에 반영한다."""
    app = globals().get("_BROADCAST_OS")
    if app is None:
        return
    dm = getattr(app, "device_manager", None)
    if dm is None or detail is None:
        return
    try:
        dm.sync_decklink_detail(detail)
    except Exception:
        pass


def _hyperdeck_lock_owner(action):
    if action == "record":
        return "recording"
    if action == "play":
        return "playback"
    return None


_HD_EXPECTED_STATE = {"play": "play", "record": "record", "stop": "stopped"}


def _hyperdeck_acquire(deck, owner, action, priority=None):
    """HyperDeck 전송(재생/녹화) 잠금을 얻는다. 실패하면 충돌 dict."""
    try:
        resource = f"hyperdeck:{int(deck.index)}"
    except Exception:
        resource = f"hyperdeck:{deck.index}"
    lm = _hardware_locks()
    if lm is None:      # Broadcast OS 초기화 실패: 기존 동작 보존
        return {"ok": True, "resource": resource, "lease_id": None,
                "owner": owner, "reason": "no_lock_manager"}
    if priority is None:
        priority = PRIORITY_RECORD if action == "record" else PRIORITY_PGM
    res = lm.acquire(resource, owner, priority=priority, ttl=None,
                     engine="hyperdeck",
                     meta={"action": action, "index": getattr(deck, "index", 0),
                           "host": getattr(deck, "host", ""),
                           "port": getattr(deck, "port", HYPERDECK_CONTROL_PORT)})
    if res.get("ok"):
        res["owner"] = owner
        return res
    return _lock_conflict_dict(res) or res


def _hyperdeck_release(deck, owner=None, lease_id=None, reason="released"):
    lm = _hardware_locks()
    if lm is None:
        return {"ok": True, "reason": "no_lock_manager"}
    resource = f"hyperdeck:{getattr(deck, 'index', '')}"
    try:
        return lm.release(resource, owner=owner, lease_id=lease_id, reason=reason)
    except Exception as exc:
        return {"ok": False, "reason": str(exc)}


# --- Broadcast OS Phase 3: 핵심 /api/program 명령 라우팅 어댑터 ---------
# 기존 ProgramPlayer 동작(결과·메시지·응답 상태)은 한 글자도 바꾸지 않는다.
# 가능한 명령만 StateManager → PlayoutEngine → OutputOwnership 경로를 거치고,
# 상태가 맞지 않으면 기존 메서드를 그대로 실행하는 폴백으로 보존한다.
_PROGRAM_OS_ROUTES = {
    "play": "PLAY",
    "take": "TAKE",
    "pause": "PAUSE",
    "stop": "STOP",
    "resume": "RESUME",
    "hold": "HOLD",
}
_PROGRAM_OS_ADAPTER = None


class _ProgramPlayoutAdapter:
    """PlayoutEngine ↔ 기존 PROGRAM(ProgramPlayer) 파사드 어댑터.

    실제 조작은 기존 ProgramPlayer 가 하고(legacy_call), 이 어댑터는
    confirm_output 확인과 읽기 전용 상태 관찰만 제공한다.
    """
    name = "ProgramPlayer"

    def __init__(self, player_getter):
        self._player_getter = player_getter

    @property
    def player(self):
        return self._player_getter()

    def confirm_on_air(self):
        p = self.player
        with p.lock:
            return p.mode == "play"

    def confirm_stopped(self):
        p = self.player
        with p.lock:
            return p.mode == "stop"

    def can_execute(self, command, context=None):
        p = self.player
        with p.lock:
            if command == "PAUSE":
                return p.mode == "play"
            if command == "RESUME":
                return p.mode == "pause"
        return True

    def status(self):
        """ProgramPlayer 상태를 읽기 전용 dict 로 요약한다(가벼운 복사)."""
        p = self.player
        with p.lock:
            item = p.current_item()
            std = p.std
            total = 0.0
            position = 0.0
            if item and not is_live_item(item):
                total = p.item_frames(item) * std["den"] / std["num"]
                position = round(p.position * std["den"] / std["num"], 3)
            return {
                "mode": p.mode,
                "current": p.current,
                "item": (item or {}).get("name", ""),
                "position": position,
                "duration": round(total, 3),
                "live": is_live_item(item),
                "pvw_index": p.pvw_index,
                "pvw_ready": bool(p.pvw_ready),
                "pvw_pending": bool(p.pvw_pending),
                "pvw_error": p.pvw_error,
                "loop": p.loop,
            }


def _program_playout_adapter():
    global _PROGRAM_OS_ADAPTER
    if _PROGRAM_OS_ADAPTER is None:
        _PROGRAM_OS_ADAPTER = _ProgramPlayoutAdapter(lambda: PROGRAM)
    return _PROGRAM_OS_ADAPTER


def _attach_program_adapter(app):
    engine = getattr(app, "playout_engine", None)
    if engine is None:
        return
    adapter = _program_playout_adapter()
    if getattr(engine, "adapter", None) is not adapter:
        try:
            app.set_playout_adapter(adapter)
        except Exception:
            set_adapter = getattr(engine, "set_adapter", None)
            if callable(set_adapter):
                set_adapter(adapter)


# --- Broadcast OS Phase 4: 기존 PROGRAM 미디어 상태 읽기 전용 관찰 ---------
def _program_media_status():
    """기존 ProgramPlayer·FFmpeg 상태를 읽기 전용으로 요약한다(동작 변경 없음).

    Phase 4 미디어 파이프라인은 아직 실제 재생을 대체하지 않으므로,
    서버에서는 이 관찰값만 ``/api/os/status`` 의 ``media.legacy`` 로 노출한다.
    """
    p = PROGRAM
    ff = ffmpeg_status()
    with p.lock:
        std = dict(p.std or {})
        decs = getattr(p, "decoders", None) or {}
        decoders_alive = {}
        for slot in ("A", "B"):
            dec = decs.get(slot) if isinstance(decs, dict) else None
            try:
                decoders_alive[slot] = bool(dec is not None and dec.alive)
            except Exception:
                decoders_alive[slot] = False
        item = p.current_item()
        lipsync = _decoder_audio_stats(
            decs.get(getattr(p, "active", "A")) if isinstance(decs, dict) else None)
        return {
            "source": "ProgramPlayer",
            "mode": p.mode,
            "standard": f"{std.get('num', 0)}/{std.get('den', 1)}",
            "width": std.get("w", 0),
            "height": std.get("h", 0),
            "current": p.current,
            "item": (item or {}).get("name", ""),
            "decoders_alive": decoders_alive,
            "frames_out": int(getattr(p, "frames_out", 0) or 0),
            "dropped": int(getattr(p, "dropped", 0) or 0),
            "audio_rate": AUDIO_RATE,
            "av_offset_ms": lipsync["av_offset_ms"],
            "audio_late_ms": lipsync["audio_late_ms"],
            "audio_dropped_bytes": lipsync["audio_dropped_bytes"],
            "audio_delay_ms": lipsync["audio_delay_ms"],
            "lipsync": lipsync,
            "ffmpeg": {"ok": bool(ff.get("ok")),
                        "path": ff.get("path", ""),
                        "message": ff.get("message", "")},
            "clock": "time.monotonic",
        }


def _attach_media_observer(app):
    """Phase 4 미디어 파이프라인에 읽기 전용 관찰자를 연결한다(관문 아님)."""
    mp = getattr(app, "media_pipeline", None)
    fn = getattr(mp, "set_legacy_observer", None)
    if callable(fn):
        fn(_program_media_status)


def _program_command(action, legacy):
    """핵심 ProgramPlayer 조작을 Broadcast OS 경로로 보내고 기존 결과를 그대로 돌려준다.

    StateManager 상태표상 명령이 맞지 않거나 경로 오류가 나면 기존 동작을
    그대로 보존한다. 예외는 기존 Handler 와 같은 문구로 돌려준다.
    """
    try:
        app = broadcast_os()
    except Exception:
        app = None
    engine = getattr(app, "playout_engine", None) if app is not None else None
    command = _PROGRAM_OS_ROUTES.get(str(action or "").lower())
    if engine is None or command is None or not hasattr(engine, "submit_command"):
        return legacy()
    try:
        result = engine.submit_command(command, source="ui",
                                       legacy_call=legacy,
                                       allow_fallback=True)
        legacy_res = result.get("legacy") or {}
        return bool(legacy_res.get("ok")), legacy_res.get("message", "")
    except Exception as e:  # 라우팅 오류가 기존 동작을 막지 않는다
        return False, f"프로그램 명령 실패: {e}"


def broadcast_os_status():
    """GET /api/os/status 응답: Core 상태·출력 소유권·자원 요약·잠금·장치 레지스트리·최근 이벤트."""
    try:
        app = broadcast_os()
        if app is None:
            return {"ok": False, "message": "Broadcast OS Core를 초기화하지 못했습니다.",
                    "error": _BROADCAST_OS_ERROR}
        # v2.4.1: HyperDeck·DeckLink 장치 레지스트리를 최신으로 맞춘 뒤 읽기 전용 스냅샷
        _sync_hyperdeck_registry(app)
        try:
            app.device_manager.discover()
        except Exception:
            pass
        snap = app.status_snapshot()
        return {"ok": True, **snap}
    except Exception as e:  # 방어용
        return {"ok": False, "message": f"Broadcast OS 상태 조회 실패: {e}"}


def stop_all_media(timeout=4.0, finalize_timeout=300.0):
    """녹화·미리보기·모니터·송출·출력 ffmpeg를 모두 끝낸다.

    업데이트 교체 전에 자식 프로세스가 남아 있으면 exe/ffmpeg 파일이 잠겨
    새 파일로 바꾸지 못하고 재시작이 멈춘 것처럼 보인다. 그래서 끄기 전에
    반드시 먼저 정리한다. 한 곳이 매달려도 전체가 늦어지지 않게 각각
    스레드에서 멈추고 정해진 시간까지만 기다린다.

    v2.4.2: 녹화 중(recording)이면 멈춰서 파일을 저장하게 하고, 이미 저장
    중(saving — MP4 마무리)인 채널도 끝날 때까지 기다린다 (finalize_timeout).
    """
    calls = []
    for rec in RECORDERS.values():
        def stop_rec(r=rec):
            try:
                st = r.status()
                # recording 일 때만 멈춘다. saving 은 이미 다른 스레드가
                # _finalize 를 돌리는 중이므로 아래에서 끝나기를 기다린다.
                if st.get("recording"):
                    r.stop()          # 녹화 중이면 q 신호 → _finalize 로 마무리
            except Exception:
                pass
        calls.append(stop_rec)
    calls.append(MONITOR.stop)
    calls.append(lambda: PROGRAM_OUT.stop())
    calls.append(lambda: PVW_OUT.stop())
    calls.append(lambda: PASSTHROUGH_OUT.stop())
    calls.append(lambda: PROGRAM_FEED.stop())
    calls.append(lambda: PVW_FEED.stop())
    calls.append(lambda: STREAMER.stop("업데이트 재시작으로 송출을 멈췄습니다."))
    for kind in list(OUTPUTTER.status().keys()):
        calls.append(lambda k=kind: OUTPUTTER.stop(k))

    threads = []
    for call in calls:
        def run(c=call):
            try:
                c()
            except Exception:
                pass
        t = threading.Thread(target=run, daemon=True)
        t.start()
        threads.append(t)
    end = time.time() + max(0.1, timeout)
    for t in threads:
        t.join(max(0.0, end - time.time()))
    # 녹화 파일 마무리(리먹스)는 오래 걸릴 수 있다 — 저장 중인 채널이 모두
    # 끝날 때까지 따로 기다린다. 여기서 기다리지 않고 프로세스를 끊으면
    # .remux.mp4 가 반쯤 쓰인 채로 남고 MP4 가 완성되지 않는다.
    fin_end = time.time() + max(0.0, float(finalize_timeout or 0))
    while True:
        busy = False
        for rec in RECORDERS.values():
            try:
                st = rec.status()
            except Exception:
                continue
            if st.get("recording") or st.get("saving"):
                busy = True
                break
        if not busy or time.time() >= fin_end:
            break
        time.sleep(0.1)
    # 그래도 살아 있는 ffmpeg는 강제로 끝낸다 (파일 잠금 해제)
    leftover = [getattr(rec, "proc", None) for rec in RECORDERS.values()]
    # v2.3.6: 출력·미리보기·모니터 ffmpeg도 남으면 강제 종료한다
    for obj in (PROGRAM_OUT, PVW_OUT, PASSTHROUGH_OUT,
                PROGRAM_FEED, PVW_FEED, MONITOR, STREAMER):
        leftover.append(getattr(obj, "proc", None))
    for dec in list(getattr(PROGRAM, "decoders", {}).values()):
        leftover.append(getattr(dec, "proc", None))
    for kind in list(OUTPUTTER.status().keys()):
        info = OUTPUTTER.procs.get(kind) if hasattr(OUTPUTTER, "procs") else None
        if info:
            leftover.append(info.get("proc"))
    for proc in leftover:
        try:
            if proc is not None and proc.poll() is None:
                proc.kill()
        except Exception:
            pass


def schedule_server_shutdown(delay=0.3):
    """응답을 보낸 뒤 서버를 확실히 끝낸다 (업데이터가 파일을 교체하고 다시 켠다).

    브라우저가 응답을 받을 짧은 시간만 기다린 뒤, 남은 ffmpeg를 정리하고
    os._exit로 프로세스를 즉시 끝낸다. shutdown()이 매달려도 영향이 없게
    별도 스레드에 맡기고 기다리지 않는다 (예전에는 여기서 멈춰 교체가
    시작되지 않는 일이 있었다).
    """
    def _stop():
        time.sleep(max(0.0, delay))
        # 실제 재시작 직전에 방송 작업 상태를 다시 확인한다 (방송 중이면 강제 종료하지 않는다)
        try:
            restarting = (getattr(UPDATER, "state", "") == "restarting")
        except Exception:
            restarting = False
        if restarting:
            reason = update_busy_reason()
            if reason:
                try:
                    UPDATER.abort_restart(reason)
                except Exception:
                    pass
                try:
                    log_event("update", "재시작 취소 — " + reason)
                except Exception:
                    pass
                return
        try:
            stop_all_media()
        except Exception:
            pass
        if restarting:
            # 미디어를 정리한 뒤에 업데이터 스크립트를 띄운다
            try:
                script = getattr(UPDATER, "script", None)
                ok, err = (UPDATER._launch_updater(script) if script
                           else (False, "업데이터 스크립트가 없습니다."))
            except Exception as e:
                ok, err = False, str(e)
            if not ok:
                try:
                    UPDATER.abort_restart(f"재시작을 시작하지 못했습니다: {err}")
                except Exception:
                    pass
                try:
                    log_event("update", f"재시작 실행 실패: {err}")
                except Exception:
                    pass
                return
        try:
            if SERVER is not None:
                threading.Thread(target=SERVER.shutdown, daemon=True).start()
                time.sleep(0.2)
                try:
                    SERVER.server_close()
                except Exception:
                    pass
        except Exception:
            pass
        for stream in (sys.stdout, sys.stderr):
            try:
                if stream:
                    stream.flush()
            except Exception:
                pass
        _EXIT(0)
    threading.Thread(target=_stop, daemon=True).start()


def windows_desktop_dir():
    """윈도우 바탕화면 실제 경로 (OneDrive로 옮겨진 경우 포함)."""
    try:
        import winreg
        with winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                r"Software\Microsoft\Windows\CurrentVersion\Explorer\Shell Folders") as key:
            value, _ = winreg.QueryValueEx(key, "Desktop")
        desktop = Path(os.path.expandvars(value))
        if desktop.is_dir():
            return desktop
    except Exception:
        pass
    candidates = []
    for var in ("USERPROFILE", "OneDrive", "OneDriveConsumer"):
        base = os.environ.get(var)
        if base:
            candidates.append(Path(base) / "Desktop")
    for candidate in candidates:
        if candidate.is_dir():
            return candidate
    return candidates[0] if candidates else None


def _ps_quote(value):
    return "'" + str(value).replace("'", "''") + "'"


def shortcut_powershell_script(shortcut, target):
    """바탕화면 .lnk 바로가기를 만드는 PowerShell 명령."""
    return (
        "$s = (New-Object -ComObject WScript.Shell).CreateShortcut("
        f"{_ps_quote(shortcut)}); "
        f"$s.TargetPath = {_ps_quote(target)}; "
        f"$s.WorkingDirectory = {_ps_quote(Path(target).parent)}; "
        f"$s.IconLocation = {_ps_quote(str(target) + ',0')}; "
        "$s.Description = 'Play-Recoder'; "
        "$s.Save()")


def ensure_desktop_shortcut(target=None, desktop=None, marker=None,
                            runner=None):
    """exe 첫 실행 때 바탕화면에 바로가기를 만든다. 실패해도 실행은 계속.

    한 번 만든 뒤 사용자가 바로가기를 지우면 다시 만들지 않는다
    (표식 파일에 만든 exe 경로를 적어 두고, exe 위치가 바뀐 경우에만 갱신).
    """
    if os.environ.get("PLAYRECODER_NO_SHORTCUT"):
        return False, ""
    if target is None:
        if getattr(sys, "frozen", False):
            target = Path(sys.executable).resolve()
        elif (BASE / "Play-Recoder.exe").exists():
            target = (BASE / "Play-Recoder.exe").resolve()
        else:
            return False, ""  # 개발용 python 실행에서는 만들지 않음
    target = Path(target)
    # 설치형에서 바탕화면 아이콘 작업을 해제했으면 서버가 다시 만들지 않는다
    try:
        if (target.parent / ".no_desktop_shortcut").is_file():
            return False, ""
    except OSError:
        pass
    if desktop is None:
        if os.name != "nt":
            return False, ""
        desktop = windows_desktop_dir()
        if desktop is None:
            return False, "바탕화면 폴더를 찾지 못해 바로가기를 만들지 못했습니다."
    desktop = Path(desktop)
    shortcut = desktop / "Play-Recoder.lnk"
    marker = Path(marker) if marker else BASE / ".desktop_shortcut_done"
    try:
        if marker.read_text(encoding="utf-8").strip() == str(target):
            return False, ""
    except Exception:
        pass
    cmd = ["powershell", "-NoProfile", "-NonInteractive",
           "-ExecutionPolicy", "Bypass", "-Command",
           shortcut_powershell_script(shortcut, target)]
    try:
        if runner is None:
            result = _run_hidden(cmd, capture_output=True, text=True,
                                    timeout=15)
        else:
            result = runner(cmd)
        if getattr(result, "returncode", 1) != 0 or not shortcut.exists():
            return False, "바탕화면 바로가기를 만들지 못했습니다."
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text(str(target), encoding="utf-8")
    except Exception:
        return False, "바탕화면 바로가기를 만들지 못했습니다."
    return True, f"바탕화면에 바로가기를 만들었습니다: {shortcut}"


def _os_open_url(url):
    if os.name == "nt":
        os.startfile(url)  # noqa: S606 - 기본 브라우저로 주소 열기
        return True
    opener = "open" if sys.platform == "darwin" else "xdg-open"
    _popen_hidden([opener, url], stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL)
    return True


def open_browser(url, opener=None, starter=None):
    """기본 브라우저로 화면을 연다. 실패하면 OS 기본 연결로 한 번 더."""
    if opener is None:
        import webbrowser
        opener = webbrowser.open_new_tab
    try:
        if opener(url):
            return True
    except Exception:
        pass
    try:
        return bool((starter or _os_open_url)(url))
    except Exception:
        return False


def ui_window_already_open(url, fetcher=None):
    """이미 실행 중인 서버에 살아 있는 화면 창이 있는지 묻는다.

    True면 새 탭을 열지 않는다(창이 늘어나 소리가 겹치는 원인).
    확인이 안 되면(옛 버전 등) None을 돌려줘 기존처럼 열어 준다.
    """
    try:
        if fetcher is None:
            with urllib.request.urlopen(url + "api/ui/status",
                                        timeout=1.5) as r:
                data = json.loads(r.read().decode("utf-8"))
        else:
            data = fetcher(url + "api/ui/status")
        return bool(data.get("active"))
    except Exception:
        return None


def program_auto_onair():
    """시작 시 장치만 점검한다. 덱링크 출력은 스탠바이 ON으로만 켠다."""
    try:
        if not load_settings().get("auto_output", True):
            return
        try:
            env = decklink_environment()       # 시작 시 FFmpeg·DeckLink 지원·장치 확인
            log_event("decklink", f"시작 점검: state={env.get('state')} "
                                  f"ffmpeg={env.get('ffmpeg', {}).get('path', '')} "
                                  f"장치={len(env.get('devices') or [])}개")
        except Exception as e:
            log_event("decklink", f"시작 점검 실패: {e}")
        log_event("program", "덱링크 출력은 스탠바이 ON으로만 켜집니다")
    except Exception as e:
        log_event("program", f"자동 송출 시작 오류: {e}")


def self_check_info():
    """--self-check 출력용: 묶인 앱에서 경로·화면파일·ffmpeg·쓰기 가능 여부를 확인한다."""
    info = {
        "version": APP_VERSION, "platform": sys.platform,
        "frozen": bool(getattr(sys, "frozen", False)),
        "base": str(BASE), "data_dir": str(APP_DATA),
        "static": str(STATIC),
        "static_index": (STATIC / "index.html").is_file(),
        "ffmpeg": FFMPEG, "ffprobe": FFPROBE,
        "ffmpeg_status": ffmpeg_status(),
    }
    try:
        APP_DATA.mkdir(parents=True, exist_ok=True)
        probe = APP_DATA / ".write-check"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
        info["writable"] = True
    except Exception as e:
        info["writable"] = False
        info["write_error"] = str(e)
    return info


def _startup_log_stream():
    """콘솔 없는 빌드(console=False)에서 print·오류 출력이 사라지지 않게 로그 파일로 보낸다."""
    try:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        return open(LOG_FILE, "a", encoding="utf-8", buffering=1)
    except Exception:
        try:
            return open(os.devnull, "w", encoding="utf-8")
        except Exception:
            return None


def _install_crash_logging():
    """처리되지 않은 예외(메인·스레드)를 logs/play-recoder.log 에 남긴다 (v2.3.1).

    console=False 빌드는 창 없이 조용히 죽어 원인을 볼 수 없었다 → 파일에 남긴다.
    """
    def _hook(exc_type, exc, tb):
        try:
            log_event("crash", "".join(traceback.format_exception(exc_type, exc, tb)))
        except Exception:
            pass
    try:
        sys.excepthook = _hook
    except Exception:
        pass
    try:
        def _thread_hook(args):
            try:
                log_event("crash", "스레드 " + str(getattr(args, "thread", "")) + ": "
                          + "".join(traceback.format_exception(
                              args.exc_type, args.exc_value, args.exc_traceback)))
            except Exception:
                pass
        threading.excepthook = _thread_hook
    except Exception:
        pass


def main():
    global SERVER
    # PyInstaller 창 모드(console=False)에서는 sys.stdout/stderr 가 None 일 수 있다.
    # v2.3.1: 버리지 않고 logs/play-recoder.log 로 보내 기동 오류를 남긴다.
    if sys.stdout is None or sys.stderr is None:
        stream = _startup_log_stream()
        if sys.stdout is None and stream is not None:
            sys.stdout = stream
        if sys.stderr is None and stream is not None:
            sys.stderr = stream
    _install_crash_logging()
    try:
        log_event("startup", f"Play-Recoder v{APP_VERSION} 시작 (pid={os.getpid()}, "
                             f"frozen={bool(getattr(sys, 'frozen', False))}, "
                             f"platform={sys.platform}, base={BASE}, static={STATIC})")
    except Exception:
        pass
    try:
        broadcast_os()  # Broadcast OS Core 초기화 (실패해도 기존 기동은 계속)
    except Exception as e:
        log_event("startup", f"Broadcast OS Core 초기화 실패(기동은 계속): {e}")
    if "--version" in sys.argv:
        print(f"Play-Recoder {APP_VERSION}")
        return
    if "--self-check" in sys.argv:
        info = self_check_info()
        print(json.dumps(info, ensure_ascii=False))
        if not (info.get("static_index") and info.get("writable")):
            sys.exit(1)
        return
    try:
        APP_DATA.mkdir(parents=True, exist_ok=True)
    except Exception:
        pass
    # 중단된 맥 업데이트(.app.old)가 있으면 되살리거나 정리한다
    try:
        UPDATER.recover_interrupted_update()
    except Exception:
        pass
    UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    url = f"http://127.0.0.1:{PORT}/"
    if "--no-shortcut" not in sys.argv:
        _, message = ensure_desktop_shortcut()
        if message:
            print(message, flush=True)
    try:
        server = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    except OSError as e:
        import errno
        if e.errno == errno.EADDRINUSE:
            # 이미 실행 중이면 오류로 죽지 않는다. 화면 창이 이미 열려
            # 있으면 새 탭을 또 열지 않는다 — 창이 2~3개가 되면 창마다
            # 미리보기 소리가 나서 겹쳐 울린다(v2.2.1). 창이 닫힌
            # 상태면 기존처럼 열어 준다.
            print(f"Play-Recoder가 이미 실행 중입니다: {url}", flush=True)
            if "--no-browser" not in sys.argv:
                if ui_window_already_open(url):
                    print("화면 창이 이미 열려 있어 새 창을 열지 않습니다.",
                          flush=True)
                else:
                    open_browser(url)
            return
        raise
    SERVER = server
    print(f"Play-Recoder v{APP_VERSION}: {url}", flush=True)
    print(f"ffmpeg: {FFMPEG}")
    # v2.3.9: E-VCR 클립 목록 전용 읽기 전용 포트 (Auto-News가 GET /api/clips 로 조회)
    # 메인 서버(127.0.0.1)는 그대로 로컬 전용이고, 이 포트만 LAN에 열린다.
    if EVCR_CLIPS_PORT > 0:
        try:
            clips_server = ThreadingHTTPServer(("0.0.0.0", EVCR_CLIPS_PORT),
                                               ClipsHandler)
            threading.Thread(target=clips_server.serve_forever, daemon=True,
                             name="evcr-clips").start()
            print(f"E-VCR 클립 API: http://<이 PC IP>:{EVCR_CLIPS_PORT}/api/clips "
                  "(Auto-News 연동 · 읽기 전용)", flush=True)
        except OSError as e:
            print(f"E-VCR 클립 API 포트 {EVCR_CLIPS_PORT}를 열지 못했습니다: {e} "
                  "(로컬 /api/clips 는 그대로 동작)", flush=True)
    # 앱이 켜져 있는 동안 1·3번 SDI 신호는 계속 나간다 (화면 없이도 송출 유지)
    threading.Thread(target=program_auto_onair, daemon=True,
                     name="auto-onair").start()
    if "--no-browser" not in sys.argv:
        def _open():
            if not open_browser(url):
                print(f"브라우저가 자동으로 열리지 않으면 {url} 를 직접 열어 주세요.")
        # 서버가 듣기 시작한 뒤에 열어야 첫 화면이 바로 뜬다
        threading.Timer(0.3, _open).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass



# --- 플레이리스트 저장/불러오기, 드라이브 업로드 (rclone) ---
import queue as _queue

PLAYLIST_DIR = DATA_DIR / "playlists"
LEGACY_PLAYLIST_DIR = BASE / "playlists"
# (맥 .app 번들 안은 쓰기 금지라 실제 데이터는 APP_DATA)


def migrate_legacy_playlists(src=None, dst=None):
    """옛 exe 옆 playlists 폴더의 저장 목록을 새 데이터 폴더로 복사한다.

    이미 새 폴더에 같은 이름이 있으면 덮지 않는다(최신 저장 우선).
    복사한 개수를 돌려준다.
    """
    src = Path(src) if src else LEGACY_PLAYLIST_DIR
    dst = Path(dst) if dst else PLAYLIST_DIR
    try:
        if src.resolve() == dst.resolve() or not src.is_dir():
            return 0
    except Exception:
        return 0
    copied = 0
    try:
        dst.mkdir(parents=True, exist_ok=True)
        for f in src.glob("*.json"):
            target = dst / f.name
            if not target.exists():
                shutil.copy2(f, target)
                copied += 1
    except Exception:
        pass
    return copied
SETTINGS_FILE = APP_DATA / "settings.json"
DEFAULT_SETTINGS = {
    "drive_enabled": False,
    "rclone_remote": "gdrive:",   # rclone config로 사용자가 자기 계정 연결
    "drive_folder": "SDI녹화",
    # 덱링크 포트 배정 (Duo 2 4포트 기준, v2.0.6~ 기본값 · v2.4.1 단일 원천)
    #   기본값은 app/output/device_manager.py 의 DEFAULT_PORT_ROLES 하나만 본다:
    #   1 pgm_out / 2 rec_in(하이퍼덱) / 3 passthrough_out(from 2) / 4 none
    #   설정에서 포트마다 역할을 자유롭게 바꿀 수 있다.
    #   (v2.0.0 스위처 배치 1·2 입력 / 3 PGM / 4 PVW 도 설정으로 그대로 지정 가능)
    "decklink_ports": [
        {"port": 1, "role": _DECKLINK_DEFAULT_PORT_ROLES[1], "enabled": True, "device": ""},
        {"port": 2, "role": _DECKLINK_DEFAULT_PORT_ROLES[2], "enabled": True, "source": "hyperdeck", "device": ""},
        {"port": 3, "role": _DECKLINK_DEFAULT_PORT_ROLES[3], "enabled": True, "from_port": 2, "device": ""},
        {"port": 4, "role": _DECKLINK_DEFAULT_PORT_ROLES[4], "enabled": False, "device": ""},
    ],
    "port_pgm_out": "",          # 1번 · PGM 출력
    "port_record_in2": "",       # 2번 · 하이퍼덱 입력 (녹화 CH2)
    "port_passthrough_out": "",  # 3번 · 2번 입력 패스스루 출력
    "port_spare": "",            # 4번 · 예비 (미사용)
    "port_record_in": "",        # 녹화 CH1 입력 (선택, 기본 포트 없음)
    "port_pvw_out": "",          # 예전 PVW 출력 키 (호환용, SDI로 내보내지 않음)
    # v1.9.x 이전 설정과 호환용. port_pgm_out이 비면 port_play_out을 PGM으로 쓴다.
    "port_play_out": "",
    "port_monitor_out": "",   # 예전 모니터 출력 키 (패스스루 키가 비면 호환용으로 사용)
    "monitor_source": "program",  # program=프로그램 동시 출력(기본), ch1/ch2=녹화 채널
    "monitor_channel": 1,     # 모니터 출력으로 내보낼 녹화 채널 (1/2 전환)
    "resolution": "hd",       # sd / hd / 4k
    "gpu": "auto",            # auto / nvenc / qsv / videotoolbox / cpu
    # 1번 SDI 프로그램 출력의 방송 표준 (필드 규격·프레임레이트)
    "audio_tracks": "auto",   # auto(모노 1·2를 L/R) / mono12 / downmix
    # v2.3.12: 오디오 딜레이 수동 보정(ms, -200~+200). +는 소리를 늦추고 −는 앞당김
    "audio_delay_ms": 0,
    "ffmpeg_path": "",        # 덱링크용으로 직접 빌드한 ffmpeg 경로 (폴더 또는 exe)
    "program_standard": "1080i59.94",
    "program_loop": "off",    # off / all / one
    "manual_hold_advance": False,  # Hold 끝에서 다음 첫 화면을 수동으로 올린다
    # 화면 운용 방식: news(PVW·TAKE로 하나씩) / simple(한 창에서 순서대로 쭉)
    "program_play_mode": "simple",
    # 앱이 켜져 있는 동안 1번 PGM·3번 패스스루 SDI 출력을 자동으로 켜 둔다
    "auto_output": True,
    # 채널별 입력 소스 (OBS식 소스 선택: decklink/ndi/url/test)
    "source1_kind": "decklink", "source1_ndi": "", "source1_url": "",
    "source2_kind": "decklink", "source2_ndi": "", "source2_url": "",
    "stream_channel": 1,      # 유튜브 송출 채널 (스트림 키는 여기 저장 안 함)
    "stream_bitrate": 6000,   # 송출 비트레이트 kbps
    "stream_record_together": False,  # 송출 시작 때 녹화도 같이 시작
    "record_stream_together": False,  # 녹화 시작 때 유튜브 송출도 같이 시작
    "storage_device": "",     # 선택한 저장 장치 (내장/외장 하드/외장 SSD)
    "hyperdeck1_ip": "192.168.100.11",  # 하이퍼덱 1 IP (같은 대역, 끝자리만 다르게)
    "hyperdeck2_ip": "192.168.100.12",  # 하이퍼덱 2 IP
    "hyperdeck_download_folder": "",     # 하이퍼덱에서 가져온 파일 저장 폴더
    "hyperdeck1_record_together": False,  # CH1 녹화 시작 때 하이퍼덱 1도 같이 녹화
    "hyperdeck2_record_together": False,  # CH2 녹화 시작 때 하이퍼덱 2도 같이 녹화
    "hyperdeck1_preview_channel": 2,      # 하이퍼덱 1 미리보기로 볼 덱링크 입력 채널
    "hyperdeck2_preview_channel": 2,      # 하이퍼덱 2 미리보기로 볼 덱링크 입력 채널
    "xdcam_ip": "192.168.100.13",         # 소니 XDCAM(PDW-HD1500/F1600) IP
    "xdcam_model": "pdw-hd1500",          # 모델 (FTP 기본 비밀번호가 모델명)
    "xdcam_user": "admin",                # FTP 아이디 (기본 admin)
    "xdcam_download_folder": "",          # XDCAM에서 가져온 파일 저장 폴더
    "xdcam_backup_folder": "",            # XDCAM 디스크 전체 백업 폴더
    # v2.3.9: E-VCR(Auto-News) 연동 — 클립 목록에 넣을 폴더(여러 개는 ; 로 구분),
    # Auto-News 서버 주소(예: http://192.168.0.10:8780). 토큰은 저장하지 않는다.
    "clip_library_dirs": [],
    "evcr_autonews_url": "",
}


PORT_ROLES = _DECKLINK_PORT_ROLES
_PORT_ROLE_ALIASES = {**_DECKLINK_ROLE_ALIASES, "": "none"}
_ROLE_LEGACY_KEY = {"pgm_out": "port_pgm_out", "rec_in": "port_record_in2",
                    "passthrough_out": "port_passthrough_out", "pvw_out": "port_pvw_out",
                    "monitor_out": "port_monitor_out", "none": "port_spare"}


def normalize_decklink_ports(settings):
    """포트 1~4 역할 목록을 정규화한다. 역할은 설정에서 자유롭게 바꿀 수 있다."""
    raw = settings.get("decklink_ports") if isinstance(settings, dict) else None
    by_port = {}
    if isinstance(raw, list):
        for e in raw:
            if isinstance(e, dict) and e.get("port") in (1, 2, 3, 4):
                by_port[e["port"]] = e
    defaults = _DECKLINK_DEFAULT_PORT_ROLES
    ports = []
    for num in (1, 2, 3, 4):
        e = dict(by_port.get(num) or {})
        role = str(e.get("role") or defaults[num]).strip()
        role = _PORT_ROLE_ALIASES.get(role, role)
        if role not in PORT_ROLES:
            role = defaults[num]
        device = str(e.get("device") or "").strip()
        if not device and isinstance(settings, dict):
            # 예전 설정 키에서 장치 이름을 가져온다 (역할 기준)
            device = str(settings.get(_ROLE_LEGACY_KEY[role]) or "").strip()
            if role == "pgm_out" and not device:
                device = str(settings.get("port_play_out") or "").strip()
            if role == "passthrough_out" and not device:
                device = str(settings.get("port_monitor_out") or "").strip()
        entry = {"port": num, "role": role, "enabled": role != "none", "device": device}
        if role == "rec_in":
            entry["source"] = "hyperdeck"
        ports.append(entry)
    rec_ports = [e["port"] for e in ports if e["role"] == "rec_in"]
    for e in ports:
        if e["role"] == "passthrough_out":
            e["from_port"] = rec_ports[0] if rec_ports else 2
    return ports


def role_device(settings, role):
    """역할에 배정된 포트 장치 이름. 없으면 예전 설정 키 또는 1포트 장치 자동 배정."""
    for e in normalize_decklink_ports(settings):
        if e["role"] == role and e["device"]:
            return e["device"]
    key = _ROLE_LEGACY_KEY.get(role, "")
    explicit = str(settings.get(key) or "").strip() if key else ""
    if explicit:
        return explicit
    # UltraStudio 4K Mini(입력+출력 1개씩 동시)·Mini Recorder(입력 전용)·
    # Mini Monitor(출력 전용)처럼 장치가 하나뿐일 때는 자동으로 배정한다.
    # Duo 2 4포트처럼 포트가 여러 개면 decklink_auto_roles()가 비어 있어 예전 그대로다.
    return str(decklink_auto_roles().get(role) or "")


def role_port(settings, role):
    for e in normalize_decklink_ports(settings):
        if e["role"] == role:
            return e["port"]
    return 0


def _sync_port_legacy(settings):
    ports = normalize_decklink_ports(settings)
    settings["decklink_ports"] = ports
    seen = set()
    for e in ports:
        key = _ROLE_LEGACY_KEY[e["role"]]
        if key not in seen:
            settings[key] = e["device"]
            seen.add(key)
    return settings


def load_settings():
    global _LIVE_AUDIO_DELAY_MS
    try:
        s = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
        merged = _sync_port_legacy({**DEFAULT_SETTINGS, **s})
    except Exception:
        merged = _sync_port_legacy(dict(DEFAULT_SETTINGS))
    merged["audio_delay_ms"] = clamp_audio_delay_ms(merged.get("audio_delay_ms", 0))
    _LIVE_AUDIO_DELAY_MS = merged["audio_delay_ms"]
    return merged


# v2.4.2: 설정 파일 읽기·병합·쓰기를 한 잠금 안에서 — 동시에 저장해도 서로의
# 변경을 덮어쓰지 않는다. 쓰기는 임시 파일 + os.replace 로 원자적으로 바꾼다.
_SETTINGS_IO_LOCK = threading.RLock()


def save_settings(s):
    global _LIVE_AUDIO_DELAY_MS
    s = dict(s or {})
    if "audio_delay_ms" in s:
        s["audio_delay_ms"] = clamp_audio_delay_ms(s["audio_delay_ms"])
    with _SETTINGS_IO_LOCK:
        merged = _sync_port_legacy({**load_settings(), **s})
        data = json.dumps(merged, ensure_ascii=False, indent=2)
        target = Path(SETTINGS_FILE)
        tmp = target.with_name(
            target.name + f".tmp{os.getpid()}_{threading.get_ident()}")
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            tmp.write_text(data, encoding="utf-8")
            os.replace(tmp, target)
        finally:
            try:
                if tmp.exists():
                    tmp.unlink()
            except OSError:
                pass
        _LIVE_AUDIO_DELAY_MS = clamp_audio_delay_ms(merged.get("audio_delay_ms", 0))
    return merged


class Uploader:
    """녹화 파일을 구글 드라이브로 올린다. 인증은 rclone 설정(사용자 계정)에 맡긴다."""

    def __init__(self):
        self.jobs = []          # {file,state,error,attempts}
        self.lock = threading.Lock()
        self.q = _queue.Queue()
        threading.Thread(target=self._worker, daemon=True).start()

    def enqueue(self, path):
        job = {"file": str(path), "name": Path(path).name,
               "state": "대기", "error": "", "attempts": 0}
        with self.lock:
            self.jobs.append(job)
        self.q.put(job)
        return job

    def retry_failed(self):
        n = 0
        with self.lock:
            failed = [j for j in self.jobs if j["state"] == "실패"]
        for j in failed:
            j["state"] = "대기"; j["error"] = ""
            self.q.put(j); n += 1
        return n

    def status(self):
        with self.lock:
            return [dict(j) for j in self.jobs[-20:]]

    def _worker(self):
        while True:
            job = self.q.get()
            settings = load_settings()
            dest = settings["rclone_remote"].rstrip("/") + "/" + settings["drive_folder"].strip("/")
            job["state"] = "업로드 중"
            ok, err = False, ""
            for attempt in range(1, 4):
                job["attempts"] = attempt
                ok, err = self._upload_once(job["file"], dest)
                if ok:
                    break
                time.sleep(2 * attempt)
            job["state"] = "완료" if ok else "실패"
            job["error"] = "" if ok else err

    def _upload_once(self, path, dest):
        rclone = shutil.which("rclone") or (
            str(APP_DATA / ("rclone.exe" if os.name == "nt" else "rclone"))
            if (APP_DATA / ("rclone.exe" if os.name == "nt" else "rclone")).exists() else None)
        if rclone:
            try:
                r = _run_hidden([rclone, "copy", path, dest, "--progress=false"],
                                   capture_output=True, text=True, timeout=3600)
                if r.returncode == 0:
                    return True, ""
                return False, (r.stderr or r.stdout).strip().splitlines()[-1:] and \
                    (r.stderr or r.stdout).strip().splitlines()[-1] or "rclone 오류"
            except Exception as e:
                return False, str(e)
        # rclone이 없을 때: 목적지가 로컬 경로면 복사로 동작(시험·백업용),
        # 드라이브 원격(gdrive: 등)이면 설치 안내를 오류로 남긴다.
        if ":" not in dest.split("/")[0] or os.name == "nt" and len(dest) > 2 and dest[1] == ":":
            try:
                Path(dest).mkdir(parents=True, exist_ok=True)
                shutil.copy2(path, Path(dest) / Path(path).name)
                return True, ""
            except Exception as e:
                return False, str(e)
        return False, "rclone이 설치되어 있지 않습니다. rclone 설치 후 'rclone config'로 구글 드라이브를 연결하세요."



class Outputter:
    """덱링크 출력(재생 출력/모니터 출력). ffmpeg decklink 출력 장치 사용.

    v1.9.0부터 1번 포트(재생 출력)는 ProgramOut, 2번 포트(모니터 출력)는
    MonitorOut이 상시 프로세스로 맡는다. 이 클래스는 예전 방식(파일 하나를
    한 번 내보내는 출력)이 필요한 경우를 위해 남겨 둔다.
    """

    def __init__(self):
        self.procs = {}   # kind -> {proc, device, source, error}
        self.lock = threading.Lock()

    def _cmd(self, device, source_kind, path, start, record_device):
        if source_kind == "record":
            src = decklink_input_args(record_device)
        else:
            src = []
            if start > 0:
                src += ["-ss", f"{start:.3f}"]
            src += ["-i", str(path)]
        if device == "__test__":
            # 하드웨어 없이 출력 경로를 확인하는 널 출력
            return [FFMPEG, "-hide_banner", "-loglevel", "error", "-re",
                    *src, "-f", "null", "-"]
        return [FFMPEG, "-hide_banner", "-loglevel", "error", *src,
                "-vf", "setfield=tff", "-r", "30000/1001",
                "-c:v", "rawvideo", "-pix_fmt", "uyvy422",
                "-c:a", "pcm_s16le", "-ar", "48000", "-ac", "2",
                *decklink_output_tail(device)]

    def start(self, kind, device, source_kind, path="", start=0.0,
              record_device=""):
        """출력을 시작한다.

        예전에는 성공 확인 전에 procs[kind]에 넣어서, 실패해도 죽은 항목이
        남아 '출력 중'으로 보였다. 이제는 확인이 끝난 뒤에만 넣는다.
        """
        if not device:
            return False, "출력 포트가 선택되지 않았습니다."
        if source_kind == "play" and (not path or not Path(path).exists()):
            return False, "출력할 재생 파일이 없습니다. 먼저 파일을 재생하세요."
        if source_kind == "record" and not record_device:
            return False, "녹화 입력 포트가 선택되지 않았습니다."
        self.stop(kind)
        cmd = self._cmd(device, source_kind, path, start, record_device)
        try:
            proc = _popen_hidden(cmd, stdin=subprocess.PIPE,
                                    stdout=subprocess.DEVNULL,
                                    stderr=subprocess.PIPE, text=True)
        except Exception as e:
            return False, f"ffmpeg 실행 실패: {e}"
        entry = {"proc": proc, "device": device,
                 "source": source_kind, "error": ""}
        threading.Thread(target=self._watch, args=(entry, proc),
                         daemon=True).start()
        # lock 없이 바로 죽었는지 확인한다
        end = time.time() + 0.9
        while time.time() < end and proc.poll() is None:
            time.sleep(0.05)
        if proc.poll() is not None:
            reason = (entry["error"] or "").strip().splitlines()
            return False, "출력 시작 실패: " + (
                reason[-1] if reason else "장치를 확인하세요.")
        with self.lock:
            self.procs[kind] = entry
        return True, f"{kind} 출력 시작: {device}"

    def _watch(self, entry, proc):
        tail = []
        try:
            for line in proc.stderr:
                tail.append(line.rstrip())
                tail = tail[-10:]
                entry["error"] = "\n".join(tail)
        except Exception:
            pass
        if tail:
            log_event(f"out-{entry.get('source', '')}", "\n".join(tail[-3:]))

    def _take_locked(self, kind):
        return self.procs.pop(kind, None)

    @staticmethod
    def _end(info):
        if info is None:
            return
        proc = info.get("proc")
        if proc is None or proc.poll() is not None:
            return
        try:
            proc.stdin.write("q")
            proc.stdin.flush()
            proc.wait(timeout=5)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass

    def stop(self, kind):
        with self.lock:
            info = self._take_locked(kind)
        self._end(info)      # lock 없이 기다린다
        return True, f"{kind} 출력을 멈췄습니다."

    def status(self):
        with self.lock:
            items = list(self.procs.items())
        out = {}
        for k, v in items:
            running = v["proc"].poll() is None
            out[k] = {"running": running, "device": v["device"],
                      "source": v["source"], "error": v["error"]}
        return out


OUTPUTTER = Outputter()


def validate_ports(settings):
    """포트 중복 배정 검사. 빈 값(미사용)은 허용.

    입력과 출력이 같은 포트를 쓸 때는 저장을 막지 않고 경고만 한다
    (port_warnings). 사용자가 일부러 확인하려고 같은 포트를 볼 수도 있고,
    녹화를 임의로 끄지 말라는 요구 때문이다.
    """
    roles = [e["role"] for e in normalize_decklink_ports(settings)]
    for role, label in (("pgm_out", "PGM 출력"), ("passthrough_out", "패스스루 출력"),
                        ("pvw_out", "PVW 출력"), ("monitor_out", "모니터 출력")):
        if roles.count(role) > 1:
            return f"{label} 역할은 한 포트에만 배정할 수 있습니다."
    used = {}
    labels = {"port_record_in": "녹화 CH1 입력",
              "port_record_in2": "2번 하이퍼덱 입력"}
    for key, label in labels.items():
        dev = (settings.get(key) or "").strip()
        if not dev or dev == "__test__":
            continue
        if dev in used:
            return f"{used[dev]}와 {label}에 같은 포트가 배정됐습니다: {dev}"
        used[dev] = label
    # 예전 키(port_play_out/port_monitor_out)는 같은 방향(출력)끼리 중복만 막는다
    outs = {}
    for key, label in (("port_pgm_out", "1번 PGM 출력"),
                       ("port_passthrough_out", "3번 패스스루 출력"),
                       ("port_play_out", "재생 출력"),
                       ("port_monitor_out", "모니터 출력")):
        dev = (settings.get(key) or "").strip()
        if not dev or dev == "__test__":
            continue
        if dev in outs:
            return f"{outs[dev]}와 {label}에 같은 포트가 배정됐습니다: {dev}"
        outs[dev] = label
    return ""


def port_warnings(settings):
    """입력과 출력이 같은 포트를 쓸 때의 경고 (저장은 허용).

    녹화 입력과 PGM/PVW 출력이 겹치면 녹화를 임의로 끄지 않고 화면에만
    경고를 띄운다.
    """
    warnings = []
    ins = {"녹화 CH1 입력": (settings.get("port_record_in") or "").strip(),
           "2번 하이퍼덱 입력": (settings.get("port_record_in2") or "").strip()}
    outs = {"PGM(1번)": (settings.get("port_pgm_out")
                        or settings.get("port_play_out") or "").strip(),
            "패스스루(3번)": (settings.get("port_passthrough_out")
                             or settings.get("port_monitor_out") or "").strip()}
    for iname, idev in ins.items():
        if not idev or idev == "__test__":
            continue
        for oname, odev in outs.items():
            if odev and odev != "__test__" and odev == idev:
                if is_full_duplex_device(idev):
                    continue    # UltraStudio 4K Mini: 같은 장치로 입·출력 동시 사용 가능
                warnings.append(
                    f"{iname}와 {oname} 출력이 같은 포트입니다: {idev} — "
                    "녹화는 그대로 두지만, 이 포트는 동시에 입력·출력할 수 없습니다.")
    roles = [e["role"] for e in normalize_decklink_ports(settings)]
    if "passthrough_out" in roles and "rec_in" not in roles:
        warnings.append("패스스루 출력이 있지만 입력(rec_in) 포트가 없어 패스스루가 나가지 않습니다.")
    pgm = outs["PGM(1번)"]
    passthrough = outs["패스스루(3번)"]
    if pgm and passthrough and pgm == passthrough:
        warnings.append(f"PGM과 패스스루 출력이 같은 포트입니다: {pgm}")
    return warnings


def record_port_warning(device, settings=None):
    """녹화 입력으로 고른 포트가 PGM/패스스루 출력과 겹치는지 (경고만)."""
    settings = settings or load_settings()
    device = (device or "").strip()
    if not device or device == "__test__":
        return ""
    outs = {"PGM(1번)": (settings.get("port_pgm_out")
                        or settings.get("port_play_out") or ""),
            "패스스루(3번)": (settings.get("port_passthrough_out")
                             or settings.get("port_monitor_out") or "")}
    if is_full_duplex_device(device):
        return ""      # UltraStudio 4K Mini 등 입·출력 동시 사용 장치
    for name, dev in outs.items():
        if dev and dev == device:
            return (f"녹화 입력 {device}가 {name} 출력과 같은 포트입니다 — "
                    "녹화는 끄지 않고 그대로 두지만, 한 포트를 입력과 출력에"
                    " 동시에 쓸 수는 없습니다.")
    return ""


def default_decklink_inputs():
    """녹화 입력 기본 배정: Duo 2는 CH1 없음·CH2 2번 입력, 1포트 장치는 그 입력.

    장치 이름은 PC마다 다르지만 보통 끝에 (1)(2) 번호가 붙는다.
    번호를 못 찾으면 목록 순서대로 첫 번째·두 번째를 쓴다.
    UltraStudio 4K Mini·Mini Recorder처럼 포트가 하나뿐이면 그 입력을
    CH1·CH2 모두의 기본으로 둔다(두 채널을 동시에 열면 기존처럼 막힌다).
    """
    detail, _note = decklink_devices_detail()
    devices = [d["name"] for d in detail]
    if not devices:
        return "", ""
    auto = decklink_auto_roles(detail)
    if auto:
        rec = str(auto.get("rec_in") or "")
        return rec, rec
    def pick(num):
        for name in devices:
            if f"({num})" in name or f"[{num}]" in name:
                return name
        return devices[num - 1] if len(devices) >= num else ""
    return "", pick(2)



# --- 하이퍼덱 원격 제어 (TCP 9993 텍스트 프로토콜) + FTP 파일 전송 ---
HYPERDECK_CONTROL_PORT = 9993
# FTP 포트는 기본 21. 시험(모의 장비)에서는 환경변수로 바꿀 수 있다.
HYPERDECK_FTP_PORT = int(os.environ.get("PLAYRECODER_HYPERDECK_FTP_PORT", "21"))
HYPERDECK_TMP_DIR = APP_DATA / "hyperdeck_tmp"


def parse_hyperdeck_host(value):
    """'192.168.100.11' 또는 '192.168.100.11:9993' -> (호스트, 제어 포트)."""
    text = (value or "").strip()
    if not text:
        return "", HYPERDECK_CONTROL_PORT
    if ":" in text:
        host, _, port = text.rpartition(":")
        if host and port.isdigit():
            return host.strip(), int(port)
    return text, HYPERDECK_CONTROL_PORT


# 하이퍼덱 응답 코드: 성공 200·201~299, 실패 100~199 (제조사 문서 기준).
# 예전 코드는 "400 이상만 실패"로 봐서 1xx(구문 오류·원격 제어 꺼짐 등)를
# 성공으로 오인했다.
HYPERDECK_ERRORS = {
    100: "명령 구문 오류",
    101: "지원하지 않는 명령",
    102: "잘못된 값",
    103: "잘못된 매개변수",
    104: "잘못된 매개변수 값",
    105: "잘못된 매개변수 형식",
    106: "잘못된 매개변수 이름",
    110: "지금은 명령을 실행할 수 없음",
    111: "덱의 원격 제어가 꺼져 있음(remote enable 필요)",
    112: "지금 상태에서는 실행할 수 없음",
    113: "지원하지 않는 파일 형식",
    114: "잘못된 파일 이름",
    115: "시간 정보가 맞지 않음",
    120: "연결 실패(동시 접속 초과 또는 원격 제어 꺼짐)",
    150: "장치 상태가 맞지 않음",
}


def hyperdeck_error_text(code, title=""):
    """하이퍼덱 실패 응답(100~199)을 한국어 사유로 바꾼다."""
    reason = HYPERDECK_ERRORS.get(code) or (title or "알 수 없는 오류")
    return f"응답 {code} · {reason}"


def hyperdeck_ok(code):
    """성공은 200, 201~299. (500~599는 상태 알림이라 명령 응답이 아니다)"""
    return code == 200 or 201 <= code <= 299


def _parse_protocol_block(lines):
    """하이퍼덱 응답 블록을 (코드, 제목, {키: 값}, 원문 줄들)로 나눈다."""
    if not lines:
        return 0, "", {}, []
    m = re.match(r"(\d{3})\s*(.*)", lines[0])
    code = int(m.group(1)) if m else 0
    title = (m.group(2) if m else lines[0]).rstrip(":").strip()
    fields = {}
    for line in lines[1:]:
        if ":" in line:
            k, _, v = line.partition(":")
            fields[k.strip().lower()] = v.strip()
    return code, title, fields, lines


class HyperDeck:
    """하이퍼덱 1대. TCP 9993으로 연결해 상태 조회와 녹화/재생/정지를 보낸다."""

    def __init__(self, index):
        self.index = index
        self.lock = threading.RLock()
        self.sock = None
        self.rfile = None
        self.host = ""
        self.port = HYPERDECK_CONTROL_PORT
        self.ip_text = ""
        self.model = ""
        self.connected = False
        self.error = ""
        self.state = "연결 안 됨"     # 녹화 중 / 재생 중 / 정지 / 연결 안 됨
        self.raw_status = ""
        self.timecode = ""
        self.remaining = None         # 남은 녹화 시간(초)
        self.slot_status = ""
        self.volume = ""
        self.video_format = ""
        self.clip_name = ""
        # v2.4.1: 전송 잠금·명령 확인 상태 (전송 vs 실제 장치 상태 구분)
        self._lease_id = None
        self._lease_owner = ""
        self._lease_resource = f"hyperdeck:{index}"
        self.last_command = {}
        self.last_lock_conflict = None
    def _close_locked(self):
        for obj in (self.rfile, self.sock):
            try:
                if obj:
                    obj.close()
            except Exception:
                pass
        self.sock = self.rfile = None
        self.connected = False

    def connect(self, ip_text):
        host, port = parse_hyperdeck_host(ip_text)
        if not host:
            return False, "IP 주소를 넣어 주세요. 예: 192.168.100.11"
        with self.lock:
            self._close_locked()
            self.host, self.port, self.ip_text = host, port, ip_text.strip()
            try:
                self.sock = socket.create_connection((host, port), timeout=4)
                self.sock.settimeout(4)
                self.rfile = self.sock.makefile("r", encoding="utf-8",
                                                errors="replace", newline="\n")
                # 접속하면 500 connection info 블록이 먼저 온다
                code, title, fields, _l = _parse_protocol_block(self._read_block_locked())
                if not hyperdeck_ok(code) and code != 500:
                    # 120 connection failed 등은 "연결됨"으로 보이면 안 된다
                    self._close_locked()
                    self.state = "연결 안 됨"
                    self.error = ("하이퍼덱이 연결을 거부했습니다 ("
                                  + hyperdeck_error_text(code, title) + ")")
                    return False, self.error
                self.model = fields.get("model", "")
                self.connected = True
                self.error = ""
                self._refresh_locked()
                return True, (f"하이퍼덱 {self.index} 연결됨: {host}"
                              + (f" ({self.model})" if self.model else ""))
            except Exception as e:
                self._close_locked()
                self.state = "연결 안 됨"
                self.error = (f"연결 실패: {e}. 랜선·허브 연결과 IP 대역"
                              "(PC와 같은 192.168.100.x, 끝자리만 다르게)을 확인하세요.")
                return False, self.error

    def disconnect(self):
        self._release_transport_lease_locked(reason="disconnect")
        with self.lock:
            self._close_locked()
            self.state = "연결 안 됨"
            self.error = ""
        return True, f"하이퍼덱 {self.index} 연결을 끊었습니다."

    def _release_transport_lease_locked(self, reason="released"):
        """이 덱이 들고 있는 전송 잠금을 저장된 토큰으로 반납한다(이미 풀렸으면 무해)."""
        lease_id = self._lease_id
        owner = self._lease_owner
        self._lease_id = None
        self._lease_owner = ""
        if not lease_id:
            return None
        return _hyperdeck_release(self, owner=owner or None, lease_id=lease_id,
                                  reason=reason)

    def _confirm_state_locked(self, action):
        raw = (self.raw_status or "").lower()
        expected = _HD_EXPECTED_STATE.get(action, "")
        if not expected:
            return False
        if action == "stop":
            return raw in ("stopped", "preview", "jog")
        return raw == expected

    def _offline_command(self, action, owner):
        self.state = "연결 안 됨"
        self.error = "하이퍼덱이 연결되어 있지 않습니다. 먼저 연결하세요."
        self.last_command = {
            "action": action, "owner": str(owner or ""),
            "command_sent": False, "acknowledged": False,
            "state_confirmed": False, "offline": True,
            "hardware_required": True, "reason": "offline", "code": "OFFLINE",
            "expected_state": _HD_EXPECTED_STATE.get(action, ""),
            "observed_state": self.raw_status or "",
            "observed_label": self.state, "at": time.time(),
        }
        labels = {"record": "녹화", "play": "재생", "stop": "정지"}
        return False, f"{labels[action]} 실패: {self.error}"

    # -- 프로토콜 ----------------------------------------------------------
    def _read_block_locked(self):
        """빈 줄로 끝나는 응답 블록 한 개를 읽는다."""
        lines = []
        while True:
            line = self.rfile.readline()
            if not line:
                raise ConnectionError("하이퍼덱 연결이 끊겼습니다.")
            line = line.rstrip("\r\n")
            if line == "":
                if lines:
                    return lines
                continue
            lines.append(line)

    def _command_locked(self, command):
        """명령을 보내고 응답 블록을 받는다. 비동기 알림(5xx)은 건너뛴다."""
        if not self.connected or not self.sock:
            raise ConnectionError("하이퍼덱이 연결되어 있지 않습니다. 먼저 연결하세요.")
        self.sock.sendall((command + "\n").encode("utf-8"))
        for _ in range(20):
            code, title, fields, lines = _parse_protocol_block(
                self._read_block_locked())
            if 500 <= code < 600:
                continue  # transport/slot 변경 알림 등
            return code, title, fields, lines
        raise ConnectionError("하이퍼덱 응답을 받지 못했습니다.")

    def command(self, action, owner=None):
        cmds = {"record": "record", "play": "play", "stop": "stop"}
        labels = {"record": "녹화", "play": "재생", "stop": "정지"}
        if action not in cmds:
            return False, "조작은 녹화/재생/정지 중 하나입니다."
        self.last_lock_conflict = None
        lock_owner = str(owner or _hyperdeck_lock_owner(action) or "operator")
        if not self.connected or not self.sock:
            return self._offline_command(action, lock_owner)
        # v2.4.1: 재생/녹화는 배타 전송 잠금을 먼저 얻는다(fail-closed)
        if action in ("play", "record"):
            res = _hyperdeck_acquire(self, lock_owner, action)
            if not res.get("ok"):
                self.last_lock_conflict = res
                self.last_command = {
                    "action": action, "owner": lock_owner,
                    "command_sent": False, "acknowledged": False,
                    "state_confirmed": False, "code": res.get("code", RESOURCE_LOCKED),
                    "reason": res.get("reason", "resource_locked"),
                    "blocked_by": res.get("owner"),
                    "resource": res.get("resource", self._lease_resource),
                    "expected_state": _HD_EXPECTED_STATE.get(action, ""),
                    "observed_state": self.raw_status or "",
                    "observed_label": self.state,
                    "message": res.get("message", ""), "at": time.time(),
                }
                return False, res.get("message") or f"RESOURCE_LOCKED: 하이퍼덱 {self.index}"
            self._lease_id = res.get("lease_id")
            self._lease_owner = lock_owner
            self._lease_resource = res.get("resource", self._lease_resource)
        with self.lock:
            sent = False
            try:
                sent = True
                code, title, _f, _l = self._command_locked(cmds[action])
                if code == 111:
                    # 원격 제어가 꺼져 있으면 켜고 한 번 더 시도한다
                    c2, t2, _f2, _l2 = self._command_locked("remote: enable: true")
                    if hyperdeck_ok(c2) or c2 == 200:
                        code, title, _f, _l = self._command_locked(cmds[action])
                    else:
                        if action in ("play", "record"):
                            self._release_transport_lease_locked(reason="command_rejected")
                        self.last_command = {
                            "action": action, "owner": lock_owner,
                            "command_sent": sent, "acknowledged": False,
                            "state_confirmed": False, "ack_code": c2,
                            "ack_title": t2, "expected_state": _HD_EXPECTED_STATE.get(action, ""),
                            "observed_state": self.raw_status or "",
                            "observed_label": self.state, "at": time.time(),
                        }
                        return False, ("하이퍼덱의 원격 제어를 켤 수 없습니다 ("
                                       + hyperdeck_error_text(c2, t2) + "). "
                                       "덱 화면의 SETUP › Remote에서 켜 주세요.")
                if not hyperdeck_ok(code):
                    if action in ("play", "record"):
                        self._release_transport_lease_locked(reason="command_rejected")
                    self.last_command = {
                        "action": action, "owner": lock_owner,
                        "command_sent": sent, "acknowledged": False,
                        "state_confirmed": False, "ack_code": code,
                        "ack_title": title, "expected_state": _HD_EXPECTED_STATE.get(action, ""),
                        "observed_state": self.raw_status or "",
                        "observed_label": self.state, "at": time.time(),
                    }
                    return False, (f"하이퍼덱이 {labels[action]} 명령을 거부했습니다. ("
                                   + hyperdeck_error_text(code, title) + ")")
                time.sleep(0.2)
                self._refresh_locked()
                confirmed = self._confirm_state_locked(action)
                self.last_command = {
                    "action": action, "owner": lock_owner,
                    "command_sent": True, "acknowledged": True,
                    "state_confirmed": bool(confirmed),
                    "ack_code": code, "ack_title": title,
                    "expected_state": _HD_EXPECTED_STATE.get(action, ""),
                    "observed_state": self.raw_status or "",
                    "observed_label": self.state,
                    "lease_id": self._lease_id,
                    "resource": self._lease_resource,
                    "at": time.time(),
                }
                if action == "stop":
                    self._release_transport_lease_locked(reason="stopped")
                return True, f"하이퍼덱 {self.index} {labels[action]}"
            except Exception as e:
                self._close_locked()
                self.state = "연결 안 됨"
                self.error = str(e)
                if action in ("play", "record"):
                    self._release_transport_lease_locked(reason="command_error")
                self.last_command = {
                    "action": action, "owner": lock_owner,
                    "command_sent": sent, "acknowledged": False,
                    "state_confirmed": False,
                    "offline": isinstance(e, ConnectionError) or not self.connected,
                    "hardware_required": True, "error": str(e),
                    "expected_state": _HD_EXPECTED_STATE.get(action, ""),
                    "observed_state": self.raw_status or "",
                    "observed_label": self.state, "at": time.time(),
                }
                return False, f"{labels[action]} 실패: {e}"

    def _refresh_locked(self):
        """transport info + slot info로 상태·타임코드·남은 시간을 갱신한다."""
        code, _t, f, _l = self._command_locked("transport info")
        if hyperdeck_ok(code):
            raw = (f.get("status") or "").lower()
            self.raw_status = raw
            self.state = {"record": "녹화 중", "play": "재생 중",
                          "stopped": "정지", "preview": "정지",
                          "shuttle": "재생 중", "jog": "정지"}.get(raw, raw or "정지")
            self.timecode = (f.get("display timecode") or f.get("timecode")
                             or self.timecode)
            self.clip_name = f.get("clip name", self.clip_name)
            # v2.4.1: 장치가 정지 상태로 확인되면 남아 있던 전송 잠금을 반납한다
            if raw in ("stopped", "preview", "jog") and self._lease_id:
                self._release_transport_lease_locked(reason="device_stopped")
        try:
            code, _t, f, _l = self._command_locked("slot info")
            if hyperdeck_ok(code):
                self.slot_status = f.get("status", self.slot_status)
                self.volume = f.get("volume name", self.volume)
                self.video_format = f.get("video format", self.video_format)
                rec = f.get("recording time")
                if rec is not None and str(rec).strip().isdigit():
                    self.remaining = int(rec)
        except Exception:
            pass  # 슬롯 조회가 안 돼도 transport 상태는 유지

    def status(self, refresh=True):
        with self.lock:
            if self.connected and refresh:
                try:
                    self._refresh_locked()
                    self.error = ""
                except Exception as e:
                    self._close_locked()
                    self.state = "연결 안 됨"
                    self.error = f"연결이 끊겼습니다: {e}"
            return {
                "index": self.index, "ip": self.ip_text,
                "connected": self.connected, "model": self.model,
                "state": self.state, "raw_status": self.raw_status,
                "timecode": self.timecode, "remaining": self.remaining,
                "slot_status": self.slot_status, "volume": self.volume,
                "video_format": self.video_format,
                "clip_name": self.clip_name, "error": self.error,
                "owner": self._lease_owner or "",
                "lease_id": self._lease_id,
                "lease_resource": self._lease_resource,
                "last_command": dict(self.last_command or {}),
                "last_lock_conflict": (dict(self.last_lock_conflict)
                                       if self.last_lock_conflict else None),
            }


class HyperDeckManager:
    """하이퍼덱 2대 + 파일 전송 작업(변환 후 FTP 업로드 / FTP 다운로드)."""

    def __init__(self):
        self.decks = {1: HyperDeck(1), 2: HyperDeck(2)}
        self.together_started = set()  # PC 녹화와 같이 시작한 하이퍼덱 번호
        self.jobs = []
        self.jobs_lock = threading.Lock()
        self._job_seq = 0

    def _deck(self, index):
        try:
            return self.decks.get(int(index))
        except (TypeError, ValueError):
            return None

    def status(self):
        with self.jobs_lock:
            jobs = [dict(j) for j in self.jobs[-10:]]
        return {"decks": {str(i): d.status() for i, d in self.decks.items()},
                "hyperdeck_jobs": jobs}

    def connect(self, index, ip):
        deck = self._deck(index)
        return deck.connect(ip) if deck else (False, "하이퍼덱은 1 또는 2입니다.")

    def disconnect(self, index):
        deck = self._deck(index)
        return deck.disconnect() if deck else (False, "하이퍼덱은 1 또는 2입니다.")

    def command(self, index, action, owner=None):
        deck = self._deck(index)
        if not deck:
            return False, "하이퍼덱은 1 또는 2입니다."
        return deck.command(action, owner=owner)

    def confirmation(self, index):
        """마지막 명령의 전송/확인 상태 (명령 전송 ↔ 장치 확인 상태 구분)."""
        deck = self._deck(index)
        return dict(deck.last_command or {}) if deck else {}

    def last_lock_conflict(self, index):
        deck = self._deck(index)
        return (dict(deck.last_lock_conflict)
                if deck is not None and deck.last_lock_conflict else None)

    def _blocked_command(self, deck, action, owner, res):
        deck.last_lock_conflict = res
        deck.last_command = {
            "action": action, "owner": owner,
            "command_sent": False, "acknowledged": False,
            "state_confirmed": False,
            "code": res.get("code", RESOURCE_LOCKED),
            "reason": res.get("reason", "resource_locked"),
            "blocked_by": res.get("owner"),
            "resource": res.get("resource", f"hyperdeck:{deck.index}"),
            "expected_state": _HD_EXPECTED_STATE.get(action, ""),
            "observed_state": deck.raw_status or "",
            "observed_label": deck.state,
            "message": res.get("message", ""), "at": time.time(),
        }
        return False, res.get("message") or f"RESOURCE_LOCKED: 하이퍼덱 {deck.index}"

    def _ensure_connected(self, index):
        """연결이 안 돼 있으면 저장된 IP로 붙어 본다. (덱, 오류문) 반환."""
        deck = self._deck(index)
        if deck is None:
            return None, "하이퍼덱은 1 또는 2입니다."
        if deck.status(refresh=False)["connected"]:
            return deck, ""
        ip = str(load_settings().get(f"hyperdeck{int(index)}_ip") or "").strip()
        if not ip:
            return None, "하이퍼덱 IP가 설정되지 않았습니다."
        ok, msg = deck.connect(ip)
        return (deck, "") if ok else (None, msg)

    def cue_for_preview(self, index, clip):
        """PVW 차례: 그 클립 첫 화면에서 멈춰 SDI 출력(2번 입력)으로 내보낸다.

        PC로 파일을 복사하지 않고 TCP 9993만 쓴다. `goto`로 그 클립을 고른 뒤
        `play`→`stop`을 보내 첫 프레임에서 서게 한다. 화면이 실제로 어느
        프레임에 멈추는지는 덱의 정지 동작에 따르며 프레임 단위 정밀도는
        보장되지 않는다(장비 없이 확인할 수 없는 부분).
        """
        deck, err = self._ensure_connected(index)
        if deck is None:
            return False, err
        # v2.4.1: PVW 큐잉은 보조(미리보기) 잠금 — PGM 재생 중인 덱을 빼앗지 못한다
        deck.last_lock_conflict = None
        lock_owner = "preview_cue"
        if not deck.connected or not deck.sock:
            return deck._offline_command("play", lock_owner)
        res = _hyperdeck_acquire(deck, lock_owner, "play",
                                 priority=PRIORITY_MONITORING)
        if not res.get("ok"):
            return self._blocked_command(deck, "play", lock_owner, res)
        deck._lease_id = res.get("lease_id")
        deck._lease_owner = lock_owner
        deck._lease_resource = res.get("resource", f"hyperdeck:{deck.index}")
        try:
            with deck.lock:
                name = str(clip or "").strip()
                if name:
                    cmd = (f"goto: clip id: {name}" if name.isdigit()
                           else f"goto: clip: {name}")
                    code, title, _f, _l = deck._command_locked(cmd)
                    if not hyperdeck_ok(code):
                        deck._release_transport_lease_locked(reason="cue_failed")
                        return False, ("클립을 고르지 못했습니다 ("
                                       + hyperdeck_error_text(code, title) + ")")
                code, title, _f, _l = deck._command_locked("play")
                if not hyperdeck_ok(code):
                    deck._release_transport_lease_locked(reason="cue_failed")
                    return False, ("재생 명령 실패 ("
                                   + hyperdeck_error_text(code, title) + ")")
                time.sleep(0.4)      # 첫 프레임이 SDI로 나올 시간
                deck._command_locked("stop")
                deck._refresh_locked()
                confirmed = deck._confirm_state_locked("stop")
                deck.last_command = {
                    "action": "cue", "owner": lock_owner,
                    "command_sent": True, "acknowledged": True,
                    "state_confirmed": bool(confirmed),
                    "expected_state": "stopped",
                    "observed_state": deck.raw_status or "",
                    "observed_label": deck.state, "clip": str(clip or ""),
                    "at": time.time(),
                }
                deck._release_transport_lease_locked(reason="cue_stopped")
            return True, f"하이퍼덱 {index} '{clip}' 첫 화면에서 대기"
        except Exception as e:
            deck._release_transport_lease_locked(reason="cue_error")
            deck._close_locked()
            return False, f"하이퍼덱 큐잉 실패: {e}"

    def play_for_pgm(self, index):
        """TAKE: PVW에 세워 둔 하이퍼덱 항목을 실제로 재생한다."""
        deck, err = self._ensure_connected(index)
        if deck is None:
            return False, err
        return deck.command("play")

    def play_clip(self, index, clip):
        """하이퍼덱 전용 플레이리스트: 그 클립을 골라 바로 재생한다."""
        deck, err = self._ensure_connected(index)
        if deck is None:
            return False, err
        deck.last_lock_conflict = None
        lock_owner = "playback"
        if not deck.connected or not deck.sock:
            return deck._offline_command("play", lock_owner)
        res = _hyperdeck_acquire(deck, lock_owner, "play", priority=PRIORITY_PGM)
        if not res.get("ok"):
            return self._blocked_command(deck, "play", lock_owner, res)
        deck._lease_id = res.get("lease_id")
        deck._lease_owner = lock_owner
        deck._lease_resource = res.get("resource", f"hyperdeck:{deck.index}")
        try:
            with deck.lock:
                name = str(clip or "").strip()
                if not name:
                    deck._release_transport_lease_locked(reason="play_clip_failed")
                    return False, "클립 이름이 없습니다."
                cmd = (f"goto: clip id: {name}" if name.isdigit()
                       else f"goto: clip: {name}")
                code, title, _f, _l = deck._command_locked(cmd)
                if not hyperdeck_ok(code):
                    deck._release_transport_lease_locked(reason="play_clip_failed")
                    return False, ("클립을 고르지 못했습니다 ("
                                   + hyperdeck_error_text(code, title) + ")")
                code, title, _f, _l = deck._command_locked("play")
                if not hyperdeck_ok(code):
                    deck._release_transport_lease_locked(reason="play_clip_failed")
                    return False, ("재생 명령 실패 ("
                                   + hyperdeck_error_text(code, title) + ")")
                deck._refresh_locked()
                confirmed = deck._confirm_state_locked("play")
                deck.last_command = {
                    "action": "play", "owner": lock_owner,
                    "command_sent": True, "acknowledged": True,
                    "state_confirmed": bool(confirmed),
                    "expected_state": "play",
                    "observed_state": deck.raw_status or "",
                    "observed_label": deck.state, "clip": str(clip or ""),
                    "lease_id": deck._lease_id,
                    "resource": deck._lease_resource, "at": time.time(),
                }
            return True, f"하이퍼덱 {index} '{clip}' 재생"
        except Exception as e:
            deck._release_transport_lease_locked(reason="play_clip_error")
            deck._close_locked()
            return False, f"하이퍼덱 재생 실패: {e}"

    def stop_after_pgm(self, index):
        """하이퍼덱 항목이 PGM에서 빠지면 덱을 멈춘다."""
        deck, err = self._ensure_connected(index)
        if deck is None:
            return False, err
        return deck.command("stop")

    def record_together(self, index):
        """PC 녹화 시작에 맞춰 하이퍼덱도 녹화한다.

        연결이 안 돼 있으면 저장된 IP로 먼저 연결을 시도한다.
        이미 녹화 중이면(수동 시작) 건드리지 않고, 같이 정지 대상에서도 뺀다.
        """
        deck = self._deck(index)
        if deck is None:
            return False, "하이퍼덱은 1 또는 2입니다."
        if not deck.connected:
            ip = load_settings().get(f"hyperdeck{deck.index}_ip", "")
            ok, msg = deck.connect(ip)
            if not ok:
                return False, (f"하이퍼덱 {deck.index} 같이 녹화 실패: {msg}")
        if deck.status().get("state") == "녹화 중":
            return True, f"하이퍼덱 {deck.index}는 이미 녹화 중입니다."
        ok, msg = deck.command("record")
        if ok:
            self.together_started.add(deck.index)
            return True, f"하이퍼덱 {deck.index}도 같이 녹화를 시작했습니다."
        return False, f"하이퍼덱 {deck.index} 같이 녹화 실패: {msg}"

    def stop_together(self, index):
        """같이 시작한 하이퍼덱만 PC 녹화 정지에 맞춰 멈춘다."""
        deck = self._deck(index)
        if deck is None or deck.index not in self.together_started:
            return True, ""
        self.together_started.discard(deck.index)
        ok, msg = deck.command("stop")
        if ok:
            return True, f"하이퍼덱 {deck.index}도 같이 정지했습니다."
        return False, f"하이퍼덱 {deck.index} 정지 실패: {msg}"

    # -- FTP ---------------------------------------------------------------
    def _ftp(self, deck):
        host = deck.host
        if not host:
            settings = load_settings()
            host, _p = parse_hyperdeck_host(
                settings.get(f"hyperdeck{deck.index}_ip", ""))
        if not host:
            raise ConnectionError("하이퍼덱 IP가 없습니다. 먼저 IP를 넣고 연결하세요.")
        ftp = ftplib.FTP()
        ftp.connect(host, HYPERDECK_FTP_PORT, timeout=10)
        ftp.login()  # 익명 로그인 (아이디·비밀번호 없음)
        ftp.set_pasv(True)
        return ftp

    def list_files(self, index):
        deck = self._deck(index)
        if deck is None:
            return False, "하이퍼덱은 1 또는 2입니다.", []
        try:
            ftp = self._ftp(deck)
            try:
                files = []
                try:
                    for name, facts in ftp.mlsd():
                        if name in (".", ".."):
                            continue
                        if facts.get("type") == "dir":
                            continue
                        files.append({"name": name,
                                      "size": int(facts.get("size") or 0)})
                except Exception:
                    for name in ftp.nlst():
                        base = Path(name).name
                        if base in (".", ".."):
                            continue
                        size = 0
                        try:
                            size = ftp.size(name) or 0
                        except Exception:
                            pass
                        files.append({"name": base, "size": size})
                files.sort(key=lambda x: x["name"])
                return True, f"하이퍼덱 {index} 파일 {len(files)}개", files
            finally:
                try:
                    ftp.quit()
                except Exception:
                    ftp.close()
        except Exception as e:
            return False, f"파일 목록 조회 실패: {e}", []

    # -- 전송 작업 -----------------------------------------------------------
    def _new_job(self, deck_index, direction, name):
        with self.jobs_lock:
            self._job_seq += 1
            job = {"id": self._job_seq, "deck": deck_index,
                   "direction": direction, "name": name,
                   "phase": "준비 중", "progress": 0,
                   "state": "진행 중", "error": "", "result": ""}
            self.jobs.append(job)
            self.jobs = self.jobs[-20:]
            return job

    def _update_job(self, job, **kw):
        with self.jobs_lock:
            job.update(kw)

    def start_upload(self, index, path):
        deck = self._deck(index)
        if deck is None:
            return False, "하이퍼덱은 1 또는 2입니다.", None
        src = Path(path or "").expanduser()
        if not src.is_file():
            return False, "전송할 파일을 찾을 수 없습니다. 파일을 고르거나 PC 경로를 넣어 주세요.", None
        job = self._new_job(deck.index, "upload", src.name)
        threading.Thread(target=self._upload_worker, args=(deck, src, job),
                         daemon=True).start()
        return True, f"{src.name} 변환 후 하이퍼덱 {index}로 전송합니다.", dict(job)

    def _convert_h264(self, src, job):
        """하이퍼덱에서 재생되게 H.264 MP4로 변환한다. 진행률을 작업에 반영."""
        HYPERDECK_TMP_DIR.mkdir(parents=True, exist_ok=True)
        dest = HYPERDECK_TMP_DIR / (src.stem + ".mp4")
        info = probe(src) or {}
        duration = float(info.get("duration") or 0)
        enc_args, _choice = h264_encoder_args(
            load_settings().get("gpu", "auto"), "25M", realtime=False)
        cmd = [FFMPEG, "-hide_banner", "-loglevel", "error", "-y",
               "-i", str(src),
               "-vf", "scale='min(1920,iw)':'min(1080,ih)':"
                      "force_original_aspect_ratio=decrease,"
                      "pad=ceil(iw/2)*2:ceil(ih/2)*2,fps=30000/1001",
               *enc_args, "-profile:v", "high",
               "-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-ac", "2",
               "-movflags", "+faststart",
               "-progress", "pipe:1", "-nostats", str(dest)]
        self._update_job(job, phase="H.264 변환 중", progress=0)
        proc = _popen_hidden(cmd, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, text=True)
        tail = []
        def _drain_err():
            for line in proc.stderr:
                tail.append(line.rstrip())
        threading.Thread(target=_drain_err, daemon=True).start()
        for line in proc.stdout:
            m = re.match(r"out_time_ms=(\d+)", line.strip())
            if m and duration > 0:
                pct = min(99, int(int(m.group(1)) / 1_000_000 / duration * 100))
                self._update_job(job, progress=pct)
        proc.wait()
        if proc.returncode != 0 or not dest.exists():
            raise RuntimeError("H.264 변환 실패: "
                               + (tail[-1] if tail else "ffmpeg 오류"))
        return dest

    def _upload_worker(self, deck, src, job):
        try:
            converted = self._convert_h264(src, job)
            total = converted.stat().st_size
            sent = [0]
            self._update_job(job, phase="하이퍼덱으로 전송 중", progress=0,
                             name=converted.name)
            ftp = self._ftp(deck)
            try:
                def _cb(chunk):
                    sent[0] += len(chunk)
                    if total:
                        self._update_job(
                            job, progress=min(99, int(sent[0] / total * 100)))
                with open(converted, "rb") as f:
                    ftp.storbinary(f"STOR {converted.name}", f,
                                   blocksize=262144, callback=_cb)
            finally:
                try:
                    ftp.quit()
                except Exception:
                    ftp.close()
            self._update_job(job, phase="전송 완료", progress=100,
                             state="완료", result=converted.name)
        except Exception as e:
            self._update_job(job, phase="실패", state="실패", error=str(e))

    def start_download(self, index, name, folder=""):
        deck = self._deck(index)
        if deck is None:
            return False, "하이퍼덱은 1 또는 2입니다.", None
        base = Path(name or "").name
        if not base:
            return False, "가져올 파일을 고르세요.", None
        dest_dir = Path(folder or "").expanduser() if folder else APP_DATA / "recordings"
        if not dest_dir.is_absolute():
            dest_dir = APP_DATA / dest_dir
        job = self._new_job(deck.index, "download", base)
        threading.Thread(target=self._download_worker,
                         args=(deck, base, dest_dir, job), daemon=True).start()
        return True, f"하이퍼덱 {index}에서 {base} 가져옵니다.", dict(job)

    def _download_worker(self, deck, name, dest_dir, job):
        try:
            dest_dir.mkdir(parents=True, exist_ok=True)
            # 이미 있는 파일은 덮어쓰지 않고 번호를 붙인다 (녹화 파일 보호)
            stem, suffix = Path(name).stem, Path(name).suffix
            dest = dest_dir / name
            counter = 2
            while dest.exists():
                dest = dest_dir / f"{stem} ({counter}){suffix}"
                counter += 1
            # 받는 도중 끊겨도 반쯤 받은 파일이 남지 않게 임시 이름으로 받는다
            tmp = dest_dir / (".part_" + dest.name)
            self._update_job(job, phase="하이퍼덱에서 가져오는 중", progress=0,
                             name=dest.name)
            ftp = self._ftp(deck)
            try:
                total = 0
                try:
                    total = ftp.size(name) or 0
                except Exception:
                    pass
                got = [0]
                with open(tmp, "wb") as f:
                    def _cb(chunk):
                        f.write(chunk)
                        got[0] += len(chunk)
                        if total:
                            self._update_job(
                                job, progress=min(99, int(got[0] / total * 100)))
                    ftp.retrbinary(f"RETR {name}", _cb, blocksize=262144)
            finally:
                try:
                    ftp.quit()
                except Exception:
                    ftp.close()
            os.replace(tmp, dest)     # 다 받은 뒤에야 최종 이름으로 바꾼다
            self._update_job(job, phase="가져오기 완료", progress=100,
                             state="완료", result=str(dest))
        except Exception as e:
            try:
                if 'tmp' in dir() and Path(tmp).exists():
                    Path(tmp).unlink()
            except OSError:
                pass
            self._update_job(job, phase="실패", state="실패", error=str(e))


HYPERDECKS = HyperDeckManager()

# --- 소니 XDCAM (PDW-HD1500/F1600) FTP 가져오기·백업 -----------------------
# XDCAM은 네트워크로 재생/녹화 조작이 안 된다(조작은 본체·RS-422).
# 기가비트 랜 FTP로 디스크 안 HD422 MXF 클립을 PC로 가져와(복사) 메인
# 플레이리스트(1번 출력)에서 재생하는 방식이다. FTP 기본 아이디는 admin,
# 기본 비밀번호는 모델명(pdw-hd1500 / pdw-f1600). 디스크가 들어 있고
# 정지 상태여야 로그인된다.
XDCAM_FTP_PORT = int(os.environ.get("PLAYRECODER_XDCAM_FTP_PORT", "21"))
XDCAM_MODELS = ("pdw-hd1500", "pdw-f1600")


class XdcamManager:
    """소니 XDCAM 1대: FTP 연결·클립 목록·가져오기·전체 백업·보내기."""

    def __init__(self):
        self.connected = False
        self.ip = ""
        self.model = "pdw-hd1500"
        self.user = "admin"
        self._password = ""        # 메모리에만 둔다 (설정 파일에 저장 안 함)
        self.error = ""
        self.clip_count = None
        self.jobs = []
        self.jobs_lock = threading.Lock()
        self._job_seq = 0

    def status(self):
        with self.jobs_lock:
            jobs = [dict(j) for j in self.jobs[-10:]]
        return {"xdcam": {"connected": self.connected, "ip": self.ip,
                          "model": self.model, "user": self.user,
                          "error": self.error,
                          "clip_count": self.clip_count},
                "xdcam_jobs": jobs}

    def _credentials(self):
        """(아이디, 비밀번호). 비밀번호를 비우면 모델명이 기본값이다."""
        return (self.user or "admin"), (self._password or self.model)

    def _apply_settings(self):
        st = load_settings()
        self.ip = str(st.get("xdcam_ip") or "").strip()
        model = str(st.get("xdcam_model") or "pdw-hd1500").strip().lower()
        self.model = model if model in XDCAM_MODELS else "pdw-hd1500"
        self.user = str(st.get("xdcam_user") or "admin").strip() or "admin"

    def _ftp(self):
        if not self.ip:
            self._apply_settings()
        host, port = parse_hyperdeck_host(self.ip)
        if not host:
            raise ConnectionError("XDCAM IP가 없습니다. 먼저 IP를 넣고 연결하세요.")
        if port == HYPERDECK_CONTROL_PORT:
            port = XDCAM_FTP_PORT
        ftp = ftplib.FTP()
        ftp.connect(host, port, timeout=10)
        user, password = self._credentials()
        ftp.login(user, password)
        ftp.set_pasv(True)
        return ftp

    @staticmethod
    def _close(ftp):
        try:
            ftp.quit()
        except Exception:
            try:
                ftp.close()
            except Exception:
                pass

    def _list_clips(self, ftp):
        """디스크 Clip 폴더의 MXF 목록 [{name, size, path}]."""
        for folder in ("Clip", "/Clip", ""):
            try:
                if folder:
                    ftp.cwd(folder)
            except Exception:
                continue
            files = []
            try:
                for name, facts in ftp.mlsd():
                    base = Path(name).name
                    if facts.get("type") == "dir":
                        continue
                    if Path(base).suffix.lower() == ".mxf":
                        files.append({"name": base,
                                      "size": int(facts.get("size") or 0),
                                      "path": f"{folder}/{base}" if folder
                                              else base})
            except Exception:
                files = []
                for name in ftp.nlst():
                    base = Path(name).name
                    if Path(base).suffix.lower() != ".mxf":
                        continue
                    size = 0
                    try:
                        size = ftp.size(name) or 0
                    except Exception:
                        pass
                    files.append({"name": base, "size": size,
                                  "path": f"{folder}/{base}" if folder
                                          else base})
            if files or folder == "":
                files.sort(key=lambda x: x["name"])
                return files
        return []

    def connect(self, ip, model="", user="", password=""):
        ip = (ip or "").strip()
        if not ip:
            return False, "XDCAM IP를 넣어 주세요."
        self.ip = ip
        model = (model or "").strip().lower()
        if model in XDCAM_MODELS:
            self.model = model
        self.user = (user or "").strip() or "admin"
        self._password = password or ""
        try:
            ftp = self._ftp()
            try:
                clips = self._list_clips(ftp)
            finally:
                self._close(ftp)
        except Exception as e:
            self.connected = False
            self.error = (f"XDCAM 연결 실패: {e} "
                          "(디스크가 들어 있고 정지 상태인지, IP·비밀번호를 확인하세요)")
            return False, self.error
        self.connected = True
        self.error = ""
        self.clip_count = len(clips)
        save_settings({"xdcam_ip": self.ip, "xdcam_model": self.model,
                       "xdcam_user": self.user})
        return True, f"XDCAM에 연결했습니다. 클립 {len(clips)}개가 있습니다."

    def disconnect(self):
        self.connected = False
        self.clip_count = None
        self.error = ""
        return True, "XDCAM 연결을 해제했습니다."

    def _ensure(self):
        if self.connected:
            return ""
        if not self.ip:
            self._apply_settings()
        ok, msg = self.connect(self.ip, self.model, self.user, self._password)
        return "" if ok else msg

    def list_files(self):
        err = self._ensure()
        if err:
            return False, err, []
        try:
            ftp = self._ftp()
            try:
                files = self._list_clips(ftp)
            finally:
                self._close(ftp)
        except Exception as e:
            self.connected = False
            self.error = f"클립 목록 조회 실패: {e}"
            return False, self.error, []
        self.clip_count = len(files)
        return True, f"XDCAM 클립 {len(files)}개", files

    # -- 전송 작업 -----------------------------------------------------------
    def _new_job(self, direction, name):
        with self.jobs_lock:
            self._job_seq += 1
            job = {"id": self._job_seq, "direction": direction, "name": name,
                   "phase": "준비 중", "progress": 0, "state": "진행 중",
                   "error": "", "result": ""}
            self.jobs.append(job)
            self.jobs = self.jobs[-20:]
            return job

    def _update_job(self, job, **kw):
        with self.jobs_lock:
            job.update(kw)

    @staticmethod
    def _dest_dir(folder, default_name):
        dest = Path(folder or "").expanduser() if folder else APP_DATA / default_name
        if not dest.is_absolute():
            dest = APP_DATA / dest
        return dest

    @staticmethod
    def _check_space(dest_dir, total_bytes):
        """저장 폴더 남은 용량 확인. 부족하면 거부 메시지, 충분하면 "".

        클립 총 크기 + 5GB 여유(녹화 중이면 +20GB 여유)보다 남은
        용량이 작으면 시작을 거부한다.
        """
        try:
            recording = any(r.status()["recording"]
                            for r in RECORDERS.values())
        except Exception:
            recording = False
        reserve = (20 if recording else 5) * 1000 ** 3
        need = int(total_bytes or 0) + reserve
        probe = Path(dest_dir)
        while not probe.exists() and probe.parent != probe:
            probe = probe.parent
        try:
            free = shutil.disk_usage(probe).free
        except OSError:
            return ""
        if free < need:
            return (f"저장 공간이 부족합니다 "
                    f"(필요 {need / 1000 ** 3:.1f} GB, "
                    f"남음 {free / 1000 ** 3:.1f} GB)")
        return ""

    def _fetch_one(self, ftp, clip, dest, on_bytes):
        """클립 하나를 임시 이름으로 받아 최종 이름으로 바꾼다."""
        tmp = dest.parent / (".part_" + dest.name)
        got = [0]
        with open(tmp, "wb") as f:
            def _cb(chunk):
                f.write(chunk)
                got[0] += len(chunk)
                on_bytes(len(chunk))
            ftp.retrbinary(f"RETR {clip['path']}", _cb, blocksize=262144)
        os.replace(tmp, dest)
        return got[0]

    def start_download(self, name, folder=""):
        base = Path(name or "").name
        if not base:
            return False, "가져올 클립을 고르세요.", None
        err = self._ensure()
        if err:
            return False, err, None
        dest_dir = self._dest_dir(folder, "recordings")
        job = self._new_job("download", base)
        threading.Thread(target=self._download_worker,
                         args=(base, dest_dir, job), daemon=True).start()
        return True, f"XDCAM에서 {base} 가져옵니다.", dict(job)

    def _download_worker(self, name, dest_dir, job):
        tmp = None
        try:
            dest_dir.mkdir(parents=True, exist_ok=True)
            stem, suffix = Path(name).stem, Path(name).suffix
            dest = dest_dir / name
            counter = 2
            while dest.exists():      # 기존 파일은 덮어쓰지 않는다
                dest = dest_dir / f"{stem} ({counter}){suffix}"
                counter += 1
            tmp = dest_dir / (".part_" + dest.name)
            self._update_job(job, phase="XDCAM에서 가져오는 중", progress=0,
                             name=dest.name)
            ftp = self._ftp()
            try:
                clips = {c["name"]: c for c in self._list_clips(ftp)}
                clip = clips.get(name) or {"name": name, "size": 0,
                                           "path": f"Clip/{name}"}
                total = clip["size"]
                space_err = self._check_space(dest_dir, total)
                if space_err:
                    raise OSError(space_err)
                got = [0]
                def _on(n):
                    got[0] += n
                    if total:
                        self._update_job(
                            job, progress=min(99, int(got[0] / total * 100)))
                self._fetch_one(ftp, clip, dest, _on)
            finally:
                self._close(ftp)
            self._update_job(job, phase="가져오기 완료", progress=100,
                             state="완료", result=str(dest))
        except Exception as e:
            try:
                if tmp is not None and tmp.exists():
                    tmp.unlink()
            except OSError:
                pass
            self._update_job(job, phase="실패", state="실패", error=str(e))

    def start_backup(self, folder=""):
        err = self._ensure()
        if err:
            return False, err, None
        dest_dir = self._dest_dir(folder, "xdcam_backup")
        job = self._new_job("backup", "디스크 전체 백업")
        threading.Thread(target=self._backup_worker,
                         args=(dest_dir, job), daemon=True).start()
        return True, f"XDCAM 디스크 전체를 {dest_dir}에 백업합니다.", dict(job)

    @staticmethod
    def _disc_key(clips):
        """디스크 식별자 — 디스크 안 클립 이름·크기 목록의 해시 (12자리).

        XDCAM FTP 는 디스크 번호를 주지 않으므로 클립 묶음으로 구분한다.
        다른 디스크에 같은 이름 클립이 있어도 각자 다른 폴더로 백업돼
        덮어쓰거나 같은 크기라고 건너뛰는 일이 없다. 같은 디스크를 다시
        백업하면 같은 폴더에 이어받는다(이미 받은 같은 크기 파일은 건너뜀).
        """
        h = hashlib.sha256()
        for c in sorted(clips, key=lambda x: str(x.get("name", ""))):
            h.update(f"{c.get('name', '')}:{int(c.get('size') or 0)}\n"
                     .encode("utf-8"))
        return h.hexdigest()[:12]

    def _backup_worker(self, dest_dir, job):
        """디스크 클립 전체를 디스크별 폴더(dest_dir/disc_<키>)로 복사한다."""
        disc_dir = None
        try:
            dest_dir.mkdir(parents=True, exist_ok=True)
            ftp = self._ftp()
            try:
                clips = self._list_clips(ftp)
                # v2.4.2: 디스크별 폴더 — 다른 디스크의 같은 이름 클립을 덮지 않는다
                disc_dir = Path(dest_dir) / ("disc_" + self._disc_key(clips))
                disc_dir.mkdir(parents=True, exist_ok=True)
                total = sum(c["size"] for c in clips) or 1
                need_bytes = sum(
                    c["size"] for c in clips
                    if not ((disc_dir / c["name"]).exists() and c["size"]
                            and (disc_dir / c["name"]).stat().st_size
                            == c["size"]))
                space_err = self._check_space(dest_dir, need_bytes)
                if space_err:
                    raise OSError(space_err)
                done_bytes = [0]
                copied = skipped = 0
                for i, clip in enumerate(clips, 1):
                    dest = disc_dir / clip["name"]
                    if dest.exists() and clip["size"] and \
                            dest.stat().st_size == clip["size"]:
                        skipped += 1
                        done_bytes[0] += clip["size"]
                        self._update_job(
                            job, phase=f"백업 중 {i}/{len(clips)} "
                                       f"{clip['name']} (이미 있어 건너뜀)",
                            progress=min(99, int(done_bytes[0] / total * 100)))
                        continue
                    self._update_job(
                        job, phase=f"백업 중 {i}/{len(clips)} {clip['name']}",
                        progress=min(99, int(done_bytes[0] / total * 100)))
                    def _on(n):
                        done_bytes[0] += n
                        self._update_job(
                            job, progress=min(99, int(done_bytes[0] / total * 100)))
                    self._fetch_one(ftp, clip, dest, _on)
                    copied += 1
            finally:
                self._close(ftp)
            self._update_job(
                job, phase=f"백업 완료 · 복사 {copied}개 · 건너뜀 {skipped}개",
                progress=100, state="완료", result=str(disc_dir))
        except Exception as e:
            # 실패하면 남은 .part_* 임시 파일을 지운다 (디스크 폴더 포함)
            try:
                base = disc_dir if disc_dir is not None else Path(dest_dir)
                for part in list(base.glob(".part_*")) + \
                        list(Path(dest_dir).glob(".part_*")):
                    try:
                        part.unlink()
                    except OSError:
                        pass
            except OSError:
                pass
            self._update_job(job, phase="실패", state="실패", error=str(e))

    def start_upload(self, path):
        src = Path(path or "").expanduser()
        if src.suffix.lower() != ".mxf":
            return False, "XDCAM 디스크에는 HD422 MXF 파일만 보낼 수 있습니다.", None
        if not src.is_file():
            return False, "보낼 파일을 찾을 수 없습니다. PC 경로를 넣어 주세요.", None
        err = self._ensure()
        if err:
            return False, err, None
        job = self._new_job("upload", src.name)
        threading.Thread(target=self._upload_worker, args=(src, job),
                         daemon=True).start()
        return True, f"{src.name}을 XDCAM 디스크로 보냅니다.", dict(job)

    def _upload_worker(self, src, job):
        try:
            total = src.stat().st_size
            sent = [0]
            self._update_job(job, phase="XDCAM 디스크로 보내는 중", progress=0)
            ftp = self._ftp()
            try:
                def _cb(chunk):
                    sent[0] += len(chunk)
                    if total:
                        self._update_job(
                            job, progress=min(99, int(sent[0] / total * 100)))
                with open(src, "rb") as f:
                    ftp.storbinary(f"STOR Clip/{src.name}", f,
                                   blocksize=262144, callback=_cb)
            finally:
                self._close(ftp)
            self._update_job(job, phase="보내기 완료", progress=100,
                             state="완료", result=src.name)
        except Exception as e:
            self._update_job(job, phase="실패", state="실패", error=str(e))


XDCAM = XdcamManager()



def hyperdeck_summary():
    """녹화 탭에 보여 줄 하이퍼덱 상태 (네트워크 조회 없이 마지막 값).

    같이 녹화 중인지도 알려 주어, PC 녹화는 멈췄는데 덱은 계속 도는 상황을
    화면에서 바로 볼 수 있게 한다 (1단계: 녹화 실패 알림).
    """
    out = {}
    for idx, deck in HYPERDECKS.decks.items():
        try:
            st = deck.status(refresh=False)
        except Exception:
            continue
        out[str(idx)] = {"connected": st["connected"], "state": st["state"],
                         "error": st["error"],
                         "together": idx in HYPERDECKS.together_started}
    return out



UPLOADER = Uploader()


# --- 자동 업데이트 (GitHub 릴리즈 확인 → zip 다운로드 → 재시작 때 교체) ---
# 실행 중인 exe는 윈도우에서 덮어쓸 수 없어서, 받아서 풀어 둔 뒤
# 재시작 시점에 작은 스크립트(업데이터)가 종료를 기다렸다가 교체하고
# 다시 실행한다. 설정·스트림 키·녹화 파일은 교체 대상에서 뺀다.
from app2.updater import (  # noqa: E402
    UPDATE_PRESERVE,
    UPDATE_CHECK_INTERVAL,
    parse_version,
    version_newer,
    _validate_zip_infos,
    _mac_app_bundle_ok,
    is_dmg_file,
    _shq,
    _update_target_os,
    _norm_machine_arch,
    _asset_target_os,
    _asset_machine_arch,
    pick_update_asset,
    pick_installer_asset,
    pick_installer_manifest_asset,
    update_asset_matches_platform,
    update_busy_reason,
    update_guard_reason,
    Updater,
)






























# 업데이트 적용/재시작과 방송 작업(녹화·송출·재생) 시작이 동시에 일어나지 않게
# 두 확인을 한 잠금으로 묶는다.
_UPDATE_WORK_LOCK = threading.RLock()








UPDATER = Updater()


if __name__ == "__main__":
    main()
