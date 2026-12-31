"""녹화 — Recorder(채널 1·2) · FeedBroker(모니터·송출 공용 피드) · fMP4 펌프 · MKV→MP4 리먹스 (v2.4.2 #20: server.py 에서 분리).

server.py 전역(FFMPEG·RECORDERS 를 쓰는 잠금/로그 함수·disk_guard·probe·h264_encoder_args
등)은 ``S.<이름>`` 으로 호출 시점에 읽는다. RECORDERS/FEED_BROKERS 인스턴스는 이
모듈에서 만들고 server.py 가 import 해 그대로 re-export 한다(같은 객체).
"""
from ._server_ns import S
def pump_fmp4(stdout, on_init, on_box, on_ready=None):
    """fMP4 스트림을 MP4 박스 경계로 잘라 초기화 세그먼트와 조각으로 나눈다.

    늦게 붙은 브라우저가 조각 중간부터 받으면 재생을 못 하므로 항상 박스
    경계(moof 시작)부터 받게 하고, ftyp+moov(초기화 세그먼트)는 따로 보관한다.
    녹화 미리보기와 프로그램 미리보기가 같은 함수를 쓴다.
    """
    buf = bytearray()
    init_done = False
    reader = getattr(stdout, "read1", stdout.read)
    while True:
        # read1은 지금 있는 만큼만 돌려준다 (read는 64KB가 모일 때까지 기다린다)
        chunk = reader(65536)
        if not chunk:
            return
        buf += chunk
        while len(buf) >= 8:
            size = int.from_bytes(buf[0:4], "big")
            typ = bytes(buf[4:8])
            header = 8
            if size == 1:
                if len(buf) < 16:
                    break
                size = int.from_bytes(buf[8:16], "big")
                header = 16
            elif size == 0:
                size = len(buf)
            if size < header:
                # 박스 형식이 아니면 그대로 흘려보낸다
                if not init_done:
                    init_done = True
                    if on_ready:
                        on_ready()
                on_box(bytes(buf))
                buf = bytearray()
                break
            if len(buf) < size:
                break
            box = bytes(buf[:size])
            del buf[:size]
            if not init_done:
                on_init(box)
                if typ == b"moov":
                    init_done = True
                    if on_ready:
                        on_ready()
                continue
            on_box(box)
        if not init_done and len(buf) > 4 * 1024 * 1024:
            # 초기화 세그먼트를 못 찾아도 스트림은 계속 흘려보낸다
            init_done = True
            if on_ready:
                on_ready()
            on_box(bytes(buf))
            buf = bytearray()


def _unique_recording_outfile(folder_p, base, ext):
    """녹화 파일 이름이 겹치지 않게 <base>, <base>_1, <base>_2 … 를 고른다.

    최종 파일(.mp4/.mxf)과 MKV 작업 파일(.part.mkv) 둘 다 검사한다.
    (예전에는 base.part.mkv 만 검사해서, 끝내기 번호(_1 등)의 .part.mkv 가
    남아 있으면 같은 이름을 반복해 고르며 무한 링을 돌았다.)
    """
    outfile = folder_p / (base + ext)
    n = 1
    while outfile.exists() or outfile.with_suffix(".part.mkv").exists():
        outfile = folder_p / f"{base}_{n}{ext}"
        n += 1
    return outfile


def _remux_duration_ok(work, tmp):
    """리먹스 결과(tmp MP4)의 길이가 원본(work MKV)과 맞는지 ffprobe 로 확인한다.

    반환: (ok, 사유). 길이를 읽지 못하거나 너무 짧으면 실패 — 잘린 MP4 로
    원본 MKV 를 대신하지 않게 한다.
    """
    try:
        if not S.Path(tmp).exists() or S.Path(tmp).stat().st_size <= 0:
            return False, "리먹스 결과 파일이 비어 있습니다"
    except OSError as e:
        return False, f"리먹스 결과를 확인할 수 없습니다: {e}"
    src = S.probe(str(work)) or {}
    dst = S.probe(str(tmp)) or {}
    try:
        src_d = float(src.get("duration") or 0)
        dst_d = float(dst.get("duration") or 0)
    except (TypeError, ValueError):
        return False, "길이를 읽지 못했습니다"
    if src_d <= 0:
        return False, "원본 길이를 읽지 못해 확인할 수 없습니다"
    if dst_d <= 0:
        return False, "리먹스 결과의 길이를 읽지 못했습니다"
    # 컨테이너 경계에서 1~2프레임 차이는 날 수 있어, 1초 또는 2% 중 큰 값까지 허용
    tol = max(1.0, src_d * 0.02)
    if abs(src_d - dst_d) > tol:
        return False, (f"길이가 맞지 않습니다 (원본 {src_d:.1f}초 → "
                            f"리먹스 {dst_d:.1f}초)")
    return True, ""


