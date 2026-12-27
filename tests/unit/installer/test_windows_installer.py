"""Windows 설치형(Setup.exe) 준비 — 구조 점검·데이터 보존·업데이트 충돌 방지."""
import importlib.util
import re
import tempfile
from pathlib import Path

import server

ROOT = Path(__file__).resolve().parents[3]
BUILD_PATH = ROOT / "installer" / "build_installer.py"
ISS_PATH = ROOT / "installer" / "Play-Recoder.iss"
SPEC_PATH = ROOT / "Play-Recoder-windows.spec"
DRAFT_WORKFLOW = ROOT / "drafts" / "build-windows-installer.yml"


def _load_build_module():
    spec = importlib.util.spec_from_file_location("play_recoder_build_installer",
                                                  BUILD_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_installer_layout_check_passes_for_repository():
    mod = _load_build_module()
    assert mod.check_layout(ROOT, stage=Path("/nonexistent-stage")) == []


def test_installer_check_detects_payload_problems():
    mod = _load_build_module()
    with tempfile.TemporaryDirectory() as d:
        stage = Path(d) / "Play-Recoder"
        internal = stage / "_internal"
        internal.mkdir(parents=True)
        # 최상위 exe·_internal·README 가 없으면 문제
        problems = mod.check_layout(ROOT, stage=stage)
        assert any("Play-Recoder.exe" in p for p in problems)
        assert any("README-Windows.txt" in p for p in problems)

        (stage / "Play-Recoder.exe").write_bytes(b"MZ")
        (stage / "README-Windows.txt").write_text("readme", encoding="utf-8")
        (internal / "python312.dll").write_bytes(b"dll")
        assert mod.check_layout(ROOT, stage=stage) == []

        # 사용자 데이터(설정·플레이리스트·녹화 등)가 묶음에 섞이면 잡는다
        for name in ("settings.json", "playlists", "recordings", "uploads",
                     "logs", "stream_key.txt", "oauth_token.json"):
            (stage / name).write_text("user data", encoding="utf-8")
        problems = mod.check_layout(ROOT, stage=stage)
        for name in ("settings.json", "playlists", "recordings", "uploads",
                     "logs", "stream_key.txt", "oauth_token.json"):
            assert any(name in p for p in problems), (name, problems)

        # _internal 안에 exe 가 들어간 중첩 구조도 잡는다
        (internal / "Play-Recoder.exe").write_bytes(b"MZ")
        assert any("_internal 안에 실행 파일" in p
                   for p in mod.check_layout(ROOT, stage=stage))


def test_inno_setup_script_settings_and_data_preservation_rules():
    t = ISS_PATH.read_text(encoding="utf-8-sig")
    # 설치 위치·권한·출력 이름
    assert "DefaultDirName={localappdata}\\Play-Recoder" in t
    assert "PrivilegesRequired=lowest" in t
    assert "OutputBaseFilename=Play-Recoder-Setup-v{#AppVersion}" in t
    assert "UninstallDisplayIcon={app}\\{#AppExeName}" in t
    assert "CloseApplications=yes" in t
    # 바탕화면·시작 메뉴 아이콘은 작업(Tasks)으로 선택
    assert '[Tasks]' in t
    assert 'Name: "desktopicon"' in t
    assert 'Name: "startmenuicon"' in t
    assert 'Name: "{autodesktop}\\Play-Recoder"' in t
    assert 'Name: "{group}\\Play-Recoder"' in t
    # onedir 최상위 실행 파일 + _internal 만 설치
    assert 'Source: "{#SourceDir}\\{#AppExeName}"' in t
    assert 'Source: "{#SourceDir}\\_internal\\*"' in t
    assert "Flags: ignoreversion recursesubdirs createallsubdirs" in t
    # 업그레이드 때 _internal 만 교체하고 사용자 데이터는 [InstallDelete] 로 지우지 않는다
    m = re.search(r"\[InstallDelete\](?P<body>.*?)(?:\n\[|\Z)", t, re.S)
    assert m
    body = "\n".join(ln for ln in m.group("body").splitlines()
                     if not ln.strip().startswith(";"))
    assert '{app}\\_internal' in body
    for keep in ("settings.json", "playlists", "recordings", "uploads", "logs"):
        assert keep not in body
    # 제거 때 사용자 데이터는 '예'를 고른 경우에만 지운다 (기본 아니오)
    assert "RemoveUserData" in t and "MB_DEFBUTTON2" in t
    assert "{userappdata}\\Play-Recoder" in t
    # 설치 표식(Updater 설치형 감지)·바탕화면 선택 표식
    for marker in (".installed-by-setup", ".desktop_shortcut_done",
                   ".no_desktop_shortcut"):
        assert marker in t
    # 설치 파일에 사용자 데이터를 직접 넣는 [Files] 항목이 없다
    files_section = t[t.index("[Files]"):t.index("[Icons]")]
    for name in ("settings.json", "playlists", "recordings", "uploads", "logs"):
        assert name not in files_section


def test_pyinstaller_spec_is_onedir_top_level_exe():
    s = SPEC_PATH.read_text(encoding="utf-8")
    assert "exclude_binaries=True" in s
    assert "COLLECT(" in s
    assert "BUNDLE(" not in s
    assert 'APP_NAME = "Play-Recoder"' in s
    assert 'datas.append((str(static_dir), "static"))' in s
    # PyInstaller 6 의 EXE(version=...) 는 버전 리소스 파일 경로를 받는다(문자열 금지)
    assert "version=APP_VERSION" not in s
    assert "version=str(_version_file)" in s and "VSVersionInfo(" in s
    # 설치형 묶음에 사용자 데이터를 넣지 않는다
    for name in ("settings.json", "playlists", "recordings", "uploads", "logs"):
        assert name not in s.split("Analysis(")[0].split('"""')[-1]


def test_installer_workflow_present_and_existing_workflow_preserved():
    wf = ROOT / ".github" / "workflows" / "build-windows-installer.yml"
    # 실제 워크플로가 저장소에 올라와 있어야 한다
    assert wf.exists()
    w = wf.read_text(encoding="utf-8")
    for must in ("innosetup", "build_installer.py", "Play-Recoder-Setup",
                 "actions/upload-artifact", "softprops/action-gh-release",
                 "python -m pytest tests/ -q"):
        assert must in w
    # 같은 내용의 초안도 저장소 안에 남아 있다
    draft = DRAFT_WORKFLOW.read_text(encoding="utf-8")
    for must in ("innosetup", "build_installer.py", "Play-Recoder-Setup"):
        assert must in draft
    # 기존 워크플로는 단일 exe·zip 배포로 그대로 남는다
    old = (ROOT / ".github" / "workflows" / "build-windows.yml").read_text(encoding="utf-8")
    assert "--onefile" in old and "Play-Recoder-windows.zip" in old
    assert "Setup" not in old


def test_server_installed_build_detection(tmp_path):
    assert server.is_installed_build(tmp_path, "win32", True) is False
    (tmp_path / ".installed-by-setup").write_text("v2.2.8", encoding="utf-8")
    assert server.is_installed_build(tmp_path, "win32", True) is True
    # Windows frozen 빌드가 아니면 설치형으로 보지 않는다
    assert server.is_installed_build(tmp_path, "linux", True) is False
    assert server.is_installed_build(tmp_path, "win32", False) is False
    # unins000.exe 만 있어도 설치형으로 본다
    other = tmp_path / "other"
    other.mkdir()
    (other / "unins000.exe").write_bytes(b"MZ")
    assert server.is_installed_build(other, "win32", True) is True


def test_pick_installer_asset_prefers_highest_setup_version():
    assets = [
        {"name": "Play-Recoder-windows.zip",
         "browser_download_url": "https://x/win.zip"},
        {"name": "Play-Recoder.exe", "browser_download_url": "https://x/exe"},
        {"name": "Play-Recoder-Setup-v2.2.9.exe",
         "browser_download_url": "https://x/setup-229"},
        {"name": "Play-Recoder-Setup-v2.2.10.exe",
         "browser_download_url": "https://x/setup-2210"},
        {"name": "Play-Recoder-Setup-v2.2.10.exe.sha256",
         "browser_download_url": "https://x/sha"},
    ]
    chosen = server.pick_installer_asset(assets)
    assert chosen["name"] == "Play-Recoder-Setup-v2.2.10.exe"
    assert chosen["browser_download_url"] == "https://x/setup-2210"
    assert server.pick_installer_asset([assets[0], assets[1]]) is None
    assert server.pick_installer_asset([]) is None


def test_updater_installed_mode_now_downloads_setup_exe_instead_of_stopping(tmp_path):
    """v2.3.13: 설치형(Setup.exe)도 이제 앱 안에서 새 Setup.exe 를 받아 설치를 준비한다.

    (예전에는 apply_async() 가 False 로 멈춰 버려 버튼이 반응하지 않았다)
    """
    import hashlib
    import json
    import os
    import time

    (tmp_path / ".installed-by-setup").write_text("v2.2.8", encoding="utf-8")
    up = server.Updater(base=tmp_path, current="2.2.8", platform="win32",
                        frozen=True, busy_check=lambda: "")
    assert up.install_mode == "installed"
    st = up.status()
    assert st["install_mode"] == "installed"
    assert st["install_requires_setup"] is True

    up.latest = "2.3.0"
    up.asset = {"name": "Play-Recoder-windows.zip",
                "browser_download_url": "https://x/win.zip"}
    up.release_url = "https://x/release"
    up.state = "available"
    # Setup 자산이 없으면 릴리즈 페이지를 안내하고 오류로 표시한다
    up.installer_asset = None
    ok, msg = up.apply_async()
    assert ok is False and "https://x/release" in msg and "설치 파일" in msg
    assert up.state == "error"

    # Setup 자산(과 매니페스트)이 있으면 내려받아 검증하고 설치 스크립트를 준비한다
    payload = b"MZ" + os.urandom(32)
    man = json.dumps({"version": "2.3.0",
                      "installer": "Play-Recoder-Setup-v2.3.0.exe",
                      "size": len(payload),
                      "sha256": hashlib.sha256(payload).hexdigest()}).encode()
    up.installer_asset = {"name": "Play-Recoder-Setup-v2.3.0.exe",
                          "size": len(payload),
                          "browser_download_url": "https://x/setup-230"}
    up.installer_manifest_asset = {
        "name": "Play-Recoder-Setup-v2.3.0.manifest.json",
        "size": len(man), "browser_download_url": "https://x/setup-230.json"}
    routes = {"setup-230.json": man, "setup-230": payload}

    class _Resp:
        def __init__(self, data):
            self._d, self._p = data, 0
            self.headers = {"Content-Length": str(len(data))}

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self, n=None):
            out = self._d[self._p:] if n is None else self._d[self._p:self._p + n]
            self._p += len(out)
            return out

    def fake_open(url, timeout=20):
        for k, v in routes.items():
            if k in url:
                return _Resp(v)
        raise OSError(url)

    up._open = fake_open
    up.state = "available"
    up.progress = 0
    ok, _msg = up.apply_async()
    assert ok is True
    end = time.time() + 8
    while time.time() < end and up.status()["state"] not in ("ready", "error"):
        time.sleep(0.02)
    st = up.status()
    assert st["state"] == "ready" and st["progress"] == 100, st
    assert st["installer_asset"]["name"] == "Play-Recoder-Setup-v2.3.0.exe"
    assert (tmp_path / ".update" / "Play-Recoder-Setup-v2.3.0.exe").read_bytes() == payload
    ps = Path(up.script).read_bytes().decode("utf-8-sig")
    assert "/SILENT" in ps and "/CLOSEAPPLICATIONS" in ps and "/RESTARTAPPLICATIONS" in ps

    # 같은 zip 이라도 포터블(표식 없음)은 예전 자동 업데이트 경로를 그대로 쓴다
    portable_dir = tmp_path / "portable"
    portable_dir.mkdir()
    portable = server.Updater(base=portable_dir, current="2.2.8", platform="win32",
                              frozen=True, busy_check=lambda: "")
    assert portable.install_mode == "portable"
    assert portable.status()["install_requires_setup"] is False


def test_desktop_shortcut_respects_no_desktop_icon_marker(tmp_path):
    base = tmp_path / "app"
    base.mkdir()
    exe = base / "Play-Recoder.exe"
    exe.write_bytes(b"MZ")
    desktop = tmp_path / "Desktop"
    desktop.mkdir()
    marker = base / ".desktop_shortcut_done"
    calls = []

    class R:
        returncode = 0

    def runner(cmd):
        calls.append(cmd)
        (desktop / "Play-Recoder.lnk").write_bytes(b"lnk")
        return R()

    (base / ".no_desktop_shortcut").write_text("1", encoding="utf-8")
    ok, msg = server.ensure_desktop_shortcut(
        target=exe, desktop=desktop, marker=marker, runner=runner)
    assert ok is False and msg == ""
    assert calls == []
    assert not (desktop / "Play-Recoder.lnk").exists()
