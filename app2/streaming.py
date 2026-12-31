"""유튜브 RTMP 송출 — StreamManager · 스트림 키 보관 · 구글 OAuth(로그인·키 가져오기) (v2.4.2 #20: server.py 에서 분리).

STREAM_KEY_FILE·OAUTH_CLIENT_FILE·OAUTH_TOKEN_FILE·STREAM_RTMP_BASE·STREAM_BITRATES_KBPS
같은 경로·상수와 FFMPEG 경로는 server.py 소유이고, 이 모듈은 ``S.<이름>`` 으로 읽는다.
STREAMER 싱글턴은 이 모듈에서 만들고 server.py 가 re-export 한다.
"""
from ._server_ns import S
def load_saved_stream_key():
    try:
        return S.STREAM_KEY_FILE.read_text(encoding="utf-8").strip()
    except Exception:
        return ""


def save_stream_key(key):
    """스트림 키는 설정 파일에 넣지 않고 별도 파일에 권한 600으로 저장한다."""
    S.STREAM_KEY_FILE.write_text(key.strip() + "\n", encoding="utf-8")
    try:
        S.os.chmod(S.STREAM_KEY_FILE, 0o600)
    except OSError:
        pass


def clear_saved_stream_key():
    try:
        S.STREAM_KEY_FILE.unlink()
    except OSError:
        pass


def _save_private_json(path, data):
    path.write_text(S.json.dumps(data), encoding="utf-8")
    try:
        S.os.chmod(path, 0o600)
    except OSError:
        pass


def _load_private_json(path):
    try:
        return S.json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}


def oauth_redirect_uri():
    return f"http://127.0.0.1:{S.PORT}/oauth/callback"


def oauth_status():
    """자격증명 값은 절대 내보내지 않고 설정 여부만 알린다."""
    client = S._load_private_json(S.OAUTH_CLIENT_FILE)
    token = S._load_private_json(S.OAUTH_TOKEN_FILE)
    return {"has_client": bool(client.get("client_id")
                               and client.get("client_secret")),
            "connected": bool(token.get("refresh_token")
                              or token.get("access_token")),
            "redirect_uri": S.oauth_redirect_uri()}


_OAUTH_STATES = set()


def oauth_auth_url():
    client = S._load_private_json(S.OAUTH_CLIENT_FILE)
    if not client.get("client_id") or not client.get("client_secret"):
        return ""
    state = S.secrets.token_urlsafe(24)
    S._OAUTH_STATES.add(state)
    q = S.urllib.parse.urlencode({
        "client_id": client["client_id"],
        "redirect_uri": S.oauth_redirect_uri(),
        "response_type": "code",
        "scope": S.OAUTH_SCOPE,
        "access_type": "offline",
        "prompt": "consent",
        "state": state})
    return "https://accounts.google.com/o/oauth2/v2/auth?" + q


def _oauth_token_request(form):
    data = S.urllib.parse.urlencode(form).encode()
    req = S.urllib.request.Request(
        "https://oauth2.googleapis.com/token", data=data,
        headers={"Content-Type": "application/x-www-form-urlencoded"})
    with S.urllib.request.urlopen(req, timeout=20) as r:
        return S.json.loads(r.read().decode("utf-8"))


def oauth_exchange_code(code):
    client = S._load_private_json(S.OAUTH_CLIENT_FILE)
    token = S._oauth_token_request({
        "code": code, "client_id": client.get("client_id", ""),
        "client_secret": client.get("client_secret", ""),
        "redirect_uri": S.oauth_redirect_uri(),
        "grant_type": "authorization_code"})
    old = S._load_private_json(S.OAUTH_TOKEN_FILE)
    if not token.get("refresh_token") and old.get("refresh_token"):
        token["refresh_token"] = old["refresh_token"]
    S._save_private_json(S.OAUTH_TOKEN_FILE, token)
    return token


def oauth_access_token():
    token = S._load_private_json(S.OAUTH_TOKEN_FILE)
    if token.get("access_token") and token.get("expires_at", 0) > S.time.time() + 60:
        return token["access_token"]
    if not token.get("refresh_token"):
        return token.get("access_token", "")
    client = S._load_private_json(S.OAUTH_CLIENT_FILE)
    fresh = S._oauth_token_request({
        "refresh_token": token["refresh_token"],
        "client_id": client.get("client_id", ""),
        "client_secret": client.get("client_secret", ""),
        "grant_type": "refresh_token"})
    token.update(fresh)
    token["expires_at"] = S.time.time() + int(fresh.get("expires_in", 3600))
    S._save_private_json(S.OAUTH_TOKEN_FILE, token)
    return token.get("access_token", "")


