"""v2.3.13: 설치형(Setup.exe)에서도 앱 안 자동 업데이트가 동작한다.

실기 제보: 「Setup.exe로 설치했는데 업데이트가 자동으로 안 돼, 반응도 없고 /
저번에 다시 시작도 하고 알아서 하던데」

- 예전 단일 exe(포터블)는 zip 을 받아 스스로 교체·재시작했지만, 설치형
  (install_mode == "installed": .installed-by-setup 또는 unins000.exe)은
  apply_async()가 "설치형으로 설치되어 있습니다 …" 라고 False 로 멈춰 버려
  다운로드·진행률·재시작이 아무 일도 하지 않았다.
- 이제 설치형은 릴리즈의 Play-Recoder-Setup-v<ver>.exe 와
  Play-Recoder-Setup-v<ver>.manifest.json 을 받아 sha256·크기를 확인한 뒤,
  재시작 때 조용히( /SILENT /CLOSEAPPLICATIONS /RESTARTAPPLICATIONS /NORESTART )
  설치하고 다시 켜는 PowerShell 스크립트를 준비한다.
- 매니페스트가 없으면 GitHub 자산의 size(와 있으면 digest)로 확인하고 안내한다.
- 설치 파일을 찾지 못하거나 검증이 실패하면 명확한 오류 메시지를 돌려준다.
"""
import hashlib
import io
import json
import time
import zipfile
from pathlib import Path

import pytest

import server


from frontend_bundle import frontend_source
class FakeResp:
    """urllib 응답 대신 쓰는 가짜 응답 (read / headers)."""

    def __init__(self, data: bytes):
        self._data = data
        self._pos = 0
        self.headers = {"Content-Length": str(len(data))}

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def read(self, n=None):
        if n is None or n < 0:
            out = self._data[self._pos:]
            self._pos = len(self._data)
            return out
        out = self._data[self._pos:self._pos + n]
        self._pos += len(out)
        return out


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _setup_payload(n=40000) -> bytes:
    # 실제 Setup.exe 대신 내용은 무엇이든 되고, 크기·해시만 맞으면 된다.
    return b"MZ" + bytes((i * 7) % 251 for i in range(n))


def _manifest_bytes(version="2.3.13", payload=b"", sha256=None, size=None,
                    installer=None):
    man = {
        "app": "Play-Recoder", "version": version,
        "installer": installer or f"Play-Recoder-Setup-v{version}.exe",
        "size": len(payload) if size is None else size,
        "sha256": sha256 if sha256 is not None else _sha(payload),
        "install_dir": "%LOCALAPPDATA%\\Play-Recoder",
        "payload": "pyinstaller onedir (Play-Recoder.exe + _internal)",
    }
    return json.dumps(man, ensure_ascii=False).encode("utf-8")


def _installed_base(tmp_path):
    base = tmp_path / "installed"
    base.mkdir()
    (base / server.INSTALLER_MARKER).write_text("v2.3.12", encoding="utf-8")
    return base


def _api_payload(tag="v2.3.13", assets=None):
    data = {"tag_name": tag, "html_url": "https://github.com/x/releases/latest",
            "assets": assets or []}
    return json.dumps(data).encode("utf-8")


def _wait(pred, timeout=8.0, step=0.02):
    end = time.time() + timeout
    while time.time() < end:
        if pred():
            return True
        time.sleep(step)
    return False


def _patch_open(up, routes):
    """up._open 을 url→bytes 표로 바꿔 끼운다."""
    def fake_open(url, timeout=20):
        for key, data in routes.items():
            if key in url:
                return FakeResp(data)
        raise OSError(f"가짜 응답 없음: {url}")
    up._open = fake_open


def _installed_updater(tmp_path, busy=None):
    base = _installed_base(tmp_path)
    return base, server.Updater(base=base, current="2.3.12", platform="win32",
                                frozen=True, machine="AMD64",
                                busy_check=busy or (lambda: ""))


# --- 설치형: 매니페스트 sha256·크기 확인 → 다운로드 → 실행 스크립트 준비 ---------

