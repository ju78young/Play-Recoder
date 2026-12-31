# -*- mode: python ; coding: utf-8 -*-
"""Play-Recoder — macOS(.app) 빌드 설정 (Apple Silicon arm64)

  .github/workflows/build-macos.yml 또는 scripts/build_macos.sh 가 이 파일로 빌드합니다.
    python -m PyInstaller --noconfirm --clean Play-Recoder-mac.spec

  · server.py 는 표준 라이브러리만 쓰는 단일 파일 + static/index.html 이다.
  · 맥 .app 은 /Applications 안에 두면 꾸러미가 읽기 전용이므로, 설정·로그·녹화·
    플레이리스트는 실행 중에 ~/Library/Application Support/Play-Recoder 에 쓴다
    (server.py 의 APP_DATA / DATA_DIR).
  · 덱링크 입출력은 nonfree 라이선스 때문에 배포본에 넣을 수 없다 — 사용자가
    Homebrew(ffmpeg-dl 등)·직접 빌드한 덱링크 ffmpeg를 /opt/homebrew/bin,
    /usr/local/bin 또는 앱 설정의 'ffmpeg 경로'에 두면 그 빌드를 먼저 고른다.
  · 일반 미리보기·테스트용으로 tools/ffmpeg/ffmpeg·ffprobe(arm64 정적 빌드)가
    있으면 꾸러미 bin/ 에 함께 넣는다 (없으면 Homebrew ffmpeg 를 쓴다).
"""

import os
import re
import sys
from pathlib import Path

APP_NAME = "Play-Recoder"
BUNDLE_ID = "com.ju78young.play-recoder"
PROJECT = Path(SPECPATH).resolve()

# 워크플로가 넘겨 주는 버전 (v2.2.7 → 2.2.7). 없으면 server.py 의 APP_VERSION.
_src = (PROJECT / "server.py").read_text(encoding="utf-8")
_m = re.search(r'APP_VERSION = os\.environ\.get\("PLAYRECODER_VERSION", "([^"]+)"\)', _src)
APP_VERSION = (os.environ.get("PLAYRECODER_VERSION") or (_m.group(1) if _m else "0.0.0")).lstrip("v")

datas = []
binaries = []
hiddenimports = []

# v2.4.2 #20: server.py 에서 분리한 실제 동작 모듈(app2/)을 통째로 번들에 넣는다.
# (server.py → app2.* 정적 import 를 PyInstaller 가 따라가지만, 동적 import 가
#  생겨도 ModuleNotFoundError 없이 켜지게 명시한다)
if str(PROJECT) not in sys.path:
    sys.path.insert(0, str(PROJECT))
from PyInstaller.utils.hooks import collect_submodules  # noqa: E402
hiddenimports += collect_submodules("app2")

static_dir = PROJECT / "static"
if static_dir.is_dir():
    datas.append((str(static_dir), "static"))
# v2.4.0: static/js/*.js 모듈(switcher-state·preview-ab·audio-meter)도 번들에 포함한다.
# (위 static 폴더 통째 포함에 이미 들어가지만, 모듈이 빠지면 화면이 죽으므로 명시한다)
js_dir = static_dir / "js"
if js_dir.is_dir():
    datas.append((str(js_dir), "static/js"))

# ffmpeg·ffprobe (arm64 정적 빌드) — 있으면 함께 넣는다
for tool in ("ffmpeg", "ffprobe"):
    p = PROJECT / "tools" / "ffmpeg" / tool
    if p.is_file():
        binaries.append((str(p), "bin"))
        print(f"[spec] {tool}: 꾸러미에 넣습니다 ({p.stat().st_size / 1048576:.0f}MB)")
    else:
        print(f"[spec] {tool}: 없음 — 넣지 않습니다 (Homebrew /opt/homebrew/bin 것을 찾습니다)")

a = Analysis(
    [str(PROJECT / "server.py")],
    pathex=[str(PROJECT)],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=["pytest", "tkinter"],
    noarchive=False,
)
pyz = PYZ(a.pure)

icon = PROJECT / "Play-Recoder.icns"
exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name=APP_NAME,
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,                 # 창 프로그램 (터미널 없이 실행, 브라우저를 연다)
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch="arm64",           # 맥미니 M4 등 Apple Silicon 네이티브
    codesign_identity=None,        # 서명 없음(무료 배포) — 워크플로에서 ad-hoc 서명
    entitlements_file=None,
    icon=str(icon) if icon.exists() else None,
)
coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    name=APP_NAME,
)

app = BUNDLE(
    coll,
    name=f"{APP_NAME}.app",
    icon=str(icon) if icon.exists() else None,
    bundle_identifier=BUNDLE_ID,
    info_plist={
        "CFBundleName": APP_NAME,
        "CFBundleDisplayName": "Play-Recoder",
        "CFBundleShortVersionString": APP_VERSION,
        "CFBundleVersion": APP_VERSION,
        "LSMinimumSystemVersion": "12.0",
        "NSHighResolutionCapable": True,
        "NSRequiresAquaSystemAppearance": False,
        "LSApplicationCategoryType": "public.app-category.video",
        "NSHumanReadableCopyright": "ju78young/Play-Recoder",
        # 같은 네트워크의 하이퍼덱(TCP 9993)·소니 XDCAM(FTP)·유튜브 송출 연결
        "NSLocalNetworkUsageDescription": (
            "같은 네트워크의 하이퍼덱·소니 XDCAM 장치와 유튜브 송출 서버에 연결합니다."
        ),
    },
)
