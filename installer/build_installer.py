#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Play-Recoder — Windows 설치형(Play-Recoder-Setup-v<ver>.exe) 빌드.

    python installer/build_installer.py                # PyInstaller onedir → Inno Setup(ISCC)
    python installer/build_installer.py --check        # 구조·스크립트 점검만 (어느 OS 에서나)
    python installer/build_installer.py --stage-only   # PyInstaller onedir 묶음까지만
    python installer/build_installer.py --verify       # 만든 Setup.exe 와 묶음 폴더 확인

만드는 것
    dist/Play-Recoder-Setup-v<ver>.exe
      → %LOCALAPPDATA%\\Play-Recoder 에 설치 (관리자 권한 불필요)
      → 최상위 Play-Recoder.exe + _internal\\... (PyInstaller onedir)
      → 바탕화면·시작 메뉴 바로가기(선택), 제어판 제거(Uninstall)
      → 업그레이드·제거 시 사용자 데이터(설정·플레이리스트·녹화·업로드·로그) 보존

필요한 것 (Windows 빌드 PC / GitHub Actions windows-latest)
    · Python 3.12 + PyInstaller  (pip install pyinstaller)
    · Inno Setup 6 (ISCC.exe) — https://jrsoftware.org/isinfo.php  (또는 choco install innosetup)

설치형은 기존 단일 파일(Play-Recoder.exe / Play-Recoder-windows.zip) 배포와 병행한다.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
SPEC = ROOT / "Play-Recoder-windows.spec"
ISS = HERE / "Play-Recoder.iss"
STAGE = ROOT / "dist" / "Play-Recoder"
DIST = ROOT / "dist"
WORKFLOW_DRAFT = ROOT / "drafts" / "build-windows-installer.yml"

APP_NAME = "Play-Recoder"
EXE_NAME = "Play-Recoder.exe"
FORBIDDEN_PAYLOAD = (
    "settings.json", "playlists", "recordings", "uploads", "logs",
    "stream_key.txt", "oauth_client.json", "oauth_token.json",
    ".update", ".update-result.txt", ".installed-by-setup",
    ".desktop_shortcut_done", ".no_desktop_shortcut", "hyperdeck_tmp",
)


def log(*a):
    print(*a, flush=True)


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def server_version(root: Path = ROOT) -> str:
    src = (Path(root) / "server.py").read_text(encoding="utf-8")
    m = re.search(r'APP_VERSION = os\.environ\.get\("PLAYRECODER_VERSION", "([^"]+)"\)', src)
    return (m.group(1) if m else "0.0.0").lstrip("v")