def test_installed_apply_downloads_setup_verifies_manifest_and_prepares_script(tmp_path):
    payload = _setup_payload()
    man = _manifest_bytes("2.3.13", payload)
    winzip = b"PK\x03\x04not-a-real-zip"

    base, up = _installed_updater(tmp_path)
    assert up.install_mode == "installed"
    assets = [
        {"name": "Play-Recoder-windows.zip", "size": len(winzip),
         "digest": "sha256:" + _sha(winzip),
         "browser_download_url": "https://dl.example/Play-Recoder-windows.zip"},
        {"name": "Play-Recoder-Setup-v2.3.13.exe", "size": len(payload),
         "browser_download_url": "https://dl.example/Play-Recoder-Setup-v2.3.13.exe"},
        {"name": "Play-Recoder-Setup-v2.3.13.manifest.json", "size": len(man),
         "browser_download_url": "https://dl.example/Play-Recoder-Setup-v2.3.13.manifest.json"},
    ]
    _patch_open(up, {
        "api.github.com": _api_payload("v2.3.13", assets),
        "manifest.json": man,
        "Setup-v2.3.13.exe": payload,
    })
    assert up.check_async(force=True) is True
    assert _wait(lambda: up.status()["state"] == "available"), up.status()
    st = up.status()
    assert st["update_available"] is True and st["latest"] == "2.3.13"
    assert st["installer_asset"]["name"] == "Play-Recoder-Setup-v2.3.13.exe"
    assert st["installer_manifest_asset"]["name"] == "Play-Recoder-Setup-v2.3.13.manifest.json"

    ok, msg = up.apply_async()
    assert ok is True, msg                       # 예전에는 여기서 False 로 멈췄다
    assert up.status()["state"] in ("downloading", "ready")
    assert _wait(lambda: up.status()["state"] == "ready", timeout=10), up.status()
    st = up.status()
    assert st["progress"] == 100 and st["state"] == "ready"
    assert "2.3.13" in st["message"] and "설치" in st["message"]
    assert "매니페스트" in st["message"]

    # 받아 둔 설치 파일·매니페스트가 임시(.update) 폴더에 있고 내용이 맞다
    work = base / ".update"
    got_exe = work / "Play-Recoder-Setup-v2.3.13.exe"
    assert got_exe.is_file() and got_exe.read_bytes() == payload
    assert _sha(got_exe.read_bytes()) == _sha(payload)
    assert (work / "setup.manifest.json").is_file()

    # 재시작 때 돌릴 PowerShell 스크립트: 조용한 업그레이드 + 앱 다시 켜기
    script = Path(up.script)
    assert up.script and script.is_file()
    raw = script.read_bytes()
    assert raw.startswith(b"\xef\xbb\xbf")         # 한글 경로용 UTF-8 BOM
    ps = raw.decode("utf-8-sig")
    assert "Play-Recoder-Setup-v2.3.13.exe" in ps
    assert "$setup" in ps and "Start-Process -FilePath $setup" in ps
    for flag in ("/SILENT", "/CLOSEAPPLICATIONS", "/RESTARTAPPLICATIONS",
                 "/NORESTART", "/SUPPRESSMSGBOXES"):
        assert flag in ps, flag
    assert "-PassThru -Wait" in ps                 # 설치가 끝날 때까지 기다린다
    assert "Play-Recoder.exe" in ps                # 설치 뒤 새 버전 다시 켜기
    assert "Start-Process -FilePath $exe" in ps
    assert "PYINSTALLER_RESET_ENVIRONMENT" in ps
    assert "out-file" in ps.lower() and ".update-result.txt" in ps


def test_installed_manifest_sha256_mismatch_sets_error(tmp_path):
    payload = _setup_payload()
    bad_man = _manifest_bytes("2.3.13", payload, sha256="0" * 64)
    base, up = _installed_updater(tmp_path)
    assets = [
        {"name": "Play-Recoder-Setup-v2.3.13.exe", "size": len(payload),
         "browser_download_url": "https://dl.example/Play-Recoder-Setup-v2.3.13.exe"},
        {"name": "Play-Recoder-Setup-v2.3.13.manifest.json", "size": len(bad_man),
         "browser_download_url": "https://dl.example/Play-Recoder-Setup-v2.3.13.manifest.json"},
    ]
    _patch_open(up, {
        "api.github.com": _api_payload("v2.3.13", assets),
        "manifest.json": bad_man,
        "Setup-v2.3.13.exe": payload,
    })
    assert up.check_async(force=True) is True
    assert _wait(lambda: up.status()["state"] == "available")
    ok, _ = up.apply_async()
    assert ok is True
    assert _wait(lambda: up.status()["state"] == "error", timeout=10), up.status()
    st = up.status()
    assert "해시" in st["error"] and "다릅니다" in st["error"]
    assert st["message"].startswith("업데이트 실패")
    assert st["progress"] == 0
    assert not up.script


def test_installed_without_manifest_and_without_digest_is_rejected(tmp_path):
    """v2.4.2: 매니페스트도 없고 GitHub 자산 digest(sha256)도 없으면 설치를 거부한다."""
    payload = _setup_payload(12345)
    base, up = _installed_updater(tmp_path)
    assets = [
        {"name": "Play-Recoder-Setup-v2.3.13.exe", "size": len(payload),
         "browser_download_url": "https://dl.example/Play-Recoder-Setup-v2.3.13.exe"},
    ]
    _patch_open(up, {
        "api.github.com": _api_payload("v2.3.13", assets),
        "Setup-v2.3.13.exe": payload,
    })
    assert up.check_async(force=True) is True
    assert _wait(lambda: up.status()["state"] == "available")
    assert up.status()["installer_manifest_asset"] is None
    ok, _ = up.apply_async()
    assert ok is True
    assert _wait(lambda: up.status()["state"] == "error", timeout=10), up.status()
    st = up.status()
    assert "해시" in st["error"] and "거부" in st["error"], st
    assert not up.script
    assert not (base / ".update" / "Play-Recoder-Setup-v2.3.13.exe").is_file()


