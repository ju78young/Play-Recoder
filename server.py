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
















from app2.streaming import (  # noqa: E402
    load_saved_stream_key,
    save_stream_key,
    clear_saved_stream_key,
    _save_private_json,
    _load_private_json,
    oauth_redirect_uri,
    oauth_status,
    _OAUTH_STATES,
    oauth_auth_url,
    _oauth_token_request,
    oauth_exchange_code,
    oauth_access_token,
    oauth_fetch_stream_key,
    StreamManager,
    STREAMER,
)





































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
from app2.streamdeck import (  # noqa: E402
    STREAMDECK_ACTIONS,
    _STREAMDECK_IDS,
    _sd_queue,
    _sd_lock,
    _sd_token_cache,
    SD_COMMAND_TTL,
    streamdeck_token,
    streamdeck_info,
    streamdeck_poll,
    streamdeck_command,
    _streamdeck_direct,
)












# --- v2.3.4 방송 상태·명령 중앙 관리 --------------------------------------
from app2.output_control import (  # noqa: E402
    BroadcastCommandGate,
    COMMAND_GATE,
    broadcast_state,
    _output_device_or_preview,
    _reset_auto_retry,
    _ensure_watchdog,
    pgm_output_start,
    pgm_output_stop,
    pvw_output_start,
    pvw_output_stop,
    passthrough_output_start,
    passthrough_output_stop,
    program_onair,
    standby_on,
    standby_off_output,
    cue_pgm,
    output_off,
)


































# --- v2.3.9: E-VCR(Auto-News) 연동 ------------------------------------------
# Auto-News(뉴스데스크)의 evcr-playlist/1.0 큐시트를 Play-Recoder 플레이리스트로
# 불러온다. 규약 문서: Auto-News docs/EVCR_BRIDGE.md
#   GET  {E-VCR}/api/clips        → { ok, clips:[{id,name,path,duration_s,size}], count }
#   evcr-playlist/1.0             → 슬롯별 지정(evcr_clip) / 빈 슬롯(slot_status=empty)
from app2.clips import (  # noqa: E402
    EVCR_FORMAT,
    EVCR_CLIPS_PORT,
    CLIP_ID_LEN,
    _CLIP_PROBE_CACHE,
    _CLIP_PROBE_LOCK,
    EVCR_ITEM_KEYS,
    clip_id_for,
    clip_library_dirs,
    clip_probe_duration,
    clip_entry,
    list_clips,
    _evcr_path_key,
    _evcr_name_key,
    match_evcr_clip,
    suggest_clip_for,
    _evcr_blank_item,
    evcr_import_items,
    evcr_normalize_url,
    evcr_fetch_remote,
    reveal_in_file_manager,
    ClipsHandler,
)
# 플레이리스트 저장·불러오기에서 그대로 보존할 E-VCR 항목 속성
































# v2.4.2 #20: HTTP 라우트(기능별 위임) — app2/routes/*
from app2 import routes as _routes  # noqa: E402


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
        if not _routes.dispatch_get(self, u, q):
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
        if not _routes.dispatch_post(self, u):
            self._json({"error": "not found"}, 404)


SERVER = None  # 자동 업데이트 재시작 때 종료시키기 위해 보관
_EXIT = os._exit  # 시험에서 바꿔 끼울 수 있게 (프로세스를 실제로 끝내지 않고 확인)


# --- Broadcast OS Core (Phase 2) 비침습 브리지 --------------------------
# 기존 재생·녹화·송출 흐름은 그대로 두고, 읽기 전용 상태 조회(GET /api/os/status)
# 용도로 app.bootstrap → app.application 의 Core 인스턴스만 조립한다.
from app2.broadcast_bridge import (  # noqa: E402
    _BROADCAST_OS,
    _BROADCAST_OS_ERROR,
    broadcast_os,
    _DL_OWNERSHIP_CHANNELS,
    _hardware_locks,
    _output_ownership,
    _decklink_lock_resource,
    _preview_lease_still_held,
    _lock_conflict_dict,
    _with_lock_conflict,
    _acquire_ownership_channels,
    _release_ownership_channels,
    _attach_hardware_wiring,
    _cached_decklink_probe,
    _hyperdeck_registry_entries,
    _sync_hyperdeck_registry,
    _sync_decklink_registry,
    _hyperdeck_lock_owner,
    _HD_EXPECTED_STATE,
    _hyperdeck_acquire,
    _hyperdeck_release,
    _PROGRAM_OS_ROUTES,
    _PROGRAM_OS_ADAPTER,
    _ProgramPlayoutAdapter,
    _program_playout_adapter,
    _attach_program_adapter,
    _program_media_status,
    _attach_media_observer,
    _program_command,
    broadcast_os_status,
    stop_all_media,
    schedule_server_shutdown,
)




# --- Broadcast OS v2.4.1: 실경로 HardwareLockManager·장치 레지스트리 연결 ---
# server.py 의 실제 출력·녹화·HyperDeck 명령 경로가 이 잠금을 먼저 얻는다.




































# --- Broadcast OS Phase 3: 핵심 /api/program 명령 라우팅 어댑터 ---------
# 기존 ProgramPlayer 동작(결과·메시지·응답 상태)은 한 글자도 바꾸지 않는다.
# 가능한 명령만 StateManager → PlayoutEngine → OutputOwnership 경로를 거치고,
# 상태가 맞지 않으면 기존 메서드를 그대로 실행하는 폴백으로 보존한다.








# --- Broadcast OS Phase 4: 기존 PROGRAM 미디어 상태 읽기 전용 관찰 ---------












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


from app2.transfer import (  # noqa: E402
    Uploader,
    Outputter,
    OUTPUTTER,
    UPLOADER,
)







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
from app2.hyperdeck import (  # noqa: E402
    HYPERDECK_CONTROL_PORT,
    HYPERDECK_FTP_PORT,
    HYPERDECK_TMP_DIR,
    parse_hyperdeck_host,
    HYPERDECK_ERRORS,
    hyperdeck_error_text,
    hyperdeck_ok,
    _parse_protocol_block,
    HyperDeck,
    HyperDeckManager,
    HYPERDECKS,
    hyperdeck_summary,
)
# FTP 포트는 기본 21. 시험(모의 장비)에서는 환경변수로 바꿀 수 있다.




# 하이퍼덱 응답 코드: 성공 200·201~299, 실패 100~199 (제조사 문서 기준).
# 예전 코드는 "400 이상만 실패"로 봐서 1xx(구문 오류·원격 제어 꺼짐 등)를
# 성공으로 오인했다.













# --- 소니 XDCAM (PDW-HD1500/F1600) FTP 가져오기·백업 -----------------------
# XDCAM은 네트워크로 재생/녹화 조작이 안 된다(조작은 본체·RS-422).
# 기가비트 랜 FTP로 디스크 안 HD422 MXF 클립을 PC로 가져와(복사) 메인
# 플레이리스트(1번 출력)에서 재생하는 방식이다. FTP 기본 아이디는 admin,
# 기본 비밀번호는 모델명(pdw-hd1500 / pdw-f1600). 디스크가 들어 있고
# 정지 상태여야 로그인된다.
from app2.xdcam import (  # noqa: E402
    XDCAM_FTP_PORT,
    XDCAM_MODELS,
    XdcamManager,
    XDCAM,
)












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