# ------------------------------------------------------------------ 점검
def check_layout(root: Path = ROOT, stage: Path | None = None,
                 iss: Path | None = None, spec: Path | None = None) -> list[str]:
    """설치형 스크립트·PyInstaller 설정·묶음 폴더의 구조를 점검한다.

    Windows 가 아닌 곳에서도 실행할 수 있으며, 문제 목록(빈 목록 = 통과)을 돌려준다.
    """
    root = Path(root)
    stage = Path(stage) if stage is not None else (root / "dist" / "Play-Recoder")
    iss = Path(iss) if iss is not None else (root / "installer" / "Play-Recoder.iss")
    spec = Path(spec) if spec is not None else (root / "Play-Recoder-windows.spec")
    problems: list[str] = []

    for rel in ("server.py", "icon.ico", "static/index.html",
                "Play-Recoder-windows.spec", "installer/Play-Recoder.iss",
                "installer/build_installer.py", "drafts/build-windows-installer.yml"):
        if not (root / rel).is_file():
            problems.append(f"파일 없음: {rel}")

    # --- PyInstaller onedir spec --------------------------------------
    if spec.is_file():
        s = spec.read_text(encoding="utf-8", errors="replace")
        for must, why in (
            ("exclude_binaries=True", "onedir 최상위 exe (EXE exclude_binaries)"),
            ("COLLECT(", "onedir COLLECT"),
            ('name=APP_NAME', "앱 이름 Play-Recoder"),
            ('APP_NAME = "Play-Recoder"', "APP_NAME 상수"),
            ("console=False", "콘솔 창 없는 실행"),
            ('datas.append((str(static_dir), "static"))', "static 폴더 포함"),
            ('icon=str(PROJECT / "icon.ico")', "아이콘"),
        ):
            if must not in s:
                problems.append(f"spec 에 없음: {must} ({why})")
        if "BUNDLE(" in s:
            problems.append("spec 에 macOS BUNDLE 이 들어 있습니다")
        if "onefile" in s.replace("onedir", ""):
            problems.append("spec 이 onefile 로 보입니다 (onedir 여야 함)")

    # --- Inno Setup .iss ----------------------------------------------
    if iss.is_file():
        t = iss.read_text(encoding="utf-8-sig", errors="replace")
        for must, why in (
            ("DefaultDirName={localappdata}\\Play-Recoder", "설치 경로 LOCALAPPDATA (관리자 권한 불필요)"),
            ("PrivilegesRequired=lowest", "사용자 권한 설치"),
            ("OutputBaseFilename=Play-Recoder-Setup-v{#AppVersion}", "설치 파일 이름"),
            ("UninstallDisplayIcon={app}\\{#AppExeName}", "제어판 제거 표시"),
            ("CloseApplications=yes", "실행 중 덮어쓰기 전 닫기"),
            ("[Tasks]", "바탕화면·시작 메뉴 아이콘 선택"),
            ('Name: "desktopicon"', "바탕화면 아이콘 선택 작업"),
            ('Name: "startmenuicon"', "시작 메뉴 아이콘 선택 작업"),
            ('Name: "{autodesktop}\\Play-Recoder"', "바탕화면 바로가기"),
            ('Name: "{group}\\Play-Recoder"', "시작 메뉴 바로가기"),
            ('Name: "{group}\\Play-Recoder 제거"', "시작 메뉴 제거 바로가기"),
            ('Source: "{#SourceDir}\\{#AppExeName}"', "최상위 Play-Recoder.exe 설치"),
            ('Source: "{#SourceDir}\\_internal\\*"', "_internal 라이브러리 설치"),
            ('Type: filesandordirs; Name: "{app}\\_internal"', "업그레이드 때 _internal 만 교체"),
            (".installed-by-setup", "설치형 표식"),
            (".desktop_shortcut_done", "바탕화면 바로가기 중복 생성 방지 표식"),
            (".no_desktop_shortcut", "바탕화면 아이콘 해제 존중 표식"),
            ("RemoveUserData", "제거 때 사용자 데이터 보존/선택 삭제"),
            ("MB_DEFBUTTON2", "제거 때 데이터 삭제 기본값 = 아니오"),
            ("{userappdata}\\Play-Recoder", "플레이리스트 데이터 경로 안내"),
        ):
            if must not in t:
                problems.append(f"iss 에 없음: {must} ({why})")
        # 사용자 데이터 삭제는 반드시 사용자가 '예'를 고른 경우에만
        m = re.search(r"if\s+RemoveUserData\s+then\s+begin(?P<body>.*?)end;", t, re.S)
        if not m:
            problems.append("iss: RemoveUserData 로 감싼 삭제 블록이 없습니다")
        else:
            body = m.group("body")
            for name in ("settings.json", "recordings", "{userappdata}\\Play-Recoder"):
                if name not in body:
                    problems.append(f"iss: 사용자 데이터 삭제 대상에 {name} 이 없습니다")
        # 설치 중 무조건 삭제하면 안 되는 항목이 [InstallDelete] 에 없는지 (주석 제외)
        m = re.search(r"\[InstallDelete\](?P<body>.*?)(?:\n\[|\Z)", t, re.S)
        if m:
            body = "\n".join(ln for ln in m.group("body").splitlines()
                             if not ln.strip().startswith(";"))
            for bad in ("settings.json", "playlists", "recordings", "uploads", "logs", "{app}\\*"):
                if bad in body:
                    problems.append(f"iss [InstallDelete] 가 사용자 데이터({bad})를 지울 수 있습니다")
        if "[UninstallDelete]" in t:
            m = re.search(r"\[UninstallDelete\](?P<body>.*?)(?:\n\[|\Z)", t, re.S)
            body = "\n".join(ln for ln in (m.group("body") if m else "").splitlines()
                             if not ln.strip().startswith(";"))
            if "{app}\\*" in body or "settings.json" in body:
                problems.append("iss [UninstallDelete] 가 사용자 데이터를 무조건 지웁니다")

    # --- 워크플로 초안 ------------------------------------------------
    wf = root / "drafts" / "build-windows-installer.yml"
    if wf.is_file():
        w = wf.read_text(encoding="utf-8", errors="replace")
        for must in ("innosetup", "build_installer.py", "Play-Recoder-Setup",
                     "softprops/action-gh-release", "tests/"):
            if must not in w:
                problems.append(f"워크플로 초안에 없음: {must}")
    if not (root / ".gitignore").is_file() or "!Play-Recoder-windows.spec" not in \
            (root / ".gitignore").read_text(encoding="utf-8", errors="replace"):
        problems.append(".gitignore 에 !Play-Recoder-windows.spec 예외가 없습니다")

    # --- 묶음 폴더(dist/Play-Recoder)가 있으면 ------------------------
    if stage.is_dir():
        if not (stage / EXE_NAME).is_file():
            problems.append(f"묶음 최상위에 {EXE_NAME} 가 없습니다: {stage}")
        if not (stage / "_internal").is_dir():
            problems.append(f"묶음에 _internal 폴더가 없습니다: {stage}")
        if (stage / "_internal" / EXE_NAME).exists():
            problems.append("_internal 안에 실행 파일이 들어 있습니다(최상위여야 함)")
        for name in FORBIDDEN_PAYLOAD:
            if (stage / name).exists():
                problems.append(f"묶음에 사용자 데이터/표식({name})이 들어 있습니다")
        if not (stage / "README-Windows.txt").is_file():
            problems.append("묶음에 README-Windows.txt 가 없습니다")
    return problems