def oauth_fetch_stream_key():
    """유튜브 liveStreams에서 스트림 키를 가져와 저장한다. 키 값은 반환하지 않는다."""
    access = S.oauth_access_token()
    if not access:
        return False, "구글 로그인이 필요합니다."
    q = S.urllib.parse.urlencode(
        {"part": "cdn,snippet,status", "mine": "true"})
    req = S.urllib.request.Request(
        "https://www.googleapis.com/youtube/v3/liveStreams?" + q,
        headers={"Authorization": "Bearer " + access})
    try:
        with S.urllib.request.urlopen(req, timeout=20) as r:
            data = S.json.loads(r.read().decode("utf-8"))
    except Exception as e:
        return False, f"스트림 키를 가져오지 못했습니다: {e}"
    for item in data.get("items", []):
        key = (item.get("cdn", {}).get("ingestionInfo", {})
               .get("streamName", "")).strip()
        if key:
            S.save_stream_key(key)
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
        self.lock = S.threading.Lock()

    def status(self):
        with self.lock:
            running = self.proc is not None and self.proc.poll() is None
            return {"streaming": running,
                    "channel": self.channel if running else 0,
                    "elapsed": (S.time.time() - self.started) if running else 0,
                    "bitrate_kbps": self.bitrate_kbps,
                    "has_saved_key": bool(S.load_saved_stream_key()),
                    "oauth": S.oauth_status(),
                    "error": self.error}

    def _sanitize(self, text):
        text = S.mask_secrets(text or "")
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
        if channel not in S.RECORDERS:
            return False, "채널은 1 또는 2입니다."
        if bitrate_kbps not in S.STREAM_BITRATES_KBPS:
            return False, "송출 비트레이트를 목록에서 골라 주세요."
        rec = S.RECORDERS[channel]
        if not rec.status()["recording"]:
            return False, (f"채널 {channel} 녹화를 먼저 시작하세요. "
                           "녹화 중인 신호를 나눠 송출합니다.")
        if not rec.monitor_feed:
            return False, "송출 피드가 없습니다. 녹화를 다시 시작해 주세요."
        key = (stream_key or "").strip() or S.load_saved_stream_key()
        if not key:
            return False, "유튜브 스트림 키를 넣어 주세요."
        S.register_secret(key)     # 로그·화면에 키가 남지 않게
        if save_key:
            S.save_stream_key(key)
        else:
            S.clear_saved_stream_key()
        venc, _used = S.h264_encoder_args(
            gpu, f"{bitrate_kbps}k", realtime=True)
        src = ["-fflags", "nobuffer", "-flags", "low_delay",
               "-probesize", "1000000", "-analyzeduration", "1000000",
               "-i", f"tcp://127.0.0.1:{S.MONITOR_OUT_BASE + channel}"]
        base = S.STREAM_RTMP_BASE.strip()
        if base == "null":
            dest = ["-f", "null", "-"]          # 시험용 널 출력
        elif base.startswith("file:"):
            dest = ["-f", "flv", base[5:]]       # 시험용 파일 출력
        else:
            dest = ["-f", "flv", "-flvflags", "no_duration_filesize",
                    base.rstrip("/") + "/" + key]
        cmd = [S.FFMPEG, "-hide_banner", "-loglevel", "error", *src,
               *venc, "-g", "60", "-keyint_min", "60",
               "-sc_threshold", "0",
               "-c:a", "aac", "-b:a", "160k", "-ar", "48000", "-ac", "2",
               *dest]
        try:
            proc = S._popen_hidden(cmd, stdin=S.subprocess.PIPE,
                                    stdout=S.subprocess.DEVNULL,
                                    stderr=S.subprocess.PIPE)
        except Exception as e:
            return False, f"ffmpeg 실행 실패: {e}"
        with self.lock:
            self.proc = proc
            self.channel = channel
            self.bitrate_kbps = bitrate_kbps
            self.started = S.time.time()
            self._key = key
            self.error = ""
        S.threading.Thread(target=self._watch, args=(proc,),
                         daemon=True).start()
        # lock 없이 바로 죽었는지 확인한다 (실패 사유를 읽을 시간을 준다)
        end = S.time.time() + 1.2
        while S.time.time() < end and proc.poll() is None:
            S.time.sleep(0.05)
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
            S.log_event("stream", "\n".join(tail[-3:]))


STREAMER = StreamManager()