def test_installed_without_manifest_but_with_digest_is_verified(tmp_path):
    """매니페스트가 없어도 GitHub 자산 digest(sha256)가 있으면 해시를 확인하고 진행한다."""
    payload = _setup_payload(12345)
    base, up = _installed_updater(tmp_path)
    assets = [
        {"name": "Play-Recoder-Setup-v2.3.13.exe", "size": len(payload),
         "digest": "sha256:" + _sha(payload),
         "browser_download_url": "https://dl.example/Play-Recoder-Setup-v2.3.13.exe"},
    ]
    _patch_open(up, {
        "api.github.com": _api_payload("v2.3.13", assets),
        "Setup-v2.3.13.exe": payload,
    })
    assert up.check_async(force=True) is True
    assert _wait(lambda: up.status()["state"] == "available")
    ok, _ = up.apply_async()
    assert ok is True
    assert _wait(lambda: up.status()["state"] == "ready", timeout=10), up.status()
    st = up.status()
    assert "GitHub 자산 해시" in st["message"] and "매니페스트 없음" in st["message"]
    assert (base / ".update" / "Play-Recoder-Setup-v2.3.13.exe").is_file()
    assert Path(up.script).is_file()


def test_installed_without_manifest_and_bad_size_fails(tmp_path):
    payload = _setup_payload(9000)
    base, up = _installed_updater(tmp_path)
    assets = [
        {"name": "Play-Recoder-Setup-v2.3.13.exe", "size": 9000 + 777,
         "digest": "sha256:" + _sha(payload),
         "browser_download_url": "https://dl.example/Play-Recoder-Setup-v2.3.13.exe"},
    ]
    _patch_open(up, {
        "api.github.com": _api_payload("v2.3.13", assets),
        "Setup-v2.3.13.exe": payload,
    })
    assert up.check_async(force=True) is True
    assert _wait(lambda: up.status()["state"] == "available")
    assert up.apply_async()[0] is True
    assert _wait(lambda: up.status()["state"] == "error", timeout=10), up.status()
    st = up.status()
    assert "끊겼습니다" in st["error"] or "다릅니다" in st["error"], st


def test_installed_missing_installer_asset_returns_clear_error_not_ready(tmp_path):
    """설치 파일(Setup.exe) 자산이 없는 릴리즈면 명확한 오류를 돌려준다."""
    base, up = _installed_updater(tmp_path)
    assets = [{"name": "Play-Recoder-windows.zip", "size": 10,
               "browser_download_url": "https://dl.example/Play-Recoder-windows.zip"}]
    _patch_open(up, {"api.github.com": _api_payload("v2.3.13", assets)})
    assert up.check_async(force=True) is True
    assert _wait(lambda: up.status()["state"] == "available")
    ok, msg = up.apply_async()
    assert ok is False
    assert "설치 파일" in msg and "2.3.13" in msg
    assert "releases" in msg
    st = up.status()
    assert st["state"] == "error" and st["error"] == msg


def test_installed_apply_and_restart_blocked_while_broadcasting(tmp_path):
    payload = _setup_payload()
    man = _manifest_bytes("2.3.13", payload)
    busy = {"msg": "녹화 중에는 업데이트할 수 없습니다."}
    base, up = _installed_updater(tmp_path, busy=lambda: busy["msg"])
    assets = [
        {"name": "Play-Recoder-Setup-v2.3.13.exe", "size": len(payload),
         "browser_download_url": "https://dl.example/Play-Recoder-Setup-v2.3.13.exe"},
        {"name": "Play-Recoder-Setup-v2.3.13.manifest.json", "size": len(man),
         "browser_download_url": "https://dl.example/Play-Recoder-Setup-v2.3.13.manifest.json"},
    ]
    _patch_open(up, {
        "api.github.com": _api_payload("v2.3.13", assets),
        "manifest.json": man,
        "Setup-v2.3.13.exe": payload,
    })
    assert up.check_async(force=True) is True
    assert _wait(lambda: up.status()["state"] == "available")
    ok, msg = up.apply_async()
    assert ok is False and "녹화" in msg
    assert up.status()["state"] == "available"
    # 준비(ready) 상태에서도 방송 중이면 재시작을 시작하지 않는다
    up.state, up.script = "ready", Path(base) / ".update" / "apply-update.ps1"
    ok, msg = up.restart()
    assert ok is False and "녹화" in msg
    assert up.status()["state"] == "ready"