class Recorder:
    """채널 하나를 녹화한다. 2채널 동시 녹화는 Recorder 두 개로 한다.

    녹화 중에는 같은 ffmpeg 한 개가 입력을 한 번만 열어 세 갈래로 나눈다:
    녹화 파일 + 브라우저 미리보기(fMP4) + 덱링크 모니터 출력.
    같은 입력 포트를 미리보기/모니터용으로 또 열면 카드가 막으므로,
    반드시 한 파이프라인에서 갈라야 녹화 중에도 미리보기와 모니터가 산다.

    H.264/H.265는 MP4(+faststart)로 바로 쓰지 않고 **MKV로 녹화한 뒤** 정지할 때
    MP4로 리먹스한다. +faststart는 녹화가 끝난 뒤 파일 전체를 다시 쓰기 때문에
    긴 파일에서 15초 안에 끝나지 않고, 그때 강제 종료하면 moov가 없어 파일
    전체가 재생 불가가 된다. MKV는 조각(cluster) 단위라 도중에 죽어도 재생된다.
    """

    def __init__(self, channel=1):
        self.channel = channel
        self.proc = None
        self.started = 0.0
        self.outfile = ""
        self.workfile = ""
        self.codec = ""
        self.resolution = "hd"
        self.device = ""
        self.source_kind = ""
        self.error = ""
        # v2.4.1: 실장비 입력 잠금(녹화 중 같은 입력 포트를 다른 소유자가 못 열게)
        self._lock_resource = ""
        self._lock_lease = None
        self.last_lock_conflict = None
        self.state = "idle"      # idle / starting / recording / saving
        self.stderr_tail = []
        self.exit_code = None
        self.stop_requested = False
        self.disk_warning = ""
        self.alert = {}          # {"id": n, "text": 사유} — 화면이 한 번만 띄운다
        self._alert_seq = 0
        # self.lock 안에서는 절대 기다리지 않는다. 상태 조회(pollRecord)가
        # 녹화 시작·정지에 막히면 화면이 1초씩 멈춘 것처럼 보인다.
        self.lock = S.threading.Lock()
        self.io_lock = S.threading.Lock()      # ffmpeg stderr 꼬리
        self._finalize_lock = S.threading.Lock()
        # 미리보기 구독자(브라우저 연결)들과 fMP4 초기화 세그먼트(ftyp+moov)
        self._subs = []
        self._subs_lock = S.threading.Lock()
        self._init_seg = b""
        self._init_ready = S.threading.Event()
        self.monitor_device = ""
        self.monitor_feed = False
        self.monitor_error = ""

    # --- 상태 --------------------------------------------------------------
    STATE_LABELS = {"idle": "녹화 대기", "starting": "시작 중",
                    "recording": "녹화 중", "saving": "저장 중"}

    def _alive_locked(self):
        return self.proc is not None and self.proc.poll() is None

    def status(self):
        with self.lock:
            state = self.state
            alive = self._alive_locked()
            if state in ("recording", "starting") and not alive:
                # 이미 끝났는데 아직 마무리 전이면 저장 중으로 본다
                state = "saving"
            return {
                "channel": self.channel,
                "recording": bool(alive and state in ("recording", "starting")),
                "saving": state == "saving",
                "state": state,
                "state_label": self.STATE_LABELS.get(state, state),
                "elapsed": (S.time.time() - self.started)
                if state in ("recording", "starting") else 0,
                "outfile": self.outfile,
                "workfile": self.workfile,
                "codec": self.codec,
                "device": self.device,
                "source_kind": self.source_kind,
                "error": self.error,
                "alert": dict(self.alert) if self.alert else {},
                "exit_code": self.exit_code,
                "disk_warning": self.disk_warning,
                "preview_clients": len(self._subs),
                "monitor_feed": bool(alive and self.monitor_feed),
                "monitor_device": self.monitor_device if alive else "",
                "monitor_error": self.monitor_error,
                "lock": {"resource": getattr(self, "_lock_resource", ""),
                         "lease_id": getattr(self, "_lock_lease", None),
                         "owner": f"record_ch{self.channel}",
                         "conflict": getattr(self, "last_lock_conflict", None)},
            }

    def _acquire_hw_lock(self, device):
        """DeckLink 입력 포트 잠금 획득 (실패 시 RESOURCE_LOCKED 충돌 dict)."""
        self.last_lock_conflict = None
        lm = S._hardware_locks()
        if lm is None:
            return None
        resource = S._decklink_lock_resource("rec_in", device, "in")
        # v2.4.2: 낮은 우선순위의 입력 미리보기(/preview) 잠금이 있으면 거둬 가고 녹화가 선점한다.
        try:
            held = lm.owner_of(resource)
            if (held and held.get("owner") == S.PREVIEW_LOCK_OWNER
                    and (held.get("meta") or {}).get("source") == "/preview"):
                lm.release(resource, owner=S.PREVIEW_LOCK_OWNER,
                           lease_id=held.get("lease_id"),
                           reason="preempted_by_recording")
                S.log_event(f"rec{self.channel}",
                          f"입력 미리보기 잠금을 거둬 가고 녹화가 선점: {resource}")
        except Exception:
            pass
        res = lm.acquire(resource, f"record_ch{self.channel}",
                         priority=S.PRIORITY_RECORD, ttl=None, engine="recording",
                         meta={"role": "rec_in", "channel": self.channel,
                               "device": str(device or "")})
        if not res.get("ok"):
            conflict = S._lock_conflict_dict(res)
            self.last_lock_conflict = conflict
            return conflict
        self._lock_resource = resource
        self._lock_lease = res.get("lease_id")
        return None

    def _release_hw_lock(self, lease_id=None, reason="released"):
        if lease_id is not None and lease_id != self._lock_lease:
            return
        token = self._lock_lease
        resource = self._lock_resource
        self._lock_resource = ""
        self._lock_lease = None
        if not resource or not token:
            return
        lm = S._hardware_locks()
        if lm is not None:
            try:
                lm.release(resource, owner=f"record_ch{self.channel}",
                           lease_id=token, reason=reason)
            except Exception:
                pass

    def _set_alert(self, text):
        """화면에 띄우고 소리로 알릴 사유를 남긴다 (지우지 않고 번호만 올린다)."""
        if not text:
            return
        with self.lock:
            self._alert_seq += 1
            self.alert = {"id": self._alert_seq, "text": text}
            self.error = text
        S.log_event(f"rec{self.channel}", "경고: " + text)

    PROGRESS_RE = S.re.compile(r"^(frame|size|video|bitrate|out_time|total_size|"
                             r"dup_frames|drop_frames|speed|progress)=")

    def _error_reason(self):
        """ffmpeg stderr에서 사람에게 보여 줄 사유 한 줄을 고른다.

        ffmpeg은 진행 표시(frame=… size=…)를 stderr에 계속 찍으므로 그대로
        마지막 줄을 쓰면 사유가 아니라 진행률이 남는다.
        """
        with self.io_lock:
            lines = [line.strip() for line in self.stderr_tail if line.strip()]
        lines = [line for line in lines if not self.PROGRESS_RE.match(line)]
        if not lines:
            return "알 수 없는 오류"
        keyword = S.re.compile(r"error|invalid|failed|not found|no such|"
                             r"permission|unable|cannot|refused|could not", S.re.I)
        for line in reversed(lines):
            if keyword.search(line):
                return S.mask_secrets(line)[:400]
        return S.mask_secrets(lines[-1])[:400]

    def _stderr_text(self):
        with self.io_lock:
            return "\n".join(self.stderr_tail[-20:])

    # --- 미리보기 스트림 구독 (녹화 중 미리보기) ---
    def subscribe_preview(self):
        """미리보기 연결 하나를 등록한다. (큐, 초기화 세그먼트) 반환."""
        q = S.queue.Queue(maxsize=300)
        with self._subs_lock:
            self._subs.append(q)
            init = self._init_seg
        return q, init

    def unsubscribe_preview(self, q):
        with self._subs_lock:
            if q in self._subs:
                self._subs.remove(q)

    def _broadcast_preview(self, chunk):
        with self._subs_lock:
            subs = list(self._subs)
        for q in subs:
            try:
                q.put_nowait(chunk)
            except S.queue.Full:
                # 느린 연결은 오래된 조각을 버리고 최신 화면을 따라간다
                try:
                    q.get_nowait()
                    q.put_nowait(chunk)
                except Exception:
                    pass

    def _preview_reader(self, proc):
        """ffmpeg stdout(fMP4)을 읽어 구독자들에게 나눠준다.

        늦게 붙은 브라우저도 재생할 수 있게 ftyp+moov(초기화 세그먼트)를
        따로 보관했다가 새 구독자에게 먼저 보낸다.
        """
        def _on_init(box):
            with self._subs_lock:
                self._init_seg += box

        def _on_ready():
            self._init_ready.set()

        try:
            S.pump_fmp4(proc.stdout, _on_init, self._broadcast_preview, _on_ready)
        except Exception:
            pass
        finally:
            self._init_ready.set()
            self._broadcast_preview(None)  # 연결 종료 신호

    # --- 시작 --------------------------------------------------------------
    def _source_interlaced(self, source_kind, source_url):
        """XDCAM HD422(1080i)로 담을 때 스케일에 interl=1을 넣을지 판단한다.

        SDI HD 입력은 방송 표준대로 인터레이스인 경우가 대부분이고,
        파일·인터넷 주소는 필드 정보를 읽어 확인한다. 확인 못 하면 넣지 않는다
        (프로그레시브 영상에 interl=1을 넣으면 세로가 뭉개진다).
        """
        if source_kind == "decklink":
            return self.resolution == "hd"
        if source_kind == "url" and source_url:
            info = S.probe(source_url) or {}
            return info.get("field_order") in ("tt", "bb", "tb", "bt")
        return False

    def start(self, device, codec, folder, name, resolution="hd", gpu="auto",
              source_kind="decklink", source_url="", monitor_device=""):
        with self.lock:
            if self._alive_locked():
                return False, f"채널 {self.channel}은 이미 녹화 중입니다."
            if self.state == "saving":
                return False, (f"채널 {self.channel}은 앞 녹화를 저장하는 중입니다. "
                               "잠시 뒤 다시 눌러 주세요.")
            self.state = "starting"
            self.error = ""
            self.last_lock_conflict = None
            self.stop_requested = False
            self.exit_code = None
            self.disk_warning = ""
        try:
            ok, msg = self._start(device, codec, folder, name, resolution, gpu,
                                  source_kind, source_url, monitor_device)
            # GPU 인코더 세션 한도(NVENC 8개 등)로 실패하면 CPU로 한 번 더 시도한다
            if not ok and gpu != "cpu" and S.encoder_limit_error(msg):
                self._set_alert(f"채널 {self.channel} GPU 인코더 한도에 걸려 "
                                "CPU 인코딩으로 다시 시작합니다.")
                with self.lock:
                    self.state = "starting"
                ok, msg = self._start(device, codec, folder, name, resolution,
                                      "cpu", source_kind, source_url,
                                      monitor_device)
            return ok, msg
        except Exception as e:      # 어떤 이유로든 '시작 중'에 갇히지 않게
            with self.lock:
                self.state = "idle"
            self._release_hw_lock(reason="start_error")
            self._set_alert(f"채널 {self.channel} 녹화 시작 실패: {e}")
            return False, f"녹화 시작 실패: {e}"

    def _start(self, device, codec, folder, name, resolution, gpu,
               source_kind, source_url, monitor_device):
        if device == "__test__":
            source_kind = "test"
        # 같은 덱링크 입력 포트를 두 채널이 동시에 열 수 없으므로 막는다
        # (NDI·인터넷 주소·테스트 신호는 같은 소스 동시 사용 허용)
        if source_kind == "decklink" and device:
            for other in S.RECORDERS.values():
                if other is self:
                    continue
                st = other.status()
                if other.device == device and st["source_kind"] == "decklink" \
                        and st["recording"]:
                    return self._abort(
                        f"채널 {other.channel}이 같은 입력 포트로 녹화 중입니다: {device}")
        # v2.4.1: 입력 포트 배타 잠금 — 다른 소유자(다른 채널·미리보기 등)가 쓰면 fail-closed
        if source_kind == "decklink" and device:
            conflict = self._acquire_hw_lock(device)
            if conflict is not None:
                return self._abort(conflict.get("message") or
                                   f"RESOURCE_LOCKED: {device}")
        src, src_err = S.source_input_args(
            source_kind, device, source_url, self.channel, resolution)
        if src_err:
            return self._abort(src_err)
        folder_p = S.Path(folder or "recordings").expanduser()
        if not folder_p.is_absolute():
            folder_p = S.APP_DATA / folder_p
        try:
            folder_p.mkdir(parents=True, exist_ok=True)
        except Exception as e:
            return self._abort(f"저장 폴더를 만들 수 없습니다: {e}")
        # 저장 공간 점검: 남은 공간이 거의 없으면 시작하지 않고, 적으면 경고
        block, warn = S.disk_guard(codec, resolution, str(folder_p))
        if block:
            return self._abort(block)
        stamp = S.time.strftime("%Y%m%d_%H%M%S")
        base = S.re.sub(r'[\\/:*?"<>|]', "_", (name or "").strip()) or f"REC_{stamp}"
        base = f"{base}_CH{self.channel}"  # 파일 이름에 채널 구분
        ext = ".mxf" if codec == "xdcam" else ".mp4"
        outfile = S._unique_recording_outfile(folder_p, base, ext)
        # H.264/H.265는 MKV에 먼저 쓰고, 정지할 때 MP4로 리먹스한다
        workfile = "" if codec == "xdcam" else str(outfile.with_suffix(".part.mkv"))

        # 모니터 출력: 각 채널은 자기 신호를 로컬 피드로 내보내고 모니터 출력
        # 프로세스가 선택된 채널을 받아 덱링크 모니터 포트로 내보낸다.
        monitor_device = (monitor_device or "").strip()
        monitor_error = ""
        monitor_feed = True
        ok_feed, feed_err = S.FEED_BROKERS[self.channel].ensure()
        if not ok_feed:
            monitor_feed = False
            monitor_error = feed_err

        w, h = S.RESOLUTIONS.get(resolution, S.RESOLUTIONS["hd"])
        src_interlaced = codec == "xdcam" and self._source_interlaced(
            source_kind, source_url)
        if codec == "xdcam":
            # XDCAM HD422는 HD 규격이라 4K 선택 시에도 1920x1080으로 저장.
            # -top은 FFmpeg 6.1에서 deprecated → 9에서 제거됐고, 넣으면 인코더가
            # 아예 열리지 않는다. setfield=tff로 1080i(TFF)를 명시하고,
            # 프레임레이트를 29.97로 고정해야 HD422 규격(1080i59.94)을 벗어나지 않는다.
            rec_scale = "scale=1920:1080" + (":interl=1" if src_interlaced else "")
            enc = ["-c:v", "mpeg2video", "-pix_fmt", "yuv422p",
                   "-b:v", "50M", "-minrate", "50M", "-maxrate", "50M",
                   "-bufsize", "17825792", "-g", "15", "-bf", "2",
                   "-flags", "+ildct+ilme",
                   "-r", "30000/1001",
                   "-c:a", "pcm_s24le", "-ar", "48000", "-ac", "2",
                   "-f", "mxf"]
        else:
            rec_scale = f"scale={w}:{h}"
            mbps = S.CODEC_VIDEO_MBPS.get(codec, S.CODEC_VIDEO_MBPS["h264"]) \
                .get(resolution, 25.0)
            bitrate = f"{mbps:g}M"
            venc, used_gpu = S.h264_encoder_args(gpu, bitrate, codec=codec)
            enc = [*venc, "-g", "60",
                   "-c:a", "aac", "-b:a", "192k", "-ar", "48000",
                   # 조각을 자주 끊어 강제 종료·정전에도 앞부분이 살아남게 한다
                   "-cluster_time_limit", "500", "-f", "matroska"]

        # 입력을 한 번만 열어 녹화/미리보기/모니터로 가른다.
        # 테스트 신호는 영상·소리가 따로 들어오므로 소리는 두 번째 입력.
        audio_in = "1:a" if source_kind == "test" else "0:a"
        branches = 3 if monitor_feed else 2
        vlabels = "".join(f"[v{i}]" for i in range(branches))
        alabels = "".join(f"[a{i}]" for i in range(branches))
        filt = (f"[0:v]split={branches}{vlabels};"
                f"[{audio_in}]asplit={branches}{alabels};"
                f"[v0]{rec_scale}"
                + (",setfield=tff" if codec == "xdcam" else "")
                + "[vrec];"
                "[v1]scale='min(1280,iw)':-2[vprev]")
        if monitor_feed:
            filt += ";[v2]scale='min(1920,iw)':-2[vmon]"
        # 브라우저 미리보기는 CPU(x264)로 인코딩한다. 소비자용 지포스는 동시
        # NVENC 세션이 8개로 제한되는데, 녹화 1채널이 파일·미리보기·모니터로
        # 3개를 쓰면 2채널에 유튜브·하이퍼덱까지 더해 한도에 닿는다.
        # yuv422p 입력을 그대로 받으면 libx264가 High 4:2:2로 인코딩해
        # 브라우저·일부 기기에서 재생이 안 될 수 있다. 미리보기는 yuv420p로 맞춘다.
        prev_enc = ["-c:v", "libx264", "-preset", "ultrafast",
                    "-tune", "zerolatency", "-pix_fmt", "yuv420p"]
        if S.sys.platform == "darwin":
            names = S.ffmpeg_encoder_names()
            if "libx264" not in names and "h264_videotoolbox" in names:
                # 맥의 덱링크용 ffmpeg(비GPL 빌드)에는 libx264가 없을 수 있다
                prev_enc = ["-c:v", "h264_videotoolbox", "-realtime", "1",
                            "-allow_sw", "1", "-b:v", "3M",
                            "-pix_fmt", "yuv420p"]
        rec_target = str(outfile) if codec == "xdcam" else workfile
        cmd = [S.FFMPEG, "-hide_banner", "-y", *src,
               "-filter_complex", filt,
               # 1) 녹화 파일 (H.264는 MKV에 먼저 쓴다)
               "-map", "[vrec]", "-map", "[a0]", *enc, rec_target,
               # 2) 브라우저 미리보기 (stdout fMP4)
               "-map", "[vprev]", "-map", "[a1]", *prev_enc, "-g", "30",
               "-sc_threshold", "0",
               "-c:a", "aac", "-b:a", "128k", "-ar", "48000", "-ac", "2",
               "-f", "mp4",
               "-movflags",
               "frag_keyframe+empty_moov+default_base_moof+faststart",
               "pipe:1"]
        if monitor_feed:
            # 3) 모니터 피드: 선택된 채널만 모니터 출력 프로세스가 받아
            # 덱링크 모니터 포트로 내보낸다 (전환해도 녹화는 그대로)
            mon_enc, _u2 = S.h264_encoder_args(gpu, "12M", realtime=True)
            cmd += ["-map", "[vmon]", "-map", "[a2]", *mon_enc,
                    "-g", "30", "-sc_threshold", "0",
                    "-c:a", "aac", "-b:a", "128k", "-ar", "48000",
                    "-ac", "2", "-f", "mpegts",
                    f"tcp://127.0.0.1:{S.MONITOR_FEED_BASE + self.channel}"]
        with self._subs_lock:
            self._init_seg = b""
        self._init_ready.clear()
        with self.io_lock:
            self.stderr_tail = []
        try:
            proc = S._popen_hidden(
                cmd, stdin=S.subprocess.PIPE,
                stdout=S.subprocess.PIPE, stderr=S.subprocess.PIPE)
        except Exception as e:
            return self._abort(f"ffmpeg 실행 실패: {e}")
        with self.lock:
            self.proc = proc
            self.started = S.time.time()
            self.outfile = str(outfile)
            self.workfile = workfile
            self.codec = codec
            self.resolution = resolution
            self.device = device
            self.source_kind = source_kind
            self.monitor_device = monitor_device
            self.monitor_feed = monitor_feed
            self.monitor_error = monitor_error
            self.exit_code = None
        S.log_event(f"rec{self.channel}",
                  f"녹화 시작: {outfile} (codec={codec}, source={source_kind}, "
                  f"device={device}, interlaced_scale={src_interlaced})")
        S.threading.Thread(target=self._watch, args=(proc,), daemon=True).start()
        S.threading.Thread(target=self._preview_reader,
                         args=(proc,), daemon=True).start()
        S.threading.Thread(target=self._disk_watch, args=(proc,), daemon=True).start()
        # lock을 잡지 않고 바로 죽었는지 확인한다 (사유를 읽으려면 시간이 필요하다)
        if not self._wait_started(proc, 0.9):
            reason = self._error_reason()
            self._abort(f"녹화 시작 실패: {reason}", proc=proc)
            return False, f"녹화 시작 실패: {reason}"
        with self.lock:
            self.state = "recording"
        if warn:
            self._set_alert(f"채널 {self.channel} " + warn)
        return True, str(outfile)

    def _wait_started(self, proc, timeout):
        """lock을 잡지 않고 ffmpeg가 살아 있는지 잠깐 지켜본다."""
        end = S.time.time() + timeout
        while S.time.time() < end:
            if proc.poll() is not None:
                return False
            S.time.sleep(0.05)
        return True

    def _abort(self, message, proc=None):
        """시작 실패 정리: 프로세스·빈 파일을 남기지 않고 idle로 되돌린다."""
        with self.lock:
            current = self.proc
            self.proc = None
            self.state = "idle"
            self.monitor_feed = False
            work, dest = self.workfile, self.outfile
        for p in (proc, current):
            try:
                if p is not None and p.poll() is None:
                    p.kill()
            except Exception:
                pass
        for path in (work, dest):
            try:
                if path and S.Path(path).exists() and S.Path(path).stat().st_size == 0:
                    S.Path(path).unlink()
            except OSError:
                pass
        self._set_alert(message)
        self._release_hw_lock(reason="abort")
        return False, message

    # --- 감시 --------------------------------------------------------------
    def _watch(self, proc):
        """ffmpeg stderr를 읽어 로그에 남기고, 예상치 못한 종료를 알린다."""
        try:
            for line in proc.stderr:
                if isinstance(line, bytes):
                    line = line.decode("utf-8", "replace")
                line = line.rstrip()
                with self.io_lock:
                    for part in line.replace("\r", "\n").split("\n"):
                        if part.strip():
                            self.stderr_tail.append(part.rstrip())
                    self.stderr_tail = self.stderr_tail[-40:]
                S.log_event(f"rec{self.channel}", line.replace("\r", "\n"))
        except Exception:
            pass
        code = proc.poll()
        with self.lock:
            self.exit_code = code
            unexpected = (not self.stop_requested) and (proc is self.proc)
            if unexpected:
                self.state = "saving"
        if not unexpected:
            return
        reason = self._error_reason()
        self._set_alert(f"채널 {self.channel} 녹화가 중간에 멈췄습니다 "
                        f"(ffmpeg 종료 코드 {code}): {reason}")
        S.log_event(f"rec{self.channel}", f"예상치 못한 종료 code={code}")
        self._finalize(forced=True)

    def _disk_watch(self, proc):
        """녹화 중 저장 공간을 30초마다 확인한다 (차면 미리 알린다)."""
        folder = str(S.Path(self.outfile).parent) if self.outfile else ""
        while proc.poll() is None:
            S.time.sleep(30)
            if proc.poll() is not None:
                return
            block, warn = S.disk_guard(self.codec, self.resolution, folder)
            self.disk_warning = warn or block
            if block:
                self._set_alert(f"채널 {self.channel} " + block)
            elif warn:
                S.log_event(f"rec{self.channel}", "저장 공간 경고: " + warn)

    # --- 정지·마무리 --------------------------------------------------------
    def stop(self):
        with self.lock:
            proc = self.proc
            state = self.state
            if proc is None or state not in ("recording", "starting", "saving"):
                return False, f"채널 {self.channel}은 녹화 중이 아닙니다.", self.outfile
            self.stop_requested = True
            self.state = "saving"
        timed_out = False
        if proc.poll() is None:
            try:
                proc.stdin.write(b"q")
                proc.stdin.flush()
            except Exception:
                try:
                    proc.terminate()
                except Exception:
                    pass
            try:
                proc.wait(timeout=20)
            except S.subprocess.TimeoutExpired:
                timed_out = True
                try:
                    proc.kill()
                    proc.wait(timeout=5)
                except Exception:
                    pass
        if timed_out:
            self._set_alert(f"채널 {self.channel} 녹화가 정지 명령에 응답하지 않아 "
                            "강제로 멈췄습니다. 파일 복구를 시도합니다.")
        ok, msg = self._finalize(forced=timed_out)
        with self.lock:
            self.monitor_feed = False
            self.monitor_device = ""
            outfile = self.outfile
        return ok, msg, outfile

    def _finalize(self, forced=False):
        """녹화를 마무리한다: MKV → MP4 리먹스, 실패하면 MKV를 그대로 남긴다.

        리먹스는 다시 인코딩하지 않으므로(-c copy) 길이와 상관없이 몇 초 안에
        끝난다. 그래서 '저장 중' 표시가 잠깐만 보인다.
        """
        with self._finalize_lock:
            with self.lock:
                work, dest = self.workfile, self.outfile
                proc = self.proc
                self.proc = None
                self.state = "saving"
            if proc is not None and proc.poll() is None:
                try:
                    proc.kill()
                except Exception:
                    pass
            ok = False
            if work and S.Path(work).exists() and S.Path(work).stat().st_size > 0:
                dest_p = S.Path(dest)
                tmp = dest_p.with_name(dest_p.stem + ".remux.mp4")
                cmd = [S.FFMPEG, "-hide_banner", "-loglevel", "error", "-y",
                       "-i", work, "-c", "copy", "-movflags", "+faststart",
                       "-f", "mp4", str(tmp)]
                remux_err = ""
                remux_ok = False
                try:
                    r = S._run_hidden(cmd, capture_output=True, text=True,
                                       timeout=3600)
                    remux_err = (r.stderr or "").strip()
                    if r.returncode == 0:
                        remux_ok = True
                    else:
                        remux_err = (remux_err.splitlines()[-1]
                                     if remux_err else "") \
                            or f"ffmpeg 종료 코드 {r.returncode}"
                except S.subprocess.TimeoutExpired:
                    remux_err = "MP4 마무리 시간 초과(3600초)"
                except Exception as e:
                    remux_err = str(e)
                # 종료 코드 0 이어도 길이를 확인한다: 디스크 부족·중단으로
                # 잘린 MP4 를 성공으로 보고 원본 MKV 를 지우면 녹화가 사라진다.
                if remux_ok:
                    len_ok, len_err = S._remux_duration_ok(work, tmp)
                    if not len_ok:
                        remux_ok = False
                        remux_err = len_err
                if remux_ok and tmp.exists() and tmp.stat().st_size > 0:
                    try:
                        S.os.replace(tmp, dest_p)
                        ok = True
                        message = (("강제로 멈춘 녹화를 MKV에서 복구해 MP4로 저장했습니다: "
                                    if forced else "녹화를 저장했습니다: ") + dest)
                        try:
                            S.Path(work).unlink()   # 리먹스가 끝난 작업 파일 정리
                        except OSError:
                            pass
                    except OSError as e:
                        message = f"파일을 옮기지 못했습니다: {e}"
                else:
                    # 리먹스가 실패해도 MKV는 조각 단위라 그대로 재생된다.
                    # 잘린 .remux.mp4 는 지우고 원본 MKV 를 그대로 보존한다.
                    try:
                        if tmp.exists():
                            tmp.unlink()
                    except OSError:
                        pass
                    reason = (S.mask_secrets(remux_err.splitlines()[-1])
                              if remux_err else "알 수 없는 오류")
                    with self.lock:
                        self.outfile = work
                    ok = True
                    message = ("MP4로 마무리하지 못해 MKV 파일로 남겼습니다(재생 가능): "
                               f"{work} · 사유: " + reason)
                    self._set_alert(f"채널 {self.channel} MP4 마무리 실패 — "
                                    f"원본 MKV 를 보존했습니다: {reason}")
            elif dest and S.Path(dest).exists():
                ok = S.Path(dest).stat().st_size > 0
                message = (("녹화 파일이 비어 있습니다: " + dest) if not ok
                           else (("강제로 멈춘 녹화 파일: " if forced else "녹화를 저장했습니다: ")
                                 + dest))
            else:
                message = "녹화 파일이 만들어지지 않았습니다. logs 폴더의 로그를 확인하세요."
            with self.lock:
                self.state = "idle"
                self.workfile = ""
                if ok and not forced:
                    self.error = ""
                elif not ok:
                    self.error = message
            S.log_event(f"rec{self.channel}", "마무리: " + message)
            self._release_hw_lock(reason="finalized")
            return ok, message


