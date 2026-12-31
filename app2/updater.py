"""자동 업데이트 — GitHub 릴리즈 확인 → zip/dmz/설치형 받기 → 재시작 때 교체 (v2.4.2 #20: server.py 에서 분리).

server.py 의 전역(APP_VERSION·DATA_DIR·PROGRAM·RECORDERS·OUTPUTTER·STREAMER·
log_event·_popen_hidden 등)은 ``S.<이름>`` 으로 호출 시점에 읽는다. server.py 가
이 모듈의 공개 이름을 그대로 re-export 하므로 ``server.Updater``·
``server.update_busy_reason`` 같은 기존 참조는 그대로 동작한다.
"""
from ._server_ns import S
UPDATE_PRESERVE = {
    "settings.json", "stream_key.txt", "oauth_client.json",
    "oauth_token.json", "playlists", "recordings", "uploads",
    "hyperdeck_tmp", ".update", "__pycache__", ".desktop_shortcut_done",
    ".update-result.txt",
}


UPDATE_CHECK_INTERVAL = 600  # 확인 결과 캐시(초). 수동 확인은 강제


def parse_version(text):
    """'v1.6.0' → (1, 6, 0). 숫자가 없으면 빈 튜플."""
    nums = S.re.findall(r"\d+", str(text or ""))
    return tuple(int(n) for n in nums[:3])


def version_newer(latest, current):
    a, b = S.parse_version(latest), S.parse_version(current)
    if not a or not b:
        return False
    a += (0,) * (3 - len(a))
    b += (0,) * (3 - len(b))
    return a > b


def _validate_zip_infos(infos):
    """zip 항목이 너무 크거나 위험한 경로(../, 절대경로)가 아닌지 검사한다."""
    if len(infos) > 5000 or sum(i.file_size for i in infos) > 2_000_000_000:
        raise ValueError("zip이 너무 큽니다.")
    for info in infos:
        fn = str(info.filename or "").replace("\\", "/")
        if fn.startswith("/") or ".." in S.Path(fn).parts:
            raise ValueError("zip 안에 잘못된 경로가 있습니다.")


def _mac_app_bundle_ok(bundle):
    """macOS .app 꾸러미가 실행 가능한 상태인지 (Info.plist + 실행 파일)."""
    try:
        b = S.Path(bundle)
        exe = b / "Contents" / "MacOS" / "Play-Recoder"
        return bool(b.is_dir() and (b / "Contents" / "Info.plist").is_file()
                    and exe.is_file() and S.os.access(exe, S.os.X_OK))
    except OSError:
        return False


def is_dmg_file(path):
    """UDIF .dmg 인지 확인한다 (마지막 512바이트 꼬리표가 koly)."""
    try:
        with open(path, "rb") as f:
            f.seek(-512, S.os.SEEK_END)
            return f.read(4) == b"koly"
    except Exception:
        return False


def _shq(value):
    """sh 한 겹 작은따옴표 인용."""
    return "'" + str(value).replace("'", "'\"'\"'") + "'"


def _update_target_os(platform=None):
    """sys.platform 값을 업데이트 파일의 운영체제 이름(darwin/win32/기타)으로 바꾼다."""
    plat = str(platform or S.sys.platform).lower()
    if plat in ("darwin", "macos", "osx"):
        return "darwin"
    if plat.startswith("win") or plat == "nt":
        return "win32"
    return plat


def _norm_machine_arch(machine=None):
    """CPU 아키텍처 이름을 arm64 / x64 / x86 으로 맞춘다."""
    if machine is None:
        try:
            machine = S.platform_mod.machine()
        except Exception:
            machine = ""
    m = str(machine or "").strip().lower()
    if m in ("arm64", "arm64e", "aarch64", "armv8", "armv8l"):
        return "arm64"
    if m in ("x86_64", "amd64", "x64", "em64t"):
        return "x64"
    if m in ("i386", "i686", "x86", "ia32"):
        return "x86"
    return m


def _asset_target_os(name):
    """파일 이름만 보고 운영체제를 구분한다 (다른 OS 파일은 고르지 않는다)."""
    low = str(name or "").lower()
    if low.endswith(".dmg") or low.endswith(".pkg"):
        return "darwin"
    if S.re.search(r"(?<![a-z0-9])(macos|mac|darwin|osx)(?![a-z0-9])", low) \
            or "-mac-" in low or "_mac_" in low:
        return "darwin"
    if low.endswith(".exe") or low.endswith(".msi"):
        return "win32"
    if S.re.search(r"(?<![a-z0-9])(windows|win|win64|win32)(?![a-z0-9])", low):
        return "win32"
    if S.re.search(r"(?<![a-z0-9])(linux|ubuntu|appimage)(?![a-z0-9])", low):
        return "linux"
    return ""


def _asset_machine_arch(name):
    """파일 이름에 적힌 CPU 아키텍처를 읽는다. 표시가 없으면 빈 문자열."""
    low = str(name or "").lower()
    if S.re.search(r"(?<![a-z0-9])(arm64|aarch64|apple-silicon)(?![a-z0-9])", low):
        return "arm64"
    if S.re.search(r"(?<![a-z0-9])(x86_64|x64|amd64)(?![a-z0-9])", low):
        return "x64"
    if S.re.search(r"(?<![a-z0-9])(i386|i686|x86|win32)(?![a-z0-9])", low):
        return "x86"
    if "universal" in low:
        return "universal"
    return ""


def pick_update_asset(assets, platform=None, machine=None):
    """릴리즈 첨부 중 '이 운영체제·CPU 아키텍처에 맞는' 업데이트 파일만 고른다.

    - 윈도우: 이름이 windows 계열이고 .zip 인 파일만. 아키텍처 표시가 없으면
      공식 x64 빌드(Play-Recoder-windows.zip)일 때만 고른다.
    - macOS(Apple Silicon arm64 / Intel x64): 이름에 OS 와 같은 아키텍처가
      적힌 .zip(.app 꾸러미) → .dmg 순.
    - 맞는 파일이 없으면 다른 zip 을 임의로 고르지 않고 None 을 돌려준다.
    """
    items = [a for a in (assets or []) if a.get("browser_download_url")]
    target = S._update_target_os(platform)
    arch = S._norm_machine_arch(machine)

    def low(a):
        return str(a.get("name", "")).lower()

    def arch_ok(a):
        a_arch = S._asset_machine_arch(a.get("name"))
        if a_arch:
            return a_arch == "universal" or (arch and a_arch == arch)
        # 이름에 아키텍처가 없는 파일은 윈도우의 공식 x64 빌드만 허용한다
        return target == "win32" and arch == "x64"

    same_os = [a for a in items
               if S._asset_target_os(a.get("name")) == target and arch_ok(a)]
    if target == "darwin":
        zips = [a for a in same_os if low(a).endswith(".zip")]
        zips.sort(key=lambda a: 0 if "macos" in low(a) else 1)
        if zips:
            return zips[0]
        dmgs = [a for a in same_os if low(a).endswith(".dmg")]
        dmgs.sort(key=lambda a: 0 if "macos" in low(a) else 1)
        return dmgs[0] if dmgs else None
    if target == "win32":
        zips = [a for a in same_os if low(a).endswith(".zip")]
        for a in zips:
            if low(a) == "play-recoder-windows.zip":
                return a
        return zips[0] if zips else None
    return None


