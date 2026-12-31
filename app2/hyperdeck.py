"""Blackmagic HyperDeck 제어 — TCP 9993 프로토콜 · FTP 가져오기/보내기 · 두 대 관리 (v2.4.2 #20: server.py 에서 분리).

HYPERDECK_TMP_DIR 는 server.py 가 DATA_DIR 로 정하고, 이 모듈은 값을 참조한다
(상수는 server.py 쪽 정의를 그대로 둔다). 실장비 잠금·장치 레지스트리는 ``S`` 로 읽는다.
HYPERDECKS 싱글턴은 이 모듈에서 만들고 server.py 가 re-export 한다.
"""
from ._server_ns import S
HYPERDECK_CONTROL_PORT = 9993


HYPERDECK_FTP_PORT = int(S.os.environ.get("PLAYRECODER_HYPERDECK_FTP_PORT", "21"))


HYPERDECK_TMP_DIR = S.APP_DATA / "hyperdeck_tmp"


def parse_hyperdeck_host(value):
    """'192.168.100.11' 또는 '192.168.100.11:9993' -> (호스트, 제어 포트)."""
    text = (value or "").strip()
    if not text:
        return "", S.HYPERDECK_CONTROL_PORT
    if ":" in text:
        host, _, port = text.rpartition(":")
        if host and port.isdigit():
            return host.strip(), int(port)
    return text, S.HYPERDECK_CONTROL_PORT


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
    reason = S.HYPERDECK_ERRORS.get(code) or (title or "알 수 없는 오류")
    return f"응답 {code} · {reason}"


def hyperdeck_ok(code):
    """성공은 200, 201~299. (500~599는 상태 알림이라 명령 응답이 아니다)"""
    return code == 200 or 201 <= code <= 299