def test_installed_restart_launches_ps1_script_and_waits_for_new_version(tmp_path):
    """준비된 설치형 스크립트는 restart() → 종료 스케줄에서 PowerShell 로 띄운다."""
    base, up = _installed_updater(tmp_path)
    up.state = "ready"
    script = base / ".update" / "apply-update.ps1"
    script.parent.mkdir(parents=True, exist_ok=True)
    script.write_text("# test", encoding="utf-8")
    up.script = script
    ok, _msg = up.restart()
    assert ok is True and up.status()["state"] == "restarting"
    dumped = []
    orig_popen = server._popen_hidden
    server._popen_hidden = lambda cmd, **kw: dumped.append((cmd, kw))
    try:
        ok2, err = up._launch_updater(script)
    finally:
        server._popen_hidden = orig_popen
    assert ok2 is True, err
    assert str(script) in " ".join(str(c) for c in dumped[0][0])
    # 윈도우에서는 PowerShell -File 로 띄운다 (기존 포터블 업데이터와 같은 경로)
    # v2.4.2 #20: Updater 클래스는 app2/updater.py 로 옮겼다 (server.py 는 re-export 파사드).
    src = (Path(server.BASE) / "app2" / "updater.py").read_text(encoding="utf-8")
    launch = src[src.index("def _launch_updater(self, script):"):]
    assert '"powershell", "-NoProfile", "-ExecutionPolicy", "Bypass"' in launch
    assert '"-File", str(script)' in launch


# --- 포터블 회귀: 기존 zip 교체 흐름은 그대로 ---------------------------------

def _portable_zip() -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("server.py", "# new version\n")
        z.writestr("static/index.html", "<html>new</html>")
    return buf.getvalue()


def test_portable_flow_still_downloads_zip_and_writes_robocopy_script(tmp_path):
    payload = _portable_zip()
    base = tmp_path / "portable"
    base.mkdir()
    up = server.Updater(base=base, current="2.3.12", platform="win32",
                        frozen=False, machine="AMD64",
                        busy_check=lambda: "")
    assert up.install_mode == "portable"
    assets = [{"name": "Play-Recoder-windows.zip", "size": len(payload),
               "digest": "sha256:" + _sha(payload),
               "browser_download_url": "https://dl.example/Play-Recoder-windows.zip"}]
    _patch_open(up, {
        "api.github.com": _api_payload("v2.3.13", assets),
        "Play-Recoder-windows.zip": payload,
    })
    assert up.check_async(force=True) is True
    assert _wait(lambda: up.status()["state"] == "available")
    ok, _ = up.apply_async()
    assert ok is True
    assert _wait(lambda: up.status()["state"] == "ready", timeout=10), up.status()
    st = up.status()
    assert st["progress"] == 100
    assert (base / ".update" / "update.zip").is_file()
    work = base / ".update"
    src = work / "extracted"
    ps = up._write_updater_script(work, src, os_name="nt").read_bytes().decode("utf-8-sig")
    assert "robocopy" in ps
    assert "Play-Recoder-Setup" not in ps          # 포터블은 Setup.exe 가 아니다
    assert Path(up.script).is_file()


def test_portable_zip_hash_mismatch_still_fails(tmp_path):
    payload = _portable_zip()
    base = tmp_path / "portable2"
    base.mkdir()
    up = server.Updater(base=base, current="2.3.12", platform="win32",
                        frozen=False, machine="AMD64", busy_check=lambda: "")
    assets = [{"name": "Play-Recoder-windows.zip", "size": len(payload),
               "digest": "sha256:" + "0" * 64,
               "browser_download_url": "https://dl.example/Play-Recoder-windows.zip"}]
    _patch_open(up, {
        "api.github.com": _api_payload("v2.3.13", assets),
        "Play-Recoder-windows.zip": payload,
    })
    assert up.check_async(force=True) is True
    assert _wait(lambda: up.status()["state"] == "available")
    assert up.apply_async()[0] is True
    assert _wait(lambda: up.status()["state"] == "error", timeout=10), up.status()
    assert "해시" in up.status()["error"]


# --- UI: 설치형 안내·오류 표시 ------------------------------------------------

def test_ui_shows_installer_asset_and_error_message():
    html = frontend_source(Path(server.BASE))
    assert "d.installer_asset" in html
    assert 'if (d.ok === false && d.message)' in html
    assert "$(\"updateMsg\").textContent = d.message;" in html
    # 오류 상태에서는 제목도 실패로 보여 준다 (새 버전 안내 문구에 오류가 묻히지 않게)
    assert 'd.state === "error" && !lastFail) ? "업데이트를 준비하지 못했어요' in html
