# -*- mode: python ; coding: utf-8 -*-
"""Play-Recoder — Windows 설치형(onedir) 빌드 설정

  installer/build_installer.py 또는 .github/workflows/build-windows-installer.yml 이
  이 파일로 빌드합니다.
    python -m PyInstaller --noconfirm --clean Play-Recoder-windows.spec

  · onedir(COLLECT) 로 만든다 → dist/Play-Recoder/Play-Recoder.exe 가 최상위에
    바로 놓이고, 내부 라이브러리는 dist/Play-Recoder/_internal/ 에 들어간다.
    Inno Setup 설치형(installer/Play-Recoder.iss)이 이 폴더를 그대로 묶는다.
  · server.py 는 표준 라이브러리만 쓰는 단일 파일 + static/index.html 이다.
  · 사용자 데이터(settings.json, playlists, recordings, uploads, logs, stream_key.txt,
    oauth_*.json)는 묶음/dist 에 넣지 않는다 — 설치 폴더나 사용자 폴더에만 생긴다.
  · ffmpeg.exe·ffprobe.exe 는 포함하지 않는다(기존 Windows 배포와 같음).
    같은 폴더 또는 앱 설정의 'ffmpeg 경로'에 둔 것을 찾는다.
"""

import os
import re
import sys
from pathlib import Path

APP_NAME = "Play-Recoder"
PROJECT = Path(SPECPATH).resolve()

# 워크플로가 넘겨 주는 버전 (v2.2.8 → 2.2.8). 없으면 server.py 의 APP_VERSION.
_src = (PROJECT / "server.py").read_text(encoding="utf-8")
_m = re.search(r'APP_VERSION = os\.environ\.get\("PLAYRECODER_VERSION", "([^"]+)"\)', _src)
APP_VERSION = (os.environ.get("PLAYRECODER_VERSION") or (_m.group(1) if _m else "0.0.0")).lstrip("v")

# PyInstaller 의 EXE(version=...) 는 버전 문자열이 아니라 버전 리소스 '파일 경로'를
# 받는다. 버전에 맞춘 리소스 파일을 build/ 아래에 만들어 그 경로를 넘긴다.
_nums = [int(x) for x in re.findall(r"\d+", APP_VERSION)[:4]]
_nums += [0] * (4 - len(_nums))
_version_file = PROJECT / "build" / f"Play-Recoder-{APP_VERSION}.version.txt"
_version_file.parent.mkdir(parents=True, exist_ok=True)
_version_file.write_text(
    "VSVersionInfo(\n"
    f"  ffi=FixedFileInfo(filevers={tuple(_nums)!r}, prodvers={tuple(_nums)!r},\n"
    "                 mask=0x3f, flags=0x0, OS=0x40004, fileType=0x1, subtype=0x0, date=(0, 0)),\n"
    "  kids=[\n"
    "    StringFileInfo([\n"
    "      StringTable('040904B0', [\n"
    "        StringStruct('CompanyName', 'ju78young'),\n"
    "        StringStruct('FileDescription', 'Play-Recoder'),\n"
    f"        StringStruct('FileVersion', '{APP_VERSION}'),\n"
    "        StringStruct('InternalName', 'Play-Recoder'),\n"
    "        StringStruct('OriginalFilename', 'Play-Recoder.exe'),\n"
    "        StringStruct('ProductName', 'Play-Recoder'),\n"
    f"        StringStruct('ProductVersion', '{APP_VERSION}'),\n"
    "      ])\n"
    "    ]),\n"
    "    VarFileInfo([VarStruct('Translation', [1033, 1200])])\n"
    "  ]\n"
    ")\n",
    encoding="utf-8",
)

datas = []
static_dir = PROJECT / "static"
if static_dir.is_dir():
    datas.append((str(static_dir), "static"))
# v2.4.0: static/js/*.js 모듈(switcher-state·preview-ab·audio-meter)도 번들에 포함한다.
# (위 static 폴더 통째 포함에 이미 들어가지만, 모듈이 빠지면 화면이 죽으므로 명시한다)
js_dir = static_dir / "js"
if js_dir.is_dir():
    datas.append((str(js_dir), "static/js"))

# v2.3.1: app/ 패키지(Broadcast OS Core·Playback·Media·Output·Preview)를
# 통째로 번들에 넣는다. server.py → app.bootstrap 정적 import 외에 동적 import 가
# 생겨도 ModuleNotFoundError 없이 켜지게 한다.
if str(PROJECT) not in sys.path:
    sys.path.insert(0, str(PROJECT))
from PyInstaller.utils.hooks import collect_submodules  # noqa: E402
hiddenimports = collect_submodules("app")
# v2.4.2 #20: server.py 에서 분리한 실제 동작 모듈(app2/)도 통째로 번들에 넣는다.
hiddenimports += collect_submodules("app2")

a = Analysis(
    [str(PROJECT / "server.py")],
    pathex=[str(PROJECT)],
    binaries=[],
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=["pytest", "tkinter"],
    noarchive=False,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,          # onedir — 바깥 최상위에 Play-Recoder.exe
    name=APP_NAME,
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,                  # 검은 콘솔 창 없이 실행(브라우저 화면이 열린다)
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=str(PROJECT / "icon.ico"),
    version=str(_version_file),
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    name=APP_NAME,
)