def _parse_protocol_block(lines):
    """하이퍼덱 응답 블록을 (코드, 제목, {키: 값}, 원문 줄들)로 나눈다."""
    if not lines:
        return 0, "", {}, []
    m = S.re.match(r"(\d{3})\s*(.*)", lines[0])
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
        self.lock = S.threading.RLock()
        self.sock = None
        self.rfile = None
        self.host = ""
        self.port = S.HYPERDECK_CONTROL_PORT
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
        host, port = S.parse_hyperdeck_host(ip_text)
        if not host:
            return False, "IP 주소를 넣어 주세요. 예: 192.168.100.11"
        with self.lock:
            self._close_locked()
            self.host, self.port, self.ip_text = host, port, ip_text.strip()
            try:
                self.sock = S.socket.create_connection((host, port), timeout=4)
                self.sock.settimeout(4)
                self.rfile = self.sock.makefile("r", encoding="utf-8",
                                                errors="replace", newline="\n")
                # 접속하면 500 connection info 블록이 먼저 온다
                code, title, fields, _l = S._parse_protocol_block(self._read_block_locked())
                if not S.hyperdeck_ok(code) and code != 500:
                    # 120 connection failed 등은 "연결됨"으로 보이면 안 된다
                    self._close_locked()
                    self.state = "연결 안 됨"
                    self.error = ("하이퍼덱이 연결을 거부했습니다 ("
                                  + S.hyperdeck_error_text(code, title) + ")")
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
        return S._hyperdeck_release(self, owner=owner or None, lease_id=lease_id,
                                  reason=reason)

    def _confirm_state_locked(self, action):
        raw = (self.raw_status or "").lower()
        expected = S._HD_EXPECTED_STATE.get(action, "")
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
            "expected_state": S._HD_EXPECTED_STATE.get(action, ""),
            "observed_state": self.raw_status or "",
            "observed_label": self.state, "at": S.time.time(),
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
            code, title, fields, lines = S._parse_protocol_block(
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
        lock_owner = str(owner or S._hyperdeck_lock_owner(action) or "operator")
        if not self.connected or not self.sock:
            return self._offline_command(action, lock_owner)
        # v2.4.1: 재생/녹화는 배타 전송 잠금을 먼저 얻는다(fail-closed)
        if action in ("play", "record"):
            res = S._hyperdeck_acquire(self, lock_owner, action)
            if not res.get("ok"):
                self.last_lock_conflict = res
                self.last_command = {
                    "action": action, "owner": lock_owner,
                    "command_sent": False, "acknowledged": False,
                    "state_confirmed": False, "code": res.get("code", S.RESOURCE_LOCKED),
                    "reason": res.get("reason", "resource_locked"),
                    "blocked_by": res.get("owner"),
                    "resource": res.get("resource", self._lease_resource),
                    "expected_state": S._HD_EXPECTED_STATE.get(action, ""),
                    "observed_state": self.raw_status or "",
                    "observed_label": self.state,
                    "message": res.get("message", ""), "at": S.time.time(),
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
                    if S.hyperdeck_ok(c2) or c2 == 200:
                        code, title, _f, _l = self._command_locked(cmds[action])
                    else:
                        if action in ("play", "record"):
                            self._release_transport_lease_locked(reason="command_rejected")
                        self.last_command = {
                            "action": action, "owner": lock_owner,
                            "command_sent": sent, "acknowledged": False,
                            "state_confirmed": False, "ack_code": c2,
                            "ack_title": t2, "expected_state": S._HD_EXPECTED_STATE.get(action, ""),
                            "observed_state": self.raw_status or "",
                            "observed_label": self.state, "at": S.time.time(),
                        }
                        return False, ("하이퍼덱의 원격 제어를 켤 수 없습니다 ("
                                       + S.hyperdeck_error_text(c2, t2) + "). "
                                       "덱 화면의 SETUP › Remote에서 켜 주세요.")
                if not S.hyperdeck_ok(code):
                    if action in ("play", "record"):
                        self._release_transport_lease_locked(reason="command_rejected")
                    self.last_command = {
                        "action": action, "owner": lock_owner,
                        "command_sent": sent, "acknowledged": False,
                        "state_confirmed": False, "ack_code": code,
                        "ack_title": title, "expected_state": S._HD_EXPECTED_STATE.get(action, ""),
                        "observed_state": self.raw_status or "",
                        "observed_label": self.state, "at": S.time.time(),
                    }
                    return False, (f"하이퍼덱이 {labels[action]} 명령을 거부했습니다. ("
                                   + S.hyperdeck_error_text(code, title) + ")")
                S.time.sleep(0.2)
                self._refresh_locked()
                confirmed = self._confirm_state_locked(action)
                self.last_command = {
                    "action": action, "owner": lock_owner,
                    "command_sent": True, "acknowledged": True,
                    "state_confirmed": bool(confirmed),
                    "ack_code": code, "ack_title": title,
                    "expected_state": S._HD_EXPECTED_STATE.get(action, ""),
                    "observed_state": self.raw_status or "",
                    "observed_label": self.state,
                    "lease_id": self._lease_id,
                    "resource": self._lease_resource,
                    "at": S.time.time(),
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
                    "expected_state": S._HD_EXPECTED_STATE.get(action, ""),
                    "observed_state": self.raw_status or "",
                    "observed_label": self.state, "at": S.time.time(),
                }
                return False, f"{labels[action]} 실패: {e}"

    def _refresh_locked(self):
        """transport info + slot info로 상태·타임코드·남은 시간을 갱신한다."""
        code, _t, f, _l = self._command_locked("transport info")
        if S.hyperdeck_ok(code):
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
            if S.hyperdeck_ok(code):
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
        self.decks = {1: S.HyperDeck(1), 2: S.HyperDeck(2)}
        self.together_started = set()  # PC 녹화와 같이 시작한 하이퍼덱 번호
        self.jobs = []
        self.jobs_lock = S.threading.Lock()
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
            "code": res.get("code", S.RESOURCE_LOCKED),
            "reason": res.get("reason", "resource_locked"),
            "blocked_by": res.get("owner"),
            "resource": res.get("resource", f"hyperdeck:{deck.index}"),
            "expected_state": S._HD_EXPECTED_STATE.get(action, ""),
            "observed_state": deck.raw_status or "",
            "observed_label": deck.state,
            "message": res.get("message", ""), "at": S.time.time(),
        }
        return False, res.get("message") or f"RESOURCE_LOCKED: 하이퍼덱 {deck.index}"

    def _ensure_connected(self, index):
        """연결이 안 돼 있으면 저장된 IP로 붙어 본다. (덱, 오류문) 반환."""
        deck = self._deck(index)
        if deck is None:
            return None, "하이퍼덱은 1 또는 2입니다."
        if deck.status(refresh=False)["connected"]:
            return deck, ""
        ip = str(S.load_settings().get(f"hyperdeck{int(index)}_ip") or "").strip()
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
        res = S._hyperdeck_acquire(deck, lock_owner, "play",
                                 priority=S.PRIORITY_MONITORING)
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
                    if not S.hyperdeck_ok(code):
                        deck._release_transport_lease_locked(reason="cue_failed")
                        return False, ("클립을 고르지 못했습니다 ("
                                       + S.hyperdeck_error_text(code, title) + ")")
                code, title, _f, _l = deck._command_locked("play")
                if not S.hyperdeck_ok(code):
                    deck._release_transport_lease_locked(reason="cue_failed")
                    return False, ("재생 명령 실패 ("
                                   + S.hyperdeck_error_text(code, title) + ")")
                S.time.sleep(0.4)      # 첫 프레임이 SDI로 나올 시간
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
                    "at": S.time.time(),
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
        res = S._hyperdeck_acquire(deck, lock_owner, "play", priority=S.PRIORITY_PGM)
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
                if not S.hyperdeck_ok(code):
                    deck._release_transport_lease_locked(reason="play_clip_failed")
                    return False, ("클립을 고르지 못했습니다 ("
                                   + S.hyperdeck_error_text(code, title) + ")")
                code, title, _f, _l = deck._command_locked("play")
                if not S.hyperdeck_ok(code):
                    deck._release_transport_lease_locked(reason="play_clip_failed")
                    return False, ("재생 명령 실패 ("
                                   + S.hyperdeck_error_text(code, title) + ")")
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
                    "resource": deck._lease_resource, "at": S.time.time(),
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
            ip = S.load_settings().get(f"hyperdeck{deck.index}_ip", "")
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
            settings = S.load_settings()
            host, _p = S.parse_hyperdeck_host(
                settings.get(f"hyperdeck{deck.index}_ip", ""))
        if not host:
            raise ConnectionError("하이퍼덱 IP가 없습니다. 먼저 IP를 넣고 연결하세요.")
        ftp = S.ftplib.FTP()
        ftp.connect(host, S.HYPERDECK_FTP_PORT, timeout=10)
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
                        base = S.Path(name).name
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
        src = S.Path(path or "").expanduser()
        if not src.is_file():
            return False, "전송할 파일을 찾을 수 없습니다. 파일을 고르거나 PC 경로를 넣어 주세요.", None
        job = self._new_job(deck.index, "upload", src.name)
        S.threading.Thread(target=self._upload_worker, args=(deck, src, job),
                         daemon=True).start()
        return True, f"{src.name} 변환 후 하이퍼덱 {index}로 전송합니다.", dict(job)

    def _convert_h264(self, src, job):
        """하이퍼덱에서 재생되게 H.264 MP4로 변환한다. 진행률을 작업에 반영."""
        S.HYPERDECK_TMP_DIR.mkdir(parents=True, exist_ok=True)
        dest = S.HYPERDECK_TMP_DIR / (src.stem + ".mp4")
        info = S.probe(src) or {}
        duration = float(info.get("duration") or 0)
        enc_args, _choice = S.h264_encoder_args(
            S.load_settings().get("gpu", "auto"), "25M", realtime=False)
        cmd = [S.FFMPEG, "-hide_banner", "-loglevel", "error", "-y",
               "-i", str(src),
               "-vf", "scale='min(1920,iw)':'min(1080,ih)':"
                      "force_original_aspect_ratio=decrease,"
                      "pad=ceil(iw/2)*2:ceil(ih/2)*2,fps=30000/1001",
               *enc_args, "-profile:v", "high",
               "-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-ac", "2",
               "-movflags", "+faststart",
               "-progress", "pipe:1", "-nostats", str(dest)]
        self._update_job(job, phase="H.264 변환 중", progress=0)
        proc = S._popen_hidden(cmd, stdout=S.subprocess.PIPE,
                                stderr=S.subprocess.PIPE, text=True)
        tail = []
        def _drain_err():
            for line in proc.stderr:
                tail.append(line.rstrip())
        S.threading.Thread(target=_drain_err, daemon=True).start()
        for line in proc.stdout:
            m = S.re.match(r"out_time_ms=(\d+)", line.strip())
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
        base = S.Path(name or "").name
        if not base:
            return False, "가져올 파일을 고르세요.", None
        dest_dir = S.Path(folder or "").expanduser() if folder else S.APP_DATA / "recordings"
        if not dest_dir.is_absolute():
            dest_dir = S.APP_DATA / dest_dir
        job = self._new_job(deck.index, "download", base)
        S.threading.Thread(target=self._download_worker,
                         args=(deck, base, dest_dir, job), daemon=True).start()
        return True, f"하이퍼덱 {index}에서 {base} 가져옵니다.", dict(job)

    def _download_worker(self, deck, name, dest_dir, job):
        try:
            dest_dir.mkdir(parents=True, exist_ok=True)
            # 이미 있는 파일은 덮어쓰지 않고 번호를 붙인다 (녹화 파일 보호)
            stem, suffix = S.Path(name).stem, S.Path(name).suffix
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
            S.os.replace(tmp, dest)     # 다 받은 뒤에야 최종 이름으로 바꾼다
            self._update_job(job, phase="가져오기 완료", progress=100,
                             state="완료", result=str(dest))
        except Exception as e:
            try:
                if 'tmp' in dir() and S.Path(tmp).exists():
                    S.Path(tmp).unlink()
            except OSError:
                pass
            self._update_job(job, phase="실패", state="실패", error=str(e))


HYPERDECKS = HyperDeckManager()


def hyperdeck_summary():
    """녹화 탭에 보여 줄 하이퍼덱 상태 (네트워크 조회 없이 마지막 값).

    같이 녹화 중인지도 알려 주어, PC 녹화는 멈췄는데 덱은 계속 도는 상황을
    화면에서 바로 볼 수 있게 한다 (1단계: 녹화 실패 알림).
    """
    out = {}
    for idx, deck in S.HYPERDECKS.decks.items():
        try:
            st = deck.status(refresh=False)
        except Exception:
            continue
        out[str(idx)] = {"connected": st["connected"], "state": st["state"],
                         "error": st["error"],
                         "together": idx in S.HYPERDECKS.together_started}
    return out