def pick_installer_asset(assets):
    """릴리즈 자산 중 Windows 설치형(Play-Recoder-Setup-v*.exe)을 고른다.

    설치형으로 설치된 빌드는 앱 안에서 zip 을 덮어쓰지 않고 이 Setup.exe 를
    내려받아 실행한다. 여러 개면 가장 높은 버전을 고른다.
    """
    best = None
    best_ver = None
    for a in (assets or []):
        if not isinstance(a, dict) or not a.get("browser_download_url"):
            continue
        name = str(a.get("name") or "")
        m = S.re.match(r"^Play-Recoder-Setup-v?([0-9]+(?:\.[0-9]+)*)\.exe$", name,
                     S.re.IGNORECASE)
        if not m:
            continue
        ver = S.parse_version(m.group(1))
        if not ver:
            continue
        if best is None or ver > best_ver:
            best, best_ver = a, ver
    return best


def pick_installer_manifest_asset(assets, version=None):
    """릴리즈 자산 중 설치형 매니페스트(Play-Recoder-Setup-v*.manifest.json)를 고른다.

    manifest.json 에는 설치 파일의 size·sha256·version 이 들어 있다 (v2.3.13).
    version 을 주면 그 버전의 매니페스트만 고른다 (다른 버전 매니페스트로
    해시를 확인하지 않는다). 없으면 None → GitHub 자산의 size/digest 로 확인.
    """
    want = str(version or "").lstrip("vV")
    best = None
    best_ver = None
    for a in (assets or []):
        if not isinstance(a, dict) or not a.get("browser_download_url"):
            continue
        name = str(a.get("name") or "")
        m = S.re.match(r"^Play-Recoder-Setup-v?([0-9]+(?:\.[0-9]+)*)\.manifest\.json$",
                     name, S.re.IGNORECASE)
        if not m:
            continue
        ver = S.parse_version(m.group(1))
        if not ver:
            continue
        if want:
            if str(m.group(1)) == want:
                return a
            continue
        if best is None or ver > best_ver:
            best, best_ver = a, ver
    return best


def update_asset_matches_platform(asset, platform=None, machine=None):
    """받아 둔 파일 이름이 이 PC 의 OS·아키텍처에 맞는지 한 번 더 확인한다."""
    if not asset:
        return False
    chosen = S.pick_update_asset([asset], platform, machine)
    return bool(chosen and chosen.get("browser_download_url")
                == asset.get("browser_download_url"))


def update_busy_reason():
    """녹화·송출·SDI 출력·재생(뉴스 모드 포함) 중에는 업데이트를 막는다.

    업데이트 준비(apply)와 실제 재시작 직전에 모두 이 함수로 다시 확인한다.
    """
    for r in S.RECORDERS.values():
        st = r.status()
        if st["recording"]:
            return "녹화 중에는 업데이트할 수 없습니다. 녹화를 멈춘 뒤 다시 눌러 주세요."
        if st.get("saving"):
            # v2.4.2: 녹화를 멈춘 뒤 파일 마무리(저장) 중인 구간도 방송 작업으로 본다
            return ("녹화 파일을 저장하는 중에는 업데이트할 수 없습니다. "
                    "마무리가 끝난 뒤 다시 눌러 주세요.")
    if S.STREAMER.status().get("streaming"):
        return "유튜브 송출 중에는 업데이트할 수 없습니다. 송출을 멈춘 뒤 다시 눌러 주세요."
    for out in (S.PROGRAM_OUT, S.PVW_OUT):
        try:
            if out.running or getattr(out, "was_running", False):
                return (f"SDI {out.label} 출력 중에는 업데이트할 수 없습니다. "
                        "송출을 끈 뒤 다시 눌러 주세요.")
        except Exception:
            pass
    try:
        if S.PASSTHROUGH_OUT.running:
            return ("SDI 패스스루 출력 중에는 업데이트할 수 없습니다. "
                    "송출을 끈 뒤 다시 눌러 주세요.")
        if S.MONITOR.status().get("running"):
            return ("SDI 모니터 출력 중에는 업데이트할 수 없습니다. "
                    "출력을 멈춘 뒤 다시 눌러 주세요.")
        for info in (S.OUTPUTTER.status() or {}).values():
            if isinstance(info, dict) and info.get("running"):
                return "출력 중에는 업데이트할 수 없습니다. 출력을 멈춘 뒤 다시 눌러 주세요."
    except Exception:
        pass
    try:
        with S.PROGRAM.lock:
            mode = S.PROGRAM.mode
        if mode != "stop":
            return ("재생(뉴스 모드 포함) 중에는 업데이트할 수 없습니다. "
                    "재생을 정지한 뒤 다시 눌러 주세요.")
    except Exception:
        pass
    return ""


def update_guard_reason():
    """업데이트를 받거나 설치하는 중에는 새 방송 작업을 시작하지 않게 막는다."""
    try:
        state = S.UPDATER.status().get("state")
    except Exception:
        state = ""
    if state == "downloading":
        return ("업데이트를 받는 중에는 녹화·송출·재생을 새로 시작할 수 없습니다. "
                "다운로드가 끝나면 다시 시도해 주세요.")
    if state == "ready":
        return ("업데이트 준비가 끝났습니다. 먼저 재시작해 새 버전으로 바꾼 뒤 "
                "방송 작업을 시작해 주세요.")
    if state == "restarting":
        return "업데이트를 설치하고 다시 켜는 중입니다. 잠시 뒤 다시 시도해 주세요."
    return ""