# ------------------------------------------------------------------ 빌드
def write_windows_readme(stage: Path, version: str):
    text = f"""Play-Recoder v{version} — Windows 설치형
=======================================

■ 실행
  바탕화면 또는 시작 메뉴의 [Play-Recoder] 아이콘을 누르면 기본 브라우저에
  조작 화면이 열립니다. 검은 콘솔 창 없이 실행됩니다.
  (자동 시작: 앱이 켜져 있는 동안 PGM·패스스루 SDI 신호가 계속 나갑니다.)

■ 설치 위치
  %LOCALAPPDATA%\\Play-Recoder  (내 계정 전용 — 관리자 권한이 필요 없습니다)
    Play-Recoder.exe   실행 파일 (최상위)
    _internal\\         실행에 필요한 라이브러리

■ 데이터가 저장되는 곳 (업데이트·제거해도 보존)
  설정·로그·녹화·업로드  %LOCALAPPDATA%\\Play-Recoder\\ (settings.json, logs, recordings, uploads)
  저장한 플레이리스트     %APPDATA%\\Play-Recoder\\playlists
  ffmpeg.exe·ffprobe.exe 는 함께 들어 있지 않습니다 — 같은 폴더에 두거나
  앱 설정의 'ffmpeg 경로'에서 지정하세요. (DeckLink SDI 출력은 decklink 지원 ffmpeg 필요)

■ 업데이트
  [설정]의 업데이트 확인은 새 버전이 있으면 알려 줍니다.
  설치형은 앱 안에서 파일을 덮어쓰지 않고, GitHub 릴리즈의 새
  Play-Recoder-Setup-v<버전>.exe 를 내려받아 실행하면 됩니다.
  (같은 설치 폴더에 덮어 설치 — 설정·플레이리스트·큐시트는 그대로 남습니다.)

■ 제거
  Windows 설정 → 앱 → Play-Recoder → 제거
  (또는 시작 메뉴 → Play-Recoder → Play-Recoder 제거)
  제거할 때 "사용자 데이터도 함께 삭제할까요?"를 묻고, 기본값은 [아니오]입니다.
  [아니오]를 고르면 설정·플레이리스트·녹화 파일은 남아 다시 설치하면 이어집니다.

■ 문제가 생기면
  %LOCALAPPDATA%\\Play-Recoder\\logs\\play-recoder.log 를 확인하세요.

■ 만든 사람
  ju78young · https://github.com/ju78young/Play-Recoder
"""
    (stage / "README-Windows.txt").write_text(text, encoding="utf-8")


def find_iscc() -> Path | None:
    cands = [os.environ.get("ISCC"), shutil.which("iscc"), shutil.which("ISCC")]
    for base in (os.environ.get("ProgramFiles(x86)"), os.environ.get("ProgramFiles")):
        if base:
            cands.append(str(Path(base) / "Inno Setup 6" / "ISCC.exe"))
            cands.append(str(Path(base) / "Inno Setup 5" / "ISCC.exe"))
    for cand in cands:
        if cand and Path(cand).is_file():
            return Path(cand)
    return None


def stage_with_pyinstaller(version: str) -> list[str]:
    problems = check_layout(ROOT, stage=Path("/nonexistent"))  # 묶음 제외 구조 점검
    if problems:
        return problems
    env = dict(os.environ)
    env["PLAYRECODER_VERSION"] = version
    log(f"· PyInstaller onedir 빌드 (Play-Recoder-windows.spec, v{version})")
    r = subprocess.run(
        [sys.executable, "-m", "PyInstaller", "--noconfirm", "--clean", str(SPEC)],
        cwd=str(ROOT), env=env, capture_output=True, text=True, errors="replace")
    if r.returncode != 0:
        tail = "\n".join((r.stdout + "\n" + r.stderr).splitlines()[-30:])
        return [f"PyInstaller 빌드 실패 (rc={r.returncode}):\n{tail}"]
    if not (STAGE / EXE_NAME).is_file():
        return [f"PyInstaller 뒤에도 {EXE_NAME} 가 없습니다: {STAGE}"]
    write_windows_readme(STAGE, version)
    return check_layout(ROOT, stage=STAGE)