RECORDERS = {1: Recorder(1), 2: Recorder(2)}


RECORDER = RECORDERS[1]  # 기존 코드 호환용 (채널 1)


class FeedBroker:
    """채널 하나의 피드(모니터·송출 공용)를 중계한다.

    녹화 ffmpeg가 MPEG-TS 피드를 여기로 보내고, 모니터 출력 프로세스와
    유튜브 송출 프로세스가 각각 연결해 받아 간다. 받는 쪽이 느리거나
    없어도 녹화 쪽이 막히지 않게, 연결마다 큐를 두고 넘치면 버린다.
    """

    def __init__(self, channel):
        self.channel = channel
        self.in_sock = None
        self.out_sock = None
        self.clients = {}   # conn -> queue
        self.lock = S.threading.Lock()
        self.started = False

    def ensure(self):
        with self.lock:
            if self.started:
                return True, ""
            try:
                self.in_sock = self._listen(S.MONITOR_FEED_BASE + self.channel)
                self.out_sock = self._listen(S.MONITOR_OUT_BASE + self.channel)
            except OSError as e:
                return False, f"모니터 피드 포트를 열 수 없습니다: {e}"
            self.started = True
            S.threading.Thread(target=self._accept_feed, daemon=True).start()
            S.threading.Thread(target=self._accept_client, daemon=True).start()
            return True, ""

    @staticmethod
    def _listen(port):
        s = S.socket.socket(S.socket.AF_INET, S.socket.SOCK_STREAM)
        s.setsockopt(S.socket.SOL_SOCKET, S.socket.SO_REUSEADDR, 1)
        s.bind(("127.0.0.1", port))
        s.listen(4)
        return s

    def _accept_feed(self):
        while True:
            try:
                conn, _ = self.in_sock.accept()
            except OSError:
                return
            S.threading.Thread(target=self._pump, args=(conn,),
                             daemon=True).start()

    def _accept_client(self):
        while True:
            try:
                conn, _ = self.out_sock.accept()
            except OSError:
                return
            conn.settimeout(5)
            q = S.queue.Queue(maxsize=200)
            with self.lock:
                self.clients[conn] = q
            S.threading.Thread(target=self._client_writer, args=(conn, q),
                             daemon=True).start()

    def _drop_client(self, conn):
        with self.lock:
            self.clients.pop(conn, None)
        try:
            conn.close()
        except OSError:
            pass

    def _client_writer(self, conn, q):
        try:
            while True:
                data = q.get(timeout=30)
                if data is None:
                    break
                conn.sendall(data)
        except Exception:
            pass
        finally:
            self._drop_client(conn)

    def _pump(self, conn):
        try:
            while True:
                data = conn.recv(65536)
                if not data:
                    break
                with self.lock:
                    queues = list(self.clients.values())
                for q in queues:
                    try:
                        q.put_nowait(data)
                    except S.queue.Full:
                        pass  # 느린 쪽은 버린다 (녹화·다른 쪽 보호)
        except OSError:
            pass
        finally:
            try:
                conn.close()
            except OSError:
                pass


FEED_BROKERS = {1: FeedBroker(1), 2: FeedBroker(2)}