class Updater:
    def __init__(self, base=None, current=None, api_url=None, platform=None,
                 frozen=None, work_root=None, machine=None, busy_check=None):
        self._busy_check = busy_check
        self.base = S.Path(base) if base else S.BASE
        self.current = current or S.APP_VERSION
        self.api_url = api_url or S.UPDATE_API_URL
        self.platform = platform or S.sys.platform
        try:
            self.machine = machine or S.platform_mod.machine()
        except Exception:
            self.machine = machine or ""
        self.frozen = (bool(getattr(S.sys, "frozen", False))
                       if frozen is None else bool(frozen))
        # 설치형(Setup.exe) vs 포터블 구분 — 설치형은 앱 안 덮어쓰기 대신 Setup.exe 안내
        self.install_mode = ("installed"
                             if S.is_installed_build(self.base, self.platform, self.frozen)
                             else "portable")
        self.installer_asset = None
        self.installer_manifest_asset = None
        # 맥 .app 은 꾸러미 안에 쓸 수 없어 작업 폴더를 사용자 폴더에 둔다
        if work_root is not None:
            self.work_root = S.Path(work_root)
        elif base is None and self.platform == "darwin" and self.frozen:
            self.work_root = S.DATA_DIR
        else:
            self.work_root = self.base
        self.lock = S.threading.Lock()
        self.state = "idle"  # idle/checking/available/downloading/ready/error/restarting
        self._gen = 0        # 세대 번호: 옛 비동기 확인·다운로드 결과를 버리는 토큰
        self.latest = ""
        self.release_url = S.UPDATE_PAGE_URL
        self.asset = None
        self.progress = 0
        self.message = ""
        self.error = ""
        self.checked_at = 0.0
        self.src_dir = None      # 풀어 둔 새 파일 폴더
        self.archive = None      # 맥: 받아 둔 .zip/.dmg 파일 경로
        self.script = None       # 재시작 때 돌릴 업데이터 스크립트

    # -- 상태 --
    def status(self):
        with self.lock:
            return {
                "current": self.current,
                "latest": self.latest,
                "update_available": bool(
                    self.latest and S.version_newer(self.latest, self.current)),
                "state": self.state,
                "progress": self.progress,
                "message": self.message,
                "error": self.error,
                "install_mode": self.install_mode,
                "install_requires_setup": self.install_mode == "installed",
                "installer_asset": (dict(self.installer_asset)
                                    if self.installer_asset else None),
                "installer_manifest_asset": (dict(self.installer_manifest_asset)
                                             if self.installer_manifest_asset else None),
                "release_url": self.release_url,
                "asset_name": (self.asset or {}).get("name", ""),
                "asset_size": (self.asset or {}).get("size", 0),
                "checked_at": self.checked_at,
                "last_result": self._last_result(),
            }

    def _last_result(self):
        for root in (self.work_root, self.base):
            try:
                text = (S.Path(root) / ".update-result.txt").read_text(
                    encoding="utf-8", errors="replace").strip()
                if text:
                    return text
            except Exception:
                pass
        return ""

    def app_bundle_path(self):
        """지금 실행 중인 macOS .app 꾸러미 경로 (아니면 None)."""
        if self.platform != "darwin":
            return None
        p = S.Path(self.base).resolve() if self.base.exists() else S.Path(self.base)
        # .../Play-Recoder.app/Contents/MacOS (PyInstaller .app 의 실행 파일 위치)
        if p.name == "MacOS" and p.parent.name == "Contents" \
                and p.parent.parent.name.endswith(".app"):
            return p.parent.parent
        if self.frozen:
            return p / "Play-Recoder.app"
        return None

    def recover_interrupted_update(self):
        """지난 업데이트가 중간에 끊긴 흔적(.app.old / .app.new)을 정리·복구한다.

        - 교체 도중 꺼져 지금 .app 이 없거나 깨졌고 .app.old 가 있으면 옛 앱을 되살린다.
        - 지금 .app 이 정상이면 보관하던 .old 를 지운다.
        사용자 설정·플레이리스트(~/Library/Application Support/Play-Recoder)는 건드리지 않는다.
        """
        app = self.app_bundle_path()
        if not app:
            return ""
        app = S.Path(app)
        old = app.with_name(app.name + ".old")
        new_tmp = app.with_name(app.name + ".new")
        msg = ""
        try:
            if new_tmp.exists():
                S.shutil.rmtree(new_tmp, ignore_errors=True)
            if old.is_dir() and not S._mac_app_bundle_ok(app):
                if app.exists():
                    S.shutil.rmtree(app, ignore_errors=True)
                S.shutil.move(str(old), str(app))
                msg = f"중단된 업데이트를 되돌렸습니다: {app.name}"
            elif old.is_dir():
                S.shutil.rmtree(old, ignore_errors=True)
                msg = "이전 버전 보관분을 정리했습니다."
        except Exception as e:
            msg = f"업데이트 복구 오류: {e}"
        if msg:
            try:
                S.log_event("update", msg)
            except Exception:
                pass
        return msg

    def _set(self, **kw):
        with self.lock:
            for k, v in kw.items():
                setattr(self, k, v)

    def _set_if(self, gen, **kw):
        """gen 이 지금 세대일 때만 상태를 바꾼다 (늦게 온 옛 결과가 덮어쓰지 않게)."""
        with self.lock:
            if gen is not None and gen != self._gen:
                return False
            for k, v in kw.items():
                setattr(self, k, v)
            return True

    def is_current(self, gen):
        with self.lock:
            return gen is None or gen == self._gen

    def _busy(self):
        """지금 방송·녹화 작업이 있는지 (시험에서는 busy_check 로 바꿔 끼운다)."""
        if self._busy_check is not None:
            return self._busy_check() or ""
        return S.update_busy_reason()

    # -- 확인 --
    def ensure_checked(self):
        with self.lock:
            st = self.state
        if st in ("checking", "downloading", "ready", "restarting"):
            return
        if S.time.time() - self.checked_at >= S.UPDATE_CHECK_INTERVAL:
            self.check_async()

    def check_async(self, force=False):
        """새 버전 확인을 시작한다. 확인·다운로드·준비 중에는 겹쳐서 시작하지 않는다."""
        with self.lock:
            if self.state in ("checking", "downloading", "ready", "restarting"):
                return False
            if not force and S.time.time() - self.checked_at < S.UPDATE_CHECK_INTERVAL:
                return False
            self._gen += 1
            gen = self._gen
            self.state = "checking"
            self.error = ""
            self.message = f"v{self.current} 최신 버전 확인 중…"
        S.threading.Thread(target=self._check, args=(gen,), daemon=True).start()
        return True

    def _open(self, url, timeout=20):
        # 실제 릴리즈는 https만. 시험용 로컬 주소(환경변수 지정)만 http 허용
        u = S.urllib.parse.urlparse(url)
        local = u.hostname in ("127.0.0.1", "localhost")
        if u.scheme != "https" and not (local and "PLAYRECODER_UPDATE_API_URL"
                                        in S.os.environ):
            raise ValueError(f"허용되지 않은 주소입니다: {url}")
        req = S.urllib.request.Request(url, headers={
            "User-Agent": f"Play-Recoder/{self.current}",
            "Accept": "application/vnd.github+json"})
        return S.urllib.request.urlopen(req, timeout=timeout)

    def _check(self, gen=None):
        try:
            with self._open(self.api_url) as r:
                data = S.json.loads(r.read().decode("utf-8"))
            tag = str(data.get("tag_name") or "").lstrip("vV")
            if not S.parse_version(tag):
                raise ValueError("릴리즈 버전을 읽을 수 없습니다.")
            asset = S.pick_update_asset(data.get("assets"), self.platform,
                                      getattr(self, "machine", None))
            installer_asset = S.pick_installer_asset(data.get("assets"))
            installer_manifest = S.pick_installer_manifest_asset(data.get("assets"), tag)
            avail = S.version_newer(tag, self.current)
            with self.lock:
                if gen is not None and (gen != self._gen or self.state != "checking"):
                    return                      # 더 최근 작업이 있다 → 이 결과는 버린다
                self.latest = tag
                self.release_url = data.get("html_url") or S.UPDATE_PAGE_URL
                self.asset = asset
                self.installer_asset = installer_asset
                self.installer_manifest_asset = installer_manifest
                self.checked_at = S.time.time()
                self.error = ""
                self.state = "available" if avail else "idle"
                self.message = (f"새 버전 v{tag}가 나왔어요." if avail
                                else "최신 버전입니다.")
        except Exception as e:
            # 오프라인이어도 프로그램은 그대로 쓴다. 알림만 안 뜬다.
            with self.lock:
                if gen is not None and (gen != self._gen or self.state != "checking"):
                    return
                self.state = "error"
                self.checked_at = S.time.time()
                self.error = f"업데이트 확인 실패: {e}"
                self.message = "업데이트를 확인하지 못했습니다. 인터넷 연결을 확인해 주세요."

    # -- 다운로드·준비 --
    def apply_async(self):
        with self.lock:
            if self.state == "checking":
                return False, "업데이트를 확인하는 중입니다. 잠시 뒤 다시 눌러 주세요."
            if self.state == "downloading":
                return False, "이미 업데이트를 받고 있습니다."
            if self.state == "restarting":
                return False, "업데이트를 설치하는 중입니다."
            if self.state == "ready":
                return True, "업데이트 준비가 끝났습니다. 재시작하면 교체됩니다."
            if not (self.latest and S.version_newer(self.latest, self.current)):
                return False, "새 버전이 없습니다. 먼저 업데이트 확인을 눌러 주세요."
            installed = (self.install_mode == "installed")
            if installed:
                # v2.3.13: 설치형(Setup.exe)도 앱 안에서 새 설치 파일을 받아 검증한다.
                # (예전에는 여기서 False 로 멈춰 버려 버튼을 눌러도 아무 일이 없었다)
                if not ((self.installer_asset or {}).get("browser_download_url")):
                    msg = ("이 릴리즈에 Windows 설치 파일(Play-Recoder-Setup-v"
                           f"{self.latest}.exe)이 없습니다. GitHub 릴리즈에서 직접 "
                           f"내려받아 실행해 주세요: {self.release_url}")
                    self.state = "error"
                    self.error = msg
                    self.message = msg
                    return False, msg
            elif not self.asset:
                return False, "업데이트 파일을 찾지 못했습니다. 잠시 뒤 다시 눌러 주세요."
            busy = self._busy()
            if busy:
                return False, busy
            self._gen += 1
            gen = self._gen
            self.state = "downloading"
            self.progress = 0
            self.error = ""
            self.message = (f"v{self.latest} 설치 파일 받는 중…" if installed
                            else f"v{self.latest} 받는 중…")
        S.threading.Thread(target=(self._download_installed if installed
                                 else self._download),
                         args=(gen,), daemon=True).start()
        return True, self.message

    def _download_file(self, url, dest, total_hint=0, gen=None, *,
                       want_sha256="", include_asset_digest=True,
                       label="업데이트 파일", require_sha=True):
        """파일을 받아 해시·크기를 확인한다.

        want_sha256: 확인할 해시(없으면 릴리즈 자산의 digest 사용).
        include_asset_digest: False 면 자산 digest 대신 want_sha256 만 본다
        (설치형 Setup.exe 는 zip 자산과 다른 파일이므로).
        """
        total = int(total_hint or 0)
        digest = S.hashlib.sha256()
        got = 0
        with self._open(url, timeout=60) as r, open(dest, "wb") as f:
            total = total or int(r.headers.get("Content-Length") or 0)
            while True:
                chunk = r.read(262144)
                if not chunk:
                    break
                if not self.is_current(gen):
                    raise ValueError("업데이트 작업이 취소되었습니다.")
                f.write(chunk)
                digest.update(chunk)
                got += len(chunk)
                if total:
                    self._set_if(gen, progress=min(99, int(got / total * 100)))
        want = want_sha256
        if not want and include_asset_digest:
            want = str((self.asset or {}).get("digest") or "")
        if want.startswith("sha256:"):
            want = want[7:]
        if not want:
            # v2.4.2: SHA-256 이 없으면 설치를 거부한다 (크기만 맞으면 받아들일 수 없다)
            if require_sha:
                raise ValueError(f"받은 {label}의 SHA-256 해시 정보가 없어 설치를 "
                                 "거부합니다. 릴리즈를 확인해 주세요.")
        elif digest.hexdigest() != want.lower():
            raise ValueError(f"받은 {label}이(가) 릴리즈와 다릅니다(해시 불일치). 다시 시도해 주세요.")
        if total and got != total:
            raise ValueError("다운로드가 중간에 끊겼습니다. 다시 시도해 주세요.")
        return dest

    def _download_installed(self, gen=None):
        """설치형(Setup.exe) 업데이트: 새 설치 파일과 매니페스트를 받아 검증한다.

        1) Play-Recoder-Setup-v<ver>.manifest.json 이 있으면 sha256·size·버전 확인
        2) 없으면 GitHub 자산의 size(와 있으면 digest)로 확인하고 안내에 남긴다
        3) 받아 둔 Setup.exe 를 조용히 설치하고 다시 켜는 PowerShell 스크립트를 준비
        """
        try:
            info = self.installer_asset or {}
            url = str(info.get("browser_download_url") or "")
            name = str(info.get("name") or f"Play-Recoder-Setup-v{self.latest}.exe")
            if not url:
                raise ValueError("Windows 설치 파일(Play-Recoder-Setup-v"
                                 f"{self.latest}.exe)이 없습니다. "
                                 f"GitHub 릴리즈에서 직접 내려받아 실행해 주세요: {self.release_url}")
            manifest_asset = self.installer_manifest_asset or {}
            man_url = str(manifest_asset.get("browser_download_url") or "")
            work = self.work_root / ".update"
            S.shutil.rmtree(work, ignore_errors=True)
            work.mkdir(parents=True, exist_ok=True)
            want_sha = ""
            want_size = int(info.get("size") or 0)
            note = ""
            if man_url:
                # 1) 매니페스트: sha256·크기·버전이 이 릴리즈와 맞는지 확인한다
                man_path = work / "setup.manifest.json"
                if gen is None:
                    self._download_file(man_url, man_path,
                                        int(manifest_asset.get("size") or 0),
                                        include_asset_digest=False,
                                        require_sha=False,
                                        label="설치 매니페스트")
                else:
                    self._download_file(man_url, man_path,
                                        int(manifest_asset.get("size") or 0), gen=gen,
                                        include_asset_digest=False,
                                        require_sha=False,
                                        label="설치 매니페스트")
                try:
                    man = S.json.loads(man_path.read_text(encoding="utf-8"))
                except Exception as e:
                    raise ValueError(f"설치 매니페스트를 읽지 못했습니다: {e}")
                mver = str(man.get("version") or "").lstrip("vV")
                if mver and mver != str(self.latest).lstrip("vV"):
                    raise ValueError("설치 매니페스트 버전이 새 버전과 다릅니다 "
                                     f"(매니페스트 v{mver} · 새 버전 v{self.latest}).")
                minst = str(man.get("installer") or "")
                if minst and minst != name:
                    raise ValueError("설치 매니페스트의 파일 이름이 자산과 다릅니다 "
                                     f"({minst} ≠ {name}).")
                want_sha = str(man.get("sha256") or "").strip().lower()
                if len(want_sha) != 64:
                    raise ValueError("설치 매니페스트에 올바른 sha256이 없습니다.")
                if man.get("size"):
                    want_size = int(man["size"])
                note = "매니페스트 sha256·크기 확인됨"
            else:
                # 2) 매니페스트 자산이 없으면 GitHub 자산의 digest(sha256)로 확인한다.
                #    v2.4.2: SHA-256 이 없으면 크기만으로 설치하지 않고 거부한다.
                dig = str(info.get("digest") or "")
                if dig.startswith("sha256:"):
                    want_sha = dig[7:].strip().lower()
                    note = "GitHub 자산 해시·크기 확인됨 (매니페스트 없음)"
                else:
                    raise ValueError("설치 파일의 SHA-256 해시 정보가 없어 설치를 "
                                     "거부합니다. GitHub 릴리즈에서 직접 내려받아 "
                                     f"실행해 주세요: {self.release_url}")
            # 3) 설치 파일 내려받기 (진행률은 상태에 반영된다 → downloading → ready)
            dest = work / name
            kw = dict(want_sha256=want_sha, include_asset_digest=False,
                      label="설치 파일")
            if gen is None:
                self._download_file(url, dest, want_size, **kw)
            else:
                self._download_file(url, dest, want_size, gen=gen, **kw)
            if not self.is_current(gen):
                return
            script = self._write_installed_updater_script(work, dest)
            self._set_if(gen, state="ready", progress=100, script=script,
                         message=(f"v{self.latest} 설치 파일을 받았습니다 ({note}). "
                                  f"재시작하면 새 설치 파일({name})로 업데이트하고 다시 켭니다. "
                                  "설치 경로와 설정·녹화 파일은 그대로 둡니다."))
        except Exception as e:
            self._set_if(gen, state="error", progress=0, error=str(e),
                         message=f"업데이트 실패: {e}")

    def _download(self, gen=None):
        try:
            # OS·아키텍처가 다른 파일을 받지 않는다 (선택 단계와 별개로 한 번 더 확인)
            if not S.update_asset_matches_platform(
                    self.asset, self.platform, getattr(self, "machine", None)):
                raise ValueError("이 PC(운영체제·CPU 아키텍처)에 맞는 업데이트 파일이 "
                                 "아닙니다. 릴리즈 파일을 확인해 주세요.")
            work = self.work_root / ".update"
            extracted = work / "extracted"
            S.shutil.rmtree(work, ignore_errors=True)
            extracted.mkdir(parents=True)
            if self.platform == "darwin" and self.frozen:
                self._download_macos(work, gen=gen)
                return
            zip_path = work / "update.zip"
            if gen is None:
                self._download_file(self.asset["browser_download_url"], zip_path,
                                    self.asset.get("size") or 0)
            else:
                self._download_file(self.asset["browser_download_url"], zip_path,
                                    self.asset.get("size") or 0, gen=gen)
            src = self._extract(zip_path, extracted)
            self._sanitize(src)
            if not any((src / name).exists() for name in
                       ("Play-Recoder.exe", "PlayRecoder.exe", "server.py")):
                raise ValueError("받은 업데이트 파일이 올바르지 않습니다. 다시 시도해 주세요.")
            if not self.is_current(gen):
                return
            script = self._write_updater_script(work, src)
            self._set_if(gen, state="ready", progress=100, src_dir=src,
                         script=script,
                         message=(f"v{self.latest} 다운로드 완료. "
                                  "재시작하면 새 버전으로 교체됩니다."))
        except Exception as e:
            self._set_if(gen, state="error", progress=0, error=str(e),
                         message=f"업데이트 실패: {e}")

    def _download_macos(self, work, gen=None):
        """맥 .app: .zip(.app 꾸러미) 또는 .dmg 를 받아 두고 재시작 때 꾸러미를 교체한다.

        zip 은 Python zipfile 로 풀지 않는다(심볼릭 링크·실행 권한이 사라짐).
        업데이터 스크립트가 ditto/hdiutil 로 꺼내고 codesign(ad-hoc) 후 꾸러미를
        통째로 바꾼다. 설정·플레이리스트는 ~/Library/Application Support 에 있어
        꾸러미를 바꿔도 그대로 남는다.
        """
        name = str((self.asset or {}).get("name") or "").lower()
        is_dmg = name.endswith(".dmg")
        archive = work / ("update.dmg" if is_dmg else "update.zip")
        if gen is None:
            self._download_file(self.asset["browser_download_url"], archive,
                                self.asset.get("size") or 0)
        else:
            self._download_file(self.asset["browser_download_url"], archive,
                                self.asset.get("size") or 0, gen=gen)
        if is_dmg:
            if not S.is_dmg_file(archive):
                raise ValueError("받은 파일이 올바른 .dmg 가 아닙니다. 다시 시도해 주세요.")
        else:
            with S.zipfile.ZipFile(archive) as z:
                infos = z.infolist()
            S._validate_zip_infos(infos)
            names = [i.filename.replace("\\", "/") for i in infos]
            if not any(".app/Contents/MacOS/" in n for n in names):
                raise ValueError("받은 zip 안에 Play-Recoder.app 이 없습니다. 다시 시도해 주세요.")
        if not self.is_current(gen):
            return
        self._set_if(gen, archive=str(archive))
        script = self._write_updater_script(work, archive, os_name="darwin")
        self._set_if(gen, state="ready", progress=100, script=script,
                     message=(f"v{self.latest} 다운로드 완료. "
                              "재시작하면 앱(.app)을 새 버전으로 교체합니다."))

    def _extract(self, zip_path, dest):
        with S.zipfile.ZipFile(zip_path) as z:
            infos = z.infolist()
            S._validate_zip_infos(infos)
            dest_resolved = dest.resolve()
            for info in infos:
                target = (dest / info.filename).resolve()
                if dest_resolved != target and dest_resolved not in target.parents:
                    raise ValueError("zip 안에 잘못된 경로가 있습니다.")
            z.extractall(dest)
        # 폴더 하나로 감싸진 zip이면 그 안을 쓴다
        entries = [p for p in dest.iterdir() if p.name != "__MACOSX"]
        if len(entries) == 1 and entries[0].is_dir():
            return entries[0]
        return dest

    def _preserve_names(self):
        """업데이트 때 덮어쓰지 않을 이름 목록.

        사용자가 지정한 ffmpeg(또는 덱링크가 들어간 ffmpeg)는 업데이트 zip의
        일반 배포 ffmpeg로 바꾸면 녹화·송출이 죽는다 → 그때는 ffmpeg를 지킨다.
        """
        names = set(S.UPDATE_PRESERVE)
        if S.custom_ffmpeg_path() or S.decklink_input_supported() \
                or S.decklink_output_available():
            names |= {"ffmpeg.exe", "ffprobe.exe", "ffmpeg", "ffprobe"}
        return names

    def _sanitize(self, src):
        """설정·키·녹화 파일이 zip에 있어도 기존 것을 덮지 않게 뺀다."""
        for name in self._preserve_names():
            p = src / name
            if p.is_dir():
                S.shutil.rmtree(p, ignore_errors=True)
            elif p.exists():
                p.unlink()

    # -- 재시작·교체 --
    def _relaunch_cmd(self):
        if getattr(S.sys, "frozen", False):
            return [str(S.Path(S.sys.executable).resolve())]
        return [S.sys.executable, str(self.base / "server.py"), "--no-browser"]

    def _mac_app_updater_script(self, work, archive, result):
        """macOS .app 교체용 sh 스크립트 내용 (안정성 개선판).

        - 교체 전에 새 앱의 Info.plist·버전·실행 파일·코드 서명을 확인한다
        - 확인·서명·복사 실패 시 기존 앱을 그대로 두고 다시 켠다
        - 새 버전이 /api/health 로 정상 기동을 확인할 때까지 옛 앱(.old)을 보관한다
        - 확인이 실패하면 옛 앱으로 되돌린다 (중간에 끊겨도 trap 으로 복구)
        - 설정·플레이리스트(~/Library/Application Support)는 건드리지 않는다
        """
        app = self.app_bundle_path()
        pid = S.os.getpid()
        log = work / "update.log"
        latest = str(self.latest or "")
        version = latest.lstrip("vV")
        tpl = r"""#!/bin/sh
# Play-Recoder macOS 앱(.app) 교체 스크립트 — v@@LATEST@@
LOG=@@LOG@@
RESULT=@@RESULT@@
ARCHIVE=@@ARCHIVE@@
WORK=@@WORK@@
APP=@@APP@@
PID=@@PID@@
VERSION=@@VERSION@@
HEALTH="http://127.0.0.1:@@PORT@@/api/health"
OLD="$APP.old"
STAGE="$WORK/stage"
NEW="$STAGE/Play-Recoder.app"
DONE=0
log() { echo "[$(date '+%Y-%m-%d %H:%M:%S')] $*" >> "$LOG"; }
relaunch_old() {
  if [ -d "$APP" ]; then
    if ! open -n "$APP" >> "$LOG" 2>&1; then
      nohup "$APP/Contents/MacOS/Play-Recoder" >> "$LOG" 2>&1 &
    fi
    log "relaunch requested"
  fi
}
rollback() {
  if [ "$DONE" != "1" ] && [ -d "$OLD" ]; then
    log "rollback interrupted update"
    rm -rf "$APP"
    mv "$OLD" "$APP" >> "$LOG" 2>&1
    if [ -d "$APP" ]; then
      if ! open -n "$APP" >> "$LOG" 2>&1; then
        nohup "$APP/Contents/MacOS/Play-Recoder" >> "$LOG" 2>&1 &
      fi
    fi
  fi
}
trap rollback EXIT INT TERM

log "update start (old pid $PID, v$VERSION)"
# 1) 옛 앱이 완전히 꺼질 때까지 최대 15초 기다린다.
#    아직 살아 있으면 방송 중인지(/api/health busy) 확인한다 — 방송 중이면 강제 종료하지 않는다
i=0
while kill -0 "$PID" 2>/dev/null && [ "$(ps -o stat= -p "$PID" 2>/dev/null | cut -c1)" != "Z" ] && [ $i -lt 30 ]; do
  sleep 0.5
  i=$((i+1))
done
if kill -0 "$PID" 2>/dev/null; then
  BODY=$(curl -fsS --max-time 2 "$HEALTH" 2>/dev/null || true)
  case "$BODY" in
    *'"busy": true'*)
      log "on air (busy) -> abort update, old app kept"
      echo "fail busy" > "$RESULT"
      DONE=1
      trap - EXIT INT TERM
      exit 0
      ;;
  esac
  log "old process $PID still alive -> kill -9"
  kill -9 "$PID" 2>/dev/null
  sleep 1
fi

# 2) 받아 둔 .zip/.dmg 에서 새 Play-Recoder.app 을 꺼낸다
rm -rf "$STAGE" "$WORK/unpacked" "$WORK/mnt"
mkdir -p "$STAGE"
if [ -f "$ARCHIVE" ]; then
  case "$ARCHIVE" in
    *.dmg)
      mkdir -p "$WORK/mnt"
      if hdiutil attach -nobrowse -readonly -noautoopen -mountpoint "$WORK/mnt" "$ARCHIVE" >> "$LOG" 2>&1; then
        CAND=$(find "$WORK/mnt" -maxdepth 2 -name '*.app' -type d | head -1)
        if [ -n "$CAND" ]; then ditto "$CAND" "$NEW" >> "$LOG" 2>&1; fi
        hdiutil detach "$WORK/mnt" -force >> "$LOG" 2>&1
      else
        log "hdiutil attach failed"
      fi
      ;;
    *)
      if ditto -x -k "$ARCHIVE" "$WORK/unpacked" >> "$LOG" 2>&1 || unzip -q -o "$ARCHIVE" -d "$WORK/unpacked" >> "$LOG" 2>&1; then
        CAND=$(find "$WORK/unpacked" -maxdepth 3 -name '*.app' -type d | head -1)
        if [ -n "$CAND" ]; then ditto "$CAND" "$NEW" >> "$LOG" 2>&1; fi
      else
        log "unpack failed"
      fi
      ;;
  esac
fi

fail_keep_old() {
  log "update aborted: $1 (old app kept)"
  echo "fail $1" > "$RESULT"
  rm -rf "$STAGE" "$WORK/unpacked" "$WORK/mnt"
  DONE=1
  trap - EXIT INT TERM
  relaunch_old
  exit 0
}

# 3) 교체 전에 새 앱의 무결성(Info.plist·버전·실행 파일·코드 서명)을 확인한다
[ -d "$NEW" ] || fail_keep_old "invalid"
[ -f "$NEW/Contents/Info.plist" ] || fail_keep_old "invalid plist"
[ -x "$NEW/Contents/MacOS/Play-Recoder" ] || fail_keep_old "invalid executable"
BUNDLED=$(/usr/libexec/PlistBuddy -c 'Print :CFBundleShortVersionString' "$NEW/Contents/Info.plist" 2>/dev/null | tr -d '\r\n')
if [ "$BUNDLED" != "$VERSION" ]; then
  log "new bundle version '$BUNDLED' != '$VERSION'"
  fail_keep_old "invalid version"
fi
xattr -dr com.apple.quarantine "$NEW" >> "$LOG" 2>&1
if ! codesign --force --deep --sign - "$NEW" >> "$LOG" 2>&1; then
  fail_keep_old "sign"
fi
if ! codesign --verify --deep --strict "$NEW" >> "$LOG" 2>&1; then
  fail_keep_old "sign verify"
fi

# 4) 꾸러미를 통째로 교체한다. 옛 앱은 새 버전 정상 기동을 확인할 때까지 .old 로 보관한다
rm -rf "$OLD" "$APP.new"
if mv "$APP" "$OLD" >> "$LOG" 2>&1; then
  if ditto "$NEW" "$APP" >> "$LOG" 2>&1 || cp -R "$NEW" "$APP" >> "$LOG" 2>&1; then
    echo "pending v$VERSION" > "$RESULT"
    log "replaced $APP (old kept at $OLD)"
  else
    log "copy new app failed -> restore old"
    rm -rf "$APP"
    mv "$OLD" "$APP" >> "$LOG" 2>&1
    echo "fail copy" > "$RESULT"
    DONE=1
    trap - EXIT INT TERM
    relaunch_old
    exit 0
  fi
else
  log "move old app failed (permission?)"
  echo "fail permission" > "$RESULT"
  DONE=1
  trap - EXIT INT TERM
  relaunch_old
  exit 0
fi

# 5) 새 버전을 켜고 /api/health 로 정상 기동을 확인한다 (최대 45초).
#    확인되면 옛 버전(.old)을 지우고, 실패하면 옛 버전으로 되돌린다
if ! open -n "$APP" >> "$LOG" 2>&1; then
  nohup "$APP/Contents/MacOS/Play-Recoder" >> "$LOG" 2>&1 &
fi
log "relaunch requested"
BOOT_OK=0
i=0
while [ $i -lt 45 ]; do
  sleep 1
  i=$((i+1))
  H=$(curl -fsS --max-time 2 "$HEALTH" 2>/dev/null || true)
  if printf '%s' "$H" | grep -q "\"version\": \"$VERSION\""; then BOOT_OK=1; break; fi
done
if [ "$BOOT_OK" = "1" ]; then
  rm -rf "$OLD"
  echo "ok v$VERSION" > "$RESULT"
  log "new version healthy (v$VERSION) — old removed"
else
  log "new version failed to start -> rollback to old"
  pkill -f "$APP/Contents/MacOS/Play-Recoder" 2>/dev/null || true
  rm -rf "$APP"
  if [ -d "$OLD" ]; then mv "$OLD" "$APP" >> "$LOG" 2>&1; fi
  echo "fail boot" > "$RESULT"
  DONE=1
  trap - EXIT INT TERM
  relaunch_old
  exit 0
fi
DONE=1
trap - EXIT INT TERM
rm -rf "$STAGE" "$WORK/unpacked" "$WORK/mnt"
log "update done"
"""
        return (tpl.replace("@@LOG@@", S._shq(log))
                   .replace("@@RESULT@@", S._shq(result))
                   .replace("@@ARCHIVE@@", S._shq(archive))
                   .replace("@@WORK@@", S._shq(work))
                   .replace("@@APP@@", S._shq(app))
                   .replace("@@PID@@", str(pid))
                   .replace("@@VERSION@@", S._shq(version))
                   .replace("@@LATEST@@", latest)
                   .replace("@@PORT@@", str(S.PORT)))

    def _write_updater_script(self, work, src, os_name=None):
        pid = S.os.getpid()
        log = work / "update.log"
        result = self.base / ".update-result.txt"
        cmd = self._relaunch_cmd()
        plat = os_name or ("nt" if S.os.name == "nt" else self.platform)
        if plat == "darwin" and self.frozen:
            script = work / "apply-update.sh"
            result = self.work_root / ".update-result.txt"
            script.write_text(self._mac_app_updater_script(work, src, result),
                              encoding="utf-8")
            script.chmod(0o755)
            return script
        if plat == "nt":
            script = work / "apply-update.ps1"
            def q(x):
                return "'" + str(x).replace("'", "''") + "'"
            names = "Play-Recoder.exe", "PlayRecoder.exe", "ffmpeg.exe", "ffprobe.exe"
            restore_old = "\n".join(
                f"  if ((-not (Test-Path -LiteralPath {q(self.base / n)})) -and "
                f"(Test-Path -LiteralPath {q(self.base / (n + '.old'))})) "
                f"{{ Move-Item -LiteralPath {q(self.base / (n + '.old'))} "
                f"-Destination {q(self.base / n)} -Force -ErrorAction SilentlyContinue }}"
                for n in names)
            preserve_ffmpeg = bool(S.custom_ffmpeg_path()
                                   or S.decklink_input_supported()
                                   or S.decklink_output_available())
            delete_old = "\n".join(
                f"  Remove-Item -LiteralPath {q(self.base / (n + '.old'))} "
                f"-Force -ErrorAction SilentlyContinue"
                for n in names if not (preserve_ffmpeg and n.startswith("ff")))
            keep_ffmpeg = "" if not preserve_ffmpeg else "\n".join(
                f"  if (Test-Path -LiteralPath {q(self.base / (n + '.old'))}) "
                f"{{ Move-Item -LiteralPath {q(self.base / (n + '.old'))} "
                f"-Destination {q(self.base / n)} -Force -ErrorAction SilentlyContinue }}"
                for n in ("ffmpeg.exe", "ffprobe.exe"))
            # 실행 파일 하나(.exe)인지, 파이썬으로 도는지에 따라 다시 켜는 방법이 다르다
            is_exe = len(cmd) == 1
            exe_check = (f"Test-Path -LiteralPath {q(cmd[0])}" if is_exe else "$false")
            ps = f"""$ErrorActionPreference = 'Continue'
$log = {q(log)}
$result = {q(result)}
$src = {q(src)}
$base = {q(self.base)}
function Log($m) {{ "[$(Get-Date -Format o)] $m" | Out-File -Append -Encoding utf8 $log }}
Log "update start (old pid {pid})"
# 1) 옛 프로그램이 완전히 꺼질 때까지 최대 15초 기다린다 (그래도 남아 있으면 강제 종료)
$tries = 0
while ((Get-Process -Id {pid} -ErrorAction SilentlyContinue) -and $tries -lt 30) {{
  Start-Sleep -Milliseconds 500
  $tries++
}}
if (Get-Process -Id {pid} -ErrorAction SilentlyContinue) {{
  # 방송 중(녹화·송출·SDI 출력·재생)이면 강제 종료하지 않고 업데이트를 취소한다
  $busy = $false
  try {{
    $h = Invoke-RestMethod -Uri 'http://127.0.0.1:{S.PORT}/api/health' -TimeoutSec 2
    if ($h.busy) {{ $busy = $true }}
  }} catch {{}}
  if ($busy) {{
    Log 'on air -> abort update (old app kept)'
    "fail busy" | Out-File -Encoding utf8 $result
    exit 0
  }}
  Log "old process {pid} still alive -> Stop-Process"
  Stop-Process -Id {pid} -Force -ErrorAction SilentlyContinue
  Start-Sleep -Seconds 1
}}
# PyInstaller onefile은 부트로더 프로세스가 exe를 늦게까지 잠그므로 정리한다
Get-Process -Name 'Play-Recoder' -ErrorAction SilentlyContinue | Stop-Process -Force -ErrorAction SilentlyContinue
# 2) 잠긴 exe/ffmpeg는 이름을 .old로 바꿔 둔다 (잠금이 늦게 풀리므로 재시도)
foreach ($n in @('Play-Recoder.exe', 'PlayRecoder.exe', 'ffmpeg.exe', 'ffprobe.exe')) {{
  $p = Join-Path $base $n
  if (-not (Test-Path -LiteralPath $p)) {{ continue }}
  $moved = $false
  for ($i = 0; $i -lt 40 -and -not $moved; $i++) {{
    try {{
      Rename-Item -LiteralPath $p -NewName "$n.old" -Force -ErrorAction Stop
      $moved = $true
    }} catch {{ Start-Sleep -Milliseconds 500 }}
  }}
  Log "rename $n moved=$moved"
}}
# 3) 새 파일 복사: 실패하면 옛 파일을 되살리고 옛 버전으로 다시 켠다
$rc = 8
for ($attempt = 0; $attempt -lt 4 -and $rc -ge 8; $attempt++) {{
  if ($attempt -gt 0) {{ Start-Sleep -Seconds 2 }}
  & robocopy $src $base /E /R:3 /W:1 /XD .update __pycache__ >> $log 2>&1
  $rc = $LASTEXITCODE
}}
Log "robocopy rc=$rc"
if ($rc -ge 8) {{
{restore_old}
  "fail $rc" | Out-File -Encoding utf8 $result
  Log 'copy failed -> restored old version'
}} else {{
{keep_ffmpeg}
{delete_old}
  "ok v{self.latest}" | Out-File -Encoding utf8 $result
  Log 'copy ok'
}}
# 4) 새 버전(또는 되살린 옛 버전)을 다시 켠다 — 바로 죽으면 몇 번 더 시도
$started = $false
for ($try = 0; $try -lt 3 -and -not $started; $try++) {{
  if ({exe_check}) {{
    # onefile 재실행 때 부모의 PyInstaller 환경변수를 물려받아 실패하는 문제 방지
    $env:PYINSTALLER_RESET_ENVIRONMENT = '1'
    Start-Process -FilePath {q(cmd[0])} -WorkingDirectory $base
    Start-Sleep -Seconds 3
    if (Get-Process -Name 'Play-Recoder' -ErrorAction SilentlyContinue) {{ $started = $true }}
    else {{ Log "relaunch try=$try exited early" }}
  }} else {{
    $env:PYINSTALLER_RESET_ENVIRONMENT = '1'
    Start-Process -FilePath {q(cmd[0])}{(" -ArgumentList @(" + ", ".join(q(c) for c in cmd[1:]) + ")") if len(cmd) > 1 else ""} -WorkingDirectory $base
    $started = $true
  }}
}}
Log "relaunch started=$started"
"""
            # PowerShell이 한글 경로를 제대로 읽게 UTF-8 BOM으로 저장
            script.write_bytes(b"\xef\xbb\xbf" + ps.encode("utf-8"))
        else:
            script = work / "apply-update.sh"
            start = " ".join(f'"{c}"' for c in cmd)
            script.write_text(
                "#!/bin/sh\n"
                "i=0\n"
                f"while kill -0 {pid} 2>/dev/null && "
                f"[ \"$(ps -o stat= -p {pid} 2>/dev/null | cut -c1)\" != \"Z\" ] && "
                "[ $i -lt 30 ]; do sleep 0.5; i=$((i+1)); done\n"
                # v2.4.2: 복사가 실패하면 성공(ok)이 아니라 실패(fail)로 기록한다
                f'if cp -R "{src}/." "{self.base}/" >> "{log}" 2>&1; then\n'
                f'  echo "ok v{self.latest}" > "{result}"\n'
                "else\n"
                f'  echo "fail copy" > "{result}"\n'
                "fi\n"
                f'cd "{self.base}" && nohup {start} >> "{log}" 2>&1 &\n',
                encoding="utf-8")
            script.chmod(0o755)
        return script

    def _write_installed_updater_script(self, work, setup_exe):
        """설치형(Setup.exe) 업데이트용 PowerShell 스크립트 (v2.3.13).

        - 옛 앱 프로세스가 완전히 꺼질 때까지 기다린 뒤(방송 중이면 취소) 정리하고,
        - 받아 둔 Play-Recoder-Setup-v<ver>.exe 를 조용히 실행한다:
          /SILENT /SUPPRESSMSGBOXES /NORESTART /CLOSEAPPLICATIONS
          /RESTARTAPPLICATIONS /SP-
          (설치형 [Setup] 은 UsePreviousAppDir=yes → 같은 설치 경로에 업그레이드하고
           기존 데이터는 지우지 않는다)
        - Inno Setup 은 /SILENT 일 때 [Run] postinstall(skipifsilent)을 건너뛰므로
          스크립트가 새 버전(Play-Recoder.exe)을 직접 다시 켠다.
        """
        pid = S.os.getpid()
        log = work / "update.log"
        result = self.base / ".update-result.txt"
        exe = self.base / "Play-Recoder.exe"
        latest = str(self.latest or "")

        def q(x):
            return "'" + str(x).replace("'", "''") + "'"

        ps = f"""$ErrorActionPreference = 'Continue'
$log = {q(log)}
$result = {q(result)}
$setup = {q(setup_exe)}
$base = {q(self.base)}
$exe = {q(exe)}
function Log($m) {{ "[$(Get-Date -Format o)] $m" | Out-File -Append -Encoding utf8 $log }}
Log "setup update start (old pid {pid})"
# 1) 옛 프로그램이 완전히 꺼질 때까지 최대 15초 기다린다 (그래도 남아 있으면 강제 종료)
$tries = 0
while ((Get-Process -Id {pid} -ErrorAction SilentlyContinue) -and $tries -lt 30) {{
  Start-Sleep -Milliseconds 500
  $tries++
}}
if (Get-Process -Id {pid} -ErrorAction SilentlyContinue) {{
  # 방송 중(녹화·송출·SDI 출력·재생)이면 강제 종료하지 않고 업데이트를 취소한다
  $busy = $false
  try {{
    $h = Invoke-RestMethod -Uri 'http://127.0.0.1:{S.PORT}/api/health' -TimeoutSec 2
    if ($h.busy) {{ $busy = $true }}
  }} catch {{}}
  if ($busy) {{
    Log 'on air -> abort update (old app kept)'
    "fail busy" | Out-File -Encoding utf8 $result
    exit 0
  }}
  Log "old process {pid} still alive -> Stop-Process"
  Stop-Process -Id {pid} -Force -ErrorAction SilentlyContinue
  Start-Sleep -Seconds 1
}}
Get-Process -Name 'Play-Recoder' -ErrorAction SilentlyContinue | Stop-Process -Force -ErrorAction SilentlyContinue
Start-Sleep -Milliseconds 800
# 2) 새 설치 파일을 조용히 실행한다 (기존 설치 경로로 업그레이드 · 사용자 데이터 유지)
if (-not (Test-Path -LiteralPath $setup)) {{
  Log "setup missing: $setup"
  "fail missing setup" | Out-File -Encoding utf8 $result
  if (Test-Path -LiteralPath $exe) {{ Start-Process -FilePath $exe -WorkingDirectory $base }}
  exit 0
}}
$setupArgs = @('/SILENT', '/SUPPRESSMSGBOXES', '/NORESTART', '/CLOSEAPPLICATIONS', '/RESTARTAPPLICATIONS', '/SP-')
$rc = -1
try {{
  $p = Start-Process -FilePath $setup -ArgumentList $setupArgs -PassThru -Wait
  $rc = $p.ExitCode
}} catch {{
  Log "setup start failed: $_"
}}
Log "setup exit=$rc"
# Inno Setup 종료 코드: 0 성공 · 3010 성공(재부팅 필요)
if ($rc -ne 0 -and $rc -ne 3010) {{
  "fail setup $rc" | Out-File -Encoding utf8 $result
  Log 'setup failed -> relaunch old app'
  if (Test-Path -LiteralPath $exe) {{ Start-Process -FilePath $exe -WorkingDirectory $base }}
  exit 0
}}
# 3) 새 버전을 다시 켠다 — 바로 죽으면 몇 번 더 시도
if (-not (Test-Path -LiteralPath $exe)) {{
  "fail missing exe" | Out-File -Encoding utf8 $result
  Log "installed exe missing: $exe"
  exit 0
}}
$started = $false
for ($try = 0; $try -lt 3 -and -not $started; $try++) {{
  if ($try -gt 0) {{ Start-Sleep -Seconds 2 }}
  $env:PYINSTALLER_RESET_ENVIRONMENT = '1'
  Start-Process -FilePath $exe -WorkingDirectory $base
  Start-Sleep -Seconds 3
  if (Get-Process -Name 'Play-Recoder' -ErrorAction SilentlyContinue) {{ $started = $true }}
  else {{ Log "relaunch try=$try exited early" }}
}}
Log "relaunch started=$started"
if ($started) {{ "ok v{latest}" | Out-File -Encoding utf8 $result }}
else {{ "fail relaunch" | Out-File -Encoding utf8 $result }}
"""
        script = work / "apply-update.ps1"
        # PowerShell이 한글 경로를 제대로 읽게 UTF-8 BOM으로 저장
        script.write_bytes(b"\xef\xbb\xbf" + ps.encode("utf-8"))
        return script

    def restart(self):
        with self.lock:
            if self.state != "ready" or not self.script:
                return False, "먼저 업데이트를 받아 주세요."
            busy = self._busy()          # 재시작 직전에 방송 작업 상태를 다시 확인
            if busy:
                return False, busy
            script = self.script
            self._gen += 1              # 뒤늦게 끝난 확인·다운로드 결과를 무효화한다
            self.state = "restarting"
            self.message = "재시작하면서 새 버전으로 교체합니다…"
        # 실제 스크립트 실행은 schedule_server_shutdown 이 방송 작업이 없는지
        # 마지막으로 확인하고 미디어를 정리한 뒤에 한다.
        return True, self.message

    def abort_restart(self, reason=""):
        """재시작을 취소하고 준비(ready) 상태로 돌린다 (방송 작업이 있을 때)."""
        with self.lock:
            if self.state != "restarting":
                return False
            self.state = "ready"
            self.error = reason or ""
            self.message = reason or "업데이트 재시작을 취소했습니다."
            return True

    def _launch_updater(self, script):
        """교체 스크립트를 별도 프로세스로 띄운다.

        윈도우 .exe(콘솔 없는 PyInstaller onefile)에서는 표준 입출력 핸들이
        없어 Popen이 OSError(WinError 6)로 실패할 수 있다. 그래서 입출력을
        모두 DEVNULL로 넘기고, 그래도 안 되면 cmd start로 한 번 더 시도한다.
        여기서 조용히 실패하면 화면이 그대로 멈춘 것처럼 보인다.
        """
        devnull = {"stdin": S.subprocess.DEVNULL, "stdout": S.subprocess.DEVNULL,
                   "stderr": S.subprocess.DEVNULL}
        if S.os.name == "nt":
            # v2.3.1: CREATE_NEW_CONSOLE 은 검은 창이 잠깐 뜬다 → CREATE_NO_WINDOW
            flags = (getattr(S.subprocess, "CREATE_NO_WINDOW", 0)
                     | getattr(S.subprocess, "CREATE_NEW_PROCESS_GROUP", 0))
            attempts = [
                (["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass",
                  "-WindowStyle", "Hidden", "-File", str(script)],
                 dict(creationflags=flags, close_fds=True)),
                (["cmd", "/c", "start", "", "powershell", "-NoProfile",
                  "-ExecutionPolicy", "Bypass", "-WindowStyle", "Hidden",
                  "-File", str(script)], {}),
            ]
        else:
            attempts = [(["/bin/sh", str(script)],
                         dict(start_new_session=True))]
        last = None
        for cmd, extra in attempts:
            try:
                S._popen_hidden(cmd, cwd=str(self.base), **devnull, **extra)
                return True, ""
            except Exception as e:
                last = e
        return False, str(last)