def build(version: str | None = None, stage_only: bool = False) -> int:
    version = str(version or server_version()).lstrip("v")
    problems = check_layout(ROOT, stage=Path("/nonexistent"))
    if problems:
        return _report(problems)
    if os.name != "nt" and not sys.platform.startswith("win"):
        log("이 환경은 Windows 가 아닙니다 — PyInstaller 로 Windows exe 를 만들 수 없습니다.")
        log("Windows 빌드 PC 또는 GitHub Actions(drafts/build-windows-installer.yml)에서 실행하세요.")
        log("여기서는 --check 로 스크립트·설정 구조만 확인할 수 있습니다.")
        return 2
    problems = stage_with_pyinstaller(version)
    if problems:
        return _report(problems)
    if stage_only:
        log(f"· 묶음만 만들었습니다: {STAGE}")
        return 0
    iscc = find_iscc()
    if not iscc:
        log("ISCC.exe(Inno Setup 6)를 찾지 못했습니다 — 설치하거나 ISCC 환경변수로 지정하세요.")
        return 2
    DIST.mkdir(parents=True, exist_ok=True)
    log(f"· Inno Setup 컴파일: {iscc}")
    cmd = [str(iscc), "/Qp", f"/DAppVersion={version}",
           f"/DSourceDir={STAGE}", f"/DOutputDir={DIST}", str(ISS)]
    r = subprocess.run(cmd, cwd=str(ROOT), capture_output=True, text=True,
                       errors="replace")
    out = DIST / f"Play-Recoder-Setup-v{version}.exe"
    if r.returncode != 0 or not out.is_file():
        tail = "\n".join((r.stdout + "\n" + r.stderr).splitlines()[-30:])
        return _report([f"ISCC 실패 (rc={r.returncode}):\n{tail}"])
    manifest = {
        "app": APP_NAME, "version": version, "installer": out.name,
        "size": out.stat().st_size, "sha256": sha256(out),
        "install_dir": "%LOCALAPPDATA%\\Play-Recoder",
        "built_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "payload": "pyinstaller onedir (Play-Recoder.exe + _internal)",
    }
    (DIST / f"Play-Recoder-Setup-v{version}.manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=1), encoding="utf-8")
    log(f"■ 완성: {out} ({out.stat().st_size / 1048576:.1f} MB)")
    log(f"  sha256 {manifest['sha256']}")
    return verify(out, version)


def verify(exe: Path | None = None, version: str | None = None) -> int:
    version = str(version or server_version()).lstrip("v")
    exe = Path(exe) if exe is not None else (DIST / f"Play-Recoder-Setup-v{version}.exe")
    problems = check_layout(ROOT, stage=STAGE if STAGE.is_dir() else None)
    if exe is None or not exe.is_file():
        problems.append(f"설치 파일이 없습니다: {exe}")
    elif exe.stat().st_size < 5_000_000:
        problems.append(f"설치 파일이 너무 작습니다: {exe.stat().st_size} bytes")
    return _report(problems, exe)


def _report(problems: list[str], exe: Path | None = None) -> int:
    if problems:
        log("✖ 문제:")
        for p in problems:
            log("   -", p)
        return 1
    log("✔ 설치형 구조 점검 통과 (onedir 최상위 Play-Recoder.exe + _internal, Inno Setup 설정)")
    if exe is not None and exe.is_file():
        log(f"✔ 설치 파일: {exe} ({exe.stat().st_size / 1048576:.1f} MB)")
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Play-Recoder Windows 설치형(Setup.exe) 빌드")
    ap.add_argument("--version", default=None, help="버전 (기본: server.py APP_VERSION)")
    ap.add_argument("--check", action="store_true", help="구조·스크립트 점검만")
    ap.add_argument("--stage-only", action="store_true", help="PyInstaller onedir 묶음까지만")
    ap.add_argument("--verify", action="store_true", help="만든 설치 파일·묶음 확인")
    a = ap.parse_args(argv)
    if a.check:
        return _report(check_layout(ROOT, stage=STAGE if STAGE.is_dir() else None))
    if a.verify:
        return verify(version=a.version)
    return build(version=a.version, stage_only=a.stage_only)


if __name__ == "__main__":
    sys.exit(main())
